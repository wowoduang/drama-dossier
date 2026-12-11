#!/usr/bin/env python3
"""Quote grounding: do the quotes recorded in a dossier really occur in the text track?

AI-written events carry a `quote`. Nothing else in the pipeline checks that the
words were ever said (or shown) near the claimed time, so an invented or
mistimed quote looks exactly like a real one. This reads the timed
subtitle/ASR/OCR lines and reports, for every recorded quote:

  GROUNDED   the quote occurs verbatim in the text near the claimed time
  FUZZY      a close but not exact match (OCR/ASR error, or a paraphrase)
  MISTIMED   not near the claimed time, but found elsewhere in the track
  NOT_FOUND  nowhere in the text track (or only a weak match)
  NO_TRACK   there is no text track to check against
  TOO_SHORT  too short to check meaningfully

It never edits the dossier, and NOT_FOUND is a lead, not a verdict: a quote can
be real yet absent from the text track (spoken without subtitles, or text shown
on screen that was not transcribed). Quotes already marked PASS that cannot be
grounded are listed first, because a human signed those off.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import sys
from pathlib import Path
from typing import Any, Sequence

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dialogue_density import speech_rows  # noqa: E402

DEFAULT_WINDOW_SEC = 8.0      # ASR/subtitle timing drifts; allow this much either side of the claimed time
FUZZY_MIN = 0.80
MISTIMED_MIN = 0.90
MIN_QUOTE_CHARS = 2
QUOTE_COLLECTIONS = ("events", "character_states")
SEVERITY = {"NOT_FOUND": 0, "MISTIMED": 1, "FUZZY": 2, "TOO_SHORT": 3, "NO_TRACK": 4, "GROUNDED": 5}
_STRIP = re.compile(r"[\W_]+", re.UNICODE)


def normalize(text: Any) -> str:
    """Keep letters, digits and CJK; drop punctuation, spaces and case."""
    return _STRIP.sub("", str(text or "")).casefold()


def partial_ratio(quote: str, text: str) -> float:
    """Best similarity of `quote` against any substring of `text` of about the same length."""
    if not quote or not text:
        return 0.0
    if quote in text:
        return 1.0
    n = len(quote)
    if len(text) <= n:
        return difflib.SequenceMatcher(None, quote, text, autojunk=False).ratio()
    best = 0.0
    for width in sorted({max(1, n - 1), n, n + 1}):
        for i in range(0, len(text) - width + 1):
            matcher = difflib.SequenceMatcher(None, quote, text[i:i + width], autojunk=False)
            if matcher.real_quick_ratio() <= best or matcher.quick_ratio() <= best:
                continue
            best = max(best, matcher.ratio())
            if best >= 1.0:
                return 1.0
    return best


def _prefilter(quote: str, text: str) -> bool:
    """Cheap test so whole-track searches skip lines that cannot match."""
    chars = set(quote)
    return len(chars & set(text)) >= 0.5 * len(chars)


def ground_quote(quote: str, rows: Sequence[dict[str, Any]], time_sec: float, window: float = DEFAULT_WINDOW_SEC,
                 fuzzy_min: float = FUZZY_MIN) -> dict[str, Any]:
    q = normalize(quote)
    if len(q) < MIN_QUOTE_CHARS:
        return {"status": "TOO_SHORT", "score": None}
    if not rows:
        return {"status": "NO_TRACK", "score": None}
    prepared = [(r, normalize(r["text"])) for r in rows]
    near = [(r, t) for r, t in prepared if t and r["end_sec"] >= time_sec - window and r["start_sec"] <= time_sec + window]
    best, best_row = 0.0, None
    for row, text in near:
        score = partial_ratio(q, text)
        if score > best:
            best, best_row = score, row
    joined = "".join(t for _, t in near)  # a quote can run across two neighbouring lines
    if joined and best < 1.0:
        score = partial_ratio(q, joined)
        if score > best:
            best, best_row = score, None
    if best >= 1.0:
        return _found("GROUNDED", best, best_row, time_sec)
    if best >= fuzzy_min:
        return _found("FUZZY", best, best_row, time_sec)
    far_best, far_row = 0.0, None
    near_ids = {id(r) for r, _ in near}
    for row, text in prepared:
        if id(row) in near_ids or not _prefilter(q, text):
            continue
        score = partial_ratio(q, text)
        if score > far_best:
            far_best, far_row = score, row
    if far_best >= MISTIMED_MIN and far_row is not None:
        return _found("MISTIMED", far_best, far_row, time_sec)
    return {"status": "NOT_FOUND", "score": round(max(best, far_best), 3)}


def _found(status: str, score: float, row: dict[str, Any] | None, time_sec: float) -> dict[str, Any]:
    out: dict[str, Any] = {"status": status, "score": round(score, 3)}
    if row is not None:
        out.update(matched_text=row["text"], matched_start=row["start_sec"], matched_end=row["end_sec"],
                   delta_sec=round(row["start_sec"] - time_sec, 3))
    return out


def check_dossier(data: dict[str, Any], rows: Sequence[dict[str, Any]], window: float = DEFAULT_WINDOW_SEC,
                  fuzzy_min: float = FUZZY_MIN) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for collection in QUOTE_COLLECTIONS:
        id_field = {"events": "event_id", "character_states": "state_id"}[collection]
        for obj in data.get(collection, []):
            if not isinstance(obj, dict) or obj.get("review_status") == "INCORRECT":
                continue
            quote = obj.get("quote")
            if not isinstance(quote, str) or not quote.strip():
                continue
            t = obj.get("playback_time")
            if not isinstance(t, (int, float)):
                continue
            result = ground_quote(quote, rows, float(t), window, fuzzy_min)
            items.append({"collection": collection, "object_id": obj.get(id_field), "time_sec": float(t), "quote": quote,
                          "review_status": obj.get("review_status", "UNREVIEWED"), **result,
                          "reviewed_pass_ungrounded": obj.get("review_status") == "PASS" and result["status"] in ("NOT_FOUND", "MISTIMED")})
    counts: dict[str, int] = {}
    for item in items:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    issues = sorted((i for i in items if i["status"] != "GROUNDED"),
                    key=lambda i: (not i["reviewed_pass_ungrounded"], SEVERITY[i["status"]], i["time_sec"]))
    return {"episode_id": data.get("episode", {}).get("episode_id"), "window_sec": window, "track_lines": len(rows),
            "checked": len(items), "counts": counts, "issues": issues, "items": items}


def load_rows(scan: str | None, subtitle: str | None) -> list[dict[str, Any]]:
    if scan:
        return speech_rows(json.loads(Path(scan).read_text(encoding="utf-8-sig")).get("cues"))
    from multimodal_scan import load_subtitles
    return [{"start_sec": r["start_sec"], "end_sec": r["end_sec"], "text": r["text"]} for r in load_subtitles(Path(subtitle))]


def main() -> None:
    p = argparse.ArgumentParser(description="核对档案里记录的台词原句是否真的出现在字幕/转录/OCR 文本中（只报告，不改档案）")
    p.add_argument("dossier")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--scan", help="multimodal_scan.py 生成的 JSON（取其中的字幕/转录线索）")
    src.add_argument("--subtitle", help="SRT/VTT 或 JSON 字幕文件（含 subtitle_ocr.py 的输出）")
    p.add_argument("--window", type=float, default=DEFAULT_WINDOW_SEC, help="允许的时间偏差（秒），默认 8")
    p.add_argument("--fuzzy", type=float, default=FUZZY_MIN, help="近似匹配阈值，默认 0.8")
    p.add_argument("--all", action="store_true", help="文本输出里也列出已落地的条目")
    p.add_argument("--json", action="store_true")
    p.add_argument("--strict", action="store_true", help="存在 NOT_FOUND 或 MISTIMED 时以退出码 2 结束")
    a = p.parse_args()
    data = json.loads(Path(a.dossier).read_text(encoding="utf-8-sig"))
    rows = load_rows(a.scan, a.subtitle)
    report = check_dossier(data, rows, a.window, a.fuzzy)
    if a.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"{report['episode_id']}：字幕/转录 {report['track_lines']} 行，核对 {report['checked']} 条台词：" +
              ("，".join(f"{k} {v}" for k, v in sorted(report["counts"].items(), key=lambda kv: SEVERITY[kv[0]])) or "无"))
        for i in (report["items"] if a.all else report["issues"]):
            flag = "  ⚠ 已 PASS" if i["reviewed_pass_ungrounded"] else ""
            extra = f" → 字幕里是“{i['matched_text']}”（{i['matched_start']:.1f}s，偏差 {i['delta_sec']:+.1f}s）" if i.get("matched_text") else ""
            print(f"- {i['status']:<9} {i['collection']}/{i['object_id']} @{i['time_sec']:.1f}s “{i['quote']}”{extra}{flag}")
        print("说明：NOT_FOUND 不等于一定错——台词可能没有字幕、或是画面文字；请回看原片核实后再改审核状态。")
    if a.strict and any(i["status"] in ("NOT_FOUND", "MISTIMED") for i in report["issues"]):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
