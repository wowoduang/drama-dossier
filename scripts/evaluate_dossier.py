#!/usr/bin/env python3
"""Evaluate a dossier against a human-annotated gold standard.

Without a yardstick, changing a prompt, a model or a rule is guesswork. This
compares what a dossier recorded with what a person says is in the episode, and
reports numbers you can track from run to run:

  events      recall (and recall of the events marked "key"), a precision LOWER
              bound, confirmed hallucinations, suspected duplicates, time error
  quotes      is the recorded line the real line?
  characters  recall, one person split into several, several merged into one
  causal      recall of the gold cause -> effect pairs
  structure   how far the recorded sequence boundaries are from the gold ones
  review      how many PASS objects are confirmed wrong (reviewer escape rate)

Honesty rules baked in:
  * A gold list can never be exhaustive, so an unmatched predicted event is
    "unverified", not "wrong". Only events that hit a known-false claim
    (`negatives`) or that a person adjudicated as wrong count as hallucinations.
  * Event matching is lexical + time, which misses paraphrases. Ambiguous cases
    are settled once in an adjudication file that is reused on every later run,
    so runs stay comparable.
Nothing here edits a dossier.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dossier_v3 import load, migrate_to_v34  # noqa: E402
from quote_grounding import normalize, partial_ratio  # noqa: E402

GOLD_VERSION = "1.0"
DEFAULT_TIME_TOL = 20.0
DEFAULT_MIN_SIM = 0.35
NEGATIVE_MIN_SIM = 0.5
DUPLICATE_MIN_SIM = 0.6
QUOTE_CORRECT = 0.9
QUOTE_PARTIAL = 0.7
BOUNDARY_TOL = 20.0
ROLE_FIELDS = ("actor", "patient", "recipient", "target")

# metric path -> "higher" / "lower" is better
METRICS = {
    "events.recall": "higher", "events.key_recall": "higher", "events.precision_lower_bound": "higher",
    "events.hallucination_rate": "lower", "events.duplicates": "lower", "events.time_error_median_sec": "lower",
    "quotes.recall": "higher", "quotes.wrong": "lower", "characters.recall": "higher", "characters.split": "lower",
    "characters.merged": "lower", "causal.recall": "higher", "structure.mae_sec": "lower",
    "structure.within_tolerance_rate": "higher", "review.escape_rate": "lower",
}
ALIASES = {"recall": "events.recall", "key_recall": "events.key_recall", "precision": "events.precision_lower_bound",
           "precision_lower_bound": "events.precision_lower_bound", "hallucination_rate": "events.hallucination_rate",
           "quote_recall": "quotes.recall", "character_recall": "characters.recall", "causal_recall": "causal.recall",
           "boundary_mae": "structure.mae_sec", "escape_rate": "review.escape_rate"}


def _num(x: Any) -> bool:
    return type(x) in (int, float) and x == x and x not in (float("inf"), float("-inf"))


def _ratio(a: float, b: float) -> float | None:
    return round(a / b, 4) if b else None


# ------------------------------------------------------------------ similarity

def _dice(a: Sequence[str], b: Sequence[str]) -> float:
    ca, cb = Counter(a), Counter(b)
    overlap = sum((ca & cb).values())
    return 2.0 * overlap / (len(a) + len(b)) if a and b else 0.0


def text_similarity(a: Any, b: Any) -> float:
    """Character + bigram overlap of two short descriptions (punctuation-insensitive). Lexical only."""
    x, y = normalize(a), normalize(b)
    if not x or not y:
        return 0.0
    if x == y:
        return 1.0
    unigram = _dice(list(x), list(y))
    if len(x) < 2 or len(y) < 2:
        return round(unigram, 4)
    bigram = _dice([x[i:i + 2] for i in range(len(x) - 1)], [y[i:i + 2] for i in range(len(y) - 1)])
    return round((unigram + bigram) / 2, 4)


# ------------------------------------------------------------------------ gold

def validate_gold(gold: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(gold, dict):
        return ["标准答案根节点必须是 JSON 对象"]
    if gold.get("gold_version") != GOLD_VERSION:
        errors.append(f"gold_version 必须是 {GOLD_VERSION!r}")
    duration = gold.get("duration_sec")
    if duration is not None and (not _num(duration) or duration <= 0):
        errors.append("duration_sec 必须是正数")
    events = gold.get("events")
    ids: set[str] = set()
    if not isinstance(events, list) or not events:
        errors.append("events 必须是非空数组")
        events = []
    for i, e in enumerate(events):
        label = f"events[{i}]"
        if not isinstance(e, dict):
            errors.append(f"{label} 必须是对象")
            continue
        gid = e.get("gold_id")
        if not isinstance(gid, str) or not gid.strip():
            errors.append(f"{label} 缺少 gold_id")
        elif gid in ids:
            errors.append(f"{label} gold_id 重复: {gid}")
        else:
            ids.add(gid)
        if not _num(e.get("time_sec")) or e["time_sec"] < 0 or (_num(duration) and e["time_sec"] > duration):
            errors.append(f"{label} time_sec 无效")
        if not isinstance(e.get("action"), str) or not e["action"].strip():
            errors.append(f"{label} action 不能为空")
        if e.get("importance", "normal") not in ("key", "normal"):
            errors.append(f"{label} importance 必须是 key 或 normal")
        if "actors" in e and (not isinstance(e["actors"], list) or any(not isinstance(a, str) for a in e["actors"])):
            errors.append(f"{label} actors 必须是字符串数组")
        if "quote" in e and not isinstance(e["quote"], str):
            errors.append(f"{label} quote 必须是字符串")
    for i, c in enumerate(gold.get("characters", [])):
        if not isinstance(c, dict) or not isinstance(c.get("name"), str) or not c["name"].strip():
            errors.append(f"characters[{i}] 需要 name")
        elif "aliases" in c and (not isinstance(c["aliases"], list) or any(not isinstance(a, str) for a in c["aliases"])):
            errors.append(f"characters[{i}].aliases 必须是字符串数组")
    for i, c in enumerate(gold.get("causal", [])):
        if not isinstance(c, dict) or c.get("from") not in ids or c.get("to") not in ids:
            errors.append(f"causal[{i}] 的 from/to 必须是已有的 gold_id")
    for i, s in enumerate(gold.get("sequences", [])):
        if not isinstance(s, dict) or not _num(s.get("start_sec")) or not _num(s.get("end_sec")) or s["end_sec"] <= s["start_sec"]:
            errors.append(f"sequences[{i}] 时间范围无效")
    for i, n in enumerate(gold.get("negatives", [])):
        if not isinstance(n, dict) or not isinstance(n.get("text"), str) or not n["text"].strip():
            errors.append(f"negatives[{i}] 需要 text")
        elif "time_sec" in n and not _num(n["time_sec"]):
            errors.append(f"negatives[{i}].time_sec 无效")
    return errors


def validate_adjudication(adj: Any, gold_ids: set[str]) -> list[str]:
    if not isinstance(adj, dict):
        return ["裁定文件根节点必须是 JSON 对象"]
    errors: list[str] = []
    matches = adj.get("matches", {})
    if not isinstance(matches, dict):
        errors.append("matches 必须是对象")
        matches = {}
    for gid, eid in matches.items():
        if gid not in gold_ids:
            errors.append(f"matches 中的 {gid!r} 不是 gold_id")
        if eid is not None and not isinstance(eid, str):
            errors.append(f"matches[{gid}] 必须是事件 ID 或 null")
    for key in ("wrong", "valid_extra"):
        if not isinstance(adj.get(key, []), list) or any(not isinstance(x, str) for x in adj.get(key, [])):
            errors.append(f"{key} 必须是事件 ID 数组")
    both = set(adj.get("wrong", [])) & set(adj.get("valid_extra", []))
    if both:
        errors.append("同一事件不能既是 wrong 又是 valid_extra: " + ", ".join(sorted(both)))
    forced = {e for e in matches.values() if isinstance(e, str)}
    if forced & set(adj.get("wrong", [])):
        errors.append("已被裁定为匹配的事件不能同时是 wrong: " + ", ".join(sorted(forced & set(adj["wrong"]))))
    return errors


# -------------------------------------------------------------------- matching

def _character_names(data: dict[str, Any]) -> dict[str, set[str]]:
    out: dict[str, set[str]] = {}
    for c in data.get("characters", []):
        if isinstance(c, dict) and c.get("character_id"):
            out[c["character_id"]] = {normalize(n) for n in [c.get("canonical_name"), *(c.get("aliases") or [])] if normalize(n)}
    return out


def considered_events(data: dict[str, Any], statuses: set[str] | None = None, import_ids: set[str] | None = None) -> list[dict[str, Any]]:
    out = []
    for e in data.get("events", []):
        if not isinstance(e, dict) or not e.get("event_id") or not _num(e.get("playback_time")):
            continue
        status = e.get("review_status") or "UNREVIEWED"
        if (status not in statuses) if statuses is not None else status == "INCORRECT":
            continue
        if import_ids is not None and e.get("import_id") not in import_ids:
            continue
        out.append(e)
    return out


def match_events(gold_events: list[dict[str, Any]], preds: list[dict[str, Any]], names: dict[str, set[str]], tol: float, min_sim: float,
                 forced: dict[str, str | None], blocked_pred: set[str] | None = None) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Greedy one-to-one matching. Adjudicated pairs go first; events a person ruled wrong never match anything."""
    by_pred = {p["event_id"]: p for p in preds}
    matches: list[dict[str, Any]] = []
    used_gold: set[str] = set()
    used_pred: set[str] = set(blocked_pred or ())
    for gid, eid in forced.items():
        used_gold.add(gid)
        if eid is not None and eid in by_pred:
            g = next(x for x in gold_events if x["gold_id"] == gid)
            used_pred.add(eid)
            matches.append({"gold_id": gid, "event_id": eid, "similarity": text_similarity(g["action"], by_pred[eid].get("action")),
                            "time_error_sec": round(abs(g["time_sec"] - by_pred[eid]["playback_time"]), 3), "adjudicated": True})
    candidates: list[tuple[float, str, str, float, float]] = []
    for g in gold_events:
        if g["gold_id"] in used_gold:
            continue
        actors = {normalize(a) for a in g.get("actors", []) if normalize(a)}
        for p in preds:
            if p["event_id"] in used_pred:
                continue
            dt = abs(g["time_sec"] - p["playback_time"])
            if dt > tol:
                continue
            sim = text_similarity(g["action"], p.get("action"))
            if sim < min_sim:
                continue
            role_names = set().union(*(names.get(p.get(f), set()) for f in ROLE_FIELDS)) if names else set()
            bonus = 0.1 if actors and actors & role_names else 0.0
            candidates.append((min(1.0, sim + bonus) * (1 - 0.5 * dt / tol), g["gold_id"], p["event_id"], sim, dt))
    for score, gid, eid, sim, dt in sorted(candidates, key=lambda c: (-c[0], c[1], c[2])):
        if gid in used_gold or eid in used_pred:
            continue
        used_gold.add(gid)
        used_pred.add(eid)
        matches.append({"gold_id": gid, "event_id": eid, "similarity": sim, "time_error_sec": round(dt, 3), "adjudicated": False})
    unmatched_gold = [g["gold_id"] for g in gold_events if g["gold_id"] not in {m["gold_id"] for m in matches}]
    matched_ids = {m["event_id"] for m in matches}
    unmatched_pred = [p["event_id"] for p in preds if p["event_id"] not in matched_ids]
    return matches, unmatched_gold, unmatched_pred


