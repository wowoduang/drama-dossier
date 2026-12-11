#!/usr/bin/env python3
"""Understanding coverage report: where is this episode's dossier still thin?

Counts say how much was recorded; this says what is likely *missing*:

  - stretches of the timeline with no recorded event at all ("blind ranges"),
    and, given the scan, whether people were talking there (dialogue the
    dossier never captured) or the stretch is picture-led (visual events that
    only a visual review can supply) or the text track cannot say;
  - characters nobody refers to, scenes and storylines without events,
    events outside every causal edge;
  - review progress, evidence mix, certainty mix, interpretation coverage.

It reads only; it never edits the dossier. The flags are leads for where to
look next, not verdicts: a quiet stretch can be genuinely uneventful.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dialogue_density import CLASS_LABELS, segment_profile, speech_rows  # noqa: E402
from dossier_v3 import ID_FIELDS, load, migrate_to_v34  # noqa: E402
from import_checks import coverage_report  # noqa: E402
from review_priority import object_index, reference_graph  # noqa: E402

DEFAULT_WINDOW_SEC = 60.0
DEFAULT_MIN_BLIND_SEC = 120.0
BLIND_SHARE_FLAG = 0.15
LOW_PASS_RATIO = 0.5
LOW_EVENTS_PER_MIN = 0.5


def _count(rows: list[Any], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for row in rows:
        if isinstance(row, dict):
            value = str(row.get(key) or "—")
            out[value] = out.get(value, 0) + 1
    return dict(sorted(out.items()))


def blind_ranges(data: dict[str, Any], scan: dict[str, Any] | None, window: float, min_blind: float) -> list[dict[str, Any]]:
    duration = float(data.get("episode", {}).get("duration_sec") or 0)
    if duration <= 0 or window <= 0:
        return []
    bins = int(duration // window) + (1 if duration % window else 0)
    busy = [False] * max(bins, 1)
    for event in data.get("events", []):
        t = event.get("playback_time") if isinstance(event, dict) else None
        if isinstance(t, (int, float)) and 0 <= t <= duration:
            busy[min(len(busy) - 1, int(t // window))] = True
    rows = speech_rows(scan.get("cues")) if scan else []
    source = scan.get("subtitle_source") if scan else None
    scan_duration = ((scan or {}).get("media") or {}).get("duration_sec")
    ranges: list[dict[str, Any]] = []
    i = 0
    while i < len(busy):
        if busy[i]:
            i += 1
            continue
        j = i
        while j < len(busy) and not busy[j]:
            j += 1
        start, end = i * window, min(duration, j * window)
        if end - start >= min_blind:
            classes: dict[str, int] = {}
            for k in range(i, j):
                a, b = k * window, min(duration, (k + 1) * window)
                cls = segment_profile(rows, a, b, scan_duration, source)["class"] if scan else "unknown"
                classes[cls] = classes.get(cls, 0) + 1
            if classes.get("dialogue") or classes.get("mixed"):
                kind = "dialogue_without_events"
            elif classes.get("visual"):
                kind = "visual_without_events"
            else:
                kind = "unknown_without_events"
            ranges.append({"start_sec": round(start, 3), "end_sec": round(end, 3), "duration_sec": round(end - start, 3),
                           "kind": kind, "window_classes": dict(sorted(classes.items()))})
        i = j
    return ranges


def build_report(data: dict[str, Any], scan: dict[str, Any] | None = None, window: float = DEFAULT_WINDOW_SEC,
                 min_blind: float = DEFAULT_MIN_BLIND_SEC) -> dict[str, Any]:
    episode = data.get("episode", {})
    duration = float(episode.get("duration_sec") or 0)
    index = object_index(data)
    _, cited_by = reference_graph(data)
    events = [e for e in data.get("events", []) if isinstance(e, dict)]

    review: dict[str, dict[str, int]] = {}
    total = passed = 0
    for collection in ID_FIELDS:
        if collection in ("review_history", "media_cues", "import_log"):
            continue
        rows = [r for r in data.get(collection, []) if isinstance(r, dict)]
        if rows:
            review[collection] = _count(rows, "review_status")
            total += len(rows)
            passed += review[collection].get("PASS", 0)
    ranges = blind_ranges(data, scan, window, min_blind)
    blind_sec = sum(r["duration_sec"] for r in ranges)

    appearing = {a.get("character_id") for a in data.get("appearances", []) if isinstance(a, dict)}
    unreferenced = [c["character_id"] for c in data.get("characters", [])
                    if isinstance(c, dict) and c.get("character_id") and not cited_by.get(c["character_id"]) and c["character_id"] not in appearing]
    scene_ids_used = {e.get("scene_id") for e in events}
    scenes_without_events = [s["scene_id"] for s in data.get("scenes", []) if isinstance(s, dict) and s.get("scene_id") and s["scene_id"] not in scene_ids_used]
    storylines_without_events = [s["storyline_id"] for s in data.get("storylines", [])
                                 if isinstance(s, dict) and s.get("storyline_id") and not s.get("event_ids")]
    in_edges = {end for edge in data.get("causal_edges", []) if isinstance(edge, dict) for end in (edge.get("from_event"), edge.get("to_event"))}
    isolated = [e["event_id"] for e in events if e.get("event_id") and e["event_id"] not in in_edges] if len(events) >= 5 else []
    without_evidence = [e["event_id"] for e in events if e.get("event_id") and not e.get("evidence_ids")]

    sequences = [s for s in data.get("sequences", []) if isinstance(s, dict) and isinstance(s.get("start_sec"), (int, float))]
    sequence_coverage = coverage_report([(s["start_sec"], s["end_sec"]) for s in sequences], duration) if sequences else None
    per_minute = round(len(events) / (duration / 60), 2) if duration > 0 else None

    flags: list[dict[str, str]] = []
    def flag(level: str, text: str) -> None:
        flags.append({"level": level, "text": text})
    if duration > 0 and blind_sec / duration >= BLIND_SHARE_FLAG:
        flag("high", f"{blind_sec / duration:.0%} 的时长（{blind_sec:.0f}s）没有任何事件记录")
    dialogue_blind = [r for r in ranges if r["kind"] == "dialogue_without_events"]
    visual_blind = [r for r in ranges if r["kind"] == "visual_without_events"]
    unknown_blind = [r for r in ranges if r["kind"] == "unknown_without_events"]
    if dialogue_blind:
        flag("high", f"{len(dialogue_blind)} 处区间字幕里有大量对白却没有任何事件：很可能漏记了对白事件")
    if visual_blind:
        flag("medium", f"{len(visual_blind)} 处区间以画面为主且没有事件：画面事件需要视觉审核（multimodal_scan 的 AI 审核提示）")
    if unknown_blind:
        flag("medium", f"{len(unknown_blind)} 处无事件区间无法判断对白情况：" + ("请提供 --scan 以结合字幕判断" if not scan else "字幕/转录缺失或提前结束，建议补充（硬字幕可用 subtitle_ocr.py）"))
    if total and passed / total < LOW_PASS_RATIO:
        flag("medium", f"只有 {passed / total:.0%} 的对象已通过审核（{passed}/{total}）；优先级见 review_priority.py")
    if duration >= 600 and per_minute is not None and per_minute < LOW_EVENTS_PER_MIN:
        flag("medium", f"事件密度偏低：{per_minute} 条/分钟")
    if without_evidence:
        flag("high", f"{len(without_evidence)} 个事件没有任何证据引用")
    if unreferenced:
        flag("low", f"{len(unreferenced)} 个人物没有被任何对象引用，也没有出场记录")
    if scenes_without_events:
        flag("low", f"{len(scenes_without_events)} 个场景下没有事件")
    if isolated and len(isolated) / len(events) > 0.5:
        flag("low", f"{len(isolated)}/{len(events)} 个事件不在任何因果边上；因果结构可能还没梳理")
    if sequence_coverage and sequence_coverage["percent"] is not None and sequence_coverage["percent"] < 60:
        flag("low", f"结构段落只覆盖时间轴的 {sequence_coverage['percent']}%")

    return {
        "episode_id": episode.get("episode_id"), "title": episode.get("title"), "duration_sec": duration,
        "counts": {c: len(data.get(c, [])) for c in ID_FIELDS if c not in ("review_history", "media_cues", "import_log") and data.get(c)},
        "review": review, "pass_ratio": round(passed / total, 3) if total else None,
        "evidence": {"by_type": _count(data.get("evidence", []), "type"), "by_quality": _count(data.get("evidence", []), "quality")},
        "events": {"count": len(events), "per_minute": per_minute, "by_certainty": _count(events, "certainty"),
                   "by_modality": _count(events, "modality"), "with_quote": sum(1 for e in events if e.get("quote")),
                   "without_evidence": without_evidence, "isolated_from_causal_graph": isolated},
        "blind_ranges": ranges, "blind_share": round(blind_sec / duration, 3) if duration > 0 else None,
        "characters_unreferenced": unreferenced, "scenes_without_events": scenes_without_events,
        "storylines_without_events": storylines_without_events, "sequence_coverage": sequence_coverage,
        "scan_used": bool(scan), "flags": flags, "known_objects": len(index),
    }


def _mmss(sec: float) -> str:
    m, s = divmod(int(sec), 60)
    return f"{m:02d}:{s:02d}"


def main() -> None:
    p = argparse.ArgumentParser(description="理解覆盖度报告：这一集的档案还薄在哪里（只读，不改档案）")
    p.add_argument("dossier")
    p.add_argument("--scan", help="multimodal_scan.py 的 JSON；提供后可判断无事件区间里有没有对白")
    p.add_argument("--window", type=float, default=DEFAULT_WINDOW_SEC, help="统计窗口秒数，默认 60")
    p.add_argument("--min-blind", type=float, default=DEFAULT_MIN_BLIND_SEC, help="连续多少秒没有事件才算盲区，默认 120")
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    data = migrate_to_v34(load(a.dossier))
    scan = json.loads(Path(a.scan).read_text(encoding="utf-8-sig")) if a.scan else None
    r = build_report(data, scan, a.window, a.min_blind)
    if a.json:
        print(json.dumps(r, ensure_ascii=False, indent=2))
        return
    ev = r["events"]
    print(f"{r['episode_id']} {r['title'] or ''}：时长 {_mmss(r['duration_sec'])}，事件 {ev['count']} 条（{ev['per_minute']} 条/分钟），"
          f"审核通过 {r['pass_ratio'] if r['pass_ratio'] is not None else '—'}")
    print("证据：" + "，".join(f"{k} {v}" for k, v in r["evidence"]["by_type"].items()) + " ｜ 确定性：" + "，".join(f"{k} {v}" for k, v in ev["by_certainty"].items()))
    for rng in r["blind_ranges"]:
        classes = "，".join(f"{CLASS_LABELS.get(k, k)} {v}" for k, v in rng["window_classes"].items())
        print(f"盲区 {_mmss(rng['start_sec'])}–{_mmss(rng['end_sec'])}（{rng['duration_sec']:.0f}s）{rng['kind']}  [{classes}]")
    for f in sorted(r["flags"], key=lambda x: {"high": 0, "medium": 1, "low": 2}[x["level"]]):
        print(f"[{f['level']:<6}] {f['text']}")
    if not r["flags"]:
        print("没有发现明显的覆盖缺口。")
    print("说明：这些是继续查看的线索，不是结论——安静的区间也可能确实没有事件。")


if __name__ == "__main__":
    main()
