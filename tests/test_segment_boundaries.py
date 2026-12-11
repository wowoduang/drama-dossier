import json
import os
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import segment_boundaries as sb  # noqa: E402
from film_understanding import init_session, make_prompt, material_decision, prepare_segment, status  # noqa: E402

CHILD_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
TEXT = "一二三四五六七八九十"


def line(start, end, text=TEXT):
    return {"cue_type": "transcript_segment", "start_sec": start, "end_sec": end, "details": {"text": text}}


def shot(t):
    return {"cue_type": "shot_change", "start_sec": t, "end_sec": t}


def silence(a, b):
    return {"cue_type": "audio_silence", "start_sec": a, "end_sec": b}


def spans(segments):
    return [(s["start_sec"], s["end_sec"]) for s in segments]


class FallbackTest(unittest.TestCase):
    def test_fixed_segments_match_the_original_loop(self):
        self.assertEqual(spans(sb.fixed_segments(601, 300)), [(0.0, 300.0), (300.0, 600.0), (600.0, 601.0)])
        self.assertEqual(spans(sb.fixed_segments(600, 300)), [(0.0, 300.0), (300.0, 600.0)])
        self.assertEqual([s["segment_id"] for s in sb.fixed_segments(601, 300)], ["S0001", "S0002", "S0003"])

    def test_no_evidence_means_exactly_the_old_plan(self):
        for cues in ([], None, [{"cue_type": "audio_peak", "start_sec": 10, "end_sec": 11}], ["junk"]):
            segments, report = sb.plan_segments(601, 300, cues)
            self.assertEqual(segments, sb.fixed_segments(601, 300))
            self.assertEqual(report["mode"], "fixed")

    def test_short_video_is_one_segment(self):
        segments, report = sb.plan_segments(200, 300, [shot(10)])
        self.assertEqual(spans(segments), [(0.0, 200.0)])
        self.assertEqual(report["mode"], "fixed")

    def test_bad_arguments(self):
        for args in ((0, 300, []), (float("nan"), 300, []), (600, 0, []), (600, float("inf"), [])):
            with self.assertRaises(ValueError):
                sb.plan_segments(*args)
        with self.assertRaises(ValueError):
            sb.plan_segments(600, 300, [], window_sec=-1)


