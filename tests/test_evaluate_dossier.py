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
import evaluate_dossier as ev  # noqa: E402
from dossier_v3 import empty_dossier, save_atomic  # noqa: E402

CHILD_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


def event(eid, t, action, status="UNREVIEWED", actor=None, quote="", certainty="F1_DIRECT", **kw):
    return {"event_id": eid, "playback_time": t, "actor": actor, "patient": None, "recipient": None, "target": None, "action": action,
            "modality": "actual", "polarity": "positive", "quote": quote, "evidence_ids": [], "certainty": certainty, "review_status": status, **kw}


def char(cid, name, aliases=()):
    return {"character_id": cid, "canonical_name": name, "aliases": list(aliases), "identity_status": "confirmed", "evidence_ids": [], "review_status": "PASS"}


def dossier():
    d = empty_dossier("EP001", "测试集", 1800)
    d["characters"] += [char("C1", "甲", ["王爷"]), char("C2", "乙"), char("C4", "丙"), char("C5", "小丙"), char("C6", "丁戊", ["丁", "戊"])]
    d["events"] += [
        event("E1", 62, "甲下令将信交给乙", "PASS", "C1", "把信交给乙"),
        event("E2", 405, "乙发现信被人调包", quote="这信不是原来那封"),
        event("E3", 910, "丙当众揭穿甲"),
        event("E4", 1195, "甲被软禁", "PASS", quote="你终于来了"),
        event("E5", 1203, "甲被软禁在府中"),                       # the same thing recorded a second time, with more words
        event("E6", 300, "乙遇到大雨"),                              # real or not, the gold list does not say
        event("E7", 600, "甲杀死了乙", "PASS"),                      # a statement the annotator knows is false
        event("E8", 1710, "两人联手"),                               # paraphrase the lexical matcher cannot see
        event("E9", 100, "完全不存在的事", "INCORRECT"),             # already rejected: not evaluated
        event("E10", 1500, "乙从城墙翻出", certainty="I2_PLAUSIBLE"),
    ]
    d["causal_edges"] += [
        {"cause_id": "X1", "from_event": "E1", "to_event": "E2", "type": "CAUSES", "evidence_ids": [], "review_status": "UNREVIEWED"},
        {"cause_id": "X2", "from_event": "E2", "to_event": "E3", "type": "CAUSES", "evidence_ids": [], "review_status": "UNREVIEWED"},
        {"cause_id": "X3", "from_event": "E4", "to_event": "E3", "type": "CAUSES", "evidence_ids": [], "review_status": "UNREVIEWED"},
    ]
    d["sequences"] += [{"sequence_id": "SQ1", "start_sec": 0, "end_sec": 590, "title": "a"}, {"sequence_id": "SQ2", "start_sec": 590, "end_sec": 1230, "title": "b"},
                       {"sequence_id": "SQ3", "start_sec": 1230, "end_sec": 1800, "title": "c"}]
    return d


def gold():
    return {
        "gold_version": "1.0", "episode_id": "EP001", "duration_sec": 1800, "annotator": "测试",
        "events": [
            {"gold_id": "G1", "time_sec": 60, "action": "甲命令把信交给乙", "actors": ["甲"], "quote": "把信交给乙", "importance": "key"},
            {"gold_id": "G2", "time_sec": 400, "action": "乙在途中发现信被调包", "quote": "这信不是原来的那封", "importance": "key"},
            {"gold_id": "G3", "time_sec": 900, "action": "丙在宴会上当众揭穿甲"},
            {"gold_id": "G4", "time_sec": 1200, "action": "甲被软禁", "quote": "我早就知道你会来", "importance": "key"},
            {"gold_id": "G5", "time_sec": 1500, "action": "乙逃出城外"},
            {"gold_id": "G6", "time_sec": 1700, "action": "丁与戊结盟", "importance": "key"},
        ],
        "characters": [{"name": "甲", "aliases": ["王爷"]}, {"name": "乙"}, {"name": "丙", "aliases": ["小丙", "丙公子"]}, {"name": "丁"}, {"name": "戊"}],
        "causal": [{"from": "G1", "to": "G2", "type": "CAUSES"}, {"from": "G2", "to": "G3", "type": "REVEALS"}, {"from": "G3", "to": "G4", "type": "CAUSES"}],
        "sequences": [{"start_sec": 0, "end_sec": 600}, {"start_sec": 600, "end_sec": 1200}, {"start_sec": 1200, "end_sec": 1800}],
        "negatives": [{"text": "甲杀了乙", "time_sec": 600}],
    }


