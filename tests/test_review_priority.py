import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import review_priority as rp  # noqa: E402
from dossier_v3 import empty_dossier, save_atomic  # noqa: E402

CHILD_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


def event(eid, t, **kw):
    base = {"event_id": eid, "playback_time": t, "actor": None, "patient": None, "recipient": None, "target": None, "action": f"动作{eid}",
            "modality": "actual", "polarity": "positive", "quote": "", "evidence_ids": ["V1"], "certainty": "F1_DIRECT", "review_status": "UNREVIEWED"}
    base.update(kw)
    return base


def dossier():
    d = empty_dossier("EP1", "测试", 600)
    d["evidence"] += [
        {"evidence_id": "V1", "type": "SUB", "start_sec": 1, "end_sec": 2, "raw": "字幕", "quality": "high", "review_status": "PASS"},
        {"evidence_id": "V2", "type": "VIS", "start_sec": 3, "end_sec": 4, "raw": "", "quality": "low", "review_status": "PASS"},
    ]
    d["characters"] += [
        {"character_id": "C1", "canonical_name": "甲", "aliases": [], "identity_status": "confirmed", "evidence_ids": ["V1"], "review_status": "PASS"},
        {"character_id": "C2", "canonical_name": "乙", "aliases": [], "identity_status": "unknown", "evidence_ids": ["V1"], "review_status": "UNREVIEWED"},
    ]
    d["events"] += [
        event("E1", 10, review_status="PASS"),
        event("E2", 100, certainty="I3_SPECULATIVE", modality="imagined", evidence_ids=[], actor="C2"),
        event("E3", 200),
        event("E4", 300, certainty="I2_PLAUSIBLE", evidence_ids=["V2"]),
    ]
    d["causal_edges"] += [
        {"cause_id": "X1", "from_event": "E2", "to_event": "E3", "type": "CAUSES", "evidence_ids": ["V1"], "review_status": "UNREVIEWED"},
        {"cause_id": "X2", "from_event": "E2", "to_event": "E4", "type": "REVEALS", "evidence_ids": ["V1"], "review_status": "UNREVIEWED"},
    ]
    d["storylines"].append({"storyline_id": "L1", "title": "主线", "event_ids": ["E1", "E2"], "character_ids": [], "evidence_ids": [], "review_status": "PASS"})
    d["sequences"].append({"sequence_id": "SQ1", "start_sec": 0, "end_sec": 300, "title": "起因", "event_ids": ["E2"], "source": "ai", "review_status": "UNREVIEWED"})
    return d


def by_id(result):
    return {i["object_id"]: i for i in result["queue"]}


class GraphTest(unittest.TestCase):
    def test_reference_graph_follows_any_id_field_including_nested(self):
        d = dossier()
        d["sequences"][0]["key_beats"] = [{"time_sec": 5, "text": "x", "event_id": "E4"}]
        cites, cited_by = rp.reference_graph(d)
        self.assertIn("E2", cites["SQ1"])
        self.assertIn("E4", cites["SQ1"])           # found inside a list of dicts
        self.assertEqual(cited_by["E2"], {"X1", "X2", "L1", "SQ1"})
        self.assertNotIn("E2", cites["E2"])
        self.assertNotIn("E1", cites["E2"])         # an object never "cites" an ID only mentioned in prose elsewhere

    def test_text_that_merely_looks_like_an_id_is_not_a_reference(self):
        d = dossier()
        d["events"][2]["action"] = "他提到了 E4 号方案"   # prose, not an ID-valued field
        cites, _ = rp.reference_graph(d)
        self.assertNotIn("E4", cites["E3"])


