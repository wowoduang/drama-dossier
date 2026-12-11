import copy
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import import_checks as ck  # noqa: E402
import interpretation_layer as il  # noqa: E402
import interpretation_model as im  # noqa: E402
from dossier_v3 import (  # noqa: E402
    add_review, empty_dossier, load, markdown_report, migrate_to_v34, save_atomic, unresolved, validate,
)
from import_ai_review import import_review  # noqa: E402

DURATION = 1800
# Child processes print Chinese; pin their stdio to UTF-8 so results do not depend on the host's default code page.
CHILD_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


def fixture():
    d = empty_dossier("EP001", "测试集", DURATION, "cut-A")
    d["evidence"].append({"evidence_id": "V1", "type": "SUB", "start_sec": 59, "end_sec": 61, "raw": "字幕", "quality": "high", "review_status": "PASS"})
    d["storylines"].append({"storyline_id": "L1", "title": "主线", "status": "ACTIVE", "character_ids": [], "event_ids": [], "evidence_ids": [], "review_status": "PASS"})
    for eid, t in (("E1", 60), ("E2", 400), ("E3", 900), ("E4", 1500)):
        d["events"].append({
            "event_id": eid, "scene_id": None, "playback_time": t, "actor": None, "patient": None, "recipient": None,
            "target": None, "action": f"事件{eid}", "modality": "actual", "polarity": "positive", "quote": "",
            "evidence_ids": ["V1"], "certainty": "F1_DIRECT", "review_status": "PASS",
        })
    return d


def answer(**over):
    base = {
        "episode_identity": {"episode_id": "EP001", "title": "测试集", "source_version": "cut-A", "duration_sec": DURATION},
        "sequences": [
            {"ref": "S1", "start_sec": 0, "end_sec": 300, "title": "起因", "summary": "事情起因", "position": "opening",
             "function": "establish", "storyline_ids": ["L1"], "primary_storyline_id": "L1", "event_ids": ["E1"]},
            {"ref": "S2", "start_sec": "05:00", "end_sec": "15:00", "title": "冲突", "summary": "冲突升级", "position": "development",
             "function": "escalation", "storyline_ids": ["L1"], "event_ids": ["E2", "E3"]},
            {"ref": "S3", "start_sec": 900, "end_sec": 1800, "title": "收束", "summary": "尾声", "position": "resolution",
             "function": "resolution", "event_ids": ["E4"]},
        ],
        "audience_curve": [
            {"time_sec": 30, "intensity": 40, "valence": 10, "emotion_type": "curiosity", "title": "起", "sequence_refs": ["S1"]},
            {"time_sec": 400, "intensity": 75, "valence": -30, "emotion_type": "tension", "title": "紧", "importance": "key",
             "description": "压力", "sequence_refs": ["S2"]},
            {"time_sec": 700, "intensity": 50, "valence": 0, "emotion_type": "release", "title": "松", "sequence_refs": ["S2"]},
            {"time_sec": 1100, "intensity": 90, "valence": -60, "emotion_type": "anxiety", "title": "峰", "importance": "peak",
             "description": "高点", "sequence_refs": ["S3"]},
            {"time_sec": 1700, "intensity": 45, "valence": -10, "emotion_type": "aftertaste", "title": "余", "rhythm_role": "aftertaste"},
        ],
    }
    base.update(over)
    return base


