#!/usr/bin/env python3
"""Interpretation layer: structure sequences + audience-experience curve.

Workflow (no model is called here; AI answers are exchanged as files):

  prompt  dossier.json out.md          build the task prompt from recorded events
  import  dossier.json answer.json     import the AI answer as UNREVIEWED candidates
  report  dossier.json                 coverage, uncovered events, shape warnings
  check-subtitle subtitle --duration N flag a subtitle file from the wrong cut

Everything imported is interpretation: source=ai, review_status=UNREVIEWED.
An answer can never self-approve, lock itself, or invent event/evidence IDs.
"""
from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import provenance  # noqa: E402
from dossier_v3 import load, migrate_to_v34, save_atomic, uid, validate  # noqa: E402
from import_checks import (  # noqa: E402
    check_identity, coverage_report, covered_fraction, curve_shape_warnings, equal_division_suspected,
    expected_curve_points, loose_json_loads, merge_ranges, parse_time, subtitle_overhang,
)
from interpretation_model import (  # noqa: E402
    CURVE_IMPORTANCE, EMOTION_TYPES, FUNCTIONS, POSITIONS, RHYTHM_ROLES,
)

VERSION = "1.0.0"
MODES = ("append", "fill-empty", "replace")
TIME_TOLERANCE = 2.0          # seconds an item may overhang the episode before it is rejected
MIN_SEQUENCE_SEC = 2.0
CURVE_FILL_GAP = 5.0          # fill-empty: skip a point this close to an existing one
CURVE_PROTECT_GAP = 2.0       # replace: skip a point this close to a protected one
SEQUENCE_FILL_MAX_COVERED = 0.2
SEQUENCE_PROTECT_MAX_COVERED = 0.5
MIN_SEQUENCE_PERCENT_COVERED = 60.0

_BEAT_TEXT = re.compile(r"^\s*((?:\d+:)?\d{1,3}:\d{2}(?:[.,]\d+)?|\d+(?:\.\d+)?\s*[sS])\s*[-–—:：、.]?\s*(.+?)\s*$")


class ItemRejected(ValueError):
    """One AI item failed validation; the rest of the answer is still usable."""


# ------------------------------------------------------------------ helpers

def _is_protected(row: dict[str, Any]) -> bool:
    """Human work and reviewed readings are never overwritten by an AI import."""
    return row.get("locked") is True or row.get("source") == "manual" or row.get("review_status") == "PASS"


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _enum(value: Any, allowed: tuple[str, ...], label: str, warnings: list[str], *, required: bool = False) -> str | None:
    if value is None or value == "":
        if required:
            raise ItemRejected(f"缺少 {label}")
        return None
    key = str(value).strip().lower().replace("-", "_").replace(" ", "_")
    if key in allowed:
        return key
    if required:
        raise ItemRejected(f"{label} 无效: {value!r}（可选：{', '.join(allowed)}）")
    warnings.append(f"{label} 无效 {value!r}，已留空")
    return None


def _id_list(value: Any, known: set[str] | dict[str, Any], label: str) -> list[str]:
    """Event/evidence references are factual claims: an unknown ID rejects the item."""
    if value is None:
        return []
    if not isinstance(value, list):
        raise ItemRejected(f"{label} 必须是数组")
    out: list[str] = []
    for v in value:
        if not isinstance(v, str) or v not in known:
            raise ItemRejected(f"{label} 引用了不存在的 ID: {v!r}")
        if v not in out:
            out.append(v)
    return out


def _clamped(value: float, duration: float, label: str) -> float:
    if duration > 0 and value > duration:
        if value <= duration + TIME_TOLERANCE:
            return duration
        raise ItemRejected(f"{label} {value} 秒超出本集时长 {duration} 秒")
    return value


def _time(value: Any, label: str) -> float:
    try:
        return parse_time(value, label)
    except ValueError as exc:
        raise ItemRejected(str(exc)) from exc


def _confidence(value: Any, warnings: list[str]) -> float | None:
    if value is None:
        return None
    if type(value) in (int, float) and 0 <= value <= 1:
        return float(value)
    warnings.append(f"confidence 无效 {value!r}（需为 0-1 数字），已留空")
    return None


# ------------------------------------------------------------ normalisation

