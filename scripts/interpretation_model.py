"""Optional dossier interpretation layer: structure sequences + audience curve.

Both collections are *interpretation*, not story facts. They cite events and
evidence but never change them, and a reading cannot be confirmed (PASS) before
the facts it rests on are. Extends the dossier like character_state_model does:
optional collections, validated at the end of dossier_v3.validate.
"""
from __future__ import annotations

import math
from typing import Any

COLLECTIONS = {"sequences": "sequence_id", "audience_curve": "curve_point_id"}

# Structure position (where in the episode's shape) and function (what the
# sequence does) are separate axes: lapian-style single type lists mix them.
POSITIONS = ("opening", "development", "turning_point", "climax", "resolution", "coda")
FUNCTIONS = ("establish", "conflict", "escalation", "reveal", "reversal", "reaction", "transition", "resolution", "emotional_beat")
EMOTION_TYPES = ("curiosity", "humor", "warmth", "romance", "tension", "anxiety", "sadness", "conflict", "hope", "release", "inspiration", "aftertaste")
RHYTHM_ROLES = ("setup", "rise", "drop", "pressure", "release", "cooldown", "suspense", "peak", "low", "aftertaste")
CURVE_IMPORTANCE = ("normal", "key", "peak", "low")
SOURCES = ("ai", "manual")
STATUSES = {"UNREVIEWED", "PASS", "NEED_EVIDENCE", "INCORRECT", "DISPUTED"}

SEQUENCE_FIELDS = {
    "sequence_id", "start_sec", "end_sec", "title", "summary", "position", "function", "function_note",
    "primary_storyline_id", "storyline_ids", "event_ids", "evidence_ids", "key_beats",
    "information_control", "rhythm", "confidence", "source", "locked", "review_status", "notes", "import_id",
}
CURVE_FIELDS = {
    "curve_point_id", "time_sec", "intensity", "valence", "emotion_type", "rhythm_role", "title",
    "description", "sequence_ids", "event_ids", "importance", "show_label", "source", "locked",
    "review_status", "notes", "import_id",
}
TIME_EPSILON = 0.05


def _num(x: Any) -> bool:
    return type(x) in (int, float) and math.isfinite(x)


def _index(data: dict[str, Any], collection: str, field: str) -> dict[str, dict[str, Any]]:
    return {x.get(field): x for x in data.get(collection, []) if isinstance(x, dict) and isinstance(x.get(field), str)}


def dependency_problems(data: dict[str, Any], row: dict[str, Any], collection: str) -> list[str]:
    """Why this interpretation cannot be PASS yet (empty list = it can)."""
    events = _index(data, "events", "event_id")
    event_ids = row.get("event_ids") or []
    sequence_ids = row.get("sequence_ids") or []
    problems: list[str] = []
    if collection == "sequences" and not event_ids:
        problems.append("PASS 需要至少一个 event_ids：解读必须锚定到事实")
    if collection == "audience_curve" and not event_ids and not sequence_ids:
        problems.append("PASS 需要 event_ids 或 sequence_ids 作为锚点")
    for eid in event_ids:
        event = events.get(eid)
        if event is not None and event.get("review_status", "UNREVIEWED") != "PASS":
            problems.append(f"引用的事件 {eid} 尚未 PASS")
    if collection == "audience_curve":
        sequences = _index(data, "sequences", "sequence_id")
        for sid in sequence_ids:
            seq = sequences.get(sid)
            if seq is not None and seq.get("review_status", "UNREVIEWED") != "PASS":
                problems.append(f"引用的段落 {sid} 尚未 PASS")
    return problems


def review_guard(data: dict[str, Any], candidate: dict[str, Any], collection: str, status: str, reviewer: str) -> None:
    """Called by dossier_v3.add_review before anything is mutated."""
    if collection not in COLLECTIONS or status != "PASS":
        return
    if not str(reviewer or "").strip():
        raise ValueError("解读层对象 PASS 必须填写审核者")
    problems = dependency_problems(data, candidate, collection)
    if problems:
        raise ValueError("解读层对象不能先于其依赖的事实通过：" + "；".join(problems))


def _ref_errors(row: dict[str, Any], field: str, known: dict[str, Any], label: str) -> list[str]:
    values = row.get(field, [])
    if not isinstance(values, list) or any(not isinstance(v, str) or v not in known for v in values):
        return [f"{label}: {field} 必须是有效 ID 数组"]
    if len(set(values)) != len(values):
        return [f"{label}: {field} 存在重复 ID"]
    return []


def _common_errors(row: dict[str, Any], label: str) -> list[str]:
    errors: list[str] = []
    if row.get("source", "manual") not in SOURCES:
        errors.append(f"{label}: source 必须是 {'/'.join(SOURCES)}")
    if not isinstance(row.get("locked", False), bool):
        errors.append(f"{label}: locked 必须是布尔值")
    if row.get("review_status", "UNREVIEWED") not in STATUSES:
        errors.append(f"{label}: 审核状态无效")
    confidence = row.get("confidence")
    if confidence is not None and (not _num(confidence) or not 0 <= confidence <= 1):
        errors.append(f"{label}: confidence 必须在 0-1")
    return errors


