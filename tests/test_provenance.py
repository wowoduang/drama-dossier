import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import provenance as pv  # noqa: E402
import review_priority as rp  # noqa: E402
import understanding_report as ur  # noqa: E402
from dossier_v3 import empty_dossier, load, migrate_to_v34, save_atomic, unresolved, validate  # noqa: E402

CHILD_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def event(eid, **kw):
    base = {"event_id": eid, "playback_time": 10, "actor": None, "action": "x", "modality": "actual", "polarity": "positive", "quote": "",
            "evidence_ids": [], "certainty": "F1_DIRECT", "review_status": "UNREVIEWED"}
    base.update(kw)
    return base


class Files:
    def __init__(self, test):
        self.tmp = tempfile.TemporaryDirectory()
        test.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def write(self, name, text="内容"):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return path


class BeginFinishTest(unittest.TestCase):
    def setUp(self):
        self.files = Files(self)
        self.answer = self.files.write("answer.json", '{"a": 1}')
        self.prompt = self.files.write("prompt.md", "提示词")

    def data(self):
        d = empty_dossier("EP1", "t", 600)
        d["events"] += [event("OLD1"), event("OLD2", import_id="IMP_earlier")]
        d["import_log"].append({"import_id": "IMP_earlier", "imported_at": NOW.isoformat(), "tool": "t", "kind": "ai_visual_review",
                                "answer_file": "old.json", "answer_sha256": "0" * 64, "prompt_file": None, "prompt_sha256": None,
                                "model": None, "params": {}, "counts": {}, "note": ""})
        return d

    def test_sha256_is_the_real_digest(self):
        self.assertEqual(pv.file_sha256(self.answer), hashlib.sha256(b'{"a": 1}').hexdigest())

    def test_roundtrip_logs_and_stamps_only_what_this_import_created(self):
        d = self.data()
        state = pv.begin(d, "ai_visual_review", self.answer, self.prompt)
        d["events"].append(event("NEW1"))
        d["evidence"].append({"evidence_id": "NEWV", "type": "VIS", "start_sec": 1, "end_sec": 2, "raw": "", "quality": "low", "review_status": "UNREVIEWED"})
        import_id = pv.finish(d, state, tool="import_ai_review.py", model="模型甲", counts={"events": 1, "observations": 1}, params={"t": 0}, now=NOW)
        row = d["import_log"][-1]
        self.assertEqual(row["import_id"], import_id)
        self.assertEqual((row["tool"], row["kind"], row["model"], row["params"]), ("import_ai_review.py", "ai_visual_review", "模型甲", {"t": 0}))
        self.assertEqual((row["answer_file"], row["prompt_file"]), ("answer.json", "prompt.md"))
        self.assertEqual(row["answer_sha256"], hashlib.sha256(b'{"a": 1}').hexdigest())
        self.assertEqual(row["prompt_sha256"], hashlib.sha256("提示词".encode()).hexdigest())
        self.assertEqual(row["counts"], {"events": 1, "observations": 1})
        by_id = {e["event_id"]: e for e in d["events"]}
        self.assertEqual(by_id["NEW1"]["import_id"], import_id)
        self.assertEqual(d["evidence"][0]["import_id"], import_id)
        self.assertNotIn("import_id", by_id["OLD1"])                  # existed before: not claimed
        self.assertEqual(by_id["OLD2"]["import_id"], "IMP_earlier")   # already stamped: not overwritten
        self.assertEqual(validate(d), [])

    def test_an_object_that_already_names_its_origin_keeps_it(self):
        d = self.data()
        state = pv.begin(d, "ai_visual_review", self.answer)
        d["events"].append(event("MERGED", import_id="IMP_earlier"))  # created during this import but already attributed elsewhere
        d["events"].append(event("PLAIN"))
        import_id = pv.finish(d, state, tool="t", now=NOW)
        by_id = {e["event_id"]: e for e in d["events"]}
        self.assertEqual(by_id["MERGED"]["import_id"], "IMP_earlier")
        self.assertEqual(by_id["PLAIN"]["import_id"], import_id)

    def test_model_and_prompt_are_recorded_as_unknown_unless_given(self):
        d = self.data()
        state = pv.begin(d, "interpretation", self.answer)
        pv.finish(d, state, tool="t", now=NOW)
        row = d["import_log"][-1]
        self.assertEqual((row["model"], row["prompt_file"], row["prompt_sha256"]), (None, None, None))
        self.assertEqual(validate(d), [])

    def test_unknown_kind_is_refused(self):
        with self.assertRaisesRegex(ValueError, "未知导入类型"):
            pv.begin(self.data(), "mystery", self.answer)

    def test_the_same_answer_cannot_be_imported_twice_by_accident(self):
        d = self.data()
        state = pv.begin(d, "interpretation", self.answer)
        first = pv.finish(d, state, tool="t", now=NOW)
        with self.assertRaisesRegex(ValueError, first):
            pv.begin(d, "interpretation", self.answer)
        # a different kind with identical bytes is a different import; so is different content
        self.assertIsNotNone(pv.begin(d, "ai_visual_review", self.answer))
        self.assertIsNotNone(pv.begin(d, "interpretation", self.files.write("other.json", "另一份")))

    def test_deliberate_reimport_is_allowed_and_marked(self):
        d = self.data()
        pv.finish(d, pv.begin(d, "interpretation", self.answer), tool="t", now=NOW)
        state = pv.begin(d, "interpretation", self.answer, allow_duplicate=True)
        second = pv.finish(d, state, tool="t", now=datetime(2026, 1, 3, tzinfo=timezone.utc))
        row = next(r for r in d["import_log"] if r["import_id"] == second)
        self.assertIn("重复导入", row["note"])
        self.assertEqual(len({r["import_id"] for r in d["import_log"]}), 3)

    def test_begin_does_not_modify_the_dossier(self):
        d = self.data()
        before = copy.deepcopy(d)
        pv.begin(d, "interpretation", self.answer, self.prompt)
        self.assertEqual(d, before)