# --------------------------------------------------------------------- metrics

def _quote_metrics(gold_events: list[dict[str, Any]], matches: list[dict[str, Any]], by_pred: dict[str, dict[str, Any]]) -> dict[str, Any]:
    matched = {m["gold_id"]: m["event_id"] for m in matches}
    items, counts = [], Counter()
    for g in gold_events:
        if not normalize(g.get("quote")):
            continue
        eid = matched.get(g["gold_id"])
        if eid is None:
            status, ratio = "missed_event", None
        else:
            pq = normalize(by_pred[eid].get("quote"))
            if not pq:
                status, ratio = "quote_missing", None
            else:
                gq = normalize(g["quote"])
                ratio = round(max(partial_ratio(gq, pq), partial_ratio(pq, gq)), 3)
                status = "correct" if ratio >= QUOTE_CORRECT else "partial" if ratio >= QUOTE_PARTIAL else "wrong"
        counts[status] += 1
        items.append({"gold_id": g["gold_id"], "event_id": eid, "status": status, "ratio": ratio})
    total = len(items)
    return {"gold_quotes": total, "correct": counts["correct"], "partial": counts["partial"], "wrong": counts["wrong"],
            "quote_missing": counts["quote_missing"], "missed_event": counts["missed_event"],
            "recall": _ratio(counts["correct"], total), "items": items}


