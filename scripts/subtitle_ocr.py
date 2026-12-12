#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""subtitle_ocr.py — 从画面硬字幕提取全片台词（准确度远高于语音转录）

为什么需要它：
古装剧、方言、儿童演员、多人抢话，Whisper 会错到没法用。
实测原台词「朕本布衣，上承天命，下顺民心」被转成「诸崇巴，上崇天道，下顺人心」，
「重八哥」变「妈妈哥」。这种稿子当剧情证据就是灾难。
但这类片子通常把官方字幕烧在画面上，那些字是准确的。

两种识别模式：

  rec（默认，快 70 倍）
    字幕位置固定，不需要“检测”这一步。
    先用白色像素掩码找到最底部那一行字，裁紧，再只跑识别。
    实测 20–30 ms/帧，可以逐帧全识别，不用跳帧。
    要求：字幕是白字（或接近白）。

  det（保底，慢）
    走完整的文本检测 + 识别，约 2200 ms/帧。
    用在字幕是黄字、双行、或 rec 模式读不准的片子上。

输出（与旧版相同，query.py / fix_typos.py / relation_scan.py 继续可用）：
  <stem>.subtitle.json        [{start, end, text, conf}]
  <stem>.subtitle.srt
新增旁路文件（不改变上面两个文件的格式）：
  <stem>.subtitle.meta.json   来源=硬字幕 OCR、引擎、参数、覆盖率、低置信度条数

接入主流程：把 <stem>.subtitle.json 交给 multimodal_scan.py --subtitle。扫描结果会记录
subtitle_origin=hard_subtitle_ocr，并把每行的 OCR 置信度写进 transcript_segment 线索。

依赖（可选，见 requirements-optional.txt）：numpy、opencv-python-headless、rapidocr-onnxruntime。
本模块的纯逻辑（合并、统计、写文件）不需要这些依赖；cv2/numpy 只在真正处理画面时才导入。

用法：
  python subtitle_ocr.py video.mp4
  python subtitle_ocr.py video.mp4 --mode det          # 读不准时换这个
  python subtitle_ocr.py video.mp4 --start 200 --end 330
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Callable

LOW_CONF = 0.75          # 低于此置信度的行计入 meta 的 low_conf_lines
LOW_COVERAGE_PCT = 15.0  # 覆盖率低于此值时提示可能没有硬字幕或参数不对
SIMILAR_MERGE = 0.70


def _require_image_libs():
    """cv2/numpy are only needed when pixels are processed, so importing this module never needs them."""
    try:
        import cv2
        import numpy as np
    except ImportError as exc:  # pragma: no cover - message path
        raise RuntimeError("处理画面需要 numpy 和 opencv-python-headless（见 requirements-optional.txt）") from exc
    return cv2, np


def fmt_ts(sec: float) -> str:
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")


def similar(a: str, b: str) -> float:
    """字符级重合比例。够用，不引额外依赖。"""
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    sa, sb = set(a), set(b)
    return len(sa & sb) / max(len(sa), len(sb))


def find_text_row(mask, min_h, max_h):
    """在掩码里找最底部那一行字。

    字幕有两个特征：贴着画面下方、是连续的一行。
    找到高度合适、位置最靠下的连续白像素带，就是字幕行。
    """
    rs = mask.sum(axis=1)
    thr = max(3, mask.shape[1] * 0.004)
    on = rs > thr
    segs, s = [], None
    for i, v in enumerate(on):
        if v and s is None:
            s = i
        elif not v and s is not None:
            segs.append((s, i))
            s = None
    if s is not None:
        segs.append((s, len(on)))
    if not segs:
        return None
    cand = [x for x in segs if min_h <= x[1] - x[0] <= max_h]
    if not cand:
        cand = segs
    return max(cand, key=lambda x: x[1])