class ImportChecksTest(unittest.TestCase):
    def test_parse_time_accepts_common_forms(self):
        self.assertEqual(ck.parse_time(12.5), 12.5)
        self.assertEqual(ck.parse_time("12.5"), 12.5)
        self.assertEqual(ck.parse_time("90s"), 90.0)
        self.assertEqual(ck.parse_time("01:30"), 90.0)
        self.assertEqual(ck.parse_time("1:02:03"), 3723.0)
        self.assertEqual(ck.parse_time("00:12,500"), 12.5)

    def test_parse_time_rejects_bad_values(self):
        for bad in (True, None, -1, "abc", "1:75", float("nan"), float("inf"), [1], "1:61:00"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                ck.parse_time(bad)

    def test_loose_json_extracts_fenced_and_prose(self):
        self.assertEqual(ck.loose_json_loads('好的：\n```json\n{"a": 1}\n```\n以上'), {"a": 1})
        self.assertEqual(ck.loose_json_loads('结果如下 {"a": [1, 2]} 完毕'), {"a": [1, 2]})

    def test_loose_json_repairs_only_when_strict_fails(self):
        self.assertEqual(ck.loose_json_loads('{"a": [1, 2,], "b": 3,}'), {"a": [1, 2], "b": 3})
        # a comma-bracket sequence inside a string must survive untouched
        self.assertEqual(ck.loose_json_loads('{"t": "x,]"}'), {"t": "x,]"})
        self.assertEqual(ck.loose_json_loads('{\u201ca\u201d: 1}'), {"a": 1})

    def test_loose_json_reports_truncation(self):
        with self.assertRaises(ValueError):
            ck.loose_json_loads('{"a": [1, 2')
        with self.assertRaises(ValueError):
            ck.loose_json_loads("没有任何 JSON")

    def test_identity_checks(self):
        ep = {"episode_id": "EP001", "title": "第一集", "source_version": "cut-A", "duration_sec": 1800}
        ok = {"episode_id": " ep001 ", "title": "第一集", "source_version": "CUT-A", "duration_sec": 1798}
        self.assertEqual(ck.check_identity(ep, ok), ([], []))
        errors, _ = ck.check_identity(ep, {**ok, "episode_id": "EP002"})
        self.assertTrue(any("episode_id 不一致" in e for e in errors))
        errors, _ = ck.check_identity(ep, {**ok, "source_version": "cut-B"})
        self.assertTrue(any("source_version" in e for e in errors))
        errors, _ = ck.check_identity(ep, {**ok, "duration_sec": 2400})
        self.assertTrue(any("时长不一致" in e for e in errors))
        errors, warnings = ck.check_identity(ep, {**ok, "title": "完全无关"})
        self.assertEqual(errors, [])
        self.assertTrue(any("标题" in w for w in warnings))

    def test_identity_missing_is_error_only_when_required(self):
        errors, _ = ck.check_identity({"episode_id": "EP001"}, None, require=True)
        self.assertTrue(errors)
        errors, warnings = ck.check_identity({"episode_id": "EP001"}, None, require=False)
        self.assertEqual(errors, [])
        self.assertTrue(warnings)

    def test_coverage_report_finds_gaps(self):
        report = ck.coverage_report([(0, 100), (90, 200), (500, 600)], 600, min_gap=30)
        self.assertEqual(report["covered_sec"], 300)
        self.assertEqual(report["percent"], 50.0)
        self.assertEqual(report["gaps"], [{"start_sec": 200.0, "end_sec": 500.0}])

    def test_equal_division_detection(self):
        self.assertTrue(ck.equal_division_suspected([300, 300, 300, 300, 300, 300]))
        self.assertFalse(ck.equal_division_suspected([120, 400, 250, 700, 330]))
        self.assertFalse(ck.equal_division_suspected([300, 300, 300]))  # too few to judge

    def test_subtitle_overhang_flags_wrong_cut(self):
        normal = [{"start_sec": 0, "end_sec": 2700}]
        self.assertIsNone(ck.subtitle_overhang(normal, 2701))
        self.assertIsNone(ck.subtitle_overhang([{"start_sec": 0, "end_sec": 2760}], 2700))  # credits ad
        self.assertIsNotNone(ck.subtitle_overhang([{"start_sec": 0, "end_sec": 7200}], 2700))
        # a 2 minute clip with a full-length subtitle is held to a tighter limit
        self.assertIsNotNone(ck.subtitle_overhang([{"start_sec": 0, "end_sec": 1560}], 120))
        self.assertIsNone(ck.subtitle_overhang([], 2700))

    def test_curve_shape_warnings(self):
        def pts(values):
            return [{"time_sec": i * 200, "intensity": v} for i, v in enumerate(values)]
        healthy = pts([40, 70, 45, 85, 50, 90, 55, 60, 45])
        healthy[5]["importance"] = "peak"
        self.assertEqual(ck.curve_shape_warnings(healthy, 1800), [])
        rising = ck.curve_shape_warnings(pts([10, 20, 30, 40, 50, 60]), 1800)
        self.assertTrue(any("单调上升" in w for w in rising))
        flat = ck.curve_shape_warnings(pts([50, 52, 51, 50, 53]), 1800)
        self.assertTrue(any("平线" in w for w in flat))
        few = ck.curve_shape_warnings(pts([10, 90]), 1800)
        self.assertTrue(any("点数偏少" in w for w in few))


class ModelValidationTest(unittest.TestCase):
    def test_empty_dossier_has_layer_and_validates(self):
        d = empty_dossier()
        self.assertEqual((d["sequences"], d["audience_curve"]), ([], []))
        self.assertEqual(validate(d), [])

    def test_old_dossier_without_layer_still_valid_and_migrates(self):
        d = load(ROOT / "examples" / "minimal-episode.json")
        d.pop("sequences", None)
        d.pop("audience_curve", None)
        self.assertEqual(validate(copy.deepcopy(d)), [])
        migrated = migrate_to_v34(d)
        self.assertEqual((migrated["sequences"], migrated["audience_curve"]), ([], []))

    def valid_rows(self):
        d = fixture()
        d["sequences"] = [{
            "sequence_id": "SQ1", "start_sec": 0, "end_sec": 300, "title": "起因", "summary": "s", "position": "opening",
            "function": "establish", "primary_storyline_id": "L1", "storyline_ids": ["L1"], "event_ids": ["E1"],
            "evidence_ids": ["V1"], "key_beats": [{"time_sec": 60, "text": "节拍", "event_id": "E1"}],
            "confidence": 0.7, "source": "ai", "locked": False, "review_status": "UNREVIEWED",
        }]
        d["audience_curve"] = [{
            "curve_point_id": "AC1", "time_sec": 60, "intensity": 70, "valence": -20, "emotion_type": "tension",
            "rhythm_role": "peak", "title": "峰", "sequence_ids": ["SQ1"], "event_ids": ["E1"], "importance": "peak",
            "source": "manual", "locked": True, "review_status": "UNREVIEWED",
        }]
        return d

    def test_valid_layer_passes(self):
        self.assertEqual(validate(self.valid_rows()), [])

    def assert_error(self, mutate, needle):
        d = self.valid_rows()
        mutate(d)
        errors = validate(d)
        self.assertTrue(any(needle in e for e in errors), errors)

    def test_rejects_structural_problems(self):
        self.assert_error(lambda d: d["sequences"][0].update(end_sec=0), "start_sec/end_sec 无效")
        self.assert_error(lambda d: d["sequences"][0].update(end_sec=DURATION + 100), "超出本集时长")
        self.assert_error(lambda d: d["sequences"][0].update(bogus=1), "未知字段")
        self.assert_error(lambda d: d["sequences"][0].update(title=" "), "title 不能为空")
        self.assert_error(lambda d: d["sequences"][0].update(event_ids=["NOPE"]), "event_ids 必须是有效 ID 数组")
        self.assert_error(lambda d: d["sequences"][0].update(event_ids=["E1", "E1"]), "重复")
        self.assert_error(lambda d: d["sequences"][0].update(primary_storyline_id="L1", storyline_ids=[]), "primary_storyline_id")
        self.assert_error(lambda d: d["sequences"][0].update(position="middle"), "position 无效")
        self.assert_error(lambda d: d["sequences"][0].update(confidence=1.5), "confidence")
        self.assert_error(lambda d: d["sequences"][0].update(key_beats=[{"time_sec": 900, "text": "x"}]), "不在本段时间范围内")
        self.assert_error(lambda d: d["sequences"][0].update(source="robot"), "source")
        self.assert_error(lambda d: d["audience_curve"][0].update(intensity=101), "intensity")
        self.assert_error(lambda d: d["audience_curve"][0].update(valence=-101), "valence")
        self.assert_error(lambda d: d["audience_curve"][0].update(emotion_type="joy"), "emotion_type")
        self.assert_error(lambda d: d["audience_curve"][0].update(sequence_ids=["NOPE"]), "sequence_ids")
        self.assert_error(lambda d: d["audience_curve"][0].update(time_sec=DURATION + 99), "超出本集时长")

    def test_id_collides_across_collections(self):
        self.assert_error(lambda d: d["sequences"][0].update(sequence_id="E1"), "跨集合稳定 ID 冲突")

    def test_pass_cannot_precede_its_facts(self):
        def make_pass(d):
            d["events"][0]["review_status"] = "UNREVIEWED"
            d["sequences"][0]["review_status"] = "PASS"
        self.assert_error(make_pass, "尚未 PASS")
        self.assert_error(lambda d: d["sequences"][0].update(review_status="PASS", event_ids=[]), "至少一个 event_ids")

    def test_curve_pass_requires_passed_sequence(self):
        def make_pass(d):
            d["audience_curve"][0]["review_status"] = "PASS"
        self.assert_error(make_pass, "段落 SQ1 尚未 PASS")

    def test_add_review_guards_and_order(self):
        d = self.valid_rows()
        d["events"][0]["review_status"] = "UNREVIEWED"
        with self.assertRaisesRegex(ValueError, "审核者"):
            add_review(d, "SQ1", "PASS", "核对", reviewer="")
        with self.assertRaisesRegex(ValueError, "不能先于其依赖的事实通过"):
            add_review(d, "SQ1", "PASS", "核对", reviewer="ed")
        self.assertEqual(d["sequences"][0]["review_status"], "UNREVIEWED")  # nothing mutated
        self.assertEqual(d["review_history"], [])
        d["events"][0]["review_status"] = "PASS"
        add_review(d, "SQ1", "PASS", "核对原片", reviewer="ed")
        add_review(d, "AC1", "PASS", "核对原片", reviewer="ed")
        self.assertEqual(validate(d), [])
        self.assertEqual([r["object_id"] for r in d["review_history"]], ["SQ1", "AC1"])

    def test_non_pass_review_needs_no_reviewer_and_queue_lists_layer(self):
        d = self.valid_rows()
        self.assertIn(("sequences", "SQ1", "UNREVIEWED"), unresolved(d))
        self.assertIn(("audience_curve", "AC1", "UNREVIEWED"), unresolved(d))
        add_review(d, "SQ1", "NEED_EVIDENCE", "需要回看原片")
        self.assertEqual(d["sequences"][0]["review_status"], "NEED_EVIDENCE")

    def test_report_marks_layer_as_interpretation(self):
        text = markdown_report(self.valid_rows())
        self.assertIn("结构层（解读，非事实）", text)
        self.assertIn("观众体验曲线（解读，非事实）", text)
        self.assertIn("SQ1", text)


class ImporterTest(unittest.TestCase):
    def run_import(self, d=None, payload=None, mode="append", **kw):
        d = d if d is not None else fixture()
        return d, il.import_interpretation(d, payload if payload is not None else answer(), mode, **kw)

    def test_happy_path_imports_unreviewed_ai_candidates(self):
        d, result = self.run_import()
        self.assertEqual((result["sequences_added"], result["curve_points_added"]), (3, 5))
        self.assertEqual(result["rejected"], [])
        self.assertEqual(validate(d), [])
        for row in d["sequences"] + d["audience_curve"]:
            self.assertEqual((row["source"], row["locked"], row["review_status"]), ("ai", False, "UNREVIEWED"))
        s2 = next(r for r in d["sequences"] if r["title"] == "冲突")
        self.assertEqual((s2["start_sec"], s2["end_sec"]), (300.0, 900.0))  # "05:00" and "15:00" parsed
        key = next(r for r in d["audience_curve"] if r["time_sec"] == 400)
        self.assertEqual(key["sequence_ids"], [s2["sequence_id"]])  # local ref mapped to the generated ID
        self.assertTrue(key["show_label"])

    def test_answer_cannot_self_approve_lock_or_pick_ids(self):
        payload = answer()
        payload["sequences"][0].update(review_status="PASS", locked=True, source="manual", sequence_id="MINE")
        payload["audience_curve"][0].update(review_status="PASS", locked=True, source="manual", curve_point_id="MINE2")
        d, _ = self.run_import(payload=payload)
        self.assertFalse(any(r["sequence_id"] == "MINE" for r in d["sequences"]))
        self.assertFalse(any(r["curve_point_id"] == "MINE2" for r in d["audience_curve"]))
        self.assertTrue(all(r["review_status"] == "UNREVIEWED" and not r["locked"] and r["source"] == "ai"
                            for r in d["sequences"] + d["audience_curve"]))

    def test_identity_mismatch_aborts_and_leaves_dossier_untouched(self):
        d = fixture()
        before = copy.deepcopy(d)
        payload = answer()
        payload["episode_identity"]["episode_id"] = "EP999"
        with self.assertRaisesRegex(ValueError, "身份校验未通过"):
            il.import_interpretation(d, payload)
        self.assertEqual(d, before)

    def test_missing_identity_needs_explicit_opt_out(self):
        payload = answer()
        del payload["episode_identity"]
        with self.assertRaisesRegex(ValueError, "episode_identity"):
            il.import_interpretation(fixture(), payload)
        d, result = self.run_import(payload=payload, require_identity=False)
        self.assertTrue(result["sequences_added"])
        d, _ = self.run_import(payload=payload, skip_identity_check=True)

    def test_wrong_source_version_or_duration_is_rejected(self):
        for field, value in (("source_version", "cut-B"), ("duration_sec", 2700)):
            payload = answer()
            payload["episode_identity"][field] = value
            with self.assertRaisesRegex(ValueError, "身份校验未通过"):
                il.import_interpretation(fixture(), payload)

    def test_invented_ids_reject_only_that_item(self):
        payload = answer()
        payload["sequences"][1]["event_ids"] = ["E2", "GHOST"]
        payload["audience_curve"][1]["event_ids"] = ["GHOST"]
        d, result = self.run_import(payload=payload)
        reasons = {(r["collection"], r["index"]): r["reason"] for r in result["rejected"]}
        self.assertIn("GHOST", reasons[("sequences", 1)])
        self.assertIn(("audience_curve", 1), reasons)
        self.assertEqual(len(d["sequences"]), 2)
        self.assertEqual(len(d["audience_curve"]), 4)
        self.assertEqual(validate(d), [])

    def test_bad_items_are_rejected_with_reasons(self):
        payload = answer()
        payload["sequences"] += [
            {"start_sec": 0, "end_sec": 10, "summary": "没标题"},
            {"start_sec": 0, "end_sec": 10, "title": "没总结"},
            {"start_sec": 100, "end_sec": 101, "title": "太短", "summary": "x"},
            {"start_sec": 1700, "end_sec": 9000, "title": "超出", "summary": "x"},
            {"start_sec": "abc", "end_sec": 10, "title": "坏时间", "summary": "x"},
            "不是对象",
        ]
        payload["audience_curve"] += [
            {"time_sec": 10, "intensity": 150, "emotion_type": "tension", "title": "强度越界"},
            {"time_sec": 10, "intensity": 50, "emotion_type": "joy", "title": "未知情绪"},
            {"time_sec": 10, "intensity": 50, "emotion_type": "tension", "title": " "},
            {"time_sec": 99999, "intensity": 50, "emotion_type": "tension", "title": "超时"},
        ]
        _, result = self.run_import(payload=payload)
        self.assertEqual(len(result["rejected"]), 10)

    def test_small_overhang_is_clamped_but_validates(self):
        payload = answer()
        payload["sequences"][2]["end_sec"] = DURATION + 1.5
        d, _ = self.run_import(payload=payload)
        self.assertEqual(max(r["end_sec"] for r in d["sequences"]), DURATION)

    def test_nothing_accepted_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "没有任何条目通过校验"):
            il.import_interpretation(fixture(), answer(sequences=[{"title": "x"}], audience_curve=[]))
        with self.assertRaisesRegex(ValueError, "没有可导入"):
            il.import_interpretation(fixture(), answer(sequences=[], audience_curve=[]))

    def test_unknown_storyline_and_refs_are_dropped_with_warnings(self):
        payload = answer()
        payload["sequences"][0]["storyline_ids"] = ["L1", "AI_MADE_UP"]
        payload["audience_curve"][0]["sequence_refs"] = ["S1", "S404"]
        d, result = self.run_import(payload=payload)
        s1 = next(r for r in d["sequences"] if r["title"] == "起因")
        self.assertEqual(s1["storyline_ids"], ["L1"])
        self.assertTrue(any("AI_MADE_UP" in w for w in result["warnings"]))
        self.assertTrue(any("S404" in w for w in result["warnings"]))

    def test_unwraps_chat_wrapper_and_string_key_beats(self):
        payload = answer()
        payload["sequences"][0]["key_beats"] = ["01:00 关键节拍", "99:00 超出范围的节拍", {"time": 90, "text": "对象节拍", "event_id": "GHOST"}]
        d, result = self.run_import(payload={"result": payload})
        beats = next(r for r in d["sequences"] if r["title"] == "起因")["key_beats"]
        self.assertEqual([b["time_sec"] for b in beats], [60.0, 90.0])
        self.assertNotIn("event_id", beats[1])
        self.assertTrue(any("key_beats[1]" in w for w in result["warnings"]))

    def test_append_adds_again(self):
        d, _ = self.run_import()
        il.import_interpretation(d, answer(), "append")
        self.assertEqual(len(d["sequences"]), 6)

    def test_fill_empty_only_fills_uncovered_time(self):
        d = fixture()
        il.import_interpretation(d, answer(sequences=answer()["sequences"][:1], audience_curve=[]))
        before = len(d["sequences"])
        _, result = self.run_import(d=d, payload=answer(), mode="fill-empty")
        self.assertEqual(result["sequences_added"], 2)  # S1 (0-300) already covered
        self.assertEqual(len(d["sequences"]), before + 2)
        self.assertTrue(any("fill-empty" in r["reason"] for r in result["rejected"]))

    def test_fill_empty_keeps_curve_points_apart(self):
        d, _ = self.run_import()
        payload = answer(sequences=[], audience_curve=[
            {"time_sec": 32, "intensity": 50, "emotion_type": "curiosity", "title": "太近"},
            {"time_sec": 300, "intensity": 50, "emotion_type": "curiosity", "title": "够远"},
        ])
        _, result = self.run_import(d=d, payload=payload, mode="fill-empty")
        self.assertEqual(result["curve_points_added"], 1)

    def test_replace_keeps_protected_and_removes_the_rest(self):
        d, _ = self.run_import()
        d["sequences"][0].update(locked=True)
        d["sequences"][1].update(source="manual")
        d["sequences"][2].update(review_status="PASS")
        d["audience_curve"][0].update(locked=True)
        keep_seq = {r["sequence_id"] for r in d["sequences"]}
        _, result = self.run_import(d=d, payload=answer(sequences=[
            {"start_sec": 0, "end_sec": 200, "title": "与受保护重叠", "summary": "x", "event_ids": ["E1"]},
        ], audience_curve=[
            {"time_sec": 1750, "intensity": 50, "emotion_type": "curiosity", "title": "不与受保护点冲突"},
        ]), mode="replace")
        self.assertEqual(result["sequences_removed"], 0)  # all three were protected
        self.assertEqual({r["sequence_id"] for r in d["sequences"]}, keep_seq)
        self.assertEqual(result["sequences_added"], 0)
        self.assertEqual(result["curve_points_added"], 1)
        self.assertTrue(any("受保护" in r["reason"] for r in result["rejected"]))

    def test_replace_swaps_unprotected_ai_objects_and_fixes_dangling_refs(self):
        d, _ = self.run_import()
        d["audience_curve"][0].update(locked=True)  # protected point cites an AI sequence that will be replaced
        old_seq_ids = {r["sequence_id"] for r in d["sequences"]}
        _, result = self.run_import(d=d, payload=answer(), mode="replace")
        self.assertEqual(result["sequences_removed"], 3)
        self.assertFalse(old_seq_ids & {r["sequence_id"] for r in d["sequences"]})
        self.assertEqual(len(d["sequences"]), 3)
        self.assertEqual(validate(d), [])
        locked = next(r for r in d["audience_curve"] if r["locked"])
        self.assertEqual(locked["sequence_ids"], [])  # the replaced sequence it cited is gone
        self.assertTrue(any("失效" in w for w in result["warnings"]))

    def test_invalid_mode(self):
        with self.assertRaises(ValueError):
            il.import_interpretation(fixture(), answer(), "merge")

    def test_quality_warnings_for_mechanical_slicing(self):
        d = fixture()
        payload = answer(sequences=[
            {"start_sec": i * 300, "end_sec": (i + 1) * 300, "title": f"段{i}", "summary": "x", "event_ids": []} for i in range(6)
        ], audience_curve=[
            {"time_sec": 100 + i * 250, "intensity": 20 + i * 10, "emotion_type": "tension", "title": f"点{i}"} for i in range(6)
        ])
        _, result = self.run_import(d=d, payload=payload)
        text = "\n".join(result["quality_warnings"])
        self.assertIn("平均切分", text)
        self.assertIn("单调上升", text)

    def test_quality_warnings_for_skimming(self):
        payload = answer(sequences=[{"start_sec": 0, "end_sec": 200, "title": "只看了开头", "summary": "x", "event_ids": ["E1"]}], audience_curve=[])
        _, result = self.run_import(payload=payload)
        text = "\n".join(result["quality_warnings"])
        self.assertIn("段落数偏少", text)
        self.assertIn("只覆盖时间轴", text)

    def test_report_lists_events_outside_sequences_and_gaps(self):
        d = fixture()
        il.import_interpretation(d, answer(sequences=answer()["sequences"][:1], audience_curve=[]))
        report = il.build_report(d)
        self.assertEqual(report["events_outside_sequences"], ["E2", "E3", "E4"])
        self.assertEqual(report["coverage"]["gaps"], [{"start_sec": 300.0, "end_sec": 1800.0}])
        self.assertEqual(report["review_status"]["sequences"], {"UNREVIEWED": 1})

    def test_report_flags_too_few_events(self):
        d = fixture()
        d["events"] = d["events"][:1]
        self.assertTrue(any("事件数偏少" in w for w in il.build_report(d)["quality_warnings"]))

    def test_prompt_contains_events_rules_and_enums(self):
        d = fixture()
        d["events"][1]["review_status"] = "INCORRECT"
        text = il.build_prompt(d)
        self.assertIn("| E1 |", text)
        self.assertNotIn("| E2 |", text)  # events a reviewer marked INCORRECT are not offered as facts
        for value in im.POSITIONS + im.FUNCTIONS + im.EMOTION_TYPES + im.RHYTHM_ROLES:
            self.assertIn(value, text)
        self.assertIn("episode_identity", text)
        self.assertIn("EP001", text)
        self.assertIn("不要按时长平均切", text)
        self.assertIn("不是开心程度", text)
        self.assertIn("- L1：主线", text)


