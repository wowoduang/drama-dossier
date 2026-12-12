import importlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

try:  # the image libraries are optional; pure-logic tests below never need them
    import cv2
    import numpy as np
except ImportError:  # pragma: no cover
    cv2 = np = None

import subtitle_ocr as ocr  # noqa: E402
import multimodal_scan as ms  # noqa: E402
import batch_media_scan as bm  # noqa: E402


def row(start, end, text, conf):
    return {"start": start, "end": end, "text": text, "conf": conf}


class PureLogicTest(unittest.TestCase):
    def test_module_imports_without_cv2_and_numpy(self):
        saved = sys.modules.pop("subtitle_ocr")
        try:
            with patch.dict(sys.modules, {"cv2": None, "numpy": None}):
                fresh = importlib.import_module("subtitle_ocr")
                self.assertEqual(fresh.fmt_ts(3661.5), "01:01:01,500")
                with self.assertRaisesRegex(RuntimeError, "opencv-python-headless"):
                    fresh.tight_crop(object(), 200, 12, 110)
        finally:
            sys.modules["subtitle_ocr"] = saved

    def test_fmt_ts_and_srt(self):
        self.assertEqual(ocr.fmt_ts(0), "00:00:00,000")
        self.assertEqual(ocr.fmt_ts(59.9996 - 0.0006), "00:00:59,999")
        self.assertEqual(ocr.srt_text([row(1, 2.5, "你好吗", 0.9), row(3, 4, "再见了", 0.8)]),
                         "1\n00:00:01,000 --> 00:00:02,500\n你好吗\n\n2\n00:00:03,000 --> 00:00:04,000\n再见了\n\n")

    def test_similar(self):
        self.assertEqual(ocr.similar("朕本布衣", "朕本布衣"), 1.0)
        self.assertEqual(ocr.similar("", "x"), 0.0)
        self.assertGreaterEqual(ocr.similar("朕本布衣上承天命", "朕本布衣上承天令"), 0.7)
        self.assertLess(ocr.similar("朕本布衣", "完全不同"), 0.7)

    def test_tracker_merges_repeated_reads_and_keeps_the_fuller_version(self):
        tr = ocr.Tracker(step=0.5)
        tr.take(1.0, "朕本布衣上承天命下顺", 0.80)
        tr.take(1.5, "朕本布衣上承天命下顺民", 0.78)    # one character fuller, confidence not much lower -> keep this one
        tr.take(2.0, "朕本布衣上承天命下顺民", 0.92)    # same text, better confidence
        tr.take(2.5, "完全不同的另一句话", 0.9)          # a different line closes the first
        tr.close()
        self.assertEqual(len(tr.subs), 2)
        first = tr.subs[0]
        self.assertEqual((first["start"], first["end"], first["text"], first["conf"]), (1.0, 2.5, "朕本布衣上承天命下顺民", 0.92))
        self.assertEqual(tr.subs[1]["start"], 2.5)

    def test_tracker_ignores_empty_text_and_close_is_idempotent(self):
        tr = ocr.Tracker(1.0)
        tr.take(0, "", 0.9)
        tr.close(); tr.close()
        self.assertEqual(tr.subs, [])

    def test_postprocess_drops_short_low_confidence_noise_and_merges_neighbours(self):
        subs = [row(0, 1, "嗯", 0.6), row(2, 3, "重八哥你来了", 0.9), row(3, 4, "重八哥你来了吗", 0.88), row(5, 6, "ok", 0.95)]
        cleaned = ocr.postprocess(subs)
        self.assertEqual([r["text"] for r in cleaned], ["重八哥你来了吗", "ok"])
        self.assertEqual((cleaned[0]["start"], cleaned[0]["end"]), (2, 4))

    def test_stats(self):
        stats = ocr.ocr_stats([row(0, 10, "甲乙丙丁", 0.95), row(20, 30, "戊己庚辛", 0.6)], 100)
        self.assertEqual(stats, {"lines": 2, "coverage_sec": 20.0, "coverage_pct": 20.0, "low_conf_lines": 1})
        self.assertIsNone(ocr.ocr_stats([], 0)["coverage_pct"])

    def test_write_outputs_keeps_the_list_format_other_tools_read(self):
        subs = [row(1.0, 2.0, "你好吗朋友", 0.91)]
        with tempfile.TemporaryDirectory() as tmp:
            meta = ocr.build_meta("/x/ep01.mp4", {"mode": "rec"}, {"video_duration_sec": 60.0}, ocr.ocr_stats(subs, 60))
            jp, sp, mp = ocr.write_outputs(subs, tmp, "ep01", meta)
            self.assertEqual(Path(jp).name, "ep01.subtitle.json")
            data = json.loads(Path(jp).read_text(encoding="utf-8"))
            self.assertIsInstance(data, list)  # query.py / fix_typos.py / relation_scan.py read a plain list
            self.assertEqual(set(data[0]), {"start", "end", "text", "conf"})
            self.assertIn("-->", Path(sp).read_text(encoding="utf-8"))
            sidecar = json.loads(Path(mp).read_text(encoding="utf-8"))
            self.assertEqual((sidecar["origin"], sidecar["video"], sidecar["lines"]), ("hard_subtitle_ocr", "ep01.mp4", 1))


