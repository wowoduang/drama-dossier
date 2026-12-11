#!/usr/bin/env python3
"""Risk-tiered review queue: which unresolved objects deserve a human first.

A flat list of "unreviewed" objects treats a speculative, evidence-free event
that three other objects rely on the same as a well-evidenced scene label.
This ranks them by *structural* signals only, never by guessing from words:

  - no evidence, low-quality evidence, or only ASR/inference evidence
  - weak certainty (I2/I3/X) or a modality that is not "actual"
  - an unconfirmed character identity
  - how many other objects cite it, and whether any already-PASS object does
  - how many strong causal edges run through it
  - (optional) a quote that could not be found in the text track

Tiers:  P0 must review before anything downstream is trusted,  P1 should review,
P2 low risk (a reproducible sample is queued for spot checks),  BLOCKED are
interpretation objects that cannot be PASS until the facts they cite are.
Nothing is modified.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dossier_v3 import ID_FIELDS, load, migrate_to_v34  # noqa: E402
from interpretation_model import COLLECTIONS as INTERPRETATION, dependency_problems  # noqa: E402

UNRESOLVED = {"UNREVIEWED", "NEED_EVIDENCE", "DISPUTED"}
SKIP_COLLECTIONS = {"review_history", "media_cues", "import_log"}
P0_MIN, P1_MIN = 6.0, 3.0
DEFAULT_SAMPLE_RATE = 0.2
TIER_ORDER = {"P0": 0, "P1": 1, "P2": 2, "BLOCKED": 3}
BASE_RISK = {"events": 1.0, "causal_edges": 1.0, "characters": 1.0, "character_states": 1.0, "character_state_changes": 1.0,
             "knowledge_states": 1.0, "evidence": 0.5, "scenes": 0.5, "appearances": 0.5, "relations": 0.5, "storylines": 0.5,
             "threads": 0.5, "highlights": 0.5, "story_arcs": 0.5, "sequences": 0.5, "audience_curve": 0.5}
EVIDENCE_EXPECTED = {"events", "causal_edges", "character_states", "character_state_changes", "knowledge_states", "relations"}
CERTAINTY_RISK = {"I1_STRONG": 0.5, "I2_PLAUSIBLE": 1.5, "I3_SPECULATIVE": 2.5, "X_INTERPRETATION": 1.0}
STRONG_CAUSE = {"CAUSES", "REVEALS", "BLOCKS", "MOTIVATES", "ENABLES"}
GROUNDING_RISK = {"NOT_FOUND": 3.0, "MISTIMED": 2.0, "FUZZY": 0.5}


def _strings(value: Any, depth: int = 0) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif depth < 3 and isinstance(value, list):
        for item in value:
            yield from _strings(item, depth + 1)
    elif depth < 3 and isinstance(value, dict):
        for item in value.values():
            yield from _strings(item, depth + 1)


def object_index(data: dict[str, Any]) -> dict[str, tuple[str, dict[str, Any]]]:
    index: dict[str, tuple[str, dict[str, Any]]] = {}
    for collection, id_field in ID_FIELDS.items():
        if collection in SKIP_COLLECTIONS:
            continue
        for obj in data.get(collection, []):
            if isinstance(obj, dict) and isinstance(obj.get(id_field), str):
                index[obj[id_field]] = (collection, obj)
    return index


def reference_graph(data: dict[str, Any]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """(cites, cited_by): which dossier objects refer to which, by any ID-valued field."""
    index = object_index(data)
    cites: dict[str, set[str]] = {oid: set() for oid in index}
    cited_by: dict[str, set[str]] = {oid: set() for oid in index}
    for oid, (collection, obj) in index.items():
        own = ID_FIELDS[collection]
        for key, value in obj.items():
            if key in (own, "review_status"):
                continue
            for text in _strings(value):
                if text != oid and text in index:
                    cites[oid].add(text)
                    cited_by[text].add(oid)
    return cites, cited_by


def _status(obj: dict[str, Any]) -> str:
    return obj.get("review_status") or "UNREVIEWED"


def label(collection: str, obj: dict[str, Any]) -> str:
    if collection == "events":
        return str(obj.get("action", ""))[:40]
    if collection == "characters":
        return str(obj.get("canonical_name", ""))
    if collection == "causal_edges":
        return f"{obj.get('from_event')} → {obj.get('to_event')} {obj.get('type', '')}"
    if collection in ("character_states", "character_state_changes"):
        return str(obj.get("value") or obj.get("reason") or "")[:40]
    return str(obj.get("title") or obj.get("summary") or obj.get("text") or obj.get("raw") or "")[:40]


def score_object(collection: str, obj: dict[str, Any], ctx: dict[str, Any]) -> list[tuple[float, str]]:
    reasons: list[tuple[float, str]] = [(BASE_RISK.get(collection, 0.5), "对象类型的基础风险")]
    add = lambda points, text: reasons.append((points, text))  # noqa: E731
    oid = obj[ID_FIELDS[collection]]
    status = _status(obj)
    if status == "DISPUTED":
        add(2.0, "状态为 DISPUTED：此前有人提出异议")
    elif status == "NEED_EVIDENCE":
        add(1.0, "状态为 NEED_EVIDENCE：缺证据待补")

    evidence_ids = obj.get("evidence_ids")
    if collection in EVIDENCE_EXPECTED and isinstance(evidence_ids, list) and not evidence_ids:
        add(3.0, "没有任何证据引用")
    elif isinstance(evidence_ids, list) and evidence_ids:
        evs = [ctx["index"][e][1] for e in evidence_ids if e in ctx["index"] and ctx["index"][e][0] == "evidence"]
        if evs and all(e.get("quality") == "low" for e in evs):
            add(1.5, "所有证据质量为 low")
        if evs and all(e.get("type") in ("ASR", "INF") for e in evs):
            add(1.0, "证据只有语音转录/推断，没有字幕、画面或硬字幕")

    if collection in ("events", "character_states", "character_state_changes", "causal_edges", "knowledge_states", "relations"):
        certainty = CERTAINTY_RISK.get(obj.get("certainty"), 0.0)
        if certainty:
            add(certainty, f"确定性等级 {obj.get('certainty')}")
    if collection == "events":
        if obj.get("modality") not in (None, "actual"):
            add(1.0, f"模态为 {obj.get('modality')}（不是实际发生），容易被误当成已发生")
        if obj.get("polarity") == "negative":
            add(0.5, "否定式事件，容易被误读")
        strong = ctx["strong_causal"].get(oid, 0)
        if strong:
            add(min(2.0, 0.5 * strong), f"处在 {strong} 条强因果边上")
        shaky = sum(1 for field in ("actor", "patient", "recipient", "target") if ctx["unconfirmed"].get(obj.get(field)))
        if shaky:
            add(min(2.0, float(shaky)), f"涉及 {shaky} 个身份未确认的人物")
    if collection == "characters":
        identity = obj.get("identity_status")
        if identity == "unknown":
            add(2.5, "人物身份为 unknown")
        elif identity == "probable":
            add(1.0, "人物身份只是 probable")
    if collection == "causal_edges" and obj.get("type") == "POSSIBLE_CAUSE":
        add(1.0, "因果关系只是 POSSIBLE_CAUSE")
    if collection in INTERPRETATION and obj.get("source") == "ai":
        add(0.5, "AI 生成的解读")

    grounding = ctx["grounding"].get(oid)
    if grounding in GROUNDING_RISK:
        add(GROUNDING_RISK[grounding], f"台词核对结果 {grounding}")

    dependents = ctx["cited_by"].get(oid, set())
    if dependents:
        add(min(3.0, 0.6 * len(dependents)), f"被 {len(dependents)} 个对象引用")
        passed = [d for d in dependents if d in ctx["index"] and _status(ctx["index"][d][1]) == "PASS" and ctx["index"][d][0] != "evidence"]
        if passed:
            add(min(4.0, 2.0 * len(passed)), f"已通过审核的 {len(passed)} 个对象依赖它")
    return reasons


def _sampled(object_id: str, salt: str, rate: float) -> bool:
    digest = hashlib.sha256(f"{salt}:{object_id}".encode("utf-8")).hexdigest()
    return int(digest[:8], 16) % 10000 < rate * 10000


def build_queue(data: dict[str, Any], grounding: dict[str, str] | None = None, sample_rate: float = DEFAULT_SAMPLE_RATE) -> dict[str, Any]:
    if not 0 <= sample_rate <= 1:
        raise ValueError("sample_rate 必须在 0 到 1 之间")
    index = object_index(data)
    _, cited_by = reference_graph(data)
    strong: dict[str, int] = {}
    for edge in data.get("causal_edges", []):
        if isinstance(edge, dict) and edge.get("type") in STRONG_CAUSE:
            for end in (edge.get("from_event"), edge.get("to_event")):
                if isinstance(end, str):
                    strong[end] = strong.get(end, 0) + 1
    unconfirmed = {c["character_id"]: True for c in data.get("characters", [])
                   if isinstance(c, dict) and c.get("identity_status") in ("unknown", "probable") and c.get("character_id")}
    ctx = {"index": index, "cited_by": cited_by, "strong_causal": strong, "unconfirmed": unconfirmed, "grounding": grounding or {}}
    salt = str(data.get("episode", {}).get("episode_id", ""))
    items: list[dict[str, Any]] = []
    for oid, (collection, obj) in index.items():
        if _status(obj) not in UNRESOLVED:
            continue
        reasons = score_object(collection, obj, ctx)
        score = round(sum(p for p, _ in reasons), 2)
        blocked: list[str] = []
        if collection in INTERPRETATION:
            blocked = dependency_problems(data, obj, collection)
        tier = "BLOCKED" if blocked else "P0" if score >= P0_MIN else "P1" if score >= P1_MIN else "P2"
        item = {"object_id": oid, "collection": collection, "label": label(collection, obj), "review_status": _status(obj),
                "tier": tier, "score": score, "reasons": [t for p, t in sorted(reasons, key=lambda r: -r[0]) if p > 0],
                "sampled": tier == "P2" and _sampled(oid, salt, sample_rate)}
        if blocked:
            item["blocked_by"] = blocked
        items.append(item)
    items.sort(key=lambda i: (TIER_ORDER[i["tier"]], -i["score"], i["object_id"]))
    counts = {t: sum(1 for i in items if i["tier"] == t) for t in TIER_ORDER}
    counts["P2_sampled"] = sum(1 for i in items if i["sampled"])
    queue = [i for i in items if i["tier"] != "P2" or i["sampled"]]
    return {"episode_id": data.get("episode", {}).get("episode_id"), "unresolved": len(items), "counts": counts,
            "sample_rate": sample_rate, "queue": queue, "unsampled_p2": [i["object_id"] for i in items if i["tier"] == "P2" and not i["sampled"]]}


def grounding_map(report: dict[str, Any]) -> dict[str, str]:
    return {i["object_id"]: i["status"] for i in report.get("items", []) if i.get("object_id")}


def main() -> None:
    p = argparse.ArgumentParser(description="按结构化风险信号给未解决的审核项排优先级（只读，不改档案）")
    p.add_argument("dossier")
    p.add_argument("--grounding", help="quote_grounding.py --json 的输出；NOT_FOUND/MISTIMED 的台词会被提高优先级")
    p.add_argument("--tier", choices=["P0", "P1", "P2", "BLOCKED", "ALL"], default="ALL")
    p.add_argument("--limit", type=int, default=30)
    p.add_argument("--sample-rate", type=float, default=DEFAULT_SAMPLE_RATE, help="P2 低风险项的抽检比例，默认 0.2（按对象 ID 可复现抽样）")
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    data = migrate_to_v34(load(a.dossier))
    grounding = grounding_map(json.loads(Path(a.grounding).read_text(encoding="utf-8-sig"))) if a.grounding else None
    try:
        result = build_queue(data, grounding, a.sample_rate)
    except ValueError as exc:
        raise SystemExit(str(exc))
    if a.tier != "ALL":
        result["queue"] = [i for i in result["queue"] if i["tier"] == a.tier]
    if a.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    c = result["counts"]
    print(f"{result['episode_id']}：未解决 {result['unresolved']} 项 —— P0 {c['P0']}（必须审）、P1 {c['P1']}（应当审）、"
          f"P2 {c['P2']}（抽检 {c['P2_sampled']}）、BLOCKED {c['BLOCKED']}（暂时不能 PASS，原因见各项）")
    for item in result["queue"][:a.limit]:
        print(f"[{item['tier']:<7}] {item['score']:>5.1f}  {item['collection']}/{item['object_id']}  {item['label']}")
        for reason in item["reasons"][:4]:
            print(f"            · {reason}")
        for problem in item.get("blocked_by", [])[:3]:
            print(f"            ⏸ {problem}")
    if len(result["queue"]) > a.limit:
        print(f"… 还有 {len(result['queue']) - a.limit} 项（--limit 调整）")


if __name__ == "__main__":
    main()
