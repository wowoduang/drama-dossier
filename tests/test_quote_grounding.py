import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import quote_grounding as qg  # noqa: E402

CHILD_ENV = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}


def row(a, b, text):
    return {"start_sec": a, "end_sec": b, "text": text}


ROWS = [row(10, 12, "把信给他。"), row(100, 103, "你为何要"), row(103, 105, "这样做？"), row(200, 205, "朕本布衣，上承天命，下顺民心")]


def event(eid, t, quote, status="UNREVIEWED"):
    return {"event_id": eid, "playback_time": t, "quote": quote, "review_status": status, "action": "x"}


class MatchingTest(unittest.TestCase):
    def test_normalize_drops_punctuation_space_and_case(self):
        self.assertEqual(qg.normalize("  把信，给他！ "), "把信给他")
        self.assertEqual(qg.normalize("Hello, World"), "helloworld")
        self.assertEqual(qg.normalize(None), "")

    def test_partial_ratio(self):
        self.assertEqual(qg.partial_ratio("信给他", "把信给他了吗"), 1.0)
        self.assertGreaterEqual(qg.partial_ratio("朕本布衣上承天命", "他说朕本布衣上承天令然后走了"), 0.85)
        self.assertLess(qg.partial_ratio("我早就知道你会来", "今天天气不错"), 0.5)
        self.assertEqual(qg.partial_ratio("", "abc"), 0.0)
        self.assertGreater(qg.partial_ratio("把信给他吧", "把信给他"), 0.8)  # text shorter than the quote

    def test_verbatim_quote_near_the_claimed_time_is_grounded(self):
        result = qg.ground_quote("把信给他。", ROWS, 11)
        self.assertEqual((result["status"], result["score"], result["matched_text"]), ("GROUNDED", 1.0, "把信给他。"))
        self.assertEqual(qg.ground_quote("把信给他", ROWS, 15)["status"], "GROUNDED")  # 3 s of drift, punctuation differs

    def test_a_quote_may_run_across_two_neighbouring_lines(self):
        result = qg.ground_quote("你为何要这样做", ROWS, 102)
        self.assertEqual(result["status"], "GROUNDED")
        self.assertNotIn("matched_text", result)  # no single line holds it

    def test_ocr_or_asr_variants_are_fuzzy_not_grounded(self):
        result = qg.ground_quote("朕本布衣上承天令下顺民心", ROWS, 202)
        self.assertEqual(result["status"], "FUZZY")
        self.assertGreaterEqual(result["score"], 0.8)
        self.assertEqual(result["matched_text"], "朕本布衣，上承天命，下顺民心")

    def test_real_quote_at_the_wrong_time_is_mistimed(self):
        result = qg.ground_quote("朕本布衣上承天命下顺民心", ROWS, 10)
        self.assertEqual(result["status"], "MISTIMED")
        self.assertEqual(result["matched_start"], 200)
        self.assertEqual(result["delta_sec"], 190.0)

    def test_window_is_respected(self):
        self.assertEqual(qg.ground_quote("把信给他", ROWS, 30)["status"], "MISTIMED")          # 18 s away, default window 8 s
        self.assertEqual(qg.ground_quote("把信给他", ROWS, 30, window=30)["status"], "GROUNDED")

    def test_invented_quote_is_not_found(self):
        result = qg.ground_quote("我早就知道你会来", ROWS, 11)
        self.assertEqual(result["status"], "NOT_FOUND")
        self.assertLess(result["score"], 0.8)

    def test_no_track_and_too_short(self):
        self.assertEqual(qg.ground_quote("把信给他", [], 10)["status"], "NO_TRACK")
        self.assertEqual(qg.ground_quote("好", ROWS, 10)["status"], "TOO_SHORT")
        self.assertEqual(qg.ground_quote("，。！", ROWS, 10)["status"], "TOO_SHORT")  # only punctuation