def _normalize_beats(raw: Any, start: float, end: float, events: dict, warnings: list[str]) -> list[dict[str, Any]]:
    if raw in (None, ""):
        return []
    if not isinstance(raw, list):
        warnings.append("key_beats 不是数组，已忽略")
        return []
    beats: list[dict[str, Any]] = []
    for i, item in enumerate(raw):
        beat: dict[str, Any] = {}
        try:
            if isinstance(item, str):
                match = _BEAT_TEXT.match(item)
                if not match:
                    raise ItemRejected("字符串节拍需以时间码开头")
                beat = {"time_sec": parse_time(match.group(1), "节拍时间"), "text": match.group(2)}
            elif isinstance(item, dict):
                text = _text(item.get("text"))
                if not text:
                    raise ItemRejected("缺少 text")
                beat = {"time_sec": parse_time(item.get("time_sec", item.get("time")), "节拍时间"), "text": text}
                event_id = item.get("event_id")
                if event_id is not None:
                    if event_id in events:
                        beat["event_id"] = event_id
                    else:
                        warnings.append(f"key_beats[{i}].event_id 不存在，已移除")
            else:
                raise ItemRejected("节拍必须是字符串或对象")
            if not start - TIME_TOLERANCE <= beat["time_sec"] <= end + TIME_TOLERANCE:
                raise ItemRejected("不在本段时间范围内")
        except ValueError as exc:
            warnings.append(f"key_beats[{i}] 已丢弃：{exc}")
            continue
        beats.append(beat)
    return beats


def normalize_sequence(item: Any, ctx: dict[str, Any]) -> tuple[dict[str, Any], str | None, list[str]]:
    """AI item -> sequence row. Returns (row, local ref, warnings). Raises ItemRejected."""
    if not isinstance(item, dict):
        raise ItemRejected("必须是对象")
    warnings: list[str] = []
    duration = ctx["duration"]
    start = _time(item.get("start_sec", item.get("start")), "start_sec")
    end = _time(item.get("end_sec", item.get("end")), "end_sec")
    if duration > 0 and start >= duration:
        raise ItemRejected(f"start_sec {start} 秒不在本集时长 {duration} 秒之内")
    end = _clamped(end, duration, "end_sec")
    if end - start < MIN_SEQUENCE_SEC:
        raise ItemRejected(f"段落过短（{end - start:.1f} 秒）")
    title, summary = _text(item.get("title")), _text(item.get("summary"))
    if not title:
        raise ItemRejected("缺少 title（需为具体剧情事件标题）")
    if not summary:
        raise ItemRejected("缺少 summary（故事总结）")

    event_ids = _id_list(item.get("event_ids"), ctx["events"], "event_ids")
    evidence_ids = _id_list(item.get("evidence_ids"), ctx["evidence"], "evidence_ids")
    if not event_ids:
        warnings.append("未引用任何 event_ids：该解读暂时无法核证")
    for eid in event_ids:
        t = ctx["events"][eid].get("playback_time")
        if isinstance(t, (int, float)) and not start - TIME_TOLERANCE <= t <= end + TIME_TOLERANCE:
            warnings.append(f"引用的事件 {eid}（{t:.1f}s）不在本段时间范围内")

    storyline_ids: list[str] = []
    for sid in item.get("storyline_ids") or []:
        if isinstance(sid, str) and sid in ctx["storylines"]:
            if sid not in storyline_ids:
                storyline_ids.append(sid)
        else:
            warnings.append(f"storyline_ids 中的 {sid!r} 不是档案已有剧情线，已移除")
    primary = item.get("primary_storyline_id")
    if primary is not None and primary not in storyline_ids:
        if isinstance(primary, str) and primary in ctx["storylines"]:
            storyline_ids.insert(0, primary)
        else:
            warnings.append(f"primary_storyline_id {primary!r} 不是档案已有剧情线，已留空")
            primary = None

    row: dict[str, Any] = {
        "sequence_id": uid("SEQ"),
        "start_sec": start,
        "end_sec": end,
        "title": title,
        "summary": summary,
        "position": _enum(item.get("position"), POSITIONS, "position", warnings),
        "function": _enum(item.get("function"), FUNCTIONS, "function", warnings),
        "function_note": _text(item.get("function_note")),
        "primary_storyline_id": primary,
        "storyline_ids": storyline_ids,
        "event_ids": event_ids,
        "evidence_ids": evidence_ids,
        "key_beats": _normalize_beats(item.get("key_beats"), start, end, ctx["events"], warnings),
        "information_control": _text(item.get("information_control")),
        "rhythm": _text(item.get("rhythm")),
        "confidence": _confidence(item.get("confidence"), warnings),
        "source": "ai",
        "locked": False,
        "review_status": "UNREVIEWED",
    }
    ref = item.get("ref")
    return row, ref if isinstance(ref, str) and ref.strip() else None, warnings