class SimilarityTest(unittest.TestCase):
    def test_paraphrase_scores_higher_than_unrelated_text(self):
        self.assertEqual(ev.text_similarity("甲命令把信交给乙", "甲下令将信交给乙"), 0.5893)
        self.assertEqual(ev.text_similarity("甲杀了乙", "甲命令把信交给乙"), 0.1667)
        self.assertEqual(ev.text_similarity("甲，命令！", "甲命令"), 1.0)  # punctuation is ignored
        self.assertEqual(ev.text_similarity("", "x"), 0.0)
        self.assertEqual(ev.text_similarity("甲", "甲"), 1.0)


class GoldValidationTest(unittest.TestCase):
    def test_a_good_gold_validates(self):
        self.assertEqual(ev.validate_gold(gold()), [])

    def test_rejects_bad_gold(self):
        cases = []
        g = gold(); g["gold_version"] = "0.1"; cases.append((g, "gold_version"))
        g = gold(); g["events"] = []; cases.append((g, "events"))
        g = gold(); g["events"][1]["gold_id"] = "G1"; cases.append((g, "重复"))
        g = gold(); g["events"][0]["time_sec"] = 99999; cases.append((g, "time_sec"))
        g = gold(); g["events"][0]["action"] = " "; cases.append((g, "action"))
        g = gold(); g["events"][0]["importance"] = "huge"; cases.append((g, "importance"))
        g = gold(); g["causal"].append({"from": "G1", "to": "NOPE"}); cases.append((g, "causal"))
        g = gold(); g["sequences"][0]["end_sec"] = 0; cases.append((g, "sequences"))
        g = gold(); g["negatives"].append({"text": ""}); cases.append((g, "negatives"))
        g = gold(); g["characters"].append({"name": ""}); cases.append((g, "characters"))
        for bad, needle in cases:
            self.assertTrue(any(needle in e for e in ev.validate_gold(bad)), needle)
        self.assertTrue(ev.validate_gold([]))

    def test_evaluate_refuses_an_invalid_gold(self):
        g = gold(); g["events"] = []
        with self.assertRaisesRegex(ValueError, "标准答案无效"):
            ev.evaluate(dossier(), g)


