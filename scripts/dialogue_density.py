#!/usr/bin/env python3
"""Dialogue density from timed subtitle/ASR lines (standard library only).

This measures the *text track*, not what happens on screen. Sparse text is a
reason to look harder at the picture, never evidence that nothing happens, and
a missing or truncated subtitle track is reported as "unknown", not as
"picture-led". Subtitle density is not the same as spoken density either:
hard-coded subtitles that were never transcribed do not appear here at all.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from pathlib import Path
from typing import Any, Iterable, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_checks import merge_ranges  # noqa: E402

TRANSCRIPT_TYPES = ("transcript_segment",)
VISUAL_MAX_UPM = 40.0        # at or below this many text units per minute a stretch is picture-led
DIALOGUE_MIN_UPM = 160.0     # at or above this it is dialogue-led
VISUAL_MAX_RATIO = 0.12      # subtitles on screen less than this share of the time -> picture-led
MIN_SPEECH_GAP_SEC = 1.0     # shorter pauses between lines are not usable gaps
MIN_WINDOW_SEC = 10.0        # a per-minute rate is never extrapolated from a stretch shorter than this
QUIET_MIN_SEC = 8.0          # a stretch with no text this long is reported as a quiet window
TRUNCATED_TRACK_SEC = 60.0   # text track ends this long before the video does -> cannot judge the rest

CLASS_LABELS = {"dialogue": "对白为主", "mixed": "对白与画面并重", "visual": "画面为主", "unknown": "无法判断"}

_CJK = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
_WORD = re.compile(r"[A-Za-z0-9]+(?:'[A-Za-z]+)?")


def _num(x: Any) -> bool:
    return type(x) in (int, float) and math.isfinite(x)


def text_units(text: str) -> int:
    """Approximate spoken amount: one unit per CJK character, two per Latin/number word."""
    return len(_CJK.findall(text)) + 2 * len(_WORD.findall(text))


def speech_rows(cues: Iterable[Any] | None, types: Sequence[str] = TRANSCRIPT_TYPES) -> list[dict[str, Any]]:
    """Timed subtitle/ASR lines from scan cues. Malformed or zero-length lines are skipped."""
    rows: list[dict[str, Any]] = []
    for cue in cues or []:
        if not isinstance(cue, dict) or cue.get("cue_type") not in types:
            continue
        start, end = cue.get("start_sec"), cue.get("end_sec")
        if not _num(start) or not _num(end) or start < 0 or end <= start:
            continue
        details = cue.get("details")
        text = details.get("text") if isinstance(details, dict) else ""
        text = text if isinstance(text, str) else ""
        rows.append({"start_sec": float(start), "end_sec": float(end), "text": text, "units": text_units(text)})
    rows.sort(key=lambda r: (r["start_sec"], r["end_sec"]))
    return rows


def merged_speech(rows: Sequence[dict[str, Any]]) -> list[tuple[float, float]]:
    return merge_ranges((r["start_sec"], r["end_sec"]) for r in rows)


def speech_gaps(rows: Sequence[dict[str, Any]], duration: float, min_gap: float = MIN_SPEECH_GAP_SEC) -> list[tuple[float, float]]:
    """Pauses between spoken lines (including before the first and after the last). [] when there is no text track."""
    merged = merged_speech(rows)
    if not merged:
        return []
    total = float(duration) if _num(duration) and duration > 0 else merged[-1][1]
    gaps: list[tuple[float, float]] = []
    cursor = 0.0
    for start, end in merged:
        if start - cursor >= min_gap:
            gaps.append((cursor, min(start, total)))
        cursor = max(cursor, end)
    if total - cursor >= min_gap:
        gaps.append((cursor, total))
    return gaps


def classify(units_per_min: float, speech_ratio: float) -> str:
    if units_per_min >= DIALOGUE_MIN_UPM:
        return "dialogue"
    if units_per_min <= VISUAL_MAX_UPM or speech_ratio <= VISUAL_MAX_RATIO:
        return "visual"
    return "mixed"


def window_stats(rows: Sequence[dict[str, Any]], merged: Sequence[tuple[float, float]], start: float, end: float) -> dict[str, Any]:
    """Density inside [start, end]. A line straddling the edge counts in proportion to its overlap."""
    length = end - start
    units = 0.0
    lines = 0
    for row in rows:
        overlap = min(end, row["end_sec"]) - max(start, row["start_sec"])
        if overlap <= 0:
            continue
        lines += 1
        units += row["units"] * overlap / (row["end_sec"] - row["start_sec"])
    speech = sum(max(0.0, min(end, b) - max(start, a)) for a, b in merged)
    upm = units * 60.0 / length if length > 0 else 0.0
    ratio = speech / length if length > 0 else 0.0
    # a stretch of a few seconds scaled up to "per minute" says nothing: one short line would read as a dialogue-heavy scene
    kind = classify(upm, ratio) if length >= MIN_WINDOW_SEC else "unknown"
    return {"units": round(units, 1), "lines": lines, "units_per_min": round(upm, 1),
            "speech_ratio": round(ratio, 3), "class": kind}


def timeline(rows: Sequence[dict[str, Any]], duration: float, window: float = 60.0, step: float | None = None) -> list[dict[str, Any]]:
    """Sliding windows over the whole episode (default: back-to-back one-minute windows)."""
    if not _num(duration) or duration <= 0 or not _num(window) or window <= 0:
        raise ValueError("duration 和 window 必须是正数")
    step = float(step) if step else float(window)
    if step <= 0:
        raise ValueError("step 必须是正数")
    merged = merged_speech(rows)
    out: list[dict[str, Any]] = []
    start = 0.0
    while start < duration:
        end = min(float(duration), start + window)
        if end - start < MIN_WINDOW_SEC and out:
            # a stub at the end of the episode is folded into the previous window instead of being judged on its own
            start = out[-1]["start_sec"]
            out.pop()
        out.append({"start_sec": round(start, 3), "end_sec": round(end, 3), **window_stats(rows, merged, start, end)})
        if end >= duration:
            break
        start += step
    return out


def segment_profile(rows: Sequence[dict[str, Any]], start: float, end: float, duration: float | None = None,
                    subtitle_source: Any = None) -> dict[str, Any]:
    """Density profile of one segment, or an honest "unknown" when the text track cannot speak for it."""
    if not rows:
        reason = "未提供字幕/转录" if not subtitle_source else "字幕/转录文件中没有可用的带时间行"
        return {"available": False, "class": "unknown", "label": CLASS_LABELS["unknown"], "reason": reason}
    if end - start < MIN_WINDOW_SEC:
        return {"available": False, "class": "unknown", "label": CLASS_LABELS["unknown"],
                "reason": f"本段只有 {max(0.0, end - start):.1f} 秒，不按分钟外推对白密度"}
    merged = merged_speech(rows)
    last_end = merged[-1][1]
    judged_through = None
    if _num(duration) and last_end < end and duration - last_end >= TRUNCATED_TRACK_SEC:
        # the text track stops well before the video does: silence after it is missing text, not a quiet picture
        if last_end - start < 0.5 * (end - start):
            return {"available": False, "class": "unknown", "label": CLASS_LABELS["unknown"],
                    "reason": f"字幕/转录在 {last_end:.0f} 秒之后没有内容，无法判断本段对白密度"}
        end = judged_through = last_end  # judge only the part the text track covers
    stats = window_stats(rows, merged, start, end)
    quiet: list[dict[str, float]] = []
    cursor = start
    for a, b in merged:
        if b <= start:
            continue
        if a >= end:
            break
        a, b = max(a, start), min(b, end)
        if a - cursor >= QUIET_MIN_SEC:
            quiet.append({"start_sec": round(cursor, 3), "end_sec": round(a, 3)})
        cursor = max(cursor, b)
    if end - cursor >= QUIET_MIN_SEC:
        quiet.append({"start_sec": round(cursor, 3), "end_sec": round(end, 3)})
    result = {"available": True, **stats, "label": CLASS_LABELS[stats["class"]],
              "quiet_windows": quiet[:5],
              "longest_quiet_sec": round(max((q["end_sec"] - q["start_sec"] for q in quiet), default=0.0), 3)}
    if judged_through is not None:
        result["judged_through_sec"] = round(judged_through, 3)  # the rest of the stretch lies beyond the text track
    return result


def scan_profile(scan: dict[str, Any], start: float, end: float) -> dict[str, Any]:
    duration = (scan.get("media") or {}).get("duration_sec")
    return segment_profile(speech_rows(scan.get("cues")), start, end, duration, scan.get("subtitle_source"))


def prompt_note(profile: dict[str, Any]) -> str:
    """One paragraph telling the AI how to weigh text against picture for this segment."""
    kind = profile.get("class")
    if kind == "unknown":
        return f"对白密度：{profile.get('reason', '无法判断')}。请自行从音轨确认对白，不要把“没有字幕”理解为“没有对白”。"
    upm = profile.get("units_per_min", 0)
    if kind == "visual":
        return (f"对白密度：本段字幕/转录稀少（约 {upm:g} 字当量/分钟）。这不代表没有事情发生：请优先依据连续画面，"
                "逐镜头描述可见动作、人物位置、表情和道具，不得因文字少而略过；声音线索请另行核对。")
    if kind == "dialogue":
        return (f"对白密度：本段字幕/转录密集（约 {upm:g} 字当量/分钟）。请逐条核对说话人，字幕只证明文字出现，不自动证明谁在说；"
                "同时不要只复述台词而漏掉画面里的动作和反应。")
    return f"对白密度：本段对白与画面并重（约 {upm:g} 字当量/分钟）；请同时核对字幕和画面。"


def _mmss(sec: float) -> str:
    m, s = divmod(int(sec), 60)
    return f"{m:02d}:{s:02d}"


def main() -> None:
    p = argparse.ArgumentParser(description="按时间窗口统计字幕/转录的对白密度（衡量文本轨道，不代表画面信息量）")
    p.add_argument("scan", help="multimodal_scan.py 生成的 JSON")
    p.add_argument("--window", type=float, default=60.0, help="窗口秒数，默认 60")
    p.add_argument("--step", type=float, help="窗口步长，默认等于窗口（不重叠）")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()
    scan = json.loads(Path(args.scan).read_text(encoding="utf-8-sig"))
    duration = (scan.get("media") or {}).get("duration_sec")
    if not _num(duration) or duration <= 0:
        raise SystemExit("扫描结果缺少有效影片时长")
    rows = speech_rows(scan.get("cues"))
    if not rows:
        raise SystemExit("扫描结果没有字幕/转录行：无法统计对白密度（请在扫描时提供 --subtitle）")
    try:
        windows = timeline(rows, duration, args.window, args.step)
    except ValueError as exc:
        raise SystemExit(str(exc))
    counts: dict[str, int] = {}
    for w in windows:
        counts[w["class"]] = counts.get(w["class"], 0) + 1
    if args.json:
        print(json.dumps({"duration_sec": duration, "lines": len(rows), "class_counts": counts, "windows": windows}, ensure_ascii=False, indent=2))
        return
    print(f"字幕/转录 {len(rows)} 行；窗口 {len(windows)} 个：" + "，".join(f"{CLASS_LABELS[k]} {v}" for k, v in sorted(counts.items())))
    for w in windows:
        print(f"{_mmss(w['start_sec'])}-{_mmss(w['end_sec'])}  {w['units_per_min']:>6.1f} 字当量/分  覆盖 {w['speech_ratio']:.0%}  {CLASS_LABELS[w['class']]}")
    print("注意：这是文本轨道的统计，不代表画面信息量；硬字幕未转录时不会出现在这里。")


if __name__ == "__main__":
    main()
