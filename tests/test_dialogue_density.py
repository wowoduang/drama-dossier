import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import dialogue_density as dd  # noqa: E402

CHILD_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


def line(start, end, text="一二三四五六七八九十"):
    return {"cue_type": "transcript_segment", "start_sec": start, "end_sec": end, "details": {"text": text}}


def rows_of(*cues):
    return dd.speech_rows(list(cues))


class TextUnitsTest(unittest.TestCase):
    def test_cjk_and_latin(self):
        self.assertEqual(dd.text_units("你好，世界！"), 4)  # punctuation is free
        self.assertEqual(dd.text_units("Hello world"), 4)  # two units per word
        self.assertEqual(dd.text_units("我 love 你"), 4)
        self.assertEqual(dd.text_units("..."), 0)


class SpeechRowsTest(unittest.TestCase):
    def test_filters_and_sorts(self):
        cues = [
            line(20, 25), line(0, 5),
            {"cue_type": "shot_change", "start_sec": 3, "end_sec": 3},                      # wrong type
            {"cue_type": "transcript_segment", "start_sec": 5, "end_sec": 5, "details": {"text": "零长"}},  # zero length
            {"cue_type": "transcript_segment", "start_sec": -1, "end_sec": 2, "details": {"text": "负"}},
            {"cue_type": "transcript_segment", "start_sec": float("nan"), "end_sec": 2, "details": {"text": "x"}},
            {"cue_type": "transcript_segment", "start_sec": 1, "end_sec": 2},                # no details
            "not a cue", None,
        ]
        rows = dd.speech_rows(cues)
        self.assertEqual([(r["start_sec"], r["end_sec"]) for r in rows], [(0.0, 5.0), (1.0, 2.0), (20.0, 25.0)])
        self.assertEqual(rows[1]["units"], 0)
        self.assertEqual(dd.speech_rows(None), [])


class GapsAndStatsTest(unittest.TestCase):
    def test_speech_gaps_include_edges_and_ignore_short_pauses(self):
        rows = rows_of(line(5, 10), line(10.5, 20), line(40, 50))
        self.assertEqual(dd.speech_gaps(rows, 60), [(0.0, 5.0), (20.0, 40.0), (50.0, 60)])
        self.assertEqual(dd.speech_gaps([], 60), [])  # no text track: nothing is "a pause"

    def test_overlapping_lines_do_not_double_count_speech_time(self):
        rows = rows_of(line(0, 10), line(5, 15))
        stats = dd.window_stats(rows, dd.merged_speech(rows), 0, 20)
        self.assertEqual(stats["speech_ratio"], 0.75)

    def test_straddling_line_counts_in_proportion(self):
        rows = rows_of(line(0, 10))  # 10 units over 10 s
        stats = dd.window_stats(rows, dd.merged_speech(rows), 5, 15)
        self.assertEqual(stats["units"], 5.0)
        self.assertEqual(stats["units_per_min"], 30.0)

    def test_classification_thresholds(self):
        self.assertEqual(dd.classify(200, 0.8), "dialogue")
        self.assertEqual(dd.classify(100, 0.5), "mixed")
        self.assertEqual(dd.classify(30, 0.5), "visual")
        self.assertEqual(dd.classify(100, 0.05), "visual")  # text hardly ever on screen