class MetricsTest(unittest.TestCase):
    def setUp(self):
        self.report = ev.evaluate(dossier(), gold())

    def test_event_numbers(self):
        e = self.report["events"]
        self.assertEqual((e["gold"], e["gold_key"], e["considered"], e["matched"]), (6, 4, 9, 4))   # the INCORRECT event is not evaluated
        self.assertEqual((e["recall"], e["key_recall"]), (round(4 / 6, 4), 0.75))
        self.assertEqual(e["precision_lower_bound"], round(4 / 9, 4))
        self.assertEqual((e["confirmed_hallucinations"], e["hallucination_rate"]), (1, round(1 / 9, 4)))
        self.assertEqual((e["duplicates"], e["unverified"]), (1, 3))
        self.assertEqual(e["matched"] + e["confirmed_hallucinations"] + e["duplicates"] + e["unverified"], e["considered"])  # every event is accounted for once
        self.assertEqual(e["time_error_median_sec"], 5.0)

    def test_what_was_found_and_what_was_not(self):
        pairs = {m["gold_id"]: m["event_id"] for m in self.report["matches"]}
        self.assertEqual(pairs, {"G1": "E1", "G2": "E2", "G3": "E3", "G4": "E4"})
        self.assertEqual([g["gold_id"] for g in self.report["unmatched_gold"]], ["G5", "G6"])
        self.assertEqual([u["event_id"] for u in self.report["unverified_events"]], ["E6", "E8", "E10"])
        self.assertEqual(self.report["suspected_duplicates"], [{"event_id": "E5", "duplicate_of": "E4"}])
        h = self.report["confirmed_hallucinations"][0]
        self.assertEqual((h["event_id"], h["review_status"]), ("E7", "PASS"))
        self.assertIn("甲杀了乙", h["reason"])

    def test_quotes(self):
        q = self.report["quotes"]
        self.assertEqual((q["gold_quotes"], q["correct"], q["wrong"]), (3, 2, 1))
        self.assertEqual(q["recall"], round(2 / 3, 4))
        self.assertEqual({i["gold_id"]: i["status"] for i in q["items"]}, {"G1": "correct", "G2": "correct", "G4": "wrong"})

    def test_characters_split_and_merged(self):
        c = self.report["characters"]
        self.assertEqual(c["recall"], 1.0)
        self.assertEqual((c["split"], c["split_names"]), (1, ["丙"]))      # one person recorded as 丙 and 小丙
        self.assertEqual((c["merged"], c["merged_ids"]), (1, ["C6"]))      # 丁 and 戊 recorded as one person

    def test_causal(self):
        k = self.report["causal"]
        self.assertEqual((k["gold_pairs"], k["resolvable"], k["found"]), (3, 3, 2))
        self.assertEqual(k["recall"], round(2 / 3, 4))
        self.assertEqual(k["type_accuracy"], 0.5)                           # E2->E3 found, but typed CAUSES instead of REVEALS
        self.assertEqual((k["predicted_between_matched"], k["precision_lower_bound"]), (3, round(2 / 3, 4)))

    def test_structure_boundaries(self):
        s = self.report["structure"]
        self.assertEqual((s["gold_boundaries"], s["predicted_boundaries"], s["count_difference"]), (2, 2, 0))
        self.assertEqual((s["mae_sec"], s["within_tolerance_rate"]), (20.0, 0.5))

    def test_reviewer_escapes(self):
        r = self.report["review"]
        self.assertEqual((r["pass"], r["pass_matched"], r["pass_confirmed_wrong"]), (3, 2, 1))
        self.assertEqual((r["escape_rate"], r["reviewer_escapes"]), (round(1 / 3, 4), ["E7"]))

    def test_certainty_table(self):
        self.assertEqual(self.report["by_certainty"]["I2_PLAUSIBLE"], {"events": 1, "matched": 0, "confirmed_wrong": 0, "unverified": 1})
        self.assertEqual(self.report["by_certainty"]["F1_DIRECT"]["matched"], 4)

    def test_the_dossier_is_not_modified_and_the_run_is_deterministic(self):
        d = dossier()
        before = copy.deepcopy(d)
        first = ev.evaluate(d, gold())
        self.assertEqual(d, before)
        self.assertEqual(first, ev.evaluate(d, gold()))