class SnappingTest(unittest.TestCase):
    def test_moves_a_cut_out_of_the_middle_of_a_line(self):
        cues = [line(250, 308), line(314, 380)]
        segments, report = sb.plan_segments(700, 300, cues)
        cut = segments[0]["end_sec"]
        self.assertTrue(308 < cut < 314, cut)
        first = report["boundaries"][0]
        self.assertFalse(first["inside_dialogue"])
        self.assertIn("dialogue_gap", first["method"])
        self.assertEqual((report["ideal_cuts_inside_dialogue"], report["snapped_cuts_inside_dialogue"]), (1, 0))

    def test_prefers_a_shot_change_inside_the_pause(self):
        cues = [line(250, 308), line(314, 380), shot(311.5), shot(290)]
        segments, report = sb.plan_segments(700, 300, cues)
        self.assertEqual(segments[0]["end_sec"], 311.5)
        self.assertEqual(report["boundaries"][0]["method"], "dialogue_gap+shot_change")
        self.assertTrue(report["boundaries"][0]["on_shot_change"])

    def test_never_picks_a_shot_change_inside_a_line(self):
        cues = [line(0, 380), shot(301)]  # no pause anywhere in the window, only a shot change mid-line
        _, report = sb.plan_segments(700, 300, cues)
        self.assertTrue(report["boundaries"][0]["inside_dialogue"])
        self.assertEqual(report["snapped_cuts_inside_dialogue"], 1)
        self.assertTrue(any("只能落在一句对白中间" in w for w in report["warnings"]))

    def test_a_perfect_shot_change_inside_a_line_loses_to_a_pause_further_away(self):
        # a shot change exactly on the ideal cut is attractive, but it is mid-sentence; a 4 s pause 36 s later is better
        cues = [line(0, 336), line(340, 700), shot(300)]
        segments, report = sb.plan_segments(700, 300, cues)
        self.assertTrue(336 < segments[0]["end_sec"] < 340, segments[0]["end_sec"])
        self.assertFalse(report["boundaries"][0]["inside_dialogue"])

    def test_uses_silence_when_there_is_no_text_track(self):
        segments, report = sb.plan_segments(700, 300, [silence(285, 292)])
        self.assertTrue(285 <= segments[0]["end_sec"] <= 292)
        self.assertIn("silence", report["boundaries"][0]["method"])
        self.assertTrue(any("没有字幕/转录" in w for w in report["warnings"]))

    def test_a_shot_change_alone_is_enough(self):
        segments, report = sb.plan_segments(700, 300, [shot(318)])
        self.assertEqual(segments[0]["end_sec"], 318.0)
        self.assertEqual(report["boundaries"][0]["method"], "shot_change")

    def test_respects_the_window(self):
        cues = [line(0, 100), line(100.5, 340), line(375, 700)]  # the only pause is 35 s away
        _, tight = sb.plan_segments(700, 300, cues, window_sec=10)
        self.assertTrue(tight["boundaries"][0]["inside_dialogue"])
        self.assertLessEqual(abs(tight["boundaries"][0]["shift_sec"]), 10)
        segments, wide = sb.plan_segments(700, 300, cues, window_sec=60)
        self.assertFalse(wide["boundaries"][0]["inside_dialogue"])
        self.assertTrue(340 < segments[0]["end_sec"] < 375)

    def test_window_is_clamped_so_segments_stay_sane(self):
        _, report = sb.plan_segments(700, 300, [shot(300)], window_sec=10_000)
        self.assertEqual(report["window_sec"], 135.0)  # 45% of the target

    def test_tiny_final_stub_is_merged_only_when_snapping(self):
        segments, report = sb.plan_segments(305, 300, [shot(10)])
        self.assertEqual(spans(segments), [(0.0, 305.0)])
        self.assertTrue(report["merged_tail"])
        self.assertEqual(report["boundaries"], [])
        # a stub that is long enough stays its own segment
        segments, report = sb.plan_segments(400, 300, [shot(10)])
        self.assertEqual(len(segments), 2)
        self.assertFalse(report["merged_tail"])

    def test_malformed_cues_are_ignored(self):
        cues = [line(250, 308), line(314, 380), shot(float("nan")), {"cue_type": "shot_change"}, {"cue_type": "shot_change", "start_sec": -5},
                silence(10, 5), "junk", None, 7]
        segments, _ = sb.plan_segments(700, 300, cues)
        self.assertTrue(308 < segments[0]["end_sec"] < 314)

    def test_deterministic(self):
        cues = [line(250, 308), line(314, 380), shot(311.5)]
        self.assertEqual(sb.plan_segments(700, 300, cues), sb.plan_segments(700, 300, cues))


class PropertyTest(unittest.TestCase):
    """Whatever the cues look like, the plan must still be a sane partition of the video."""

    def random_cues(self, rng, duration):
        cues = []
        t = rng.uniform(0, 20)
        while t < duration:
            length = rng.uniform(1, 12)
            cues.append(line(round(t, 2), round(min(duration, t + length), 2)))
            t += length + rng.choice([0.1, 0.4, 1.5, 3, 8, 20])
        cues += [shot(round(rng.uniform(0, duration), 2)) for _ in range(rng.randint(0, 80))]
        cues += [silence(a, a + rng.uniform(1.5, 6)) for a in (round(rng.uniform(0, duration - 10), 2) for _ in range(rng.randint(0, 6)))]
        return cues

    def test_plan_is_always_a_partition(self):
        for seed in range(60):
            rng = random.Random(seed)
            duration = rng.choice([310, 650, 1234.5, 2700, 3601])
            target = rng.choice([120, 300, 600])
            window = rng.choice([None, 5, 30, 90])
            segments, report = sb.plan_segments(duration, target, self.random_cues(rng, duration), window)
            self.assertEqual(segments[0]["start_sec"], 0.0, seed)
            self.assertEqual(segments[-1]["end_sec"], float(duration), seed)
            for a, b in zip(segments, segments[1:]):
                self.assertEqual(a["end_sec"], b["start_sec"], seed)
            for s in segments:
                self.assertGreater(s["end_sec"] - s["start_sec"], 0, seed)
            for s in segments[:-1]:
                self.assertGreaterEqual(s["end_sec"] - s["start_sec"], 0.5 * target - 1e-6, (seed, s))
            if report["mode"] == "snapped":
                effective = report["window_sec"]
                for b in report["boundaries"]:
                    self.assertLessEqual(abs(b["shift_sec"]), effective + 1e-6, seed)
                self.assertLessEqual(report["snapped_cuts_inside_dialogue"], report["ideal_cuts_inside_dialogue"], seed)

    def test_snapping_reduces_cuts_inside_dialogue(self):
        before = after = 0
        for seed in range(40):
            rng = random.Random(1000 + seed)
            _, report = sb.plan_segments(2700, 300, self.random_cues(rng, 2700))
            before += report["ideal_cuts_inside_dialogue"]
            after += report["snapped_cuts_inside_dialogue"]
        self.assertGreater(before, 20)  # the scenario is genuinely hostile to equal cuts
        self.assertLess(after, before * 0.3)


