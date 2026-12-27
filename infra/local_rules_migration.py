"""旧全局设置正则到「自定义正则」的一次性迁移。"""

from __future__ import annotations

import json
import time
from typing import Any

from core.log import get_logger
from core.regex_rules import RegexPatternError, compile_pattern
from infra.storage_words import KV_WORDLIST_VERSION

_log = get_logger()
REGEX_SETTINGS_MIGRATION_KEY = "regex_settings_to_custom_lists_v1"
_OLD_ENABLED = "advanced.rules_regex_enabled"
_OLD_PATTERNS = "advanced.rules_regex_patterns"
_OLD_SEVERITY = "advanced.severity_regex"


def _decode(value: str) -> Any:
    try:
        return json.loads(value)
    except Exception:
        return value


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _lines(value: Any) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return [line.strip() for line in str(value or "").splitlines() if line.strip()]


def migrate_legacy_regex_settings(conn: Any) -> dict[str, Any]:
    """迁移旧三项设置；无旧行时不写标记，允许设置稍后落库后再迁。"""
    report = {"migrated": False, "list_id": 0, "valid": 0, "invalid": 0}
    if conn.execute(
        "SELECT 1 FROM kv WHERE key=?", (REGEX_SETTINGS_MIGRATION_KEY,)
    ).fetchone() is not None:
        return report
    rows = dict(conn.execute(
        "SELECT key,value FROM plugin_settings WHERE key IN (?,?,?)",
        (_OLD_ENABLED, _OLD_PATTERNS, _OLD_SEVERITY),
    ).fetchall())
    if not rows:
        return report

    enabled = _as_bool(_decode(rows.get(_OLD_ENABLED, "false")))
    patterns = _lines(_decode(rows.get(_OLD_PATTERNS, '""')))
    severity = max(0, min(10, _as_int(_decode(rows.get(_OLD_SEVERITY, "6")), 6)))
    if not patterns:
        conn.execute(
            "INSERT INTO kv(key,value) VALUES(?,'1')"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (REGEX_SETTINGS_MIGRATION_KEY,),
        )
        return report
    now = time.time()
    base = "自定义正则（迁移）"
    name = base
    suffix = 2
    while conn.execute(
        "SELECT 1 FROM regex_list_defs WHERE name=?", (name,)
    ).fetchone() is not None:
        name = f"{base} {suffix}"
        suffix += 1
    cur = conn.execute(
        "INSERT INTO regex_list_defs"
        " (name,enabled,recall,warn,notify,mute,mute_seconds,severity,"
        " global_scope,ocr_image_text,created_at,updated_at)"
        " VALUES (?,?,0,0,0,0,600,?,1,0,?,?)",
        (name, int(enabled), severity, now, now),
    )
    list_id = int(cur.lastrowid)
    valid = invalid = 0
    for pattern in dict.fromkeys(patterns):
        try:
            compile_pattern(pattern)
            ok = True
        except RegexPatternError:
            ok = False
        conn.execute(
            "INSERT OR IGNORE INTO regex_rules"
            " (list_id,pattern,enabled,source,created_at,updated_at)"
            " VALUES (?,?,?,?,?,?)",
            (
                list_id, pattern, int(ok), "migrate" if ok else "migrate_invalid",
                now, now,
            ),
        )
        if ok:
            valid += 1
        else:
            invalid += 1
    conn.execute(
        "INSERT INTO kv(key,value) VALUES(?,'1')"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (REGEX_SETTINGS_MIGRATION_KEY,),
    )
    conn.execute(
        "INSERT INTO kv(key,value) VALUES(?, '1')"
        " ON CONFLICT(key) DO UPDATE SET value=CAST(CAST(value AS INTEGER)+1 AS TEXT)",
        (KV_WORDLIST_VERSION,),
    )
    report.update({
        "migrated": True, "list_id": list_id, "valid": valid, "invalid": invalid,
    })
    _log.info(
        "[N-Guard] 旧正则设置已迁入自定义正则：规则组=%s 有效=%d 无效停用=%d",
        name, valid, invalid,
    )
    return report


__all__ = ["REGEX_SETTINGS_MIGRATION_KEY", "migrate_legacy_regex_settings"]