class AdjudicationTest(unittest.TestCase):
    def adjudication(self, **over):
        base = {"matches": {"G6": "E8", "G5": None}, "wrong": ["E6"], "valid_extra": ["E10"]}
        base.update(over)
        return base

    def test_a_person_can_settle_what_the_matcher_could_not(self):
        r = ev.evaluate(dossier(), gold(), adjudication=self.adjudication())
        e = r["events"]
        self.assertEqual((e["matched"], e["recall"], e["key_recall"]), (5, round(5 / 6, 4), 1.0))   # G6 matched to the paraphrase
        self.assertEqual((e["valid_extra"], e["precision_lower_bound"]), (1, round(6 / 9, 4)))
        self.assertEqual({h["event_id"] for h in r["confirmed_hallucinations"]}, {"E6", "E7"})
        self.assertEqual(e["unverified"], 0)
        self.assertEqual([g["gold_id"] for g in r["unmatched_gold"]], ["G5"])  # still missed, now on record as a real miss
        self.assertTrue(r["settings"]["adjudication_used"])
        forced = next(m for m in r["matches"] if m["gold_id"] == "G6")
        self.assertTrue(forced["adjudicated"])

    def test_an_event_ruled_wrong_never_matches_anything(self):
        r = ev.evaluate(dossier(), gold(), adjudication={"wrong": ["E1"]})
        self.assertNotIn("G1", {m["gold_id"] for m in r["matches"]})
        self.assertIn("E1", {h["event_id"] for h in r["confirmed_hallucinations"]})
        self.assertEqual(r["review"]["pass_confirmed_wrong"], 2)   # E1 and E7 were both PASS

    def test_every_event_lands_in_exactly_one_bucket(self):
        scenarios = [None, {"wrong": ["E5"]}, {"wrong": ["E5", "E6"], "valid_extra": ["E10"], "matches": {"G6": "E8"}},
                     {"valid_extra": ["E6", "E8", "E10"]}, {"wrong": ["E1", "E4"]}]
        for adjudication in scenarios:
            e = ev.evaluate(dossier(), gold(), adjudication=adjudication)["events"]
            self.assertEqual(e["matched"] + e["valid_extra"] + e["confirmed_hallucinations"] + e["duplicates"] + e["unverified"], e["considered"], adjudication)

    def test_a_duplicate_a_person_rules_wrong_is_a_hallucination_not_a_duplicate(self):
        r = ev.evaluate(dossier(), gold(), adjudication={"wrong": ["E5"]})
        self.assertEqual(r["suspected_duplicates"], [])
        self.assertIn("E5", {h["event_id"] for h in r["confirmed_hallucinations"]})
        self.assertEqual(r["events"]["duplicates"], 0)

    def test_invalid_adjudication_is_refused(self):
        for bad, needle in [({"matches": {"G99": "E1"}}, "不是 gold_id"), ({"wrong": ["E1"], "valid_extra": ["E1"]}, "既是 wrong 又是"),
                            ({"matches": {"G6": "E8"}, "wrong": ["E8"]}, "不能同时是 wrong"), ({"wrong": "E1"}, "wrong")]:
            with self.assertRaisesRegex(ValueError, needle):
                ev.evaluate(dossier(), gold(), adjudication=bad)
        with self.assertRaisesRegex(ValueError, "不在评估范围内"):
            ev.evaluate(dossier(), gold(), adjudication={"matches": {"G6": "E9"}})   # E9 is INCORRECT, outside the evaluated set

    def test_template_lists_candidates_for_each_miss(self):
        d, g = dossier(), gold()
        report = ev.evaluate(d, g)
        template = ev.adjudication_template(report, d, g, 20.0)
        self.assertEqual(template["matches"], {"G5": None, "G6": None})
        self.assertEqual([c["event_id"] for c in template["_candidates_for_unmatched_gold"]["G5"]], ["E10"])
        untouched = ev.evaluate(d, g, adjudication=json.loads(json.dumps(template)))
        for key in ("settings",):   # only the "an adjudication file was used" flag differs
            untouched.pop(key), report.pop(key)
        self.assertEqual(untouched, report)  # an untouched template changes no metric


class ScopeTest(unittest.TestCase):
    def test_only_reviewed_events(self):
        r = ev.evaluate(dossier(), gold(), statuses={"PASS"})
        self.assertEqual(r["events"]["considered"], 3)
        self.assertEqual({m["gold_id"] for m in r["matches"]}, {"G1", "G4"})

    def test_import_filter_and_per_import_breakdown(self):
        d = dossier()
        d["import_log"] = [{"import_id": "IMP_A", "model": "模型甲", "prompt_sha256": "a" * 64, "tool": "t"},
                           {"import_id": "IMP_B", "model": "模型乙", "prompt_sha256": "b" * 64, "tool": "t"}]
        for e in d["events"]:
            e["import_id"] = "IMP_A" if e["event_id"] in {"E1", "E2", "E3", "E4"} else "IMP_B"
        report = ev.evaluate(d, gold(), by_import=True)
        self.assertEqual(report["by_import"]["IMP_A"]["matched"], 4)
        self.assertEqual(report["by_import"]["IMP_A"]["model"], "模型甲")
        self.assertEqual(report["by_import"]["IMP_B"]["matched"], 0)
        self.assertEqual(report["by_import"]["IMP_B"]["confirmed_wrong"], 1)
        only_b = ev.evaluate(d, gold(), import_ids={"IMP_B"})
        self.assertEqual((only_b["events"]["considered"], only_b["events"]["matched"]), (5, 1))   # with E4 out of scope, E5 becomes the best match for G4