class TimelineTest(unittest.TestCase):
    def setUp(self):
        # 0-60 s: dense talk, 60-120 s: nothing, 120-180 s: a few lines
        cues = [line(i * 5, i * 5 + 4, "一二三四五六七八九十一二三四五六七八九十") for i in range(12)]
        cues += [line(130, 134), line(160, 164)]
        self.rows = dd.speech_rows(cues)

    def test_windows_and_classes(self):
        windows = dd.timeline(self.rows, 180, window=60)
        self.assertEqual([w["class"] for w in windows], ["dialogue", "visual", "visual"])
        self.assertEqual((windows[0]["start_sec"], windows[0]["end_sec"]), (0.0, 60.0))
        self.assertEqual(windows[1]["lines"], 0)

    def test_last_window_is_clipped_and_sliding_step_works(self):
        windows = dd.timeline(self.rows, 150, window=60, step=45)
        self.assertEqual(windows[-1]["end_sec"], 150.0)
        self.assertEqual([w["start_sec"] for w in windows], [0.0, 45.0, 90.0])

    def test_bad_arguments(self):
        for args in ((0, 60), (180, 0), (float("nan"), 60)):
            with self.assertRaises(ValueError):
                dd.timeline(self.rows, *args)
        with self.assertRaises(ValueError):
            dd.timeline(self.rows, 180, 60, step=-5)


class ShortStretchTest(unittest.TestCase):
    """Found on a real 45-minute episode: the last 1.3 s window held one line and was extrapolated to 336 units/min, 'dialogue-led'."""

    def test_a_tiny_tail_window_is_folded_into_the_previous_one(self):
        rows = rows_of(*[line(i * 5, i * 5 + 4) for i in range(10)], line(60.2, 61.3, "一二三四五六七八九十一二三四五六七八"))
        windows = dd.timeline(rows, 61.32, window=30)
        self.assertEqual([(w["start_sec"], w["end_sec"]) for w in windows], [(0.0, 30.0), (30.0, 61.32)])  # no separate 1.32 s window
        self.assertTrue(all(w["end_sec"] - w["start_sec"] >= dd.MIN_WINDOW_SEC for w in windows))

    def test_a_short_stretch_is_never_classified_from_an_extrapolated_rate(self):
        rows = rows_of(line(0, 1.3, "一二三四五六七八九十一二三四五六七八九十"))
        stats = dd.window_stats(rows, dd.merged_speech(rows), 0, 1.32)
        self.assertGreater(stats["units_per_min"], 300)       # the arithmetic still says "very dense" ...
        self.assertEqual(stats["class"], "unknown")           # ... but nothing is claimed from it
        at_minimum = dd.window_stats(rows, dd.merged_speech(rows), 0, dd.MIN_WINDOW_SEC)
        self.assertEqual(at_minimum["class"], "mixed")        # 20 units in 10 s = 120/min: judged normally once the stretch is long enough

    def test_a_short_segment_profile_is_unavailable_not_dialogue_led(self):
        rows = rows_of(line(0, 1.3, "一二三四五六七八九十一二三四五六七八九十"), line(100, 110))
        profile = dd.segment_profile(rows, 0, 1.32, 600)
        self.assertEqual((profile["available"], profile["class"]), (False, "unknown"))
        self.assertIn("不按分钟外推", profile["reason"])
        self.assertIn("不要把“没有字幕”理解为“没有对白”", dd.prompt_note(profile))
        self.assertTrue(dd.segment_profile(rows, 0, 12, 600)["available"])  # long enough to judge

    def test_an_episode_shorter_than_one_window_is_still_one_window(self):
        windows = dd.timeline(rows_of(line(0, 4)), 8.0, window=60)
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0]["class"], "unknown")      # 8 s is too short to call