class FilesAndCliTest(unittest.TestCase):
    def test_schema_enums_match_model(self):
        schema = json.loads((ROOT / "references" / "interpretation-schema.json").read_text(encoding="utf-8"))
        seq = schema["definitions"]["sequence"]["properties"]
        pt = schema["definitions"]["audience_curve_point"]["properties"]
        self.assertEqual(set(seq["position"]["enum"]) - {None}, set(im.POSITIONS))
        self.assertEqual(set(seq["function"]["enum"]) - {None}, set(im.FUNCTIONS))
        self.assertEqual(set(pt["emotion_type"]["enum"]), set(im.EMOTION_TYPES))
        self.assertEqual(set(pt["rhythm_role"]["enum"]) - {None}, set(im.RHYTHM_ROLES))
        self.assertEqual(set(pt["importance"]["enum"]), set(im.CURVE_IMPORTANCE))
        self.assertEqual(set(seq), im.SEQUENCE_FIELDS)
        self.assertEqual(set(pt), im.CURVE_FIELDS)

    def test_record_schema_documents_layer(self):
        record = json.loads((ROOT / "record-schema.json").read_text(encoding="utf-8"))
        self.assertEqual(set(record["sequences"][0]), im.SEQUENCE_FIELDS - {"function_note", "notes"})
        self.assertEqual(set(record["audience_curve"][0]), im.CURVE_FIELDS - {"notes"})

    def test_example_answer_imports_into_minimal_episode(self):
        d = migrate_to_v34(load(ROOT / "examples" / "minimal-episode.json"))
        payload = json.loads((ROOT / "examples" / "interpretation.example.json").read_text(encoding="utf-8"))
        result = il.import_interpretation(d, payload)
        self.assertEqual((result["sequences_added"], result["curve_points_added"], result["rejected"]), (2, 4, []))
        self.assertEqual(validate(d), [])

    def test_cli_end_to_end(self):
        script = ROOT / "scripts" / "interpretation_layer.py"
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            dossier, prompt, ans = tmp / "d.json", tmp / "prompt.md", tmp / "answer.json"
            save_atomic(fixture(), dossier)
            ans.write_text("好的，结果如下：\n```json\n" + json.dumps(answer(), ensure_ascii=False) + "\n```", encoding="utf-8")

            def run(*args, ok=True):
                proc = subprocess.run([sys.executable, str(script), *args], capture_output=True, text=True, encoding="utf-8", env=CHILD_ENV)
                if ok:
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                return proc

            run("prompt", str(dossier), str(prompt))
            self.assertIn("| E1 |", prompt.read_text(encoding="utf-8"))
            proc = run("import", str(dossier), str(ans))
            self.assertIn("已导入段落 3 个、观众曲线点 5 个", proc.stdout)
            self.assertEqual(validate(load(dossier)), [])
            report = json.loads(run("report", str(dossier), "--json").stdout)
            self.assertEqual((report["sequences"], report["curve_points"]), (3, 5))
            # strict validation now reports the unreviewed layer, exactly like other unreviewed objects
            strict = subprocess.run([sys.executable, str(ROOT / "scripts" / "dossier_v3.py"), "validate", str(dossier), "--strict"],
                                    capture_output=True, text=True, encoding="utf-8", env=CHILD_ENV)
            self.assertEqual(strict.returncode, 2)
            self.assertIn("sequences/", strict.stdout)
            # wrong episode: refused, file unchanged
            wrong = answer()
            wrong["episode_identity"]["episode_id"] = "EP777"
            ans.write_text(json.dumps(wrong, ensure_ascii=False), encoding="utf-8")
            before = dossier.read_text(encoding="utf-8")
            proc = run("import", str(dossier), str(ans), ok=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("身份校验未通过", proc.stdout + proc.stderr)
            self.assertEqual(dossier.read_text(encoding="utf-8"), before)

    def test_cli_check_subtitle(self):
        script = ROOT / "scripts" / "interpretation_layer.py"
        with tempfile.TemporaryDirectory() as tmp:
            srt = Path(tmp) / "a.srt"
            srt.write_text("1\n00:00:01,000 --> 00:00:03,000\n你好\n\n2\n02:00:00,000 --> 02:00:03,000\n结尾\n", encoding="utf-8")
            bad = subprocess.run([sys.executable, str(script), "check-subtitle", str(srt), "--duration", "2700"], capture_output=True, text=True, encoding="utf-8", env=CHILD_ENV)
            self.assertEqual(bad.returncode, 3)
            self.assertIn("疑似拉错字幕版本", bad.stdout)
            good = subprocess.run([sys.executable, str(script), "check-subtitle", str(srt), "--duration", "7300"], capture_output=True, text=True, encoding="utf-8", env=CHILD_ENV)
            self.assertEqual(good.returncode, 0)


class ExistingImportPathsTest(unittest.TestCase):
    def review(self, **extra):
        d = fixture()
        review = {"observations": [{"start_sec": 10, "end_sec": 12, "visual_description": "桌上有信", "confidence": "high"}],
                  "event_candidates": [], **extra}
        return d, review

    def test_import_ai_review_rejects_other_episode(self):
        d, review = self.review(scan_identity={"source_video": "ep2.mp4", "duration_sec": 2700})
        before = copy.deepcopy(d)
        with self.assertRaisesRegex(ValueError, "身份校验未通过"):
            import_review(d, review)
        self.assertEqual(d, before)

    def test_import_ai_review_accepts_matching_or_absent_identity(self):
        d, review = self.review(scan_identity={"source_video": "ep1.mp4", "duration_sec": 1799})
        self.assertEqual(import_review(d, review)["observations"], 1)
        d, review = self.review()  # older answers carry no identity: still accepted
        self.assertEqual(import_review(d, review)["observations"], 1)

    def test_scan_payload_flags_wrong_subtitle_and_prompt_asks_for_identity(self):
        import multimodal_scan as ms
        rows = [{"start_sec": 1, "end_sec": 9000, "text": "字幕"}]
        with patch.object(ms, "probe_media", return_value={"duration_sec": 2700}), \
                patch.object(ms, "shot_cues", return_value=[]), \
                patch.object(ms, "audio_cues", return_value=([], {})), \
                patch.object(ms, "load_subtitles", return_value=rows):
            payload = ms.build_scan(Path("v.mp4"), Path("v.srt"), .3, .5, Path("frames"), 0)
        self.assertTrue(payload["subtitle_gate"]["suspect_wrong_version"])
        self.assertGreater(payload["subtitle_gate"]["overhang_sec"], 6000)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "p.md"
            ms.write_ai_review_prompt(path, payload)
            text = path.read_text(encoding="utf-8")
        self.assertIn("scan_identity", text)
        self.assertIn('"duration_sec": 2700', text)


if __name__ == "__main__":
    unittest.main()