def _character_metrics(gold: dict[str, Any], data: dict[str, Any]) -> dict[str, Any]:
    gold_chars = [{"name": c["name"], "keys": {normalize(n) for n in [c["name"], *(c.get("aliases") or [])] if normalize(n)}} for c in gold.get("characters", [])]
    doss = [{"id": c["character_id"], "name": c.get("canonical_name"), "keys": {normalize(n) for n in [c.get("canonical_name"), *(c.get("aliases") or [])] if normalize(n)}}
            for c in data.get("characters", []) if isinstance(c, dict) and c.get("character_id")]
    if not gold_chars:
        return {"gold_characters": 0, "recall": None, "split": 0, "merged": 0, "unmatched_dossier": [], "split_names": [], "merged_ids": []}
    found = split = 0
    split_names, merged_ids, missing = [], [], []
    for g in gold_chars:
        hits = [d for d in doss if d["keys"] & g["keys"]]
        found += bool(hits)
        if not hits:
            missing.append(g["name"])
        if len(hits) > 1:
            split_names.append(g["name"])
    for d in doss:
        if sum(1 for g in gold_chars if d["keys"] & g["keys"]) > 1:
            merged_ids.append(d["id"])
    unmatched = [d["id"] for d in doss if not any(d["keys"] & g["keys"] for g in gold_chars)]
    return {"gold_characters": len(gold_chars), "recall": _ratio(found, len(gold_chars)), "missing": missing, "split": len(split_names),
            "split_names": split_names, "merged": len(merged_ids), "merged_ids": merged_ids, "unmatched_dossier": unmatched}