class DossierCheckTest(unittest.TestCase):
    def dossier(self):
        return {"episode": {"episode_id": "EP1"}, "events": [
            event("E1", 11, "把信给他。", "PASS"),
            event("E2", 11, "我早就知道你会来", "PASS"),          # invented, but a human already signed it off
            event("E3", 11, "我早就知道你们会来", "UNREVIEWED"),
            event("E4", 10, "朕本布衣上承天命下顺民心"),           # real line, wrong time
            event("E5", 11, ""),                                   # no quote: skipped
            event("E6", 11, "完全编造的一句话", "INCORRECT"),      # already rejected: skipped
            {"event_id": "E7", "quote": "把信给他", "review_status": "PASS"},  # no time: skipped
        ], "character_states": [{"state_id": "S1", "playback_time": 202, "quote": "朕本布衣上承天令下顺民心", "review_status": "UNREVIEWED"}]}

    def test_report_counts_and_ordering(self):
        report = qg.check_dossier(self.dossier(), ROWS)
        self.assertEqual(report["checked"], 5)
        self.assertEqual(report["counts"], {"GROUNDED": 1, "NOT_FOUND": 2, "MISTIMED": 1, "FUZZY": 1})
        self.assertEqual([i["object_id"] for i in report["issues"]], ["E2", "E3", "E4", "S1"])
        self.assertTrue(report["issues"][0]["reviewed_pass_ungrounded"])  # signed off yet unsupported: listed first
        self.assertFalse(report["issues"][1]["reviewed_pass_ungrounded"])
        self.assertEqual(next(i for i in report["items"] if i["object_id"] == "S1")["collection"], "character_states")
        self.assertEqual(report["track_lines"], 4)

    def test_dossier_is_not_modified(self):
        data = self.dossier()
        before = json.dumps(data, ensure_ascii=False, sort_keys=True)
        qg.check_dossier(data, ROWS)
        self.assertEqual(json.dumps(data, ensure_ascii=False, sort_keys=True), before)

    def test_without_a_text_track_nothing_is_called_wrong(self):
        report = qg.check_dossier(self.dossier(), [])
        self.assertEqual(set(report["counts"]), {"NO_TRACK"})
        self.assertFalse(any(i["reviewed_pass_ungrounded"] for i in report["items"]))


class CliTest(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "scripts" / "quote_grounding.py"), *args], capture_output=True, text=True,
                              encoding="utf-8", env=CHILD_ENV)

    def test_cli_with_scan_and_with_subtitle_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            dossier = tmp / "d.json"
            dossier.write_text(json.dumps(DossierCheckTest().dossier(), ensure_ascii=False), encoding="utf-8")
            cues = [{"cue_type": "transcript_segment", "start_sec": r["start_sec"], "end_sec": r["end_sec"], "details": {"text": r["text"]}} for r in ROWS]
            scan = tmp / "scan.json"
            scan.write_text(json.dumps({"media": {"duration_sec": 300}, "cues": cues}, ensure_ascii=False), encoding="utf-8")
            result = self.run_cli(str(dossier), "--scan", str(scan), "--json")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout)["counts"]["NOT_FOUND"], 2)
            text = self.run_cli(str(dossier), "--scan", str(scan))
            self.assertIn("已 PASS", text.stdout)
            self.assertIn("NOT_FOUND 不等于一定错", text.stdout)
            self.assertIn("偏差 +190.0s", text.stdout)

            srt = tmp / "a.srt"
            srt.write_text("1\n00:00:10,000 --> 00:00:12,000\n把信给他。\n\n2\n00:03:20,000 --> 00:03:25,000\n朕本布衣，上承天命，下顺民心\n", encoding="utf-8")
            via_srt = json.loads(self.run_cli(str(dossier), "--subtitle", str(srt), "--json").stdout)
            self.assertEqual(via_srt["track_lines"], 2)
            self.assertEqual(via_srt["counts"]["GROUNDED"], 1)

            strict = self.run_cli(str(dossier), "--scan", str(scan), "--strict")
            self.assertEqual(strict.returncode, 2)
            clean = tmp / "clean.json"
            clean.write_text(json.dumps({"episode": {"episode_id": "E"}, "events": [event("E1", 11, "把信给他。")]}, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(self.run_cli(str(clean), "--scan", str(scan), "--strict").returncode, 0)

    def test_cli_requires_a_track_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            dossier = Path(tmp) / "d.json"
            dossier.write_text("{}", encoding="utf-8")
            self.assertNotEqual(self.run_cli(str(dossier)).returncode, 0)


if __name__ == "__main__":
    unittest.main()