def tight_crop(band, white_thresh, min_h, max_h):
    """裁出字幕的紧凑矩形。裁不准就别硬认，返回 None。"""
    cv2, np = _require_image_libs()
    g = cv2.cvtColor(band, cv2.COLOR_BGR2GRAY)
    m = (g > white_thresh).astype(np.uint8)
    ratio = float(m.mean())
    # 白像素太少 = 没字幕；太多 = 一片亮画面，不是字
    if ratio < 0.003 or ratio > 0.45:
        return None
    row = find_text_row(m, min_h, max_h)
    if not row:
        return None
    y0, y1 = row
    sub = m[y0:y1]
    cols = np.where(sub.sum(axis=0) > 0)[0]
    if len(cols) == 0:
        return None
    x0, x1 = int(cols.min()), int(cols.max()) + 1
    # 太窄当杂物（噪点、竖排水印残片）
    if (x1 - x0) < band.shape[1] * 0.05:
        return None
    pad_x, pad_y = 6, 4
    crop = band[max(0, y0 - pad_y):min(band.shape[0], y1 + pad_y),
                max(0, x0 - pad_x):min(band.shape[1], x1 + pad_x)]
    if crop.size == 0:
        return None
    # 字太小就放大，识别更准
    if crop.shape[0] < 48:
        s = 48.0 / crop.shape[0]
        crop = cv2.resize(crop, None, fx=s, fy=s, interpolation=cv2.INTER_CUBIC)
    return crop


class Tracker:
    """把逐帧识别结果合并成带起止时间的字幕条（逻辑与旧版 main() 内的 take/close_cur 相同）。"""

    def __init__(self, step: float):
        self.step = step
        self.subs: list[dict[str, Any]] = []
        self.cur: dict[str, Any] | None = None

    def close(self) -> None:
        if self.cur:
            self.subs.append(self.cur)
            self.cur = None

    def take(self, t: float, text: str, conf: float) -> None:
        if not text:
            return
        cur = self.cur
        if cur and similar(cur["text"], text) >= SIMILAR_MERGE:
            cur["end"] = t + self.step
            # 同一条字幕读多次，留最完整的那个版本
            if len(text) > len(cur["text"]) and conf >= cur["conf"] * 0.7:
                cur["text"], cur["conf"] = text, round(conf, 3)
            elif conf > cur["conf"] and len(text) >= len(cur["text"]):
                cur["text"], cur["conf"] = text, round(conf, 3)
        else:
            self.close()
            self.cur = {"start": t, "end": t + self.step, "text": text, "conf": round(conf, 3)}