class QueueTest(unittest.TestCase):
    def test_resolved_objects_are_not_queued(self):
        queue = by_id(rp.build_queue(dossier(), sample_rate=1.0))
        self.assertNotIn("E1", queue)
        self.assertNotIn("L1", queue)
        self.assertNotIn("V1", queue)

    def test_the_riskiest_object_is_p0_with_its_reasons(self):
        result = rp.build_queue(dossier())
        first = result["queue"][0]
        self.assertEqual((first["object_id"], first["tier"]), ("E2", "P0"))
        text = " ".join(first["reasons"])
        for needle in ("没有任何证据引用", "I3_SPECULATIVE", "imagined", "已通过审核的 1 个对象依赖它", "强因果边", "身份未确认"):
            self.assertIn(needle, text)
        self.assertGreater(first["score"], 12)

    def test_tiers_and_ordering(self):
        result = rp.build_queue(dossier(), sample_rate=1.0)
        queue = by_id(result)
        self.assertEqual(queue["E4"]["tier"], "P1")   # speculative-ish, low-quality evidence, but cited by little
        self.assertEqual(queue["C2"]["tier"], "P1")   # unknown identity
        self.assertEqual(queue["E3"]["tier"], "P2")
        self.assertEqual(queue["SQ1"]["tier"], "BLOCKED")
        tiers = [i["tier"] for i in result["queue"]]
        self.assertEqual(tiers, sorted(tiers, key=lambda t: rp.TIER_ORDER[t]))
        for tier in ("P0", "P1"):
            scores = [i["score"] for i in result["queue"] if i["tier"] == tier]
            self.assertEqual(scores, sorted(scores, reverse=True))

    def test_blocked_interpretation_names_what_it_waits_for(self):
        item = by_id(rp.build_queue(dossier()))["SQ1"]
        self.assertEqual(item["tier"], "BLOCKED")
        self.assertTrue(any("引用的事件 E2 尚未 PASS" in p for p in item["blocked_by"]))

    def test_an_unblocked_interpretation_is_ranked_normally(self):
        d = dossier()
        d["events"][1]["review_status"] = "PASS"
        item = by_id(rp.build_queue(d, sample_rate=1.0))["SQ1"]
        self.assertNotEqual(item["tier"], "BLOCKED")
        self.assertNotIn("blocked_by", item)

    def test_grounding_failures_raise_priority(self):
        plain = by_id(rp.build_queue(dossier(), sample_rate=1.0))["E3"]
        grounded = by_id(rp.build_queue(dossier(), {"E3": "NOT_FOUND"}, sample_rate=1.0))["E3"]
        self.assertEqual(plain["tier"], "P2")
        self.assertEqual(grounded["tier"], "P1")
        self.assertAlmostEqual(grounded["score"] - plain["score"], 3.0)
        self.assertIn("台词核对结果 NOT_FOUND", grounded["reasons"])
        self.assertEqual(by_id(rp.build_queue(dossier(), {"E3": "GROUNDED"}, sample_rate=1.0))["E3"]["score"], plain["score"])

    def test_disputed_and_missing_evidence_status_add_risk(self):
        d = dossier()
        d["events"][2]["review_status"] = "DISPUTED"
        self.assertIn("状态为 DISPUTED：此前有人提出异议", by_id(rp.build_queue(d, sample_rate=1.0))["E3"]["reasons"])
        d["events"][2]["review_status"] = "NEED_EVIDENCE"
        self.assertIn("状态为 NEED_EVIDENCE：缺证据待补", by_id(rp.build_queue(d, sample_rate=1.0))["E3"]["reasons"])

    def test_nothing_is_modified(self):
        d = dossier()
        before = copy.deepcopy(d)
        rp.build_queue(d)
        self.assertEqual(d, before)

    def test_words_never_raise_risk(self):
        """No keyword guessing: an event about a death is not riskier than one about lunch."""
        a, b = dossier(), dossier()
        a["events"][2]["action"] = "他被当场杀死，真相大白，惊天反转"
        b["events"][2]["action"] = "他吃了午饭"
        self.assertEqual(by_id(rp.build_queue(a, sample_rate=1.0))["E3"]["score"], by_id(rp.build_queue(b, sample_rate=1.0))["E3"]["score"])


class SamplingTest(unittest.TestCase):
    def big(self, n=400):
        d = dossier()
        d["events"] += [event(f"N{i}", 10 + i) for i in range(n)]
        return d

    def test_sampling_is_reproducible_and_respects_the_rate(self):
        d = self.big()
        a, b = rp.build_queue(d, sample_rate=0.2), rp.build_queue(d, sample_rate=0.2)
        self.assertEqual(a["queue"], b["queue"])
        low = [i for i in rp.build_queue(d, sample_rate=1.0)["queue"] if i["tier"] == "P2"]
        sampled = a["counts"]["P2_sampled"]
        self.assertGreater(len(low), 300)
        self.assertTrue(0.10 * len(low) < sampled < 0.30 * len(low), (sampled, len(low)))
        self.assertEqual(rp.build_queue(d, sample_rate=0)["counts"]["P2_sampled"], 0)
        self.assertEqual(rp.build_queue(d, sample_rate=1)["counts"]["P2_sampled"], len(low))

    def test_unsampled_low_risk_items_are_not_queued_but_are_reported(self):
        result = rp.build_queue(self.big(), sample_rate=0.0)
        self.assertTrue(all(i["tier"] != "P2" for i in result["queue"]))
        self.assertGreater(len(result["unsampled_p2"]), 300)

    def test_sampling_depends_on_the_episode(self):
        a, b = self.big(), self.big()
        b["episode"]["episode_id"] = "EP2"
        pick = lambda d: {i["object_id"] for i in rp.build_queue(d, sample_rate=0.3)["queue"] if i["tier"] == "P2"}  # noqa: E731
        self.assertNotEqual(pick(a), pick(b))

    def test_bad_rate(self):
        for rate in (-0.1, 1.5):
            with self.assertRaises(ValueError):
                rp.build_queue(dossier(), sample_rate=rate)


class CliTest(unittest.TestCase):
    def test_cli_json_tiers_and_grounding(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            path = tmp / "d.json"
            save_atomic(dossier(), path)
            run = lambda *a: subprocess.run([sys.executable, str(ROOT / "scripts" / "review_priority.py"), *a], capture_output=True, text=True,  # noqa: E731
                                            encoding="utf-8", env=CHILD_ENV)
            result = run(str(path), "--json", "--tier", "P0")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual([i["object_id"] for i in data["queue"]], ["E2"])
            self.assertEqual(data["counts"]["BLOCKED"], 1)
            report = tmp / "g.json"
            report.write_text(json.dumps({"items": [{"object_id": "E3", "status": "NOT_FOUND"}]}), encoding="utf-8")
            with_grounding = json.loads(run(str(path), "--json", "--grounding", str(report), "--sample-rate", "1").stdout)
            self.assertEqual(next(i for i in with_grounding["queue"] if i["object_id"] == "E3")["tier"], "P1")
            text = run(str(path))
            self.assertIn("P0", text.stdout)
            self.assertIn("没有任何证据引用", text.stdout)
            self.assertIn("暂时不能 PASS，原因见各项", text.stdout)
            self.assertNotEqual(run(str(path), "--sample-rate", "2").returncode, 0)


if __name__ == "__main__":
    unittest.main()