class RecShapeTest(unittest.TestCase):
    """rapidocr's recognition-only output is [text, score] in some versions and [box, text, score] (score as a string) in others."""

    def test_two_element_shape(self):
        self.assertEqual(ocr.rec_text_score(["朕本布衣", 0.93]), ("朕本布衣", 0.93))
        self.assertEqual(ocr.rec_text_score(["  朕本布衣 ", "0.5"]), ("朕本布衣", 0.5))

    def test_three_element_shape_with_a_string_score(self):
        box = [[0, 0], [10, 0], [10, 5], [0, 5]]
        self.assertEqual(ocr.rec_text_score([box, "宫中尚有御林军五千", "0.9134"]), ("宫中尚有御林军五千", 0.9134))

    def test_text_is_never_mistaken_for_the_score(self):
        # the original bug: indexing [text, score] positionally on a [box, text, score] row put the text where the score belongs
        self.assertEqual(ocr.rec_text_score([[[0, 0]], "宫中尚有御林军五干", "bad"]), ("", 0.0))

    def test_garbage_means_nothing_was_recognised(self):
        for item in ([], None, ["只有文字"], [1, 2, 3, 4], "abc", ["文字", None], ["文字", float("nan")]):
            text, conf = ocr.rec_text_score(item)
            self.assertTrue(text == "" or conf != conf, item)  # empty text, or a nan score that fails every threshold


@unittest.skipUnless(cv2 is not None and np is not None, "numpy and OpenCV required")
class ImageLogicTest(unittest.TestCase):
    def test_find_text_row_prefers_the_lowest_plausible_band(self):
        mask = np.zeros((60, 100), dtype=np.uint8)
        mask[5:25, 10:90] = 1     # a tall logo-like block
        mask[40:52, 10:90] = 1    # the caption line, lower down and of plausible height
        self.assertEqual(ocr.find_text_row(mask, 8, 30), (40, 52))
        self.assertIsNone(ocr.find_text_row(np.zeros((10, 10), dtype=np.uint8), 2, 8))

    def test_tight_crop_rejects_blank_and_bright_frames(self):
        blank = np.zeros((48, 300, 3), dtype=np.uint8)
        bright = np.full((48, 300, 3), 255, dtype=np.uint8)
        self.assertIsNone(ocr.tight_crop(blank, 200, 12, 110))
        self.assertIsNone(ocr.tight_crop(bright, 200, 12, 110))

    def test_tight_crop_cuts_around_the_caption_and_upscales_small_text(self):
        band = np.zeros((48, 300, 3), dtype=np.uint8)
        band[20:36, 60:200] = 255
        crop = ocr.tight_crop(band, 200, 12, 110)
        self.assertIsNotNone(crop)
        self.assertGreaterEqual(crop.shape[0], 48)  # small captions are enlarged for recognition
        self.assertIsNone(ocr.tight_crop(np.where(band > 0, 0, 0).astype(np.uint8) + 0, 200, 12, 110))


