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
import understanding_report as ur  # noqa: E402
from dossier_v3 import empty_dossier, save_atomic  # noqa: E402

CHILD_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
TALK = "一二三四五六七八九十一二三四五六七八九十"


def event(eid, t, scene="SC1", evidence=("V1",), status="UNREVIEWED"):
    return {"event_id": eid, "scene_id": scene, "playback_time": t, "actor": "C1", "action": f"动作{eid}", "modality": "actual",
            "polarity": "positive", "quote": "", "evidence_ids": list(evidence), "certainty": "F1_DIRECT", "review_status": status}


def dossier():
    d = empty_dossier("EP1", "测试", 600)
    d["evidence"].append({"evidence_id": "V1", "type": "SUB", "start_sec": 1, "end_sec": 2, "raw": "字幕", "quality": "high", "review_status": "PASS"})
    d["characters"] += [{"character_id": "C1", "canonical_name": "甲", "aliases": [], "identity_status": "confirmed", "evidence_ids": ["V1"], "review_status": "PASS"},
                        {"character_id": "C2", "canonical_name": "乙", "aliases": [], "identity_status": "confirmed", "evidence_ids": ["V1"], "review_status": "PASS"}]
    d["scenes"] += [{"scene_id": "SC1", "playback_start": 0, "playback_end": 60, "review_status": "PASS"},
                    {"scene_id": "SC2", "playback_start": 60, "playback_end": 600, "review_status": "PASS"}]
    d["events"] += [event("E1", 30, status="PASS"), event("E2", 40), event("E3", 100), event("E4", 590)]
    d["storylines"] += [{"storyline_id": "L1", "title": "主线", "event_ids": ["E1"], "character_ids": [], "evidence_ids": [], "review_status": "PASS"},
                        {"storyline_id": "L2", "title": "空线", "event_ids": [], "character_ids": [], "evidence_ids": [], "review_status": "UNREVIEWED"}]
    return d


def cue(a, b, text=TALK):
    return {"cue_type": "transcript_segment", "start_sec": a, "end_sec": b, "details": {"text": text}}


def scan(cues, duration=600, source="s.srt"):
    return {"media": {"duration_sec": duration}, "subtitle_source": source, "cues": cues}


DENSE_120_180 = [cue(120 + 5 * i, 120 + 5 * i + 4) for i in range(12)]


class BlindRangeTest(unittest.TestCase):
    def test_finds_the_one_stretch_without_events(self):
        ranges = ur.blind_ranges(dossier(), None, 60, 120)
        self.assertEqual([(r["start_sec"], r["end_sec"]) for r in ranges], [(120.0, 540.0)])  # E at 100 fills 60-120; E at 590 fills 540-600
        self.assertEqual(ranges[0]["kind"], "unknown_without_events")  # no scan, so nobody can say
        self.assertEqual(ranges[0]["window_classes"], {"unknown": 7})

    def test_min_blind_and_window_parameters(self):
        self.assertEqual(ur.blind_ranges(dossier(), None, 60, 500), [])
        self.assertEqual(len(ur.blind_ranges(dossier(), None, 60, 60)), 1)
        self.assertEqual(ur.blind_ranges(dossier(), None, 120, 120)[0]["start_sec"], 120.0)

    def test_dialogue_without_events_is_told_apart_from_picture_led_stretches(self):
        talk = scan(DENSE_120_180 + [cue(590, 595)])
        r = ur.blind_ranges(dossier(), talk, 60, 120)[0]
        self.assertEqual(r["kind"], "dialogue_without_events")
        self.assertEqual(r["window_classes"], {"dialogue": 1, "visual": 6})
        quiet = scan([cue(590, 595)])
        r = ur.blind_ranges(dossier(), quiet, 60, 120)[0]
        self.assertEqual((r["kind"], r["window_classes"]), ("visual_without_events", {"visual": 7}))

    def test_a_text_track_that_stops_early_does_not_make_the_rest_look_picture_led(self):
        truncated = scan(DENSE_120_180 + [cue(190, 195)])
        r = ur.blind_ranges(dossier(), truncated, 60, 120)[0]
        self.assertGreater(r["window_classes"].get("unknown", 0), 0)
        self.assertNotIn("visual", r["window_classes"])
        no_text = scan([], source=None)
        self.assertEqual(ur.blind_ranges(dossier(), no_text, 60, 120)[0]["kind"], "unknown_without_events")

    def test_events_at_the_edges_and_bad_values(self):
        d = dossier()
        d["events"] += [{"event_id": "E5", "playback_time": "oops"}, {"event_id": "E6", "playback_time": 9999}, "junk"]
        self.assertEqual(len(ur.blind_ranges(d, None, 60, 120)), 1)
        d = empty_dossier("E", "t", 0)
        self.assertEqual(ur.blind_ranges(d, None, 60, 120), [])
        self.assertEqual(ur.blind_ranges(dossier(), None, 0, 120), [])