def normalize_curve_point(item: Any, ctx: dict[str, Any], ref_map: dict[str, str]) -> tuple[dict[str, Any], list[str]]:
    if not isinstance(item, dict):
        raise ItemRejected("必须是对象")
    warnings: list[str] = []
    duration = ctx["duration"]
    t = _time(item.get("time_sec", item.get("time")), "time_sec")
    if duration > 0 and t > duration + TIME_TOLERANCE:
        raise ItemRejected(f"time_sec {t} 秒超出本集时长 {duration} 秒")
    t = _clamped(t, duration, "time_sec")
    intensity = item.get("intensity")
    if type(intensity) not in (int, float) or not 0 <= intensity <= 100:
        raise ItemRejected(f"intensity 必须是 0-100 的数字: {intensity!r}")
    valence = item.get("valence")
    if valence is not None and (type(valence) not in (int, float) or not -100 <= valence <= 100):
        warnings.append(f"valence 无效 {valence!r}（需为 -100 到 100），已留空")
        valence = None
    title = _text(item.get("title"))
    if not title:
        raise ItemRejected("缺少 title")
    emotion = _enum(item.get("emotion_type"), EMOTION_TYPES, "emotion_type", warnings, required=True)
    importance = _enum(item.get("importance"), CURVE_IMPORTANCE, "importance", warnings) or "normal"
    description = _text(item.get("description"))
    if importance in ("key", "peak") and not description:
        warnings.append("关键/峰值点缺少 description（应说明观众体验为何在此变化）")
    event_ids = _id_list(item.get("event_ids"), ctx["events"], "event_ids")

    sequence_ids: list[str] = []
    refs = item.get("sequence_refs", item.get("sequence_ids")) or []
    for ref in refs if isinstance(refs, list) else []:
        if isinstance(ref, str) and ref in ref_map:
            sequence_ids.append(ref_map[ref])
        elif isinstance(ref, str) and ref in ctx["existing_sequence_ids"]:
            sequence_ids.append(ref)
        else:
            warnings.append(f"sequence_refs 中的 {ref!r} 没有对应段落，已移除")
    row = {
        "curve_point_id": uid("ACV"),
        "time_sec": t,
        "intensity": float(intensity),
        "valence": float(valence) if valence is not None else None,
        "emotion_type": emotion,
        "rhythm_role": _enum(item.get("rhythm_role"), RHYTHM_ROLES, "rhythm_role", warnings),
        "title": title,
        "description": description,
        "sequence_ids": list(dict.fromkeys(sequence_ids)),
        "event_ids": event_ids,
        "importance": importance,
        "show_label": importance != "normal",
        "source": "ai",
        "locked": False,
        "review_status": "UNREVIEWED",
    }
    if row["valence"] is None:
        del row["valence"]
    return row, warnings


# ------------------------------------------------------------- write modes

def _apply_sequences(work: dict[str, Any], new_rows: list[dict[str, Any]], mode: str, rejected: list[dict[str, Any]],
                     origins: dict[str, int]) -> tuple[list[dict[str, Any]], int]:
    existing = work["sequences"]
    protected = [r for r in existing if _is_protected(r)]
    removed = 0
    if mode == "replace":
        base, removed = protected, len(existing) - len(protected)
        guard, limit = merge_ranges((r["start_sec"], r["end_sec"]) for r in protected), SEQUENCE_PROTECT_MAX_COVERED
    elif mode == "fill-empty":
        base = list(existing)
        guard, limit = merge_ranges((r["start_sec"], r["end_sec"]) for r in existing), SEQUENCE_FILL_MAX_COVERED
    else:
        base, guard, limit = list(existing), [], None
    kept: list[dict[str, Any]] = []
    for row in new_rows:
        if limit is not None and covered_fraction(row["start_sec"], row["end_sec"], guard) > limit:
            rejected.append({"collection": "sequences", "index": origins[row["sequence_id"]],
                             "reason": f"与已有/受保护段落重叠，{mode} 模式下跳过"})
            continue
        kept.append(row)
    work["sequences"] = sorted(base + kept, key=lambda r: (r["start_sec"], r["end_sec"]))
    return kept, removed


