"""系统内置规则的配置存储。

规则代码不在数据库中。数据库仅保存用户对每条内置规则的启用状态、范围、
动作、严重度和禁言时长，插件升级时不会覆盖这些值。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Iterable, Mapping

from core.builtin_rules import builtin_rule_specs, default_builtin_config
from core.log import get_logger
from infra.storage_words import KV_WORDLIST_VERSION

_log = get_logger()
BUILTIN_MIGRATION_KEY = "builtin_idcard_from_wordlist_v1"


def ensure_builtin_configs(conn: Any) -> int:
    """幂等补齐当前代码注册的内置规则配置，不覆盖用户值。"""
    now = time.time()
    inserted = 0
    for spec in builtin_rule_specs():
        cfg = default_builtin_config(spec)
        cursor = conn.execute(
            "INSERT OR IGNORE INTO builtin_rule_configs"
            " (rule_key,enabled,recall,warn,notify,mute,mute_seconds,severity,"
            " global_scope,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                spec.key,
                int(cfg["enabled"]),
                int(cfg["recall"]),
                int(cfg["warn"]),
                int(cfg["notify"]),
                int(cfg["mute"]),
                int(cfg["mute_seconds"]),
                int(cfg["severity"]),
                int(cfg["global_scope"]),
                now,
                now,
            ),
        )
        inserted += max(0, int(cursor.rowcount or 0))
    return inserted


def migrate_builtin_rules_from_wordlist(conn: Any) -> bool:
    """把早期放在文字词表中的身份证配置迁入内置规则表。

    旧记录只迁移一次。写入成功后删除旧文字词表记录，运行时不再存在两份配置。
    """
    marker = conn.execute(
        "SELECT 1 FROM kv WHERE key=?", (BUILTIN_MIGRATION_KEY,)
    ).fetchone()
    if marker is not None:
        return False
    row = conn.execute(
        "SELECT id,enabled,recall,warn,notify,mute,mute_seconds,severity,global_scope"
        " FROM word_list_defs WHERE detector_type='id_card_18' LIMIT 1"
    ).fetchone()
    if row is None:
        return False
    list_id, enabled, recall, warn, notify, mute, mute_seconds, severity, global_scope = row
    now = time.time()
    existing = conn.execute(
        "SELECT 1 FROM builtin_rule_configs WHERE rule_key='id_card_18'"
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO builtin_rule_configs"
            " (rule_key,enabled,recall,warn,notify,mute,mute_seconds,severity,"
            " global_scope,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                "id_card_18", int(enabled), int(recall), int(warn), int(notify),
                int(mute), max(0, int(mute_seconds)), max(0, min(10, int(severity))),
                int(global_scope), now, now,
            ),
        )
    conn.execute(
        "INSERT OR IGNORE INTO builtin_rule_targets(rule_key,group_ref)"
        " SELECT 'id_card_18',group_ref FROM word_list_targets WHERE list_id=?",
        (int(list_id),),
    )
    conn.execute("DELETE FROM word_list_targets WHERE list_id=?", (int(list_id),))
    conn.execute("DELETE FROM word_list_entries WHERE list_id=?", (int(list_id),))
    conn.execute(
        "DELETE FROM word_list_defs WHERE id=? AND detector_type='id_card_18'",
        (int(list_id),),
    )
    conn.execute(
        "INSERT INTO kv(key,value) VALUES(?,'1')"
        " ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (BUILTIN_MIGRATION_KEY,),
    )
    return True


class BuiltinRuleMixin:
    """``builtin_rule_configs`` / ``builtin_rule_targets`` 的异步读写。"""

    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 宿主覆盖
        raise NotImplementedError

    def _bump_kv(self, conn: Any, key: str) -> None:  # pragma: no cover - 宿主覆盖
        raise NotImplementedError

    async def ensure_builtin_rule_configs(self) -> int:
        if not self.ready:
            return 0
        try:
            def work() -> int:
                with self._lock:
                    count = ensure_builtin_configs(self._conn)
                    self._conn.commit()
                    return count
            return await asyncio.to_thread(work)
        except Exception as exc:
            _log.warning("[N-Guard] 初始化内置规则配置失败：%s", type(exc).__name__)
            return 0

    def _builtin_rows(self) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT rule_key,enabled,recall,warn,notify,mute,mute_seconds,severity,"
            "global_scope,created_at,updated_at FROM builtin_rule_configs ORDER BY rule_key"
        ).fetchall()
        targets: dict[str, list[str]] = {}
        for key, group_ref in self._conn.execute(
            "SELECT rule_key,group_ref FROM builtin_rule_targets ORDER BY group_ref"
        ).fetchall():
            targets.setdefault(str(key), []).append(str(group_ref))
        return [
            {
                "rule_key": str(r[0]), "enabled": bool(r[1]), "recall": bool(r[2]),
                "warn": bool(r[3]), "notify": bool(r[4]), "mute": bool(r[5]),
                "mute_seconds": int(r[6] or 0), "severity": int(r[7] or 0),
                "global_scope": bool(r[8]), "created_at": float(r[9] or 0),
                "updated_at": float(r[10] or 0), "targets": targets.get(str(r[0]), []),
            }
            for r in rows
        ]

    async def list_builtin_configs(self) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._list_builtin_configs)
        except Exception as exc:
            _log.warning("[N-Guard] 读取内置规则配置失败：%s", type(exc).__name__)
            return []

    def _list_builtin_configs(self) -> list[dict[str, Any]]:
        with self._lock:
            return self._builtin_rows()

    async def get_builtin_config(self, rule_key: str) -> dict[str, Any] | None:
        if not self.ready:
            return None
        try:
            def work() -> dict[str, Any] | None:
                with self._lock:
                    return next(
                        (r for r in self._builtin_rows() if r["rule_key"] == str(rule_key)),
                        None,
                    )
            return await asyncio.to_thread(work)
        except Exception as exc:
            _log.warning("[N-Guard] 读取内置规则配置失败：%s", type(exc).__name__)
            return None

    def _builtin_defs_for_group(self, group_ref: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT c.rule_key,c.enabled,c.recall,c.warn,c.notify,c.mute,"
            "c.mute_seconds,c.severity,c.global_scope"
            " FROM builtin_rule_configs c WHERE c.enabled=1 AND"
            " (c.global_scope=1 OR EXISTS (SELECT 1 FROM builtin_rule_targets t"
            " WHERE t.rule_key=c.rule_key AND t.group_ref=?)) ORDER BY c.rule_key",
            (str(group_ref),),
        ).fetchall()
        return [
            {
                "rule_key": str(r[0]), "enabled": bool(r[1]), "recall": bool(r[2]),
                "warn": bool(r[3]), "notify": bool(r[4]), "mute": bool(r[5]),
                "mute_seconds": int(r[6] or 0), "severity": int(r[7] or 0),
                "global_scope": bool(r[8]),
            }
            for r in rows
        ]

    async def builtin_configs_for_group(self, group_ref: str) -> list[dict[str, Any]]:
        if not self.ready or not str(group_ref or "").strip():
            return []
        try:
            return await asyncio.to_thread(self._builtin_defs_for_group, str(group_ref))
        except Exception as exc:
            _log.warning("[N-Guard] 读取群生效内置规则失败：%s", type(exc).__name__)
            return []

    async def save_builtin_config(
        self,
        rule_key: str,
        *,
        enabled: bool,
        recall: bool,
        warn: bool,
        notify: bool,
        mute: bool,
        mute_seconds: int,
        severity: int,
        global_scope: bool,
        targets: Iterable[str],
    ) -> bool:
        if not self.ready:
            return False
        refs = sorted({str(x).strip() for x in targets if str(x).strip()})

        def work() -> bool:
            with self._lock:
                if self._conn.execute(
                    "SELECT 1 FROM builtin_rule_configs WHERE rule_key=?", (str(rule_key),)
                ).fetchone() is None:
                    raise ValueError("内置规则不存在")
                now = time.time()
                self._conn.execute(
                    "UPDATE builtin_rule_configs SET enabled=?,recall=?,warn=?,notify=?,"
                    "mute=?,mute_seconds=?,severity=?,global_scope=?,updated_at=?"
                    " WHERE rule_key=?",
                    (
                        int(bool(enabled)), int(bool(recall)), int(bool(warn)),
                        int(bool(notify)), int(bool(mute)), max(0, int(mute_seconds)),
                        max(0, min(10, int(severity))), int(bool(global_scope)), now,
                        str(rule_key),
                    ),
                )
                self._conn.execute(
                    "DELETE FROM builtin_rule_targets WHERE rule_key=?", (str(rule_key),)
                )
                self._conn.executemany(
                    "INSERT OR IGNORE INTO builtin_rule_targets(rule_key,group_ref)"
                    " VALUES (?,?)",
                    [(str(rule_key), ref) for ref in ([] if global_scope else refs)],
                )
                self._bump_kv(self._conn, KV_WORDLIST_VERSION)
                self._conn.commit()
            return True

        try:
            return await asyncio.to_thread(work)
        except ValueError:
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 保存内置规则配置失败：%s", type(exc).__name__)
            return False


__all__ = [
    "BUILTIN_MIGRATION_KEY",
    "BuiltinRuleMixin",
    "ensure_builtin_configs",
    "migrate_builtin_rules_from_wordlist",
]