def _causal_metrics(gold: dict[str, Any], data: dict[str, Any], matches: list[dict[str, Any]]) -> dict[str, Any]:
    pairs = {(c["from"], c["to"]): c.get("type") for c in gold.get("causal", [])}
    if not pairs:
        return {"gold_pairs": 0, "recall": None, "recall_resolvable": None, "precision_lower_bound": None}
    to_pred = {m["gold_id"]: m["event_id"] for m in matches}
    to_gold = {m["event_id"]: m["gold_id"] for m in matches}
    edges = {}
    for e in data.get("causal_edges", []):
        if isinstance(e, dict) and e.get("review_status") != "INCORRECT":
            edges[(e.get("from_event"), e.get("to_event"))] = e.get("type")
    resolvable = [(a, b) for a, b in pairs if a in to_pred and b in to_pred]
    found = [(a, b) for a, b in resolvable if (to_pred[a], to_pred[b]) in edges]
    type_ok = sum(1 for a, b in found if pairs[(a, b)] in (None, edges[(to_pred[a], to_pred[b])]))
    between = [(f, t) for (f, t) in edges if f in to_gold and t in to_gold]
    correct = [(f, t) for f, t in between if (to_gold[f], to_gold[t]) in pairs]
    return {"gold_pairs": len(pairs), "resolvable": len(resolvable), "found": len(found), "recall": _ratio(len(found), len(pairs)),
            "recall_resolvable": _ratio(len(found), len(resolvable)), "type_accuracy": _ratio(type_ok, len(found)),
            "predicted_between_matched": len(between), "precision_lower_bound": _ratio(len(correct), len(between))}


def _structure_metrics(gold: dict[str, Any], data: dict[str, Any], tol: float) -> dict[str, Any]:
    g = sorted(s["start_sec"] for s in sorted(gold.get("sequences", []), key=lambda s: s["start_sec"])[1:])
    seqs = [s for s in data.get("sequences", []) if isinstance(s, dict) and _num(s.get("start_sec")) and s.get("review_status") != "INCORRECT"]
    p = sorted(s["start_sec"] for s in sorted(seqs, key=lambda s: s["start_sec"])[1:])
    if not g:
        return {"gold_boundaries": 0, "predicted_boundaries": len(p), "mae_sec": None, "within_tolerance_rate": None}
    if not p:
        return {"gold_boundaries": len(g), "predicted_boundaries": 0, "mae_sec": None, "within_tolerance_rate": 0.0}
    errors = [min(abs(x - y) for y in p) for x in g]
    return {"gold_boundaries": len(g), "predicted_boundaries": len(p), "mae_sec": round(statistics.fmean(errors), 3),
            "within_tolerance_rate": _ratio(sum(1 for e in errors if e <= tol), len(g)), "tolerance_sec": tol,
            "count_difference": len(p) - len(g)}


