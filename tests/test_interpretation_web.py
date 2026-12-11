import copy
import json
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import interpretation_layer as il  # noqa: E402
import interpretation_model as im  # noqa: E402
from dossier_v3 import add_review, validate  # noqa: E402
from test_interpretation_layer import answer, fixture  # noqa: E402

NODE = shutil.which("node")


def imported():
    d = fixture()
    payload = answer()
    payload["audience_curve"][-1]["sequence_refs"] = ["S3"]  # every point anchored, so the whole layer can reach PASS
    il.import_interpretation(d, payload)
    return d


def node(script, payload):
    """Run JS against the shared module; returns parsed stdout."""
    prelude = "const R=require('./web/interpretation-review.js');const input=JSON.parse(require('fs').readFileSync(0,'utf8'));"
    result = subprocess.run([NODE, "-e", prelude + script], input=json.dumps(payload), cwd=ROOT, text=True,
                            encoding="utf-8", errors="replace", capture_output=True)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


@unittest.skipUnless(NODE, "Node required")
class ContractTest(unittest.TestCase):
    def review_all_pass(self, data):
        js = ("let d=input;for(const c of ['sequences','audience_curve'])for(const o of d[c])"
              "d=R.review(d,c,o[R.fields[c]],'PASS','核对原片','web-editor',true);process.stdout.write(JSON.stringify(d))")
        return node(js, data)

    def test_browser_review_output_validates_in_python(self):
        reviewed = self.review_all_pass(imported())
        self.assertEqual(validate(reviewed), [])
        self.assertTrue(all(o["review_status"] == "PASS" for o in reviewed["sequences"] + reviewed["audience_curve"]))
        self.assertEqual(len(reviewed["review_history"]), 8)
        record = reviewed["review_history"][0]
        for key in ("review_id", "object_id", "collection", "status", "old_value", "new_value", "reason", "reviewer", "timestamp", "version"):
            self.assertIn(key, record)
        self.assertEqual(record["old_value"]["review_status"], "UNREVIEWED")

    def test_input_is_never_mutated(self):
        data = imported()
        before = copy.deepcopy(data)
        self.review_all_pass(data)
        self.assertEqual(data, before)

    def test_rejection_parity_with_python(self):
        """Every case Python refuses, the browser refuses too (the browser may be stricter, never looser)."""
        def js_outcome(data, cid, status, reviewer, checked, patch=None):
            js = ("let out;try{R.review(input.d,input.c,input.id,input.status,'因为',input.reviewer,input.checked,input.patch);out={ok:true}}"
                  "catch(e){out={ok:false,msg:e.message}}process.stdout.write(JSON.stringify(out))")
            collection = "sequences" if cid.startswith("SEQ") else "audience_curve"
            return node(js, {"d": data, "c": collection, "id": cid, "status": status, "reviewer": reviewer, "checked": checked, "patch": patch or {}})

        def py_ok(data, cid, status, reviewer, patch=None):
            try:
                add_review(copy.deepcopy(data), cid, status, "因为", reviewer=reviewer, new_value=patch)
                return True
            except (ValueError, KeyError):
                return False

        base = imported()
        seq_id = base["sequences"][0]["sequence_id"]
        point_id = base["audience_curve"][0]["curve_point_id"]
        unreviewed = copy.deepcopy(base)
        unreviewed["events"][0]["review_status"] = "UNREVIEWED"
        no_events = copy.deepcopy(base)
        no_events["sequences"][0]["event_ids"] = []
        cases = [
            (base, seq_id, "PASS", "ed", True), (base, seq_id, "PASS", "", True), (base, seq_id, "PASS", "ed", False),
            (unreviewed, seq_id, "PASS", "ed", True), (no_events, seq_id, "PASS", "ed", True),
            (base, point_id, "PASS", "ed", True),  # the curve point cites a sequence that is not PASS yet
            (base, seq_id, "NEED_EVIDENCE", "", False), (base, seq_id, "DISPUTED", "", False), (base, seq_id, "INCORRECT", "", False),
            (base, "NO_SUCH_ID", "PASS", "ed", True), (base, seq_id, "UNREVIEWED", "ed", True), (base, seq_id, "BOGUS", "ed", True),
        ]
        for data, cid, status, reviewer, checked in cases:
            js_ok = js_outcome(data, cid, status, reviewer, checked)["ok"]
            if not py_ok(data, cid, status, reviewer):
                self.assertFalse(js_ok, (cid, status, reviewer, checked))
        # and the dependency order really bites in both
        self.assertFalse(js_outcome(base, point_id, "PASS", "ed", True)["ok"])
        self.assertFalse(py_ok(base, point_id, "PASS", "ed"))

    def test_edit_parity_with_python(self):
        data = imported()
        sid = data["sequences"][0]["sequence_id"]
        pid = data["audience_curve"][0]["curve_point_id"]
        patches = {sid: {"summary": "人工改写", "position": "turning_point"}, pid: {"intensity": 55, "description": "改"}}
        js = ("let d=input.d;for(const [id,p] of Object.entries(input.patches)){const c=id===input.sid?'sequences':'audience_curve';"
              "d=R.review(d,c,id,'NEED_EVIDENCE','改写',' ',false,p)}process.stdout.write(JSON.stringify(d))")
        via_js = node(js, {"d": data, "patches": patches, "sid": sid})
        via_py = copy.deepcopy(data)
        for oid, patch in patches.items():
            add_review(via_py, oid, "NEED_EVIDENCE", "改写", new_value=patch)
        for collection in ("sequences", "audience_curve"):
            self.assertEqual(via_js[collection], via_py[collection])
        self.assertEqual(validate(via_js), [])
        self.assertEqual(via_js["sequences"][0]["source"], "manual")  # protected from later AI re-imports
        # and a later replace import leaves the edited object alone
        il.import_interpretation(via_js, answer(), "replace")
        self.assertIn(sid, [r["sequence_id"] for r in via_js["sequences"]])

    def test_edit_is_limited_to_safe_fields(self):
        data = imported()
        js = ("const out=[];for(const p of input.patches){try{R.review(input.d,input.c,input.id,'NEED_EVIDENCE','r','',false,p);out.push(true)}"
              "catch(e){out.push(e.message)}}process.stdout.write(JSON.stringify(out))")
        seq_patches = [{"event_ids": ["E1"]}, {"review_status": "PASS"}, {"sequence_id": "X"}, {"source": "ai"}, {"locked": True},
                       {"title": "  "}, {"position": "middle"}, {"summary": 5}, {"title": "合法修改"}]
        result = node(js, {"d": data, "c": "sequences", "id": data["sequences"][0]["sequence_id"], "patches": seq_patches})
        self.assertEqual(result[-1], True)
        self.assertTrue(all(r is not True for r in result[:-1]), result)
        point_patches = [{"intensity": 101}, {"intensity": -1}, {"valence": -101}, {"intensity": "5"}, {"intensity": None},
                         {"emotion_type": "joy"}, {"event_ids": []}, {"intensity": 100, "valence": -100}]
        result = node(js, {"d": data, "c": "audience_curve", "id": data["audience_curve"][0]["curve_point_id"], "patches": point_patches})
        self.assertEqual(result[-1], True)
        self.assertTrue(all(r is not True for r in result[:-1]), result)

    def test_enums_and_editable_fields_match_python_model(self):
        js = "process.stdout.write(JSON.stringify({p:R.POSITIONS,f:R.FUNCTIONS,e:R.EMOTION_TYPES,r:R.RHYTHM_ROLES,i:R.IMPORTANCE,s:R.EDITABLE,id:R.fields}))"
        out = node(js, {})
        self.assertEqual(tuple(out["p"]), im.POSITIONS)
        self.assertEqual(tuple(out["f"]), im.FUNCTIONS)
        self.assertEqual(tuple(out["e"]), im.EMOTION_TYPES)
        self.assertEqual(tuple(out["r"]), im.RHYTHM_ROLES)
        self.assertEqual(tuple(out["i"]), im.CURVE_IMPORTANCE)
        self.assertEqual(out["id"], im.COLLECTIONS)
        self.assertLessEqual(set(out["s"]["sequences"]), im.SEQUENCE_FIELDS)
        self.assertLessEqual(set(out["s"]["audience_curve"]), im.CURVE_FIELDS)
        for protected in ("review_status", "source", "locked", "event_ids", "sequence_ids", "sequence_id", "curve_point_id"):
            self.assertNotIn(protected, out["s"]["sequences"] + out["s"]["audience_curve"])

    def test_dependency_problems_match_python(self):
        from interpretation_model import dependency_problems
        data = imported()
        data["events"][0]["review_status"] = "NEED_EVIDENCE"
        js = ("const o={};for(const c of ['sequences','audience_curve'])o[c]=input[c].map(x=>R.dependencyProblems(input,x,c));process.stdout.write(JSON.stringify(o))")
        out = node(js, data)
        for collection in ("sequences", "audience_curve"):
            expected = [dependency_problems(data, row, collection) for row in data[collection]]
            self.assertEqual(out[collection], expected)

    def test_snapshot_contains_what_a_reviewer_needs(self):
        data = imported()
        point = data["audience_curve"][1]
        out = node("process.stdout.write(JSON.stringify(R.snapshot(input.d,input.o,'audience_curve')))", {"d": data, "o": point})
        self.assertEqual(out["object"]["curve_point_id"], point["curve_point_id"])
        self.assertEqual([s["sequence_id"] for s in out["sequences"]], point["sequence_ids"])
        self.assertEqual(out["episode"]["episode_id"], "EP001")

    def test_layout_helpers(self):
        data = imported()
        out = node("process.stdout.write(JSON.stringify({c:R.curveLayout(input.audience_curve,input.episode.duration_sec,1000,170,12),"
                   "s:R.sequenceLayout(input.sequences,input.episode.duration_sec,1000,12),empty:R.curveLayout([],0,1000,170),none:R.sequenceLayout([],-5,1000)}))", data)
        dots, bars = out["c"]["dots"], out["s"]
        self.assertEqual(len(dots), 5)
        self.assertEqual([d["x"] for d in dots], sorted(d["x"] for d in dots))
        self.assertTrue(all(12 <= d["x"] <= 988 and 12 <= d["y"] <= 158 for d in dots))
        peak = max(data["audience_curve"], key=lambda p: p["intensity"])
        self.assertEqual(min(dots, key=lambda d: d["y"])["id"], peak["curve_point_id"])  # highest intensity is drawn highest
        self.assertTrue(out["c"]["path"].startswith("M") and out["c"]["path"].count("L") == 4)
        self.assertEqual([b["id"] for b in bars], [s["sequence_id"] for s in sorted(data["sequences"], key=lambda s: s["start_sec"])])
        self.assertTrue(all(b["w"] >= 2 for b in bars))
        self.assertEqual(out["empty"], {"path": "", "dots": []})
        self.assertEqual(out["none"], [])


