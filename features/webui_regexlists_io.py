"""自定义正则的独立导入导出。"""

from __future__ import annotations

import csv
import io
import json
import time
from typing import Any, Mapping, Sequence

from core import keys
from core.regex_rules import MAX_RULES_PER_LIST, RegexPatternError, compile_pattern

REGEX_IMPORT_SCHEMA = "nguard.regexlist/v1"
MAX_IMPORT_BYTES = 1_000_000
MAX_IMPORT_GROUPS = 500


def regex_rule_limit(services: Mapping[str, Any]) -> int:
    """每个规则组的规则数上限；缺省 500，可在设置高级项中调整。"""
    settings = services.get("settings") if isinstance(services, Mapping) else None
    getter = getattr(settings, "get_int", None)
    if not callable(getter):
        return MAX_RULES_PER_LIST
    try:
        return max(1, int(getter(keys.ADV_REGEX_MAX_RULES_PER_LIST, MAX_RULES_PER_LIST, minimum=1)))
    except Exception:
        return MAX_RULES_PER_LIST


def _bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() not in ("", "0", "false", "no", "off", "none", "null")


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


async def build_regex_export(
    services: Mapping[str, Any], *, fmt: str = "json", list_id: int | None = None
) -> dict[str, Any]:
    store = services.get("store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "message": "存储未就绪，无法导出"}
    kind = str(fmt or "json").strip().lower()
    if kind not in ("json", "csv"):
        kind = "json"
    defs = list(await store.list_regex_lists())
    if list_id is not None:
        defs = [d for d in defs if int(d.get("id") or 0) == int(list_id)]
        if not defs:
            return {"ready": False, "message": f"找不到规则组 id={list_id}"}
    lists: list[dict[str, Any]] = []
    for definition in defs:
        rows, total = await store.list_regex_rules(
            int(definition["id"]), offset=0, limit=500
        )
        offset = len(rows)
        while offset < int(total):
            page, _ = await store.list_regex_rules(
                int(definition["id"]), offset=offset, limit=500
            )
            if not page:
                break
            rows.extend(page)
            offset += len(page)
        lists.append({
            **{k: definition.get(k) for k in (
                "name", "enabled", "recall", "warn", "notify", "mute",
                "mute_seconds", "severity", "global_scope", "ocr_image_text", "targets",
            )},
            "rules": [
                {"pattern": str(r.get("pattern") or ""),
                 "enabled": bool(r.get("enabled")),
                 "source": str(r.get("source") or "manual")}
                for r in rows
            ],
        })
    if kind == "json":
        payload = {
            "schema": REGEX_IMPORT_SCHEMA,
            "exported_at": time.time(),
            "lists": lists,
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        mime = "application/json; charset=utf-8"
        filename = "自定义正则.json"
    else:
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow([
            "list", "pattern", "enabled", "ocr_image_text", "global_scope",
            "targets", "recall", "warn", "notify", "mute", "mute_seconds", "severity",
        ])
        for group in lists:
            common = [
                group.get("name", ""), None, None, int(bool(group.get("ocr_image_text"))),
                int(bool(group.get("global_scope"))), ",".join(group.get("targets") or []),
                int(bool(group.get("recall"))), int(bool(group.get("warn"))),
                int(bool(group.get("notify"))), int(bool(group.get("mute"))),
                _int(group.get("mute_seconds"), 600), _int(group.get("severity"), 10),
            ]
            rules = group.get("rules") or []
            if not rules:
                common[1] = ""
                common[2] = 1
                writer.writerow(common)
            for rule in rules:
                common[1] = rule.get("pattern", "")
                common[2] = int(bool(rule.get("enabled")))
                writer.writerow(common)
        text = "\ufeff" + buf.getvalue()
        mime = "text/csv; charset=utf-8"
        filename = "自定义正则.csv"
    return {
        "ready": True, "text": text, "mime": mime, "filename": filename,
        "count": len(lists), "format": kind, "message": "",
    }


def _json_records(content: str) -> list[dict[str, Any]]:
    try:
        data = json.loads(content)
    except Exception as exc:
        raise ValueError(f"JSON 解析失败：{exc}") from exc
    if not isinstance(data, Mapping) or not isinstance(data.get("lists"), list):
        raise ValueError("JSON 里缺少 lists 数组")
    records: list[dict[str, Any]] = []
    for raw in data["lists"]:
        if not isinstance(raw, Mapping):
            continue
        rules_raw = raw.get("rules") if isinstance(raw.get("rules"), list) else []
        rules = []
        for item in rules_raw:
            if isinstance(item, Mapping):
                rules.append({
                    "pattern": str(item.get("pattern") or ""),
                    "enabled": _bool(item.get("enabled"), True),
                    "source": "import",
                })
            elif isinstance(item, str):
                rules.append({"pattern": item, "enabled": True, "source": "import"})
        records.append({"fields": dict(raw), "rules": rules})
    return records


def _csv_records(content: str) -> list[dict[str, Any]]:
    rows = list(csv.DictReader(io.StringIO(content.lstrip("\ufeff"))))
    grouped: dict[str, dict[str, Any]] = {}
    for row in rows:
        name = str(row.get("list") or row.get("名称") or "导入正则").strip()
        record = grouped.get(name)
        if record is None:
            targets = [x.strip() for x in str(row.get("targets") or "").split(",") if x.strip()]
            record = {
                "fields": {
                    "name": name,
                    "enabled": True,
                    "ocr_image_text": _bool(row.get("ocr_image_text"), False),
                    "global_scope": _bool(row.get("global_scope"), True),
                    "targets": targets,
                    "recall": _bool(row.get("recall"), False),
                    "warn": _bool(row.get("warn"), False),
                    "notify": _bool(row.get("notify"), False),
                    "mute": _bool(row.get("mute"), False),
                    "mute_seconds": _int(row.get("mute_seconds"), 600),
                    "severity": _int(row.get("severity"), 10),
                },
                "rules": [],
            }
            grouped[name] = record
        pattern = str(row.get("pattern") or row.get("正则") or "")
        if pattern:
            record["rules"].append({
                "pattern": pattern,
                "enabled": _bool(row.get("enabled"), True),
                "source": "import",
            })
    return list(grouped.values())


def parse_regex_import(content: str) -> dict[str, Any]:
    raw = str(content or "")
    if not raw.strip():
        return {"ready": False, "message": "导入内容为空"}
    if len(raw.encode("utf-8", "replace")) > MAX_IMPORT_BYTES:
        return {"ready": False, "message": "导入内容超过 1 MB 上限"}
    try:
        records = _json_records(raw) if raw.lstrip().startswith("{") else _csv_records(raw)
    except ValueError as exc:
        return {"ready": False, "message": str(exc)}
    if len(records) > MAX_IMPORT_GROUPS:
        return {"ready": False, "message": f"单次最多导入 {MAX_IMPORT_GROUPS} 个规则组"}
    plans = []
    for record in records:
        fields = record["fields"]
        name = str(fields.get("name") or "").strip()
        valid = []
        invalid = []
        seen = set()
        for item in record["rules"]:
            pattern = str(item.get("pattern") or "")
            if pattern in seen:
                continue
            seen.add(pattern)
            try:
                compile_pattern(pattern)
                valid.append({**item, "pattern": pattern})
            except RegexPatternError as exc:
                invalid.append({"pattern": pattern, "error": str(exc)})
        plans.append({
            "name": name, "fields": fields, "valid": valid, "invalid": invalid,
            "error": "" if name else "规则组名称不能为空",
        })
    return {"ready": True, "plans": plans, "message": ""}


async def apply_regex_import(
    services: Mapping[str, Any], content: str
) -> dict[str, Any]:
    parsed = parse_regex_import(content)
    if not parsed.get("ready"):
        return parsed
    store = services.get("store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "message": "存储未就绪"}
    existing = {str(x.get("name") or ""): x for x in await store.list_regex_lists()}
    max_rules = regex_rule_limit(services)
    results = []
    for plan in parsed["plans"]:
        name = plan["name"]
        fields = plan["fields"]
        if not name:
            results.append({"name": name, "ok": False, "message": "名称不能为空"})
            continue
        try:
            current = existing.get(name)
            list_id = await store.upsert_regex_list(
                list_id=int(current["id"]) if current else None,
                name=name,
                enabled=_bool(fields.get("enabled"), True),
                recall=_bool(fields.get("recall"), False),
                warn=_bool(fields.get("warn"), False),
                notify=_bool(fields.get("notify"), False),
                mute=_bool(fields.get("mute"), False),
                mute_seconds=_int(fields.get("mute_seconds"), 600),
                severity=_int(fields.get("severity"), 10),
                global_scope=_bool(fields.get("global_scope"), True),
                ocr_image_text=_bool(fields.get("ocr_image_text"), False),
            )
            targets = fields.get("targets") if isinstance(fields.get("targets"), list) else []
            await store.set_regex_targets(list_id, targets)
            pairs = [(x["pattern"], bool(x.get("enabled", True))) for x in plan["valid"]]
            added, duplicate = await store.add_regex_rules(
                list_id, pairs, source="import", max_rules=max_rules
            )
            existing[name] = {"id": list_id}
            results.append({
                "name": name, "ok": True, "list_id": int(list_id),
                "added": int(added), "duplicate": int(duplicate),
                "invalid": len(plan["invalid"]), "message": "",
            })
        except Exception as exc:
            results.append({"name": name, "ok": False, "message": str(exc)})
    return {
        "ready": True, "results": results,
        "totals": {
            "ok": sum(1 for x in results if x["ok"]),
            "failed": sum(1 for x in results if not x["ok"]),
            "added": sum(int(x.get("added") or 0) for x in results),
            "invalid": sum(int(x.get("invalid") or 0) for x in results),
        },
        "message": "",
    }


__all__ = [
    "REGEX_IMPORT_SCHEMA",
    "apply_regex_import",
    "build_regex_export",
    "parse_regex_import",
    "regex_rule_limit",
]