def evaluate(data: dict[str, Any], gold: dict[str, Any], *, adjudication: dict[str, Any] | None = None, time_tol: float = DEFAULT_TIME_TOL,
             min_sim: float = DEFAULT_MIN_SIM, statuses: set[str] | None = None, import_ids: set[str] | None = None,
             by_import: bool = False) -> dict[str, Any]:
    errors = validate_gold(gold)
    if errors:
        raise ValueError("标准答案无效：" + "；".join(errors))
    gold_events = gold["events"]
    gold_ids = {g["gold_id"] for g in gold_events}
    adj = adjudication or {}
    if adjudication is not None:
        adj_errors = validate_adjudication(adj, gold_ids)
        if adj_errors:
            raise ValueError("裁定文件无效：" + "；".join(adj_errors))
    preds = considered_events(data, statuses, import_ids)
    by_pred = {p["event_id"]: p for p in preds}
    forced = {gid: eid for gid, eid in adj.get("matches", {}).items()}
    unknown = [e for e in forced.values() if e is not None and e not in by_pred]
    if unknown:
        raise ValueError("裁定文件引用了不在评估范围内的事件: " + ", ".join(unknown))
    wrong = set(adj.get("wrong", [])) & set(by_pred)
    matches, unmatched_gold, unmatched_pred = match_events(gold_events, preds, _character_names(data), time_tol, min_sim, forced, wrong)
    matched_pred = {m["event_id"] for m in matches}
    valid_extra = (set(adj.get("valid_extra", [])) & set(by_pred)) - matched_pred

    negatives = gold.get("negatives", [])
    negative_hits: dict[str, str] = {}
    for eid in unmatched_pred:
        for n in negatives:
            if text_similarity(n["text"], by_pred[eid].get("action")) >= NEGATIVE_MIN_SIM and (
                    "time_sec" not in n or abs(n["time_sec"] - by_pred[eid]["playback_time"]) <= time_tol):
                negative_hits[eid] = n["text"]
                break
    confirmed = (wrong | set(negative_hits)) - matched_pred - valid_extra
    matched_by_time = {m["event_id"]: by_pred[m["event_id"]] for m in matches if not m["adjudicated"]}
    duplicates: dict[str, str] = {}
    for eid in unmatched_pred:
        if eid in confirmed or eid in valid_extra:
            continue
        p = by_pred[eid]
        for mid, m in matched_by_time.items():
            if abs(p["playback_time"] - m["playback_time"]) <= time_tol and text_similarity(p.get("action"), m.get("action")) >= max(min_sim, DUPLICATE_MIN_SIM):
                duplicates[eid] = mid
                break
    unverified = [e for e in unmatched_pred if e not in confirmed and e not in valid_extra and e not in duplicates]
    supported = len(matched_pred) + len(valid_extra)
    key_total = sum(1 for g in gold_events if g.get("importance") == "key")
    key_found = sum(1 for m in matches if next(g for g in gold_events if g["gold_id"] == m["gold_id"]).get("importance") == "key")
    errors_sec = [m["time_error_sec"] for m in matches]

    events = {"gold": len(gold_events), "gold_key": key_total, "considered": len(preds), "matched": len(matches),
              "recall": _ratio(len(matches), len(gold_events)), "key_recall": _ratio(key_found, key_total),
              "precision_lower_bound": _ratio(supported, len(preds)), "valid_extra": len(valid_extra),
              "confirmed_hallucinations": len(confirmed), "hallucination_rate": _ratio(len(confirmed), len(preds)),
              "duplicates": len(duplicates), "unverified": len(unverified),
              "time_error_median_sec": round(statistics.median(errors_sec), 3) if errors_sec else None,
              "time_error_p90_sec": round(sorted(errors_sec)[int(0.9 * (len(errors_sec) - 1))], 3) if errors_sec else None}
    status_of = {p["event_id"]: p.get("review_status") or "UNREVIEWED" for p in preds}
    passed = [e for e, s in status_of.items() if s == "PASS"]
    review = {"pass": len(passed), "pass_matched": sum(1 for e in passed if e in matched_pred), "pass_confirmed_wrong": sum(1 for e in passed if e in confirmed),
              "pass_unverified": sum(1 for e in passed if e in unverified), "escape_rate": _ratio(sum(1 for e in passed if e in confirmed), len(passed)),
              "reviewer_escapes": sorted(e for e in passed if e in confirmed)}
    by_certainty: dict[str, dict[str, int]] = {}
    for p in preds:
        row = by_certainty.setdefault(p.get("certainty") or "—", {"events": 0, "matched": 0, "confirmed_wrong": 0, "unverified": 0})
        row["events"] += 1
        row["matched"] += p["event_id"] in matched_pred
        row["confirmed_wrong"] += p["event_id"] in confirmed
        row["unverified"] += p["event_id"] in unverified
    report: dict[str, Any] = {
        "episode_id": data.get("episode", {}).get("episode_id"), "gold_episode_id": gold.get("episode_id"),
        "settings": {"time_tolerance_sec": time_tol, "min_similarity": min_sim, "statuses": sorted(statuses) if statuses else "all but INCORRECT",
                     "import_ids": sorted(import_ids) if import_ids else None, "adjudication_used": adjudication is not None,
                     "boundary_tolerance_sec": BOUNDARY_TOL},
        "events": events, "quotes": _quote_metrics(gold_events, matches, by_pred), "characters": _character_metrics(gold, data),
        "causal": _causal_metrics(gold, data, matches), "structure": _structure_metrics(gold, data, BOUNDARY_TOL),
        "review": review, "by_certainty": dict(sorted(by_certainty.items())), "matches": matches,
        "unmatched_gold": [{"gold_id": g, "time_sec": next(x for x in gold_events if x["gold_id"] == g)["time_sec"],
                            "action": next(x for x in gold_events if x["gold_id"] == g)["action"],
                            "importance": next(x for x in gold_events if x["gold_id"] == g).get("importance", "normal")} for g in unmatched_gold],
        "unverified_events": [{"event_id": e, "time_sec": by_pred[e]["playback_time"], "action": by_pred[e].get("action"),
                               "review_status": status_of[e]} for e in unverified],
        "confirmed_hallucinations": [{"event_id": e, "reason": "命中已知错误陈述：" + negative_hits[e] if e in negative_hits else "人工裁定为错误",
                                      "review_status": status_of[e]} for e in sorted(confirmed)],
        "suspected_duplicates": [{"event_id": e, "duplicate_of": d} for e, d in sorted(duplicates.items())],
    }
    if by_import:
        stamped: dict[str, dict[str, int]] = {}
        for p in preds:
            row = stamped.setdefault(p.get("import_id") or "（未记录来源）", {"events": 0, "matched": 0, "confirmed_wrong": 0})
            row["events"] += 1
            row["matched"] += p["event_id"] in matched_pred
            row["confirmed_wrong"] += p["event_id"] in confirmed
        for row in stamped.values():
            row["share_of_gold_found"] = _ratio(row["matched"], len(gold_events))
        report["by_import"] = dict(sorted(stamped.items()))
        names = {r.get("import_id"): r for r in data.get("import_log", []) if isinstance(r, dict)}
        for key, row in report["by_import"].items():
            log = names.get(key)
            if log:
                row.update(model=log.get("model"), prompt_sha256=(log.get("prompt_sha256") or "")[:12] or None, tool=log.get("tool"))
    return report