def _apply_curve(work: dict[str, Any], new_rows: list[dict[str, Any]], mode: str, rejected: list[dict[str, Any]],
                 origins: dict[str, int]) -> tuple[list[dict[str, Any]], int]:
    existing = work["audience_curve"]
    protected = [r for r in existing if _is_protected(r)]
    removed = 0
    if mode == "replace":
        base, removed, guard_rows, gap = protected, len(existing) - len(protected), protected, CURVE_PROTECT_GAP
    elif mode == "fill-empty":
        base, guard_rows, gap = list(existing), existing, CURVE_FILL_GAP
    else:
        base, guard_rows, gap = list(existing), [], None
    kept: list[dict[str, Any]] = []
    for row in new_rows:
        if gap is not None and any(abs(row["time_sec"] - g["time_sec"]) < gap for g in guard_rows):
            rejected.append({"collection": "audience_curve", "index": origins[row["curve_point_id"]],
                             "reason": f"离已有/受保护的点不足 {gap:g} 秒，{mode} 模式下跳过"})
            continue
        kept.append(row)
    work["audience_curve"] = sorted(base + kept, key=lambda r: r["time_sec"])
    return kept, removed


def _drop_dangling_refs(work: dict[str, Any], warnings: list[str]) -> None:
    """A replace can remove sequences that surviving curve points still cite."""
    alive = {s["sequence_id"] for s in work["sequences"]}
    for point in work["audience_curve"]:
        refs = point.get("sequence_ids") or []
        kept = [r for r in refs if r in alive]
        if len(kept) != len(refs):
            point["sequence_ids"] = kept
            warnings.append(f"{point['curve_point_id']}: 引用的段落已被替换，已移除失效的 sequence_ids")


# ------------------------------------------------------------------ quality

