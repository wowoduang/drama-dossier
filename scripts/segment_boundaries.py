#!/usr/bin/env python3
"""Plan film-understanding segments whose cuts avoid the middle of a line.

Equal-length segments cut wherever the clock says, often mid-sentence or
mid-shot, so the AI reads half a line at the end of one segment and the other
half at the start of the next. This planner starts from the equal-length plan
and moves each cut, within a small window, to a better place:

  1. a pause between subtitle/ASR lines (never inside a line if avoidable),
  2. a low-energy audio window,
  3. a shot change (so a clip cut from the source starts on a clean cut).

It only moves *where a segment is cut*. It never decides story meaning. With no
cue evidence at all it returns exactly the old equal-length segments.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import sys
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dialogue_density import merged_speech, speech_gaps, speech_rows  # noqa: E402

DEFAULT_WINDOW_CAP_SEC = 60.0   # never search further than this from the ideal cut
WINDOW_RATIO = 0.20             # ... or this share of the segment length, whichever is smaller
MAX_WINDOW_RATIO = 0.45         # an explicit window is clamped to this share
MIN_LEN_RATIO = 0.50            # a segment never gets shorter than this share of the target
TAIL_RATIO = 0.25               # a final stub shorter than this share of the target is merged into the previous segment
SHOT_TOLERANCE_SEC = 0.5        # "on a shot change" means within this many seconds
SPEECH_MARGIN_SEC = 0.05
GAP_CAP_SEC = 6.0               # pauses longer than this are no better than a 6 s pause
GAP_INSET_SEC = 0.25
W_GAP, W_SHOT, W_DIST = 0.45, 0.30, 0.25


def _num(x: Any) -> bool:
    return type(x) in (int, float) and math.isfinite(x)


def fixed_segments(duration: float, target_sec: float) -> list[dict[str, Any]]:
    """The original equal-length plan (kept verbatim so old sessions and tests are unaffected)."""
    segments: list[dict[str, Any]] = []
    start = 0.0
    while start < duration:
        end = min(float(duration), start + target_sec)
        segments.append({"segment_id": f"S{len(segments) + 1:04d}", "start_sec": start, "end_sec": end})
        start = end
    return segments


def _evidence(cues: Sequence[Any] | None) -> tuple[list[float], list[tuple[float, float]], list[dict[str, Any]]]:
    shots: list[float] = []
    silences: list[tuple[float, float]] = []
    for cue in cues or []:
        if not isinstance(cue, dict):
            continue
        start, end = cue.get("start_sec"), cue.get("end_sec", cue.get("start_sec"))
        if not _num(start) or not _num(end) or start < 0:
            continue
        if cue.get("cue_type") == "shot_change":
            shots.append(float(start))
        elif cue.get("cue_type") == "audio_silence" and end > start:
            silences.append((float(start), float(end)))
    return sorted(set(shots)), sorted(silences), speech_rows(cues)


class _Scorer:
    def __init__(self, duration: float, shots: list[float], silences: list[tuple[float, float]], rows: list[dict[str, Any]]):
        self.shots = shots
        self.speech = merged_speech(rows)
        self.speech_starts = [a for a, _ in self.speech]
        self.gaps = speech_gaps(rows, duration)
        self.silences = silences
        self.quiet = [("dialogue_gap", a, b) for a, b in self.gaps] + [("silence", a, b) for a, b in silences]

    def in_speech(self, t: float) -> bool:
        i = bisect.bisect_right(self.speech_starts, t) - 1
        return i >= 0 and self.speech[i][0] + SPEECH_MARGIN_SEC < t < self.speech[i][1] - SPEECH_MARGIN_SEC

    def quiet_at(self, t: float) -> tuple[float, list[str]]:
        length, kinds = 0.0, []
        for kind, a, b in self.quiet:
            if a <= t <= b:
                length = max(length, b - a)
                if kind not in kinds:
                    kinds.append(kind)
        return length, kinds

    def shot_proximity(self, t: float) -> float:
        if not self.shots:
            return 0.0
        i = bisect.bisect_left(self.shots, t)
        nearest = min(abs(self.shots[j] - t) for j in (i - 1, i) if 0 <= j < len(self.shots))
        return max(0.0, 1.0 - nearest / SHOT_TOLERANCE_SEC)

    def candidates(self, ideal: float, lo: float, hi: float) -> set[float]:
        found = {round(ideal, 3)}
        found.update(round(t, 3) for t in self.shots if lo <= t <= hi)
        for _, a, b in self.quiet:
            a, b = max(a, lo), min(b, hi)
            if b <= a:
                continue
            inset = min(GAP_INSET_SEC, (b - a) / 4)
            found.add(round((a + b) / 2, 3))
            found.add(round(min(max(ideal, a + inset), b - inset), 3))
        return {t for t in found if lo <= t <= hi}

    def score(self, t: float, ideal: float, window: float) -> float:
        gap_len, _ = self.quiet_at(t)
        distance = min(1.0, abs(t - ideal) / window) if window > 0 else 0.0
        value = W_GAP * min(gap_len, GAP_CAP_SEC) / GAP_CAP_SEC + W_SHOT * self.shot_proximity(t) + W_DIST * (1.0 - distance)
        return value - (1.0 if self.in_speech(t) else 0.0)


def plan_segments(duration: float, target_sec: float, cues: Sequence[Any] | None, window_sec: float | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return (segments, report). Falls back to equal-length segments when there is nothing to snap to."""
    if not _num(duration) or duration <= 0:
        raise ValueError("影片时长必须为正数")
    if not _num(target_sec) or target_sec <= 0:
        raise ValueError("分段时长必须为正数")
    if window_sec is not None and (not _num(window_sec) or window_sec < 0):
        raise ValueError("吸附窗口必须为非负数")
    duration, target = float(duration), float(target_sec)
    shots, silences, rows = _evidence(cues)
    evidence = {"shot_changes": len(shots), "audio_silences": len(silences), "speech_lines": len(rows)}
    ideal = []
    k = 1
    while k * target < duration - 1e-9:
        ideal.append(k * target)
        k += 1
    if not ideal:
        return fixed_segments(duration, target), {"mode": "fixed", "reason": "影片不长于一个分段", "target_sec": target, "evidence": evidence, "boundaries": [], "warnings": []}
    if not (shots or silences or rows):
        return fixed_segments(duration, target), {"mode": "fixed", "reason": "扫描结果没有镜头、静音或字幕线索可供吸附", "target_sec": target, "evidence": evidence, "boundaries": [], "warnings": []}

    window = min(DEFAULT_WINDOW_CAP_SEC, WINDOW_RATIO * target) if window_sec is None else min(float(window_sec), MAX_WINDOW_RATIO * target)
    min_len = MIN_LEN_RATIO * target
    scorer = _Scorer(duration, shots, silences, rows)
    warnings: list[str] = []
    if not rows:
        warnings.append("没有字幕/转录：无法避开对白中间，仅依据镜头切换和静音吸附")

    cuts: list[float] = []
    boundaries: list[dict[str, Any]] = []
    previous = 0.0
    for index, b in enumerate(ideal, 1):
        lo = max(previous + min_len, b - window)
        hi = min(b + window, duration - 1.0)
        pool = scorer.candidates(b, lo, hi) if lo <= hi else set()
        if not pool:  # no room for another cut here (too close to the end); the previous segment simply runs on
            continue
        chosen = max(pool, key=lambda t: (scorer.score(t, b, window), -abs(t - b)))
        gap_len, kinds = scorer.quiet_at(chosen)
        on_shot = scorer.shot_proximity(chosen) > 0
        inside = scorer.in_speech(chosen)
        methods = list(kinds) + (["shot_change"] if on_shot else [])
        boundaries.append({"index": index, "ideal_sec": round(b, 3), "snapped_sec": round(chosen, 3), "shift_sec": round(chosen - b, 3),
                           "method": "+".join(methods) or "fixed", "inside_dialogue": inside,
                           "quiet_sec": round(gap_len, 3), "on_shot_change": on_shot})
        if inside:
            warnings.append(f"第 {index} 个边界（{chosen:.1f}s）附近没有对白间隙或静音，只能落在一句对白中间；请在相邻两段核对这句话")
        cuts.append(round(chosen, 3))
        previous = chosen

    merged_tail = False
    if cuts and duration - cuts[-1] < TAIL_RATIO * target:
        cuts.pop()
        boundaries.pop()
        merged_tail = True

    edges = [0.0] + cuts + [duration]
    segments = [{"segment_id": f"S{i + 1:04d}", "start_sec": edges[i], "end_sec": edges[i + 1]} for i in range(len(edges) - 1)]
    report = {
        "mode": "snapped", "target_sec": target, "window_sec": round(window, 3), "evidence": evidence,
        "boundaries": boundaries, "merged_tail": merged_tail,
        "ideal_cuts_inside_dialogue": sum(1 for b in ideal if scorer.in_speech(b)),
        "snapped_cuts_inside_dialogue": sum(1 for x in boundaries if x["inside_dialogue"]),
        "warnings": warnings,
    }
    return segments, report