def postprocess(subs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """合并被淡入淡出拆碎、或相邻重复的条目。"""
    cleaned: list[dict[str, Any]] = []
    for r in subs:
        if len(r["text"]) <= 2 and r["conf"] < 0.9:
            continue
        if cleaned and similar(cleaned[-1]["text"], r["text"]) >= SIMILAR_MERGE:
            prev = cleaned[-1]
            prev["end"] = r["end"]
            if len(r["text"]) > len(prev["text"]):
                prev["text"], prev["conf"] = r["text"], r["conf"]
        else:
            cleaned.append(r)
    return cleaned


def ocr_stats(subs: list[dict[str, Any]], duration: float) -> dict[str, Any]:
    covered = sum(max(0.0, r["end"] - r["start"]) for r in subs)
    pct = round(covered / duration * 100, 1) if duration and duration > 0 else None
    return {"lines": len(subs), "coverage_sec": round(covered, 3), "coverage_pct": pct,
            "low_conf_lines": sum(1 for r in subs if r.get("conf", 1) < LOW_CONF)}


def srt_text(subs: list[dict[str, Any]]) -> str:
    return "".join(f"{i}\n{fmt_ts(r['start'])} --> {fmt_ts(r['end'])}\n{r['text']}\n\n" for i, r in enumerate(subs, 1))


def rec_text_score(item: Any) -> tuple[str, float]:
    """rapidocr 的 rec 输出在不同版本里有两种形状：[text, score] 与 [box, text, score]。

    只按位置硬取会在版本变化时把文字当成分数。这里两种都认：三元取中间，
    二元取第一个，分数一律转 float，转换失败就当没认出来。
    """
    try:
        text = item[1] if len(item) >= 3 else item[0]
        if not isinstance(text, str):  # recognised text is always a string; anything else is not a recognition result
            return "", 0.0
        return text.strip(), float(item[2] if len(item) >= 3 else item[1])
    except (TypeError, ValueError, IndexError):
        return "", 0.0


def extract(video: str, engine: Callable[..., Any], *, mode: str = "rec", fps: float = 2.0, sub_ratio: float = 0.20,
            side_margin: float = 0.07, white_thresh: int = 200, min_row_h: int = 12, max_row_h: int = 110,
            min_conf: float = 0.55, min_len: int = 2, start: float | None = None, end: float | None = None,
            progress: Callable[[str], None] | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """逐帧识别硬字幕。engine 与 RapidOCR 的调用约定相同（测试中可注入假引擎）。"""
    cv2, _ = _require_image_libs()
    cap = cv2.VideoCapture(video)
    if not cap.isOpened():
        raise RuntimeError("打不开视频")
    fps_src = cap.get(cv2.CAP_PROP_FPS) or 25.0
    nframes = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    dur = nframes / fps_src if fps_src else 0
    t_begin = start or 0.0
    t_finish = end if end is not None else dur
    step = 1.0 / fps
    sub_h = int(h * sub_ratio)
    sub_y = h - sub_h
    x_lo = int(w * side_margin)
    x_hi = int(w * (1 - side_margin))
    say = progress or (lambda _msg: None)
    say(f"视频 {w}x{h}  时长 {dur:.1f}s  mode={mode}")
    say(f"字幕区 x={x_lo}..{x_hi} y={sub_y}..{h}  取样 {fps}/s")
    say(f"处理区间 {t_begin:.1f}s - {t_finish:.1f}s")

    tracker = Tracker(step)
    seen = calls = 0
    t0 = time.time()
    t = t_begin
    while t < t_finish:
        cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000.0)
        ok, frame = cap.read()
        if not ok:
            break
        seen += 1
        band = frame[sub_y:h, x_lo:x_hi]
        if mode == "rec":
            crop = tight_crop(band, white_thresh, min_row_h, max_row_h)
            if crop is None:
                tracker.close()
            else:
                r, _ = engine(crop, use_det=False, use_cls=False, use_rec=True)
                calls += 1
                # 置信度必须过滤：画面里的牌匾、幌子也会被认出来，那些置信度通常 <0.4
                text, conf = rec_text_score(r[0]) if r else ("", 0.0)
                if len(text) >= min_len and conf >= min_conf:
                    tracker.take(t, text, conf)
                else:
                    tracker.close()
        else:
            big = cv2.resize(band, None, fx=2.0, fy=2.0, interpolation=cv2.INTER_CUBIC)
            r, _ = engine(big)
            calls += 1
            if r:
                items = [(min(p[0] for p in box), min(p[1] for p in box), txt, cf) for box, txt, cf in r]
                items.sort(key=lambda x: (round(x[1] / 24), x[0]))
                text = "".join(x[2] for x in items).strip()
                conf = sum(x[3] for x in items) / len(items) if items else 0
                if len(text) >= min_len and conf >= min_conf:
                    tracker.take(t, text, conf)
                else:
                    tracker.close()
        if seen % 300 == 0:
            say(f"  {t / 60:.1f}/{t_finish / 60:.1f} 分钟  识别 {calls} 次  条目 {len(tracker.subs)}  用时 {(time.time() - t0) / 60:.1f} 分")
        t += step
    tracker.close()
    cap.release()
    subs = postprocess(tracker.subs)
    info = {"width": w, "height": h, "video_duration_sec": round(dur, 3), "range_sec": [round(t_begin, 3), round(t_finish, 3)],
            "frames_seen": seen, "recognitions": calls, "elapsed_sec": round(time.time() - t0, 1)}
    return subs, info


def write_outputs(subs: list[dict[str, Any]], out_dir: str, stem: str, meta: dict[str, Any]) -> tuple[str, str, str]:
    """写 .subtitle.json（列表，格式不变）、.subtitle.srt 和旁路 .subtitle.meta.json。"""
    os.makedirs(out_dir, exist_ok=True)
    jp = os.path.join(out_dir, f"{stem}.subtitle.json")
    sp = os.path.join(out_dir, f"{stem}.subtitle.srt")
    mp = os.path.join(out_dir, f"{stem}.subtitle.meta.json")
    with open(jp, "w", encoding="utf-8") as f:
        json.dump(subs, f, ensure_ascii=False, indent=1)
    with open(sp, "w", encoding="utf-8") as f:
        f.write(srt_text(subs))
    with open(mp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=1)
    return jp, sp, mp


def build_meta(video: str, args: dict[str, Any], info: dict[str, Any], stats: dict[str, Any]) -> dict[str, Any]:
    return {"origin": "hard_subtitle_ocr", "engine": "rapidocr_onnxruntime", "video": os.path.basename(video),
            "params": args, **info, **stats, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "caveat": "OCR 会错认形近字（旨→冒、敕→教）；用作证据的台词请对照原帧确认。"}


def main() -> None:
    ap = argparse.ArgumentParser(description="硬字幕 OCR 提取")
    ap.add_argument("video")
    ap.add_argument("--mode", default="rec", choices=["rec", "det"], help="rec=快70倍(默认,限白字)  det=慢但通用")
    ap.add_argument("--fps", type=float, default=2.0, help="每秒取帧数")
    ap.add_argument("--sub-ratio", type=float, default=0.20, help="底部字幕区高度占比")
    ap.add_argument("--side-margin", type=float, default=0.07, help="左右各裁掉的比例，躲开台标和竖排水印")
    ap.add_argument("--white-thresh", type=int, default=200, help="白字灰度阈值")
    ap.add_argument("--min-row-h", type=int, default=12, help="字幕行最小像素高")
    ap.add_argument("--max-row-h", type=int, default=110, help="字幕行最大像素高")
    ap.add_argument("--min-conf", type=float, default=0.55)
    ap.add_argument("--min-len", type=int, default=2)
    ap.add_argument("--start", type=float, default=None)
    ap.add_argument("--end", type=float, default=None)
    ap.add_argument("--out-dir", default=None)
    a = ap.parse_args()

    if not os.path.exists(a.video):
        sys.exit(f"找不到视频: {a.video}")
    try:
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        sys.exit("需要安装 rapidocr-onnxruntime（见 requirements-optional.txt）")
    params = {k: getattr(a, k) for k in ("mode", "fps", "sub_ratio", "side_margin", "white_thresh", "min_row_h", "max_row_h", "min_conf", "min_len", "start", "end")}
    try:
        subs, info = extract(a.video, RapidOCR(), progress=print, **params)
    except RuntimeError as exc:
        sys.exit(str(exc))
    od = a.out_dir or os.path.dirname(os.path.abspath(a.video))
    stem = os.path.splitext(os.path.basename(a.video))[0]
    stats = ocr_stats(subs, info["range_sec"][1] - info["range_sec"][0])
    jp, sp, mp = write_outputs(subs, od, stem, build_meta(a.video, params, info, stats))
    print(f"\n完成：{stats['lines']} 条  覆盖 {stats['coverage_sec']:.0f}s = {stats['coverage_pct']}%  低置信度 {stats['low_conf_lines']} 条")
    print(f"  识别 {info['recognitions']} 次 / 看帧 {info['frames_seen']} 张  总用时 {info['elapsed_sec'] / 60:.1f} 分")
    print(f"  {jp}\n  {sp}\n  {mp}")
    if stats["coverage_pct"] is not None and stats["coverage_pct"] < LOW_COVERAGE_PCT:
        print(f"\n警告：字幕覆盖率只有 {stats['coverage_pct']}%。这部片可能没有硬字幕，或需要调整 --sub-ratio / --white-thresh / --mode det。")
    print("\n注意：OCR 也会错认形近字（旨→冒、敕→教）。凡要写进底稿的台词，用 probe.py --sub 抽原帧再确认一次。")
    print("下一步：python scripts/multimodal_scan.py <video> --subtitle " + jp)


if __name__ == "__main__":
    main()