class EmptyAndEdgeTest(unittest.TestCase):
    def test_a_dossier_that_found_nothing(self):
        r = ev.evaluate(empty_dossier("EP001", "t", 1800), gold())
        self.assertEqual((r["events"]["matched"], r["events"]["recall"], r["events"]["precision_lower_bound"]), (0, 0.0, None))
        self.assertEqual(r["characters"]["recall"], 0.0)
        self.assertEqual(r["structure"]["within_tolerance_rate"], 0.0)
        self.assertEqual(len(r["unmatched_gold"]), 6)

    def test_optional_gold_sections_may_be_absent(self):
        g = gold()
        for key in ("characters", "causal", "sequences", "negatives"):
            g.pop(key)
        r = ev.evaluate(dossier(), g)
        self.assertIsNone(r["characters"]["recall"])
        self.assertIsNone(r["causal"]["recall"])
        self.assertIsNone(r["structure"]["mae_sec"])
        self.assertEqual(r["events"]["confirmed_hallucinations"], 0)   # no negatives listed, so E7 is merely unverified

    def test_tolerance_and_similarity_are_adjustable(self):
        strict = ev.evaluate(dossier(), gold(), time_tol=3.0)
        self.assertLess(strict["events"]["matched"], 4)
        loose = ev.evaluate(dossier(), gold(), min_sim=0.2)
        self.assertGreaterEqual(loose["events"]["matched"], 4)


class ComparisonTest(unittest.TestCase):
    def test_regression_and_improvement_are_told_apart(self):
        before = ev.evaluate(dossier(), gold())
        better = ev.evaluate(dossier(), gold(), adjudication={"matches": {"G6": "E8"}})
        rows = {r["metric"]: r for r in ev.compare(before, better)}
        self.assertEqual(rows["events.recall"]["verdict"], "improved")
        self.assertEqual(rows["events.key_recall"]["verdict"], "improved")
        worse = {r["metric"]: r for r in ev.compare(better, before)}
        self.assertEqual(worse["events.recall"]["verdict"], "regressed")
        self.assertEqual(rows["structure.mae_sec"]["verdict"], "same")
        for r in ev.compare(before, before):
            self.assertIn(r["verdict"], ("same", "n/a"))

    def test_more_hallucinations_is_a_regression_not_an_improvement(self):
        base = ev.evaluate(dossier(), gold())
        worse = ev.evaluate(dossier(), gold(), adjudication={"wrong": ["E6", "E8"]})
        rows = {r["metric"]: r for r in ev.compare(base, worse)}
        self.assertEqual(rows["events.hallucination_rate"]["verdict"], "regressed")

    def test_thresholds(self):
        report = ev.evaluate(dossier(), gold())
        self.assertEqual(ev.check_thresholds(report, {"key_recall": 0.7}, {"hallucination_rate": 0.2}), [])
        failures = ev.check_thresholds(report, {"key_recall": 0.9, "recall": 0.9}, {"hallucination_rate": 0.05, "escape_rate": 0.1})
        self.assertEqual(len(failures), 4)
        self.assertTrue(any("key_recall" in f and "低于" in f for f in failures))
        self.assertTrue(any("escape_rate" in f and "高于" in f for f in failures))
        report["events"]["key_recall"] = None
        self.assertTrue(ev.check_thresholds(report, {"key_recall": 0.5}, {}))   # no value is a failure, never a silent pass


class TemplateTest(unittest.TestCase):
    def test_template_prefilled_from_a_dossier_validates(self):
        t = ev.gold_template(dossier())
        self.assertEqual((t["episode_id"], t["duration_sec"]), ("EP001", 1800))
        self.assertEqual(ev.validate_gold(t), [])
        self.assertTrue(ev.validate_gold(ev.gold_template(None)))   # the bare template still needs its duration filled in


