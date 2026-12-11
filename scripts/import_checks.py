#!/usr/bin/env python3
"""Dependency-free input hygiene checks shared by AI/ASR import paths.

These helpers only flag inputs that *look wrong*: a result that belongs to a
different episode, a subtitle file from the wrong cut, AI output that was
sliced mechanically or only skimmed the material. They never decide story
truth and never edit a dossier.
"""
from __future__ import annotations

import json
import math
import re
import statistics
from typing import Any, Iterable, Sequence

# 12:30 / 12:30.5 / 1:02:03 / 00:12,500
_CLOCK = re.compile(r"^(?:(\d+):)?(\d{1,3}):(\d{1,2}(?:[.,]\d+)?)$")
_PLAIN_SECONDS = re.compile(r"^(\d+(?:\.\d+)?)\s*[sS秒]?$")


def parse_time(value: Any, label: str = "时间") -> float:
    """Parse seconds or a timecode. Rejects bool, NaN/inf and negatives."""
    if value is None or isinstance(value, bool):
        raise ValueError(f"{label} 必须是秒数或时间码")
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        text = value.strip()
        clock = _CLOCK.match(text)
        plain = _PLAIN_SECONDS.match(text)
        if clock:
            hours, minutes, secs = clock.groups()
            sec_value = float(secs.replace(",", "."))
            minute_value = int(minutes)
            if sec_value >= 60 or (hours is not None and minute_value >= 60):
                raise ValueError(f"{label} 时间码无效: {value!r}")
            seconds = int(hours or 0) * 3600 + minute_value * 60 + sec_value
        elif plain:
            seconds = float(plain.group(1))
        else:
            raise ValueError(f"{label} 无法解析: {value!r}")
    else:
        raise ValueError(f"{label} 必须是秒数或时间码")
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(f"{label} 必须是非负有限数: {value!r}")
    return round(seconds, 3)


# ---------------------------------------------------------------- loose JSON