@unittest.skipUnless(cv2 is not None and np is not None, "numpy and OpenCV required")
class ExtractEndToEndTest(unittest.TestCase):
    """A synthetic video with two caption-like bars and a fake recogniser: exercises everything but the OCR model."""

    def make_video(self, path, fps=10, seconds=12):
        writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), fps, (320, 240))
        if not writer.isOpened():
            self.skipTest("this OpenCV build cannot write mp4v")
        for i in range(fps * seconds):
            t = i / fps
            frame = np.zeros((240, 320, 3), dtype=np.uint8)
            if 2.0 <= t < 5.0:
                frame[200:222, 60:180] = 255   # narrow bar  -> "第一句字幕"
            elif 7.0 <= t < 10.0:
                frame[200:222, 60:260] = 255   # wide bar    -> "第二句更长的字幕"
            writer.write(frame)
        writer.release()

    @staticmethod
    def fake_engine(crop, use_det=False, use_cls=False, use_rec=True):
        ratio = crop.shape[1] / crop.shape[0]
        return ([["第一句字幕", 0.93]] if ratio < 5.5 else [["第二句更长的字幕", 0.88]]), None

    def test_extract_finds_both_captions_with_times_and_confidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mp4"
            self.make_video(video)
            subs, info = ocr.extract(str(video), self.fake_engine, fps=4.0)
        self.assertEqual([s["text"] for s in subs], ["第一句字幕", "第二句更长的字幕"])
        self.assertAlmostEqual(subs[0]["start"], 2.0, delta=0.3)
        self.assertAlmostEqual(subs[0]["end"], 5.0, delta=0.5)
        self.assertAlmostEqual(subs[1]["start"], 7.0, delta=0.3)
        self.assertEqual([s["conf"] for s in subs], [0.93, 0.88])
        self.assertEqual((info["width"], info["height"]), (320, 240))
        self.assertGreater(info["recognitions"], 0)
        self.assertLess(info["recognitions"], info["frames_seen"])  # empty frames are never sent to the recogniser

    def test_extract_respects_range_and_confidence_floor(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mp4"
            self.make_video(video)
            only_second, _ = ocr.extract(str(video), self.fake_engine, fps=4.0, start=6.0, end=11.0)
            self.assertEqual([s["text"] for s in only_second], ["第二句更长的字幕"])
            strict, _ = ocr.extract(str(video), self.fake_engine, fps=4.0, min_conf=0.9)
            self.assertEqual([s["text"] for s in strict], ["第一句字幕"])  # the 0.88 line falls below the floor

    @staticmethod
    def three_shape_engine(crop, use_det=False, use_cls=False, use_rec=True):
        ratio = crop.shape[1] / crop.shape[0]
        box = [[0, 0], [5, 0], [5, 5], [0, 5]]
        return ([[box, "第一句字幕", "0.93"]] if ratio < 5.5 else [[box, "第二句更长的字幕", "0.88"]]), None

    def test_extract_works_with_the_box_text_score_shape_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            video = Path(tmp) / "clip.mp4"
            self.make_video(video)
            subs, _ = ocr.extract(str(video), self.three_shape_engine, fps=4.0)
        self.assertEqual([s["text"] for s in subs], ["第一句字幕", "第二句更长的字幕"])
        self.assertEqual([s["conf"] for s in subs], [0.93, 0.88])

    def test_unreadable_video_is_a_clear_error(self):
        with self.assertRaisesRegex(RuntimeError, "打不开视频"):
            ocr.extract("/no/such/video.mp4", self.fake_engine)


class ScanIntegrationTest(unittest.TestCase):
    def write_ocr_files(self, folder, with_meta=True):
        subs = [row(1.0, 4.0, "朕本布衣上承天命", 0.93), row(10.0, 12.0, "重八哥你来了", 0.6)]
        path = Path(folder) / "ep01.subtitle.json"
        path.write_text(json.dumps(subs, ensure_ascii=False), encoding="utf-8")
        if with_meta:
            (Path(folder) / "ep01.subtitle.meta.json").write_text(json.dumps({"origin": "hard_subtitle_ocr", "params": {"fps": 2.0}}), encoding="utf-8")
        return path

    def test_load_subtitles_keeps_ocr_confidence_but_not_for_plain_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            rows = ms.load_subtitles(self.write_ocr_files(tmp))
            self.assertEqual([r["conf"] for r in rows], [0.93, 0.6])
            plain = Path(tmp) / "asr.json"
            plain.write_text(json.dumps([{"start": 1, "end": 2, "text": "你好"}]), encoding="utf-8")
            self.assertNotIn("conf", ms.load_subtitles(plain)[0])

    def test_origin_from_sidecar_or_from_confidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_ocr_files(tmp)
            rows = ms.load_subtitles(path)
            origin, meta = ms.detect_subtitle_origin(path, rows)
            self.assertEqual((origin, meta["params"]), ("hard_subtitle_ocr", {"fps": 2.0}))
            (Path(tmp) / "ep01.subtitle.meta.json").unlink()
            self.assertEqual(ms.detect_subtitle_origin(path, rows), ("hard_subtitle_ocr", None))  # falls back to the conf field
            self.assertEqual(ms.detect_subtitle_origin(None, [{"start_sec": 0, "end_sec": 1, "text": "x"}]), (None, None))

    def test_a_broken_sidecar_does_not_break_the_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.write_ocr_files(tmp, with_meta=False)
            (Path(tmp) / "ep01.subtitle.meta.json").write_text("{not json", encoding="utf-8")
            origin, _ = ms.detect_subtitle_origin(path, ms.load_subtitles(path))
            self.assertEqual(origin, "hard_subtitle_ocr")

    def test_cues_carry_confidence_and_warning(self):
        cues = ms.subtitle_cues([{"start_sec": 1, "end_sec": 2, "text": "你好吗", "conf": 0.6}, {"start_sec": 3, "end_sec": 4, "text": "再见了"}],
                                "hard_subtitle_ocr")
        segments = [c for c in cues if c["cue_type"] == "transcript_segment"]
        self.assertEqual(segments[0]["details"]["ocr_confidence"], 0.6)
        self.assertIn("形近字", segments[0]["details"]["ocr_warning"])
        self.assertEqual(segments[0]["source"], "hard_subtitle_ocr")
        self.assertNotIn("ocr_confidence", segments[1]["details"])

    def test_subtitle_stats(self):
        stats = ms.subtitle_stats([{"start_sec": 0, "end_sec": 10, "text": "a", "conf": 0.9}, {"start_sec": 5, "end_sec": 15, "text": "b", "conf": 0.5},
                                   {"start_sec": 30, "end_sec": 40, "text": "c"}], 100)
        self.assertEqual(stats, {"lines": 3, "coverage_sec": 25.0, "coverage_pct": 25.0, "low_conf_lines": 1})

    def scan(self, subtitle):
        rows = ms.load_subtitles(subtitle)
        with patch.object(ms, "probe_media", return_value={"duration_sec": 60}), patch.object(ms, "shot_cues", return_value=[]), \
                patch.object(ms, "audio_cues", return_value=([], {})), patch.object(ms, "load_subtitles", return_value=rows):
            return ms.build_scan(Path("v.mp4"), subtitle, .3, .5, Path("frames"), 0)

    def test_scan_payload_and_prompt_mention_ocr(self):
        with tempfile.TemporaryDirectory() as tmp:
            payload = self.scan(self.write_ocr_files(tmp))
            self.assertEqual(payload["subtitle_origin"], "hard_subtitle_ocr")
            self.assertEqual(payload["subtitle_stats"]["low_conf_lines"], 1)
            self.assertEqual(payload["subtitle_stats"]["ocr_params"], {"fps": 2.0})
            self.assertTrue(all(c["source"] == "hard_subtitle_ocr" for c in payload["cues"] if c["cue_type"] == "transcript_segment"))
            prompt = Path(tmp) / "p.md"
            ms.write_ai_review_prompt(prompt, payload)
            text = prompt.read_text(encoding="utf-8")
            self.assertIn("9. 字幕来自画面硬字幕 OCR", text)
            self.assertIn("不要把 OCR 文字当作已核实的原话", text)

    def test_ordinary_subtitles_are_not_labelled_ocr(self):
        with tempfile.TemporaryDirectory() as tmp:
            srt = Path(tmp) / "a.srt"
            srt.write_text("1\n00:00:01,000 --> 00:00:03,000\n你好\n", encoding="utf-8")
            payload = self.scan(srt)
            self.assertIsNone(payload["subtitle_origin"])
            prompt = Path(tmp) / "p.md"
            ms.write_ai_review_prompt(prompt, payload)
            self.assertNotIn("硬字幕 OCR", prompt.read_text(encoding="utf-8"))

    def test_batch_scan_finds_ocr_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(bm.find_subtitle(root, "ep01"))
            (root / "ep01.json").write_text("[]", encoding="utf-8")
            (root / "ep01.srt").write_text("", encoding="utf-8")
            self.assertEqual(bm.find_subtitle(root, "ep01").name, "ep01.srt")
            (root / "ep01.subtitle.json").write_text("[]", encoding="utf-8")
            self.assertEqual(bm.find_subtitle(root, "ep01").name, "ep01.subtitle.json")  # OCR output wins


if __name__ == "__main__":
    unittest.main()