def quality_warnings(data: dict[str, Any]) -> tuple[list[str], dict[str, Any] | None]:
    """Signs of mechanical slicing / skimming. Warnings, never errors."""
    duration = data.get("episode", {}).get("duration_sec") or 0
    duration = float(duration) if isinstance(duration, (int, float)) else 0.0
    sequences, points = data.get("sequences", []), data.get("audience_curve", [])
    warnings: list[str] = []
    coverage = None
    if sequences:
        expected = max(1, int(duration // 600)) if duration > 0 else 1
        if len(sequences) < expected:
            warnings.append(f"段落数偏少：{len(sequences)} 段 / 时长 {duration:.0f}s（至少约 {expected} 段），AI 可能只看了部分材料")
        if equal_division_suspected([r["end_sec"] - r["start_sec"] for r in sequences]):
            warnings.append("段落时长几乎相等，疑似按时长平均切分而非按剧情变化")
        coverage = coverage_report([(r["start_sec"], r["end_sec"]) for r in sequences], duration)
        if coverage["percent"] is not None and coverage["percent"] < MIN_SEQUENCE_PERCENT_COVERED:
            warnings.append(f"段落只覆盖时间轴的 {coverage['percent']}%，存在 {len(coverage['gaps'])} 处 ≥ {coverage['min_gap_sec']:g} 秒的空档")
    if points:
        warnings.extend(curve_shape_warnings(points, duration))
    return warnings, coverage


# ------------------------------------------------------------------- import

def _unwrap(payload: Any) -> Any:
    """Some chat UIs wrap the answer: {"result": {...}}."""
    if isinstance(payload, dict) and not ({"sequences", "audience_curve", "audience_curve_points"} & set(payload)):
        for key in ("result", "data", "output", "analysis", "content"):
            if isinstance(payload.get(key), dict):
                return payload[key]
    return payload


def import_interpretation(data: dict[str, Any], payload: Any, mode: str = "append", *,
                          require_identity: bool = True, skip_identity_check: bool = False) -> dict[str, Any]:
    """Transactional: on any error the caller's dossier is left untouched."""
    if mode not in MODES:
        raise ValueError(f"mode 必须是 {'/'.join(MODES)}")
    payload = _unwrap(payload)
    if not isinstance(payload, dict):
        raise ValueError("AI 结果根节点必须是 JSON 对象")
    target, work = data, copy.deepcopy(data)
    work.setdefault("sequences", [])
    work.setdefault("audience_curve", [])

    warnings: list[str] = []
    if not skip_identity_check:
        errors, id_warnings = check_identity(work.get("episode", {}), payload.get("episode_identity"), require=require_identity)
        if errors:
            raise ValueError("身份校验未通过：" + "；".join(errors))
        warnings += id_warnings

    seq_in = payload.get("sequences", [])
    curve_in = payload.get("audience_curve", payload.get("audience_curve_points", []))
    if not isinstance(seq_in, list) or not isinstance(curve_in, list):
        raise ValueError("sequences 和 audience_curve 必须是数组")
    if not seq_in and not curve_in:
        raise ValueError("没有可导入的 sequences 或 audience_curve")

    duration = work.get("episode", {}).get("duration_sec") or 0
    ctx = {
        "duration": float(duration) if isinstance(duration, (int, float)) else 0.0,
        "events": {e["event_id"]: e for e in work.get("events", []) if isinstance(e, dict) and e.get("event_id")},
        "evidence": {e["evidence_id"]: e for e in work.get("evidence", []) if isinstance(e, dict) and e.get("evidence_id")},
        "storylines": {s["storyline_id"]: s for s in work.get("storylines", []) if isinstance(s, dict) and s.get("storyline_id")},
        "existing_sequence_ids": {s["sequence_id"] for s in work["sequences"] if isinstance(s, dict) and s.get("sequence_id")},
    }

    rejected: list[dict[str, Any]] = []
    new_sequences: list[dict[str, Any]] = []
    refs_by_row: dict[str, str] = {}
    seq_origin: dict[str, int] = {}
    for index, item in enumerate(seq_in):
        try:
            row, ref, item_warnings = normalize_sequence(item, ctx)
        except ItemRejected as exc:
            rejected.append({"collection": "sequences", "index": index, "reason": str(exc)})
            continue
        new_sequences.append(row)
        seq_origin[row["sequence_id"]] = index
        if ref:
            refs_by_row[ref] = row["sequence_id"]
        warnings += [f"sequences[{index}]: {w}" for w in item_warnings]

    kept_sequences, removed_sequences = _apply_sequences(work, new_sequences, mode, rejected, seq_origin)
    ctx["existing_sequence_ids"] = {s["sequence_id"] for s in work["sequences"]}
    kept_ref_ids = {r["sequence_id"] for r in kept_sequences}
    ref_map = {ref: sid for ref, sid in refs_by_row.items() if sid in kept_ref_ids}

    new_points: list[dict[str, Any]] = []
    point_origin: dict[str, int] = {}
    for index, item in enumerate(curve_in):
        try:
            row, item_warnings = normalize_curve_point(item, ctx, ref_map)
        except ItemRejected as exc:
            rejected.append({"collection": "audience_curve", "index": index, "reason": str(exc)})
            continue
        new_points.append(row)
        point_origin[row["curve_point_id"]] = index
        warnings += [f"audience_curve[{index}]: {w}" for w in item_warnings]
    kept_points, removed_points = _apply_curve(work, new_points, mode, rejected, point_origin)
    _drop_dangling_refs(work, warnings)

    if not kept_sequences and not kept_points:
        reasons = "；".join(f"{r['collection']}[{r['index']}] {r['reason']}" for r in rejected[:8]) or "没有条目被接受"
        raise ValueError("没有任何条目通过校验：" + reasons)

    errors = validate(work)
    if errors:
        raise ValueError("导入后档案校验失败：\n" + "\n".join(errors))
    quality, coverage = quality_warnings(work)
    target.clear()
    target.update(work)
    return {
        "mode": mode,
        "sequences_added": len(kept_sequences),
        "curve_points_added": len(kept_points),
        "sequences_removed": removed_sequences,
        "curve_points_removed": removed_points,
        "rejected": rejected,
        "warnings": warnings,
        "quality_warnings": quality,
        "coverage": coverage,
    }


# ------------------------------------------------------------------- report

def build_report(data: dict[str, Any]) -> dict[str, Any]:
    duration = data.get("episode", {}).get("duration_sec") or 0
    duration = float(duration) if isinstance(duration, (int, float)) else 0.0
    sequences, points = data.get("sequences", []), data.get("audience_curve", [])
    quality, coverage = quality_warnings(data)
    merged = merge_ranges((r["start_sec"], r["end_sec"]) for r in sequences)
    uncovered = [
        e["event_id"] for e in data.get("events", [])
        if isinstance(e, dict) and e.get("event_id") and e.get("review_status") != "INCORRECT"
        and isinstance(e.get("playback_time"), (int, float))
        and not any(a - 0.5 <= e["playback_time"] <= b + 0.5 for a, b in merged)
    ] if sequences else []
    events = [e for e in data.get("events", []) if isinstance(e, dict)]
    if duration >= 600 and len(events) < max(1, int(duration // 300)):
        quality.append(f"事件数偏少：{len(events)} 条 / 时长 {duration:.0f}s，事实层可能没有被完整提取")
    status: dict[str, dict[str, int]] = {}
    for name, rows in (("sequences", sequences), ("audience_curve", points)):
        counts: dict[str, int] = {}
        for r in rows:
            key = r.get("review_status", "UNREVIEWED")
            counts[key] = counts.get(key, 0) + 1
        status[name] = counts
    return {"episode_id": data.get("episode", {}).get("episode_id"), "sequences": len(sequences),
            "curve_points": len(points), "review_status": status, "coverage": coverage,
            "events_outside_sequences": uncovered, "quality_warnings": quality}


# ------------------------------------------------------------------- prompt

def _clock(sec: float) -> str:
    sec = max(0.0, float(sec))
    h, rem = divmod(int(sec), 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def build_prompt(data: dict[str, Any]) -> str:
    episode = data.get("episode", {})
    duration = float(episode.get("duration_sec") or 0)
    low, high = expected_curve_points(duration)
    events = [e for e in data.get("events", []) if isinstance(e, dict) and e.get("review_status") != "INCORRECT"]
    events.sort(key=lambda e: e.get("playback_time", 0))
    lines = [
        "# 结构层与观众体验曲线任务",
        "",
        "你是剧情结构分析助手。请基于下方【已记录事件】，为这一集给出两类**解读**：",
        "1. `sequences`：按真实剧情变化切分的段落（结构层）；",
        "2. `audience_curve`：观众体验强度曲线。",
        "",
        "这些是解读，不是剧情事实：它们引用事实、不得修改事实，导入后一律是待审核候选。",
        "",
        "## 本集身份（必须原样回显到 episode_identity）",
        f"- episode_id：{episode.get('episode_id', '')}",
        f"- 标题：{episode.get('title', '')}",
        f"- 片源版本：{episode.get('source_version', '')}",
        f"- 时长：{duration:g} 秒",
        "",
        "## 事实纪律",
        "- 只能引用下表中存在的 event_id；不得编造事件、人物或 ID。引用了不存在的 ID，该条会被整条拒收。",
        "- certainty 为 I2_PLAUSIBLE / I3_SPECULATIVE 的事件，在 summary 里必须用推测措辞，不得写成确定事实。",
        "- modality 不是 actual 的事件（planned/recalled/imagined/threatened 等）不得写成已经发生。",
        "- 没有把握的字段留空，不要脑补；不要复制字幕原文充当总结。",
        "",
        "## sequences 规则",
        "- 按剧情变化切分，不要按时长平均切；段落应基本覆盖整集时间轴，既不留大空档，也不要显著重叠。",
        "- title 必须是具体的剧情事件标题，不要用“开场建立”“矛盾升级”这类模板标题。",
        "- summary：概括这一段发生了什么（整理后的概括）。",
        f"- position（结构位置）：{' / '.join(POSITIONS)}",
        f"- function（段落功能）：{' / '.join(FUNCTIONS)}；position 与 function 是两个独立维度，各填一个值",
        "- information_control：这一段如何释放或隐藏信息；rhythm：这一段的节奏作用。",
        "- key_beats：每条带时间码，例如 {\"time_sec\": \"12:30\", \"text\": \"…\", \"event_id\": \"EVT…\"}。",
        "- storyline_ids / primary_storyline_id 只能使用下方列出的剧情线 ID。",
        "- ref：给每个段落一个本次回答内唯一的短标识（如 S1），供观众曲线引用。",
        "",
        "## audience_curve 规则",
        "- intensity（0-100）= 观众此刻的即时投入程度，不是开心程度，也不是情节重要性。",
        "- valence（-100 到 100）= 情绪方向，负为压抑/悲伤/焦虑，正为轻松/希望/满足。",
        "- 安静但揪心的戏（坦白、崩溃、无声对峙）是高强度、低或负 valence；不要把音量大小当成强度。",
        "- 不要让强度随时间机械上升；必须有真实的回落与再起，并有峰值和峰值之后的余韵（悬念结尾可无余韵）。",
        f"- 全集给 {low}-{high} 个点，不要逐段各打一个点。",
        f"- emotion_type：{' / '.join(EMOTION_TYPES)}",
        f"- rhythm_role：{' / '.join(RHYTHM_ROLES)}",
        f"- importance：{' / '.join(CURVE_IMPORTANCE)}",
        "- description：说明观众体验为什么在这里变化；sequence_refs 引用上面段落的 ref。",
        "",
        "## 输出",
        "严格返回一个 JSON 对象，不要输出 JSON 之外的内容。时间可用秒数或 mm:ss。",
        "```json",
        json.dumps({
            "episode_identity": {
                "episode_id": episode.get("episode_id", ""), "title": episode.get("title", ""),
                "source_version": episode.get("source_version", ""), "duration_sec": duration,
            },
            "sequences": [{
                "ref": "S1", "start_sec": 0, "end_sec": 180, "title": "具体剧情事件标题",
                "summary": "这一段发生了什么", "position": "opening", "function": "establish",
                "primary_storyline_id": "STL…", "storyline_ids": ["STL…"], "event_ids": ["EVT…"],
                "key_beats": [{"time_sec": "00:42", "text": "关键节拍", "event_id": "EVT…"}],
                "information_control": "信息释放方式", "rhythm": "节奏作用", "confidence": 0.7,
            }],
            "audience_curve": [{
                "time_sec": 30, "intensity": 40, "valence": 10, "emotion_type": "curiosity",
                "rhythm_role": "setup", "importance": "normal", "title": "观众体验变化点",
                "description": "为什么在这里变化", "sequence_refs": ["S1"], "event_ids": [],
            }],
        }, ensure_ascii=False, indent=2),
        "```",
        "",
        "## 剧情线",
    ]
    storylines = [s for s in data.get("storylines", []) if isinstance(s, dict)]
    lines += [f"- {s.get('storyline_id')}：{s.get('title', '')}" for s in storylines] or ["- （本档案暂无剧情线，storyline_ids 请留空）"]
    lines += ["", "## 已记录事件", "| event_id | 时间 | 动作 | modality | certainty | 审核 |", "|---|---|---|---|---|---|"]
    for e in events:
        action = str(e.get("action", "")).replace("|", "/").replace("\n", " ")
        lines.append(f"| {e.get('event_id')} | {_clock(e.get('playback_time', 0))} ({e.get('playback_time', 0):g}s) | {action[:80]} | "
                     f"{e.get('modality', '')} | {e.get('certainty', '')} | {e.get('review_status', 'UNREVIEWED')} |")
    if not events:
        lines.append("| （无事件） | | | | | |")
    lines += ["", "请同时提供本集字幕（SRT/JSON）和必要的关键帧/联系表；本程序不会自动上传任何文件。"]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------- CLI

def _read_dossier(path: str) -> dict[str, Any]:
    data = migrate_to_v34(load(path))
    errors = validate(data)
    if errors:
        raise SystemExit("档案校验失败：\n" + "\n".join(errors))
    return data


def cmd_prompt(a: argparse.Namespace) -> None:
    Path(a.output).write_text(build_prompt(_read_dossier(a.dossier)), encoding="utf-8")
    print(f"提示已生成：{a.output}")


def cmd_import(a: argparse.Namespace) -> None:
    data = _read_dossier(a.dossier)
    try:
        payload = loose_json_loads(Path(a.answer).read_text(encoding="utf-8-sig"))
        state = provenance.begin(data, "interpretation", a.answer, a.prompt_file, a.allow_duplicate)
        result = import_interpretation(data, payload, a.mode, require_identity=not a.allow_missing_identity,
                                       skip_identity_check=a.skip_identity_check)
    except ValueError as exc:
        raise SystemExit(f"导入失败：{exc}")
    import_id = provenance.finish(data, state, tool="interpretation_layer.py", model=a.model, params={"mode": a.mode},
                                  counts={"sequences": result["sequences_added"], "audience_curve": result["curve_points_added"]})
    save_atomic(data, a.output or a.dossier)
    print(f"已导入段落 {result['sequences_added']} 个、观众曲线点 {result['curve_points_added']} 个"
          f"（模式 {result['mode']}；移除旧对象 {result['sequences_removed']}+{result['curve_points_removed']}）：{a.output or a.dossier}")
    for item in result["rejected"]:
        print(f"  拒收 {item['collection']}[{item['index']}]：{item['reason']}")
    for text in result["warnings"] + result["quality_warnings"]:
        print(f"  注意：{text}")
    print(f"导入记录：{import_id}（模型 {a.model or '未记录'}）")
    print("所有导入对象均为 source=ai / UNREVIEWED；这是解读候选，不是剧情事实。")


def cmd_report(a: argparse.Namespace) -> None:
    report = build_report(_read_dossier(a.dossier))
    if a.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    cov = report["coverage"]
    print(f"{report['episode_id']}：段落 {report['sequences']} 个，观众曲线点 {report['curve_points']} 个")
    print(f"审核状态：{json.dumps(report['review_status'], ensure_ascii=False)}")
    if cov:
        print(f"时间轴覆盖：{cov['percent']}%，空档 {len(cov['gaps'])} 处")
        for gap in cov["gaps"]:
            print(f"  空档 {gap['start_sec']:.0f}-{gap['end_sec']:.0f}s")
    if report["events_outside_sequences"]:
        print("不在任何段落内的事件：" + ", ".join(report["events_outside_sequences"]))
    for text in report["quality_warnings"]:
        print(f"注意：{text}")


def cmd_check_subtitle(a: argparse.Namespace) -> None:
    from multimodal_scan import load_subtitles
    rows = load_subtitles(Path(a.subtitle))
    overhang = subtitle_overhang(rows, a.duration)
    if overhang is None:
        print(f"字幕时间范围正常（{len(rows)} 条）。")
        return
    print(f"疑似拉错字幕版本：字幕最后一条比影片时长（{a.duration:g}s）晚结束 {overhang:.0f}s。")
    raise SystemExit(3)


def main() -> None:
    p = argparse.ArgumentParser(description="解读层：结构段落与观众体验曲线（候选导入，不自动审核）")
    sub = p.add_subparsers(dest="cmd", required=True)
    q = sub.add_parser("prompt", help="根据档案事件生成 AI 任务提示")
    q.add_argument("dossier"); q.add_argument("output")
    q.set_defaults(func=cmd_prompt)
    q = sub.add_parser("import", help="导入 AI 回答为待审核候选")
    q.add_argument("dossier"); q.add_argument("answer")
    q.add_argument("--mode", choices=MODES, default="append",
                   help="append 追加；fill-empty 只补空档；replace 替换未受保护的旧 AI 对象")
    q.add_argument("--output", help="输出档案；默认覆盖输入")
    q.add_argument("--allow-missing-identity", action="store_true", help="允许回答没有 episode_identity（不推荐）")
    q.add_argument("--skip-identity-check", action="store_true", help="完全跳过身份校验（不推荐）")
    q.add_argument("--model", help="产生该回答的模型（由你填写，程序不会推断）")
    q.add_argument("--prompt-file", help="发给 AI 的提示文件（例如 prompt 子命令生成的），用于记录提示词哈希")
    q.add_argument("--allow-duplicate", action="store_true", help="允许再次导入同一份回答（默认拒绝）")
    q.set_defaults(func=cmd_import)
    q = sub.add_parser("report", help="覆盖率、空档、段外事件与曲线形态告警")
    q.add_argument("dossier"); q.add_argument("--json", action="store_true")
    q.set_defaults(func=cmd_report)
    q = sub.add_parser("check-subtitle", help="检查字幕是否明显长于影片（疑似错版）")
    q.add_argument("subtitle"); q.add_argument("--duration", type=float, required=True)
    q.set_defaults(func=cmd_check_subtitle)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