class ValidationTest(unittest.TestCase):
    def good(self):
        d = empty_dossier("EP1", "t", 60)
        d["import_log"].append({"import_id": "IMP_1", "imported_at": NOW.isoformat(), "tool": "t", "kind": "k", "answer_file": "a.json",
                                "answer_sha256": "a" * 64, "prompt_file": "p.md", "prompt_sha256": "b" * 64, "model": "m", "params": {},
                                "counts": {"events": 2}, "note": ""})
        return d

    def errors(self, mutate):
        d = self.good()
        mutate(d)
        return validate(d)

    def test_a_good_log_validates(self):
        self.assertEqual(validate(self.good()), [])
        self.assertEqual(validate(empty_dossier()), [])

    def test_rejects_malformed_rows(self):
        cases = [
            (lambda d: d["import_log"][0].update(answer_sha256="xyz"), "answer_sha256"),
            (lambda d: d["import_log"][0].update(prompt_sha256="short"), "prompt_sha256"),
            (lambda d: d["import_log"][0].update(imported_at="昨天"), "imported_at"),
            (lambda d: d["import_log"][0].update(counts={"events": -1}), "counts"),
            (lambda d: d["import_log"][0].update(counts={"events": 1.5}), "counts"),
            (lambda d: d["import_log"][0].update(model=5), "model"),
            (lambda d: d["import_log"][0].update(secret="x"), "未知字段"),
            (lambda d: d["import_log"][0].update(tool=" "), "tool"),
            (lambda d: d["import_log"][0].update(params=[]), "params"),
        ]
        for mutate, needle in cases:
            self.assertTrue(any(needle in e for e in self.errors(mutate)), needle)

    def test_a_stamp_must_point_at_a_real_import(self):
        self.assertEqual(self.errors(lambda d: d["events"].append(event("E1", import_id="IMP_1"))), [])
        errors = self.errors(lambda d: d["events"].append(event("E1", import_id="IMP_GONE")))
        self.assertTrue(any("IMP_GONE" in e and "不在 import_log" in e for e in errors))

    def test_log_ids_share_the_dossier_wide_id_space(self):
        errors = self.errors(lambda d: d["events"].append(event("IMP_1")))
        self.assertTrue(any("跨集合稳定 ID 冲突" in e for e in errors))

    def test_old_dossiers_without_a_log_stay_valid(self):
        d = load(ROOT / "examples" / "minimal-episode.json")
        d.pop("import_log", None)
        self.assertEqual(validate(copy.deepcopy(d)), [])
        self.assertEqual(migrate_to_v34(d)["import_log"], [])


class NotAReviewableObjectTest(unittest.TestCase):
    def test_log_rows_never_enter_review_queues_or_reports(self):
        d = ValidationTest().good()
        d["events"].append(event("E1", import_id="IMP_1"))
        self.assertNotIn(("import_log", "IMP_1", "UNREVIEWED"), unresolved(d))
        queue = rp.build_queue(d)
        self.assertEqual([i["object_id"] for i in queue["queue"]], ["E1"])
        _, cited_by = rp.reference_graph(d)
        self.assertNotIn("IMP_1", rp.object_index(d))        # the stamp is not a "reference" between objects
        self.assertEqual(cited_by.get("E1"), set())
        report = ur.build_report(d)
        self.assertNotIn("import_log", report["counts"])
        self.assertNotIn("import_log", report["review"])


