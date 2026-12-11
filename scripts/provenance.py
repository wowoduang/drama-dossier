#!/usr/bin/env python3
"""Import provenance: which answer, prompt and model produced which objects.

Every AI answer that is imported into a dossier gets one `import_log` row (tool,
kind, answer/prompt file hashes, the model the user says produced it, counts) and
every object that import created is stamped with its `import_id`. That makes runs
comparable (same prompt hash, different model), results reproducible, and a
repeated import of the very same answer detectable *before* it duplicates events.

Nothing here guesses: `model` is whatever the user passes, never inferred.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

LOG_FIELDS = {"import_id", "imported_at", "tool", "kind", "answer_file", "answer_sha256", "prompt_file", "prompt_sha256",
              "model", "params", "counts", "note"}
STAMPED = {"ai_visual_review": ("evidence", "events"), "interpretation": ("sequences", "audience_curve")}
OBJECT_ID_FIELDS = {"evidence": "evidence_id", "events": "event_id", "sequences": "sequence_id", "audience_curve": "curve_point_id"}
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _ids(data: dict[str, Any], collections: tuple[str, ...]) -> dict[str, set[str]]:
    return {c: {r[OBJECT_ID_FIELDS[c]] for r in data.get(c, []) if isinstance(r, dict) and isinstance(r.get(OBJECT_ID_FIELDS[c]), str)}
            for c in collections}


def find_duplicate(data: dict[str, Any], kind: str, answer_sha256: str) -> dict[str, Any] | None:
    for row in data.get("import_log", []):
        if isinstance(row, dict) and row.get("kind") == kind and row.get("answer_sha256") == answer_sha256:
            return row
    return None


def begin(data: dict[str, Any], kind: str, answer_path: str | Path, prompt_path: str | Path | None = None,
          allow_duplicate: bool = False) -> dict[str, Any]:
    """Call before importing. Refuses an answer that was already imported into this dossier."""
    if kind not in STAMPED:
        raise ValueError(f"未知导入类型 {kind!r}；可选：{', '.join(STAMPED)}")
    sha = file_sha256(answer_path)
    previous = find_duplicate(data, kind, sha)
    if previous and not allow_duplicate:
        raise ValueError(f"这份回答（{Path(answer_path).name}）已在 {previous.get('imported_at')} 导入过（{previous.get('import_id')}）；"
                         "再次导入会产生重复对象。确需重复导入请加 --allow-duplicate")
    return {"kind": kind, "answer_file": Path(answer_path).name, "answer_sha256": sha,
            "prompt_file": Path(prompt_path).name if prompt_path else None,
            "prompt_sha256": file_sha256(prompt_path) if prompt_path else None,
            "before": _ids(data, STAMPED[kind]), "duplicate_of": previous.get("import_id") if previous else None}


def finish(data: dict[str, Any], state: dict[str, Any], *, tool: str, model: str | None = None, params: dict[str, Any] | None = None,
           counts: dict[str, int] | None = None, note: str = "", now: datetime | None = None) -> str:
    """Call after a successful import: append the log row and stamp the objects this import created."""
    moment = now or datetime.now(timezone.utc)
    import_id = "IMP_" + hashlib.sha256((state["answer_sha256"] + str(moment.timestamp())).encode()).hexdigest()[:10]
    row = {"import_id": import_id, "imported_at": moment.isoformat(timespec="seconds"),
           "tool": tool, "kind": state["kind"], "answer_file": state["answer_file"], "answer_sha256": state["answer_sha256"],
           "prompt_file": state["prompt_file"], "prompt_sha256": state["prompt_sha256"], "model": model or None,
           "params": params or {}, "counts": {k: int(v) for k, v in (counts or {}).items()}, "note": note}
    if state.get("duplicate_of"):
        row["note"] = (row["note"] + "；" if row["note"] else "") + f"重复导入（此前为 {state['duplicate_of']}）"
    data.setdefault("import_log", []).append(row)
    for collection, before in state["before"].items():
        id_field = OBJECT_ID_FIELDS[collection]
        for obj in data.get(collection, []):
            if isinstance(obj, dict) and isinstance(obj.get(id_field), str) and obj[id_field] not in before and "import_id" not in obj:
                obj["import_id"] = import_id
    return import_id


def validation_errors(data: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    rows = data.get("import_log", [])
    if not isinstance(rows, list):
        return ["import_log 必须为数组"]
    known: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            errors.append("import_log 记录必须为对象")
            continue
        label = str(row.get("import_id", "import_log"))
        if not isinstance(row.get("import_id"), str) or not row["import_id"]:
            errors.append("import_log: import_id 不能为空")
        known.add(label)
        unknown = set(row) - LOG_FIELDS
        if unknown:
            errors.append(f"{label}: 未知字段: " + ", ".join(sorted(str(x) for x in unknown)))
        try:
            datetime.fromisoformat(str(row.get("imported_at")))
        except ValueError:
            errors.append(f"{label}: imported_at 不是有效时间")
        for field in ("tool", "kind"):
            if not isinstance(row.get(field), str) or not row[field].strip():
                errors.append(f"{label}: {field} 不能为空")
        if not isinstance(row.get("answer_sha256"), str) or not _HEX64.match(row["answer_sha256"]):
            errors.append(f"{label}: answer_sha256 必须是 64 位十六进制")
        if row.get("prompt_sha256") is not None and (not isinstance(row["prompt_sha256"], str) or not _HEX64.match(row["prompt_sha256"])):
            errors.append(f"{label}: prompt_sha256 必须是 64 位十六进制或为空")
        if row.get("model") is not None and not isinstance(row["model"], str):
            errors.append(f"{label}: model 必须是字符串")
        counts = row.get("counts", {})
        if not isinstance(counts, dict) or any(not isinstance(k, str) or type(v) is not int or v < 0 for k, v in counts.items()):
            errors.append(f"{label}: counts 必须是 名称→非负整数 的对象")
        if "params" in row and not isinstance(row["params"], dict):
            errors.append(f"{label}: params 必须是对象")
    for collection, id_field in OBJECT_ID_FIELDS.items():
        for obj in data.get(collection, []):
            if isinstance(obj, dict) and obj.get("import_id") is not None and obj["import_id"] not in known:
                errors.append(f"{obj.get(id_field)}: import_id {obj['import_id']!r} 不在 import_log 中")
    return errors


def summarize(data: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per import with how many objects still carry its stamp."""
    out = []
    for row in data.get("import_log", []):
        if not isinstance(row, dict):
            continue
        stamped = {c: sum(1 for o in data.get(c, []) if isinstance(o, dict) and o.get("import_id") == row.get("import_id")) for c in OBJECT_ID_FIELDS}
        out.append({**row, "objects": {c: n for c, n in stamped.items() if n}})
    return out


def main() -> None:
    p = argparse.ArgumentParser(description="列出档案的导入来源记录（模型、提示词、回答哈希、产生的对象）")
    p.add_argument("dossier")
    p.add_argument("--json", action="store_true")
    a = p.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from dossier_v3 import load
    rows = summarize(load(a.dossier))
    if a.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    if not rows:
        print("没有导入记录（此前的导入没有记录来源）。")
    for r in rows:
        print(f"{r['import_id']}  {r['imported_at']}  {r['kind']}  {r['tool']}  模型={r.get('model') or '未记录'}")
        print(f"    回答 {r['answer_file']} sha256:{r['answer_sha256'][:12]}  提示词 {r.get('prompt_file') or '未记录'}"
              + (f" sha256:{r['prompt_sha256'][:12]}" if r.get("prompt_sha256") else ""))
        print(f"    计数 {r['counts']}  现存对象 {r['objects']}" + (f"  备注 {r['note']}" if r.get("note") else ""))


if __name__ == "__main__":
    main()