def _balanced(text: str, start: int) -> str | None:
    closing = "}" if text[start] == "{" else "]"
    stack = [closing]
    in_string = escaped = False
    for i in range(start + 1, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack or ch != stack[-1]:
                return None
            stack.pop()
            if not stack:
                return text[start:i + 1]
    return None


def extract_json_text(text: str) -> str:
    """Pull the JSON payload out of a chat answer (fenced block or prose)."""
    text = text.lstrip("\ufeff").strip()
    for match in re.finditer(r"```(?:json|JSON)?\s*([\s\S]*?)```", text):
        body = match.group(1).strip()
        if body and body[0] in "{[":
            return body
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        raise ValueError("没有找到 JSON 内容")
    found = _balanced(text, min(starts))
    if found is None:
        raise ValueError("JSON 内容不完整，请检查回答是否被截断")
    return found


def _strip_trailing_commas(text: str) -> str:
    """Drop commas before } or ], never touching string contents."""
    out: list[str] = []
    in_string = escaped = False
    n = len(text)
    for i, ch in enumerate(text):
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
            out.append(ch)
        elif ch == ",":
            j = i + 1
            while j < n and text[j] in " \t\r\n":
                j += 1
            if not (j < n and text[j] in "}]"):
                out.append(ch)
        else:
            out.append(ch)
    return "".join(out)


def loose_json_loads(text: str) -> Any:
    """Strict parse first; only then try conservative repairs.

    Repairs are tried only after strict parsing fails, and a repair is accepted
    only if the result parses, so a repair can never silently alter valid JSON.
    """
    body = extract_json_text(text)
    try:
        return json.loads(body)
    except json.JSONDecodeError as first:
        repairs = (
            _strip_trailing_commas,
            lambda s: _strip_trailing_commas(s.replace("\u201c", '"').replace("\u201d", '"')),
        )
        for repair in repairs:
            try:
                return json.loads(repair(body))
            except json.JSONDecodeError:
                continue
        raise ValueError(f"JSON 解析失败: {first}") from first


# ------------------------------------------------------------------ identity

def _norm(value: Any) -> str:
    return re.sub(r"\s+", "", str(value)).casefold()


def _positive_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0


def check_identity(episode: dict[str, Any], echoed: Any, *, require: bool = True) -> tuple[list[str], list[str]]:
    """Compare the identity an AI echoed back with the dossier's episode.

    Returns (errors, warnings). episode_id, source_version (when both sides
    state one) and duration (beyond tolerance) are hard checks; a title
    mismatch is only a warning because titles are routinely abbreviated.
    """
    errors: list[str] = []
    warnings: list[str] = []
    episode = episode if isinstance(episode, dict) else {}
    bucket = errors if require else warnings
    if not isinstance(echoed, dict) or not echoed:
        bucket.append("缺少 episode_identity 回显：无法确认结果属于当前集")
        return errors, warnings

    expected_id, got_id = episode.get("episode_id"), echoed.get("episode_id")
    if got_id in (None, ""):
        bucket.append("episode_identity 缺少 episode_id")
    elif expected_id and _norm(got_id) != _norm(expected_id):
        errors.append(f"episode_id 不一致：结果属于 {got_id!r}，当前档案为 {expected_id!r}")

    expected_ver, got_ver = episode.get("source_version"), echoed.get("source_version")
    if expected_ver and got_ver and _norm(expected_ver) != _norm(got_ver):
        errors.append(f"source_version 不一致：结果基于 {got_ver!r}，当前档案为 {expected_ver!r}；不同片源版本的时间码不能混用")

    expected_dur, got_dur = episode.get("duration_sec"), echoed.get("duration_sec")
    if _positive_number(expected_dur) and _positive_number(got_dur):
        tolerance = max(5.0, 0.01 * max(float(expected_dur), float(got_dur)))
        if abs(float(expected_dur) - float(got_dur)) > tolerance:
            errors.append(f"时长不一致：结果为 {got_dur} 秒，当前档案为 {expected_dur} 秒，可能是另一集或另一版本")

    expected_title, got_title = episode.get("title"), echoed.get("title")
    if expected_title and got_title:
        a, b = _norm(expected_title), _norm(got_title)
        if a not in b and b not in a:
            warnings.append(f"标题回显不一致：{got_title!r} / {expected_title!r}")
    return errors, warnings


# ------------------------------------------------------------------ coverage

def merge_ranges(ranges: Iterable[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start, end in sorted((float(a), float(b)) for a, b in ranges if float(b) > float(a)):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def coverage_report(ranges: Iterable[tuple[float, float]], duration: float, min_gap: float = 30.0) -> dict[str, Any]:
    """How much of [0, duration] the ranges cover, and which gaps are left."""
    total = float(duration) if _positive_number(duration) else 0.0
    clipped = [(max(0.0, a), min(total, b) if total > 0 else b) for a, b in ranges]
    merged = merge_ranges(clipped)
    covered = sum(b - a for a, b in merged)
    gaps: list[dict[str, float]] = []
    if total > 0:
        cursor = 0.0
        for a, b in merged:
            if a - cursor >= min_gap:
                gaps.append({"start_sec": round(cursor, 3), "end_sec": round(a, 3)})
            cursor = max(cursor, b)
        if total - cursor >= min_gap:
            gaps.append({"start_sec": round(cursor, 3), "end_sec": round(total, 3)})
    return {
        "duration_sec": total,
        "covered_sec": round(covered, 3),
        "percent": round(100.0 * covered / total, 1) if total > 0 else None,
        "min_gap_sec": min_gap,
        "gaps": gaps,
    }


def covered_fraction(start: float, end: float, merged: Sequence[tuple[float, float]]) -> float:
    length = end - start
    if length <= 0:
        return 1.0
    return sum(max(0.0, min(end, b) - max(start, a)) for a, b in merged) / length


# --------------------------------------------------------- laziness / shape

def equal_division_suspected(durations: Sequence[float], min_count: int = 4, tolerance: float = 0.05) -> bool:
    """True when sections are (nearly) equal length: sliced by the clock, not by the story."""
    values = [float(d) for d in durations if d and d > 0]
    if len(values) < min_count:
        return False
    mean = statistics.fmean(values)
    return mean > 0 and statistics.pstdev(values) / mean <= tolerance


def expected_curve_points(duration: float) -> tuple[int, int]:
    """Soft lower/upper bound of curve points for one episode of this length."""
    if not _positive_number(duration):
        return 4, 12
    return max(4, int(duration // 600)), max(12, int(duration // 180))


def curve_shape_warnings(points: Sequence[dict[str, Any]], duration: float) -> list[str]:
    """Shape sanity of an audience-experience curve. Warnings only, never errors.

    Flags the patterns a lazy or mechanical answer tends to produce: too few
    points, a flat line, intensity that only climbs, no peak, no fall.
    """
    warnings: list[str] = []
    pts = sorted((p for p in points if isinstance(p, dict) and isinstance(p.get("time_sec"), (int, float))), key=lambda p: p["time_sec"])
    low, high = expected_curve_points(duration)
    if len(pts) < low:
        warnings.append(f"观众曲线点数偏少：{len(pts)} 个（本集时长建议至少约 {low} 个）")
    if len(pts) > high:
        warnings.append(f"观众曲线点数偏多：{len(pts)} 个（建议不超过约 {high} 个，不要逐段打点）")
    values = [float(p["intensity"]) for p in pts if isinstance(p.get("intensity"), (int, float))]
    if len(values) < 3:
        return warnings
    if max(values) - min(values) < 15:
        warnings.append("观众曲线几乎是一条平线（强度极差 < 15），没有体现起伏")
    if len(values) >= 4 and all(b >= a for a, b in zip(values, values[1:])) and values[-1] > values[0]:
        warnings.append("观众曲线强度单调上升，疑似机械递增而非真实起伏")
    rises = sum(1 for a, b in zip(values, values[1:]) if b - a >= 10)
    falls = sum(1 for a, b in zip(values, values[1:]) if a - b >= 10)
    if len(values) >= 6 and falls < 2:
        warnings.append("观众曲线缺少明显回落（强度下降 ≥ 10 的相邻点少于 2 处）")
    if len(values) >= 6 and rises < 2:
        warnings.append("观众曲线缺少明显上升（强度上升 ≥ 10 的相邻点少于 2 处）")
    if not any(p.get("importance") == "peak" or p.get("rhythm_role") == "peak" for p in pts):
        warnings.append("观众曲线没有标记峰值点（importance 或 rhythm_role 为 peak）")
    if _positive_number(duration) and all(p["time_sec"] < duration * 0.5 for p in pts):
        warnings.append("观众曲线所有点都落在前半段，后半段没有覆盖")
    return warnings


# ------------------------------------------------------ subtitle version gate

def subtitle_overhang(rows: Sequence[dict[str, Any]], duration: Any) -> float | None:
    """Seconds by which subtitles outrun the video, if clearly too many.

    A subtitle file whose last line ends far after the video does is usually
    the wrong cut (or a full-film subtitle on a clip). Threshold: more than
    min(360 s, duration), so end-credit ads of a few dozen seconds are ignored
    and short clips are held to a proportionally tighter limit.
    """
    if not rows or not _positive_number(duration):
        return None
    last_end = max((float(r.get("end_sec", 0) or 0) for r in rows if isinstance(r, dict)), default=0.0)
    overhang = last_end - float(duration)
    return round(overhang, 3) if overhang > min(360.0, float(duration)) else None