class ReportTest(unittest.TestCase):
    def flags(self, r):
        return [f["text"] for f in r["flags"]]

    def test_flags_for_missed_dialogue_and_gaps(self):
        r = ur.build_report(dossier(), scan(DENSE_120_180 + [cue(590, 595)]))
        text = "\n".join(self.flags(r))
        self.assertIn("很可能漏记了对白事件", text)
        self.assertIn("70% 的时长（420s）没有任何事件记录", text)
        self.assertEqual(r["blind_share"], 0.7)
        levels = {f["level"] for f in r["flags"]}
        self.assertIn("high", levels)

    def test_picture_led_blind_range_points_to_visual_review(self):
        r = ur.build_report(dossier(), scan([cue(590, 595)]))
        self.assertTrue(any("画面事件需要视觉审核" in t for t in self.flags(r)))
        self.assertFalse(any("漏记了对白事件" in t for t in self.flags(r)))

    def test_without_a_scan_it_asks_for_one(self):
        r = ur.build_report(dossier())
        self.assertTrue(any("请提供 --scan" in t for t in self.flags(r)))
        self.assertFalse(r["scan_used"])
        r2 = ur.build_report(dossier(), scan([], source=None))
        self.assertTrue(any("硬字幕可用 subtitle_ocr.py" in t for t in self.flags(r2)))

    def test_structural_gaps(self):
        r = ur.build_report(dossier())
        self.assertEqual(r["characters_unreferenced"], ["C2"])
        self.assertEqual(r["scenes_without_events"], ["SC2"])
        self.assertEqual(r["storylines_without_events"], ["L2"])
        self.assertEqual(r["events"]["without_evidence"], [])
        self.assertEqual(r["events"]["isolated_from_causal_graph"], [])  # fewer than 5 events: not judged
        d = dossier()
        d["events"] += [event(f"N{i}", 100 + i) for i in range(5)]
        d["events"][1]["evidence_ids"] = []
        r = ur.build_report(d)
        self.assertEqual(r["events"]["without_evidence"], ["E2"])
        self.assertEqual(len(r["events"]["isolated_from_causal_graph"]), 9)
        self.assertTrue(any("没有任何证据引用" in t for t in self.flags(r)))
        self.assertTrue(any("不在任何因果边上" in t for t in self.flags(r)))

    def test_review_progress_and_mixes(self):
        r = ur.build_report(dossier())
        self.assertEqual(r["review"]["events"], {"PASS": 1, "UNREVIEWED": 3})
        self.assertEqual(r["evidence"]["by_type"], {"SUB": 1})
        self.assertEqual(r["events"]["by_certainty"], {"F1_DIRECT": 4})
        self.assertEqual(r["events"]["per_minute"], 0.4)
        self.assertEqual(r["counts"]["events"], 4)
        self.assertEqual(r["pass_ratio"], round(7 / 11, 3))  # evidence 1 + characters 2 + scenes 2 + events 1 + storylines 1, of 11 objects

    def test_low_pass_ratio_and_event_density_flags(self):
        d = dossier()
        for e in d["events"]:
            e["review_status"] = "UNREVIEWED"
        d["characters"][0]["review_status"] = "UNREVIEWED"
        d["scenes"][0]["review_status"] = "UNREVIEWED"
        d["scenes"][1]["review_status"] = "UNREVIEWED"
        d["storylines"][0]["review_status"] = "UNREVIEWED"
        r = ur.build_report(d)
        self.assertTrue(any("已通过审核" in t for t in self.flags(r)))
        self.assertTrue(any("事件密度偏低：0.4" in t for t in self.flags(r)))

    def test_sequence_coverage_is_reported_when_present(self):
        d = dossier()
        d["sequences"].append({"sequence_id": "SQ1", "start_sec": 0, "end_sec": 120, "title": "x"})
        r = ur.build_report(d)
        self.assertEqual(r["sequence_coverage"]["percent"], 20.0)
        self.assertTrue(any("结构段落只覆盖时间轴的 20.0%" in t for t in self.flags(r)))
        self.assertIsNone(ur.build_report(dossier())["sequence_coverage"])

    def test_a_healthy_episode_has_no_flags(self):
        d = dossier()
        d["events"] = [event(f"E{i}", 20 + i * 30, status="PASS") for i in range(20)]
        d["characters"][1]["character_id"] = "C1b"
        d["scenes"].pop()
        d["storylines"].pop()
        d["storylines"][0]["event_ids"] = ["E0"]
        d["causal_edges"] = [{"cause_id": f"X{i}", "from_event": f"E{i}", "to_event": f"E{i + 1}", "type": "FOLLOWS", "evidence_ids": ["V1"], "review_status": "PASS"} for i in range(19)]
        d["appearances"] = [{"appearance_id": "A1", "character_id": "C1b", "review_status": "PASS"}]
        self.assertEqual(ur.build_report(d)["flags"], [])

    def test_report_does_not_modify_the_dossier(self):
        d = dossier()
        before = copy.deepcopy(d)
        ur.build_report(d, scan(DENSE_120_180))
        self.assertEqual(d, before)


class CliTest(unittest.TestCase):
    def test_cli_text_and_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            path, scan_path = tmp / "d.json", tmp / "scan.json"
            save_atomic(dossier(), path)
            scan_path.write_text(json.dumps(scan(DENSE_120_180 + [cue(590, 595)]), ensure_ascii=False), encoding="utf-8")
            run = lambda *a: subprocess.run([sys.executable, str(ROOT / "scripts" / "understanding_report.py"), *a], capture_output=True, text=True,  # noqa: E731
                                            encoding="utf-8", env=CHILD_ENV)
            data = json.loads(run(str(path), "--scan", str(scan_path), "--json").stdout)
            self.assertEqual(data["blind_ranges"][0]["kind"], "dialogue_without_events")
            text = run(str(path), "--scan", str(scan_path))
            self.assertEqual(text.returncode, 0, text.stderr)
            self.assertIn("盲区 02:00–09:00", text.stdout)
            self.assertIn("很可能漏记了对白事件", text.stdout)
            self.assertIn("不是结论", text.stdout)
            self.assertIn("盲区", run(str(path), "--min-blind", "60").stdout)
            self.assertNotIn("盲区 02:00", run(str(path), "--min-blind", "500").stdout)


if __name__ == "__main__":
    unittest.main()