class EdgeNotesTest(unittest.TestCase):
    def test_notes_only_for_cuts_inside_dialogue(self):
        report = {"mode": "snapped", "boundaries": [{"inside_dialogue": True}, {"inside_dialogue": False}]}
        self.assertEqual(sb.edge_notes(report, 0, 3), ["本段结尾可能切断一句对白，该句的后半在下一段开头"])
        self.assertEqual(sb.edge_notes(report, 1, 3), ["本段开头可能接着上一段切断的一句对白，请结合上一段末尾理解"])
        self.assertEqual(sb.edge_notes(report, 2, 3), [])
        self.assertEqual(sb.edge_notes({"mode": "fixed"}, 0, 3), [])
        self.assertEqual(sb.edge_notes(None, 0, 3), [])


class SessionIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.scan = self.root / "scan.json"

    def tearDown(self):
        self.tmp.cleanup()

    def write_scan(self, cues, **extra):
        self.scan.write_text(json.dumps({"media": {"duration_sec": 700}, "frame_manifest": [], "cues": cues, **extra}, ensure_ascii=False), encoding="utf-8")

    def session(self, name="session", **kw):
        folder = self.root / name
        meta = init_session(self.scan, folder, 300, **kw)
        material_decision(folder, "skipped")
        return folder, meta

    def test_init_snaps_and_records_the_plan(self):
        self.write_scan([line(250, 308), line(314, 380), shot(311.5), shot(600.4)], subtitle_source="subs.srt")
        folder, meta = self.session()
        self.assertEqual(meta["segmentation"]["mode"], "snapped")
        self.assertEqual(meta["segments"][0]["end_sec"], 311.5)
        self.assertEqual(meta["segments"][0]["end_sec"], meta["segments"][1]["start_sec"])
        saved = json.loads((folder / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["segmentation"]["boundaries"][0]["snapped_sec"], 311.5)
        self.assertEqual(set(meta["segments"][0]), {"segment_id", "start_sec", "end_sec"})  # downstream code sees the same shape

    def test_no_snap_and_no_cues_keep_equal_segments(self):
        self.write_scan([line(250, 308), line(314, 380)])
        _, meta = self.session("a", snap=False)
        self.assertEqual([(s["start_sec"], s["end_sec"]) for s in meta["segments"]], [(0.0, 300.0), (300.0, 600.0), (600.0, 700.0)])
        self.assertEqual(meta["segmentation"]["mode"], "fixed")
        self.write_scan([])
        _, meta = self.session("b")
        self.assertEqual(meta["segmentation"]["mode"], "fixed")

    def test_invalid_window_does_not_leave_a_half_made_session(self):
        self.write_scan([shot(300)])
        with self.assertRaises(ValueError):
            init_session(self.scan, self.root / "bad", 300, snap_window=-3)
        self.assertFalse((self.root / "bad").exists())

    def prompt_text(self, folder, segment_id):
        out = self.root / f"{folder.name}-{segment_id}.txt"
        make_prompt(folder, segment_id, out)
        return out.read_text(encoding="utf-8")

    def test_prompt_carries_density_profile_and_guidance(self):
        # S1: dense dialogue; S2: almost silent; S3: no text at all but the track exists earlier
        cues = [line(i * 5, i * 5 + 4, "一二三四五六七八九十一二三四五六七八九十") for i in range(60)] + [line(450, 454)]
        self.write_scan(cues, subtitle_source="subs.srt")
        folder, _ = self.session()
        first = self.prompt_text(folder, "S0001")
        self.assertIn('"dialogue_profile"', first)
        self.assertIn("对白密度：本段字幕/转录密集", first)
        second = self.prompt_text(folder, "S0002")
        self.assertIn("对白密度：本段字幕/转录稀少", second)
        self.assertIn("不代表没有事情发生", second)
        third = self.prompt_text(folder, "S0003")
        self.assertIn("没有内容，无法判断本段对白密度", third)
        self.assertNotIn("字幕/转录稀少", third)  # a truncated track is never mistaken for a picture-led stretch

    def test_prompt_without_subtitles_says_unknown(self):
        self.write_scan([shot(300)])
        folder, _ = self.session()
        text = self.prompt_text(folder, "S0001")
        self.assertIn("未提供字幕/转录", text)
        self.assertIn("不要把“没有字幕”理解为“没有对白”", text)

    def test_prompt_warns_when_a_cut_had_to_fall_inside_a_line(self):
        self.write_scan([line(0, 700, TEXT * 3)], subtitle_source="s.srt")
        folder, meta = self.session()
        self.assertTrue(meta["segmentation"]["boundaries"][0]["inside_dialogue"])
        self.assertIn("本段结尾可能切断一句对白", self.prompt_text(folder, "S0001"))
        self.assertIn("本段开头可能接着上一段切断的一句对白", self.prompt_text(folder, "S0002"))

    def test_status_and_manifest_expose_the_class(self):
        cues = [line(i * 5, i * 5 + 4, "一二三四五六七八九十一二三四五六七八九十") for i in range(60)] + [line(450, 454), line(650, 654)]
        self.write_scan(cues, subtitle_source="subs.srt")
        folder, _ = self.session()
        classes = [s["dialogue_class"] for s in status(folder)["segments"]]
        self.assertEqual(classes[0], "dialogue")
        self.assertEqual(classes[1], "visual")
        manifest = prepare_segment(folder, "S0001", self.root / "pkg")
        self.assertEqual(manifest["dialogue_profile"]["class"], "dialogue")

    def test_sessions_created_before_this_feature_still_work(self):
        self.write_scan([line(250, 308), line(314, 380)], subtitle_source="s.srt")
        folder, _ = self.session()
        path = folder / "session.json"
        meta = json.loads(path.read_text(encoding="utf-8"))
        del meta["segmentation"]
        path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        self.assertIn("对白密度", self.prompt_text(folder, "S0001"))
        self.assertEqual(len(status(folder)["segments"]), len(meta["segments"]))


class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, *args], capture_output=True, text=True, encoding="utf-8", env=CHILD_ENV)

    def test_preview_and_init_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            scan = root / "scan.json"
            scan.write_text(json.dumps({"media": {"duration_sec": 700}, "cues": [line(250, 308), line(314, 380), shot(311.5)]}, ensure_ascii=False), encoding="utf-8")
            preview = self.run_cli(str(ROOT / "scripts" / "segment_boundaries.py"), str(scan), "--segment-sec", "300")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            self.assertIn("落在对白中间的边界：1 → 0", preview.stdout)
            as_json = json.loads(self.run_cli(str(ROOT / "scripts" / "segment_boundaries.py"), str(scan), "--json").stdout)
            self.assertEqual(as_json["segments"][0]["end_sec"], 311.5)

            film = str(ROOT / "scripts" / "film_understanding.py")
            snapped = self.run_cli(film, "init", str(scan), str(root / "s1"), "--segment-sec", "300")
            self.assertEqual(snapped.returncode, 0, snapped.stderr)
            self.assertEqual(json.loads(snapped.stdout)["segments"][0]["end_sec"], 311.5)
            plain = self.run_cli(film, "init", str(scan), str(root / "s2"), "--segment-sec", "300", "--no-snap")
            self.assertEqual(json.loads(plain.stdout)["segments"][0]["end_sec"], 300.0)
            bad = self.run_cli(film, "init", str(scan), str(root / "s3"), "--snap-window", "-1")
            self.assertNotEqual(bad.returncode, 0)


if __name__ == "__main__":
    unittest.main()