class ShippedExampleTest(unittest.TestCase):
    def test_example_gold_validates_and_evaluates_the_example_dossier(self):
        from dossier_v3 import load, migrate_to_v34
        g = json.loads((ROOT / "examples" / "gold.example.json").read_text(encoding="utf-8"))
        self.assertEqual(ev.validate_gold(g), [])
        r = ev.evaluate(migrate_to_v34(load(ROOT / "examples" / "minimal-episode.json")), g)
        self.assertEqual((r["events"]["gold"], r["events"]["matched"], r["events"]["recall"], r["events"]["key_recall"]), (2, 1, 0.5, 1.0))
        self.assertEqual(r["quotes"]["correct"], 1)
        self.assertEqual([m["gold_id"] for m in r["unmatched_gold"]], ["G2"])
        self.assertEqual(r["characters"]["recall"], 1.0)


class CliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        save_atomic(dossier(), self.root / "d.json")
        (self.root / "gold.json").write_text(json.dumps(gold(), ensure_ascii=False), encoding="utf-8")

    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "scripts" / "evaluate_dossier.py"), *args], capture_output=True, text=True,
                              encoding="utf-8", env=CHILD_ENV)

    def test_run_text_json_and_out(self):
        d, g = str(self.root / "d.json"), str(self.root / "gold.json")
        text = self.run_cli("run", d, g)
        self.assertEqual(text.returncode, 0, text.stderr)
        self.assertIn("召回 67%（关键 75%）", text.stdout)
        self.assertIn("精度下限 44%", text.stdout)
        self.assertIn("一人拆成多个 1", text.stdout)
        self.assertIn("精度只是下限", text.stdout)
        out = self.root / "report.json"
        data = json.loads(self.run_cli("run", d, g, "--json", "--out", str(out)).stdout)
        self.assertEqual(data["events"]["matched"], 4)
        self.assertEqual(json.loads(out.read_text(encoding="utf-8")), data)

    def test_adjudication_round_trip(self):
        d, g, adj = str(self.root / "d.json"), str(self.root / "gold.json"), self.root / "adj.json"
        first = self.run_cli("run", d, g, "--emit-adjudication", str(adj))
        self.assertIn("待裁定文件已写入", first.stderr)
        filled = json.loads(adj.read_text(encoding="utf-8"))
        filled["matches"]["G6"] = "E8"
        adj.write_text(json.dumps(filled, ensure_ascii=False), encoding="utf-8")
        data = json.loads(self.run_cli("run", d, g, "--adjudication", str(adj), "--json").stdout)
        self.assertEqual(data["events"]["matched"], 5)

    def test_thresholds_set_the_exit_code(self):
        d, g = str(self.root / "d.json"), str(self.root / "gold.json")
        self.assertEqual(self.run_cli("run", d, g, "--min", "key_recall=0.7").returncode, 0)
        failed = self.run_cli("run", d, g, "--min", "key_recall=0.9", "--max", "hallucination_rate=0.2")
        self.assertEqual(failed.returncode, 3)
        self.assertIn("未达标：key_recall", failed.stderr)
        self.assertNotEqual(self.run_cli("run", d, g, "--min", "key_recall").returncode, 0)

    def test_compare_exit_code_flags_regressions(self):
        d, g = str(self.root / "d.json"), str(self.root / "gold.json")
        a, b = self.root / "a.json", self.root / "b.json"
        self.run_cli("run", d, g, "--out", str(a))
        adj = self.root / "adj.json"
        adj.write_text(json.dumps({"matches": {"G6": "E8"}}), encoding="utf-8")
        self.run_cli("run", d, g, "--adjudication", str(adj), "--out", str(b))
        improved = self.run_cli("compare", str(a), str(b))
        self.assertEqual(improved.returncode, 0)
        self.assertIn("events.recall", improved.stdout)
        regressed = self.run_cli("compare", str(b), str(a))
        self.assertEqual(regressed.returncode, 3)
        self.assertIn("退步", regressed.stdout)

    def test_template_command_and_bad_gold(self):
        out = self.run_cli("template", "--dossier", str(self.root / "d.json"))
        self.assertEqual(ev.validate_gold(json.loads(out.stdout)), [])
        bad = self.root / "bad.json"
        bad.write_text("{}", encoding="utf-8")
        result = self.run_cli("run", str(self.root / "d.json"), str(bad))
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("标准答案无效", result.stderr)


if __name__ == "__main__":
    unittest.main()