class CliTest(unittest.TestCase):
    def setUp(self):
        self.files = Files(self)
        self.dossier = self.files.root / "ep.json"
        save_atomic(migrate_to_v34(load(ROOT / "examples" / "minimal-episode.json")), self.dossier)
        self.answer = self.files.root / "review.json"
        self.answer.write_text((ROOT / "examples" / "ai-visual-review.example.json").read_text(encoding="utf-8"), encoding="utf-8")
        self.prompt = self.files.write("prompt.md", "审核提示")

    def run_cli(self, script, *args):
        return subprocess.run([sys.executable, str(ROOT / "scripts" / script), *args], capture_output=True, text=True, encoding="utf-8", env=CHILD_ENV)

    def test_ai_review_import_records_model_prompt_and_stamps_objects(self):
        result = self.run_cli("import_ai_review.py", str(self.dossier), str(self.answer), "--model", "模型甲", "--prompt-file", str(self.prompt))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertIn("导入记录：IMP_", result.stdout)
        data = load(self.dossier)
        self.assertEqual(validate(data), [])
        row = data["import_log"][-1]
        self.assertEqual((row["tool"], row["kind"], row["model"], row["prompt_file"]), ("import_ai_review.py", "ai_visual_review", "模型甲", "prompt.md"))
        self.assertEqual(row["counts"], {"observations": 1, "events": 1, "scenes": 0})
        imported = [e for e in data["events"] if e.get("candidate_source") == "ai_visual_review"]
        self.assertEqual({e["import_id"] for e in imported}, {row["import_id"]})
        self.assertTrue(all(e.get("import_id") == row["import_id"] for e in data["evidence"] if e.get("type") == "VIS"))

    def test_importing_the_same_answer_again_is_refused_and_changes_nothing(self):
        self.assertEqual(self.run_cli("import_ai_review.py", str(self.dossier), str(self.answer)).returncode, 0)
        before = self.dossier.read_text(encoding="utf-8")
        again = self.run_cli("import_ai_review.py", str(self.dossier), str(self.answer))
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("导入过", again.stdout + again.stderr)
        self.assertEqual(self.dossier.read_text(encoding="utf-8"), before)
        forced = self.run_cli("import_ai_review.py", str(self.dossier), str(self.answer), "--allow-duplicate")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        data = load(self.dossier)
        self.assertEqual(len(data["import_log"]), 2)
        self.assertIn("重复导入", data["import_log"][-1]["note"])

    def test_interpretation_import_records_and_stamps_too(self):
        answer = self.files.root / "interp.json"
        answer.write_text((ROOT / "examples" / "interpretation.example.json").read_text(encoding="utf-8"), encoding="utf-8")
        result = self.run_cli("interpretation_layer.py", "import", str(self.dossier), str(answer), "--model", "模型乙", "--mode", "append")
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        data = load(self.dossier)
        self.assertEqual(validate(data), [])
        row = data["import_log"][-1]
        self.assertEqual((row["kind"], row["model"], row["params"], row["counts"]), ("interpretation", "模型乙", {"mode": "append"}, {"sequences": 2, "audience_curve": 4}))
        self.assertTrue(all(o["import_id"] == row["import_id"] for o in data["sequences"] + data["audience_curve"]))
        self.assertNotEqual(self.run_cli("interpretation_layer.py", "import", str(self.dossier), str(answer)).returncode, 0)

    def test_provenance_cli_lists_imports(self):
        self.run_cli("import_ai_review.py", str(self.dossier), str(self.answer), "--model", "模型甲", "--prompt-file", str(self.prompt))
        text = self.run_cli("provenance.py", str(self.dossier))
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("模型=模型甲", text.stdout)
        self.assertIn("prompt.md", text.stdout)
        rows = json.loads(self.run_cli("provenance.py", str(self.dossier), "--json").stdout)
        self.assertEqual(rows[0]["objects"], {"evidence": 1, "events": 1})
        empty = self.files.root / "empty.json"
        save_atomic(empty_dossier("E", "t", 10), empty)
        self.assertIn("没有导入记录", self.run_cli("provenance.py", str(empty)).stdout)


if __name__ == "__main__":
    unittest.main()