def adjudication_template(report: dict[str, Any], data: dict[str, Any], gold: dict[str, Any], tol: float) -> dict[str, Any]:
    """A prefilled file for a person to settle the ambiguous cases once."""
    preds = {e["event_id"]: e for e in considered_events(data)}
    unmatched_pred = {u["event_id"] for u in report["unverified_events"]} | {d["event_id"] for d in report["suspected_duplicates"]}
    nearby: dict[str, list[dict[str, Any]]] = {}
    for g in report["unmatched_gold"]:
        near = sorted((e for e in preds.values() if e["event_id"] in unmatched_pred and abs(e["playback_time"] - g["time_sec"]) <= 2 * tol),
                      key=lambda e: abs(e["playback_time"] - g["time_sec"]))[:3]
        nearby[g["gold_id"]] = [{"event_id": e["event_id"], "time_sec": e["playback_time"], "action": e.get("action")} for e in near]
    return {"_help": "把 matches 里的 null 改成你认为对应的事件 ID（保持 null 表示确实漏了）；把确认是错的事件 ID 放进 wrong；"
                     "确认正确但标准答案没列的放进 valid_extra。以 _ 开头的键会被忽略。",
            "matches": {g["gold_id"]: None for g in report["unmatched_gold"]}, "wrong": [], "valid_extra": [],
            "_candidates_for_unmatched_gold": nearby,
            "_unverified_predicted_events": report["unverified_events"]}


# ------------------------------------------------------------------ comparison

def _get(report: dict[str, Any], path: str) -> Any:
    node: Any = report
    for key in path.split("."):
        node = node.get(key) if isinstance(node, dict) else None
    return node


def compare(before: dict[str, Any], after: dict[str, Any], tolerance: float = 0.02) -> list[dict[str, Any]]:
    rows = []
    for path, better in METRICS.items():
        a, b = _get(before, path), _get(after, path)
        if a is None or b is None:
            rows.append({"metric": path, "before": a, "after": b, "delta": None, "verdict": "n/a"})
            continue
        delta = round(b - a, 4)
        slack = 1.0 if path.endswith("_sec") else tolerance if isinstance(a, float) and a <= 1 else 0
        if abs(delta) <= slack:
            verdict = "same"
        else:
            verdict = "improved" if (delta > 0) == (better == "higher") else "regressed"
        rows.append({"metric": path, "before": a, "after": b, "delta": delta, "verdict": verdict})
    return rows