class PageStaticTest(unittest.TestCase):
    html = (ROOT / "web" / "interpretation.html").read_text(encoding="utf-8")

    def test_every_element_the_script_reads_exists(self):
        used = set(re.findall(r"\$\('([A-Za-z]+)'\)", self.html))
        declared = set(re.findall(r'\bid="([A-Za-z]+)"', self.html))
        generated = {"status", "reason", "reviewer", "checked", "save"}  # created by renderDetail()
        self.assertEqual(used - declared - generated, set())
        for name in generated:
            self.assertIn(f'id="{name}"', self.html)  # ... and renderDetail really creates them

    def test_page_is_offline_and_uses_the_shared_module(self):
        self.assertIn('<script src="interpretation-review.js"></script>', self.html)
        self.assertNotRegex(self.html, r"(src|href)=\"https?://")
        self.assertNotIn("innerHTML=data", self.html)

    def test_dynamic_text_goes_through_escaping(self):
        # every ${...} interpolated into markup that comes from the dossier must be wrapped in esc() or be a number/mmss() formatter
        script = self.html[self.html.index("<script>"):]
        interpolations = re.findall(r"\$\{([^{}]*)\}", script)
        risky = [x for x in interpolations if re.search(r"\b(o|e|b|p|s)\.(title|summary|description|action|quote|text|source|information_control|rhythm|notes)\b", x)
                 and "esc(" not in x]
        self.assertEqual(risky, [])

    def test_serve_review_lists_the_page(self):
        self.assertIn("interpretation.html", (ROOT / "scripts" / "serve_review.py").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