def edge_notes(report: dict[str, Any] | None, index: int, count: int) -> list[str]:
    """Plain-language caveats for the two edges of segment `index` (0-based) out of `count`."""
    if not report or report.get("mode") != "snapped":
        return []
    boundaries = report.get("boundaries", [])
    notes = []
    if index > 0 and index - 1 < len(boundaries) and boundaries[index - 1].get("inside_dialogue"):
        notes.append("本段开头可能接着上一段切断的一句对白，请结合上一段末尾理解")
    if index < count - 1 and index < len(boundaries) and boundaries[index].get("inside_dialogue"):
        notes.append("本段结尾可能切断一句对白，该句的后半在下一段开头")
    return notes


def main() -> None:
    p = argparse.ArgumentParser(description="预览按对白间隙/静音/镜头切换吸附后的分段边界（不创建会话）")
    p.add_argument("scan", help="multimodal_scan.py 生成的 JSON")
    p.add_argument("--segment-sec", type=float, default=300)
    p.add_argument("--window", type=float, help="吸附窗口秒数；默认 min(60, 分段时长的 20%%)")
    p.add_argument("--json", action="store_true")
    args = p.parse_args()
    scan = json.loads(Path(args.scan).read_text(encoding="utf-8-sig"))
    try:
        segments, report = plan_segments((scan.get("media") or {}).get("duration_sec"), args.segment_sec, scan.get("cues"), args.window)
    except ValueError as exc:
        raise SystemExit(str(exc))
    if args.json:
        print(json.dumps({"segments": segments, "report": report}, ensure_ascii=False, indent=2))
        return
    print(f"模式：{report['mode']}" + (f"（{report['reason']}）" if report.get("reason") else ""))
    for b in report["boundaries"]:
        print(f"  边界 {b['index']}: {b['ideal_sec']:.1f}s → {b['snapped_sec']:.1f}s（{b['shift_sec']:+.1f}s，{b['method']}"
              + ("，落在对白中间" if b["inside_dialogue"] else "") + "）")
    if report["mode"] == "snapped":
        print(f"落在对白中间的边界：{report['ideal_cuts_inside_dialogue']} → {report['snapped_cuts_inside_dialogue']}")
    for text in report["warnings"]:
        print(f"注意：{text}")
    print(f"共 {len(segments)} 段")


if __name__ == "__main__":
    main()