def check_thresholds(report: dict[str, Any], minimums: dict[str, float], maximums: dict[str, float]) -> list[str]:
    failures = []
    for table, op in ((minimums, "min"), (maximums, "max")):
        for key, limit in table.items():
            path = ALIASES.get(key, key)
            value = _get(report, path)
            if value is None:
                failures.append(f"{key}（{path}）没有可比较的值")
            elif (op == "min" and value < limit) or (op == "max" and value > limit):
                failures.append(f"{key}（{path}）= {value}，{'低于' if op == 'min' else '高于'}要求的 {limit}")
    return failures


# ------------------------------------------------------------------------- CLI

def gold_template(data: dict[str, Any] | None) -> dict[str, Any]:
    events: list[dict[str, Any]] = [{"gold_id": "G1", "time_sec": 60, "action": "用一句话写这一刻发生了什么（不要照抄 AI 的措辞）",
                                      "actors": ["人物名"], "quote": "（可选）这一刻的原话", "importance": "key"}]
    template = {"_help": "标准答案由人对照原片独立标注，不是对 AI 输出的修改。importance=key 表示剧情绕不开的关键事件。"
                         "negatives 记录 AI 曾经说错、或你确认从未发生的陈述，用来统计确认的幻觉。以 _ 开头的键会被忽略。",
                "gold_version": GOLD_VERSION, "episode_id": "", "duration_sec": 0, "annotator": "",
                "events": events, "characters": [{"name": "人物名", "aliases": ["别名"]}],
                "causal": [], "sequences": [{"start_sec": 0, "end_sec": 300, "title": "（可选）段落标题"}],
                "negatives": [{"text": "（可选）一条确认是错的陈述", "time_sec": 0}]}
    if data is not None:
        ep = data.get("episode", {})
        template.update(episode_id=ep.get("episode_id", ""), duration_sec=ep.get("duration_sec", 0))
    return template


def _fmt(x: Any, pct: bool = True) -> str:
    if x is None:
        return "—"
    return f"{x:.0%}" if pct and isinstance(x, float) and x <= 1 else str(x)


def render(report: dict[str, Any]) -> str:
    e, q, c, k, s, r = (report[x] for x in ("events", "quotes", "characters", "causal", "structure", "review"))
    out = [f"{report['episode_id']}（标准答案：{report['gold_episode_id'] or '未标注集号'}）：标准事件 {e['gold']} 条（关键 {e['gold_key']}），评估范围内的事件 {e['considered']} 条",
           f"事件：召回 {_fmt(e['recall'])}（关键 {_fmt(e['key_recall'])}）｜精度下限 {_fmt(e['precision_lower_bound'])}｜确认的幻觉 {e['confirmed_hallucinations']}（{_fmt(e['hallucination_rate'])}）"
           f"｜疑似重复 {e['duplicates']}｜未验证 {e['unverified']}｜时间误差中位 {_fmt(e['time_error_median_sec'], False)}s",
           f"台词：{q['gold_quotes']} 条，原样正确 {q['correct']}，部分 {q['partial']}，错 {q['wrong']}，漏记 {q['quote_missing']}，事件没找到 {q['missed_event']}（召回 {_fmt(q['recall'])}）",
           f"人物：召回 {_fmt(c['recall'])}｜一人拆成多个 {c['split']} {c.get('split_names', '')}｜多人并成一个 {c['merged']}",
           f"因果：{k['gold_pairs']} 对，召回 {_fmt(k['recall'])}（两端都匹配上的 {_fmt(k.get('recall_resolvable'))}）",
           f"结构：边界误差 MAE {_fmt(s['mae_sec'], False)}s，{BOUNDARY_TOL:g}s 内 {_fmt(s['within_tolerance_rate'])}，段落数差 {s.get('count_difference', '—')}",
           f"审核：PASS {r['pass']} 个，其中确认错误 {r['pass_confirmed_wrong']}（逃逸率 {_fmt(r['escape_rate'])}），未验证 {r['pass_unverified']}"]
    for row in report["unmatched_gold"][:10]:
        out.append(f"  漏掉 {row['gold_id']} @{row['time_sec']:g}s [{row['importance']}] {row['action']}")
    for row in report["confirmed_hallucinations"][:10]:
        out.append(f"  幻觉 {row['event_id']}（{row['review_status']}）{row['reason']}")
    if "by_import" in report:
        for key, row in report["by_import"].items():
            out.append(f"  来源 {key}：事件 {row['events']}，匹配 {row['matched']}，确认错误 {row['confirmed_wrong']}"
                       + (f"，模型 {row['model']}" if row.get("model") else "") + (f"，提示词 {row['prompt_sha256']}" if row.get("prompt_sha256") else ""))
    out.append("说明：精度只是下限——标准答案不可能穷尽，未匹配的预测是“未验证”而不是“错误”；歧义用 --emit-adjudication 裁定一次，之后复用。")
    return "\n".join(out)