class SegmentProfileTest(unittest.TestCase):
    def test_no_text_track_is_unknown_not_visual(self):
        profile = dd.segment_profile([], 0, 300, 600)
        self.assertEqual((profile["available"], profile["class"]), (False, "unknown"))
        self.assertIn("未提供", profile["reason"])
        self.assertIn("没有可用的带时间行", dd.segment_profile([], 0, 300, 600, "subs.srt")["reason"])

    def test_text_track_that_stops_early_is_unknown_afterwards(self):
        rows = rows_of(line(0, 10), line(20, 30))
        self.assertTrue(dd.segment_profile(rows, 0, 60, 600)["available"])
        late = dd.segment_profile(rows, 300, 600, 600)
        self.assertEqual(late["class"], "unknown")
        self.assertIn("之后没有内容", late["reason"])
        # a segment after the last line but close to the end of the video is still judged
        self.assertTrue(dd.segment_profile(rows, 40, 60, 60)["available"])

    def test_a_stretch_straddling_the_end_of_the_text_track(self):
        rows = rows_of(line(100, 140), line(150, 195))  # text stops at 195 s of a 600 s video
        mostly_beyond = dd.segment_profile(rows, 180, 240, 600)
        self.assertEqual(mostly_beyond["class"], "unknown")   # 15 s of 60 s covered: silence here means missing text
        mostly_covered = dd.segment_profile(rows, 150, 210, 600)
        self.assertTrue(mostly_covered["available"])
        self.assertEqual(mostly_covered["judged_through_sec"], 195.0)  # judged on the 45 s the track covers, not the full 60 s
        self.assertGreater(mostly_covered["speech_ratio"], 0.9)
        self.assertNotIn("judged_through_sec", dd.segment_profile(rows, 100, 190, 600))  # fully inside the track
        self.assertNotIn("judged_through_sec", dd.segment_profile(rows, 150, 210, 230))  # video ends soon after: not truncated

    def test_quiet_windows(self):
        rows = rows_of(line(0, 10), line(40, 50))
        profile = dd.segment_profile(rows, 0, 60, 60)
        self.assertEqual(profile["quiet_windows"], [{"start_sec": 10.0, "end_sec": 40.0}, {"start_sec": 50.0, "end_sec": 60.0}])
        self.assertEqual(profile["longest_quiet_sec"], 30.0)
        # a pause shorter than 8 s is not a quiet window
        self.assertEqual(dd.segment_profile(rows_of(line(0, 10), line(15, 25)), 0, 25, 25)["quiet_windows"], [])

    def test_scan_profile_reads_scan_fields(self):
        scan = {"media": {"duration_sec": 60}, "subtitle_source": "x.srt", "cues": [line(0, 5), line(30, 35)]}
        profile = dd.scan_profile(scan, 0, 60)
        self.assertTrue(profile["available"])
        self.assertEqual(profile["lines"], 2)

    def test_prompt_notes_by_class(self):
        visual = dd.prompt_note({"class": "visual", "units_per_min": 12})
        self.assertIn("不代表没有事情发生", visual)
        self.assertIn("画面", visual)
        dialogue = dd.prompt_note({"class": "dialogue", "units_per_min": 210})
        self.assertIn("说话人", dialogue)
        self.assertIn("对白与画面并重", dd.prompt_note({"class": "mixed", "units_per_min": 90}))
        unknown = dd.prompt_note({"class": "unknown", "reason": "未提供字幕/转录"})
        self.assertIn("不要把“没有字幕”理解为“没有对白”", unknown)


class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "scripts" / "dialogue_density.py"), *args],
                              capture_output=True, text=True, encoding="utf-8", env=CHILD_ENV)

    def test_cli_json_and_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            scan = Path(tmp) / "scan.json"
            cues = [line(i * 5, i * 5 + 4, "一二三四五六七八九十一二三四五六七八九十") for i in range(12)]
            scan.write_text(json.dumps({"media": {"duration_sec": 120}, "cues": cues}, ensure_ascii=False), encoding="utf-8")
            result = self.run_cli(str(scan), "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            data = json.loads(result.stdout)
            self.assertEqual(data["class_counts"], {"dialogue": 1, "visual": 1})
            text = self.run_cli(str(scan))
            self.assertIn("对白为主", text.stdout)
            self.assertIn("不代表画面信息量", text.stdout)

    def test_cli_refuses_without_text_track(self):
        with tempfile.TemporaryDirectory() as tmp:
            scan = Path(tmp) / "scan.json"
            scan.write_text(json.dumps({"media": {"duration_sec": 120}, "cues": []}), encoding="utf-8")
            result = self.run_cli(str(scan))
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("没有字幕/转录行", result.stderr)


if __name__ == "__main__":
    unittest.main()