def _sequence_errors(row: dict[str, Any], label: str, duration: float, events: dict, evidence: dict, storylines: dict) -> list[str]:
    errors: list[str] = []
    start, end = row.get("start_sec"), row.get("end_sec")
    if not _num(start) or not _num(end) or start < 0 or end <= start:
        errors.append(f"{label}: start_sec/end_sec 无效")
        start = end = None
    elif duration > 0 and end > duration + TIME_EPSILON:
        errors.append(f"{label}: end_sec 超出本集时长")
    if not isinstance(row.get("title"), str) or not row["title"].strip():
        errors.append(f"{label}: title 不能为空")
    for field in ("summary", "function_note", "information_control", "rhythm", "notes"):
        if field in row and not isinstance(row[field], str):
            errors.append(f"{label}: {field} 必须是字符串")
    if row.get("position") is not None and row["position"] not in POSITIONS:
        errors.append(f"{label}: position 无效")
    if row.get("function") is not None and row["function"] not in FUNCTIONS:
        errors.append(f"{label}: function 无效")
    errors += _ref_errors(row, "event_ids", events, label)
    errors += _ref_errors(row, "evidence_ids", evidence, label)
    errors += _ref_errors(row, "storyline_ids", storylines, label)
    primary = row.get("primary_storyline_id")
    if primary is not None and primary not in (row.get("storyline_ids") or []):
        errors.append(f"{label}: primary_storyline_id 必须包含在 storyline_ids 中")
    beats = row.get("key_beats", [])
    if not isinstance(beats, list):
        errors.append(f"{label}: key_beats 必须为数组")
        beats = []
    for i, beat in enumerate(beats):
        if not isinstance(beat, dict) or set(beat) - {"time_sec", "text", "event_id"}:
            errors.append(f"{label}: key_beats[{i}] 必须是仅含 time_sec/text/event_id 的对象")
            continue
        t = beat.get("time_sec")
        if not _num(t) or t < 0:
            errors.append(f"{label}: key_beats[{i}].time_sec 无效")
        elif start is not None and not start - TIME_EPSILON <= t <= end + TIME_EPSILON:
            errors.append(f"{label}: key_beats[{i}] 不在本段时间范围内")
        if not isinstance(beat.get("text"), str) or not beat["text"].strip():
            errors.append(f"{label}: key_beats[{i}].text 不能为空")
        if beat.get("event_id") is not None and beat["event_id"] not in events:
            errors.append(f"{label}: key_beats[{i}].event_id 事件不存在")
    return errors


def _curve_errors(row: dict[str, Any], label: str, duration: float, events: dict, sequences: dict) -> list[str]:
    errors: list[str] = []
    t = row.get("time_sec")
    if not _num(t) or t < 0:
        errors.append(f"{label}: time_sec 无效")
    elif duration > 0 and t > duration + TIME_EPSILON:
        errors.append(f"{label}: time_sec 超出本集时长")
    intensity = row.get("intensity")
    if not _num(intensity) or not 0 <= intensity <= 100:
        errors.append(f"{label}: intensity 必须在 0-100")
    valence = row.get("valence")
    if valence is not None and (not _num(valence) or not -100 <= valence <= 100):
        errors.append(f"{label}: valence 必须在 -100 到 100")
    if row.get("emotion_type") not in EMOTION_TYPES:
        errors.append(f"{label}: emotion_type 无效")
    if row.get("rhythm_role") is not None and row["rhythm_role"] not in RHYTHM_ROLES:
        errors.append(f"{label}: rhythm_role 无效")
    if row.get("importance", "normal") not in CURVE_IMPORTANCE:
        errors.append(f"{label}: importance 无效")
    if not isinstance(row.get("title"), str) or not row["title"].strip():
        errors.append(f"{label}: title 不能为空")
    for field in ("description", "notes"):
        if field in row and not isinstance(row[field], str):
            errors.append(f"{label}: {field} 必须是字符串")
    if "show_label" in row and not isinstance(row["show_label"], bool):
        errors.append(f"{label}: show_label 必须是布尔值")
    errors += _ref_errors(row, "event_ids", events, label)
    errors += _ref_errors(row, "sequence_ids", sequences, label)
    return errors


def validation_errors(data: dict[str, Any]) -> list[str]:
    """Structure, reference and review-order checks. Never judges a reading."""
    errors: list[str] = []
    events = _index(data, "events", "event_id")
    evidence = _index(data, "evidence", "evidence_id")
    storylines = _index(data, "storylines", "storyline_id")
    sequences = _index(data, "sequences", "sequence_id")
    duration = data.get("episode", {}).get("duration_sec", 0)
    duration = float(duration) if _num(duration) else 0.0
    for collection, id_field in COLLECTIONS.items():
        rows = data.get(collection, [])
        if not isinstance(rows, list):
            errors.append(f"{collection} 必须为数组")
            continue
        allowed = SEQUENCE_FIELDS if collection == "sequences" else CURVE_FIELDS
        for row in rows:
            if not isinstance(row, dict):
                errors.append(f"{collection} 记录必须为对象")
                continue
            label = str(row.get(id_field, collection))
            unknown = set(row) - allowed
            if unknown:
                errors.append(f"{label}: 未知字段: " + ", ".join(sorted(str(x) for x in unknown)))
            errors += _common_errors(row, label)
            if collection == "sequences":
                errors += _sequence_errors(row, label, duration, events, evidence, storylines)
            else:
                errors += _curve_errors(row, label, duration, events, sequences)
            if row.get("review_status") == "PASS":
                errors += [f"{label}: {p}" for p in dependency_problems(data, row, collection)]
    return errors