def _parse_thresholds(items: list[str] | None) -> dict[str, float]:
    out = {}
    for item in items or []:
        key, _, value = item.partition("=")
        try:
            out[key.strip()] = float(value)
        except ValueError:
            raise SystemExit(f"阈值格式应为 名称=数值：{item!r}")
    return out


def main() -> None:
    p = argparse.ArgumentParser(description="用人工标准答案评估档案：召回、精度下限、幻觉、台词、人物、因果、结构、审核逃逸")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="评估一份档案")
    r.add_argument("dossier"); r.add_argument("gold")
    r.add_argument("--adjudication", help="人工裁定文件（--emit-adjudication 生成，填写后复用）")
    r.add_argument("--emit-adjudication", metavar="PATH", help="把未匹配的项写成待裁定的文件")
    r.add_argument("--time-tol", type=float, default=DEFAULT_TIME_TOL, help="事件匹配的时间容差（秒），默认 20")
    r.add_argument("--min-sim", type=float, default=DEFAULT_MIN_SIM, help="事件描述的最低相似度，默认 0.35（字面相似，不理解同义转述）")
    r.add_argument("--status", help="只评估这些审核状态，逗号分隔，例如 PASS；默认评估除 INCORRECT 外的全部")
    r.add_argument("--import-id", action="append", help="只评估由这次导入产生的事件（可重复）")
    r.add_argument("--by-import", action="store_true", help="按导入来源（模型/提示词）分别统计")
    r.add_argument("--min", action="append", metavar="名称=数值", help="低于该值则退出码 3，例如 key_recall=0.8")
    r.add_argument("--max", action="append", metavar="名称=数值", help="高于该值则退出码 3，例如 hallucination_rate=0.05")
    r.add_argument("--json", action="store_true"); r.add_argument("--out", help="把报告写成 JSON，供 compare 使用")
    t = sub.add_parser("template", help="输出标准答案模板")
    t.add_argument("--dossier", help="用档案里的集号和时长预填")
    c = sub.add_parser("compare", help="对比两次评估报告")
    c.add_argument("before"); c.add_argument("after"); c.add_argument("--json", action="store_true")
    a = p.parse_args()

    if a.cmd == "template":
        data = migrate_to_v34(load(a.dossier)) if a.dossier else None
        print(json.dumps(gold_template(data), ensure_ascii=False, indent=2))
        return
    if a.cmd == "compare":
        before, after = (json.loads(Path(x).read_text(encoding="utf-8-sig")) for x in (a.before, a.after))
        rows = compare(before, after)
        if a.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for row in rows:
                mark = {"improved": "↑", "regressed": "↓ 退步", "same": "＝", "n/a": "—"}[row["verdict"]]
                print(f"{row['metric']:<34} {str(row['before']):>8} → {str(row['after']):>8}  {mark}")
        if any(row["verdict"] == "regressed" for row in rows):
            raise SystemExit(3)
        return

    data = migrate_to_v34(load(a.dossier))
    gold = json.loads(Path(a.gold).read_text(encoding="utf-8-sig"))
    adjudication = json.loads(Path(a.adjudication).read_text(encoding="utf-8-sig")) if a.adjudication else None
    try:
        report = evaluate(data, gold, adjudication=adjudication, time_tol=a.time_tol, min_sim=a.min_sim,
                          statuses=set(a.status.split(",")) if a.status else None, import_ids=set(a.import_id) if a.import_id else None,
                          by_import=a.by_import)
    except ValueError as exc:
        raise SystemExit(str(exc))
    if a.emit_adjudication:
        Path(a.emit_adjudication).write_text(json.dumps(adjudication_template(report, data, gold, a.time_tol), ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"待裁定文件已写入：{a.emit_adjudication}", file=sys.stderr)
    if a.out:
        Path(a.out).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2) if a.json else render(report))
    failures = check_thresholds(report, _parse_thresholds(a.min), _parse_thresholds(a.max))
    for failure in failures:
        print(f"未达标：{failure}", file=sys.stderr)
    if failures:
        raise SystemExit(3)


if __name__ == "__main__":
    main()
