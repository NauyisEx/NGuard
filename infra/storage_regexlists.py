"""「自定义正则」规则组、群体范围和规则持久化。

该模块与文字词表完全分离。规则组使用自己的表，单条正则拥有稳定 ID，可原位
修改并保留创建时间。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Iterable, Mapping, Sequence

from core.log import get_logger
from core.regex_rules import MAX_RULES_PER_LIST, compile_pattern
from infra.storage_words import KV_WORDLIST_VERSION

_log = get_logger()
MAX_REGEX_RULES = MAX_RULES_PER_LIST

_DEF_COLS = (
    "d.id,d.name,d.enabled,d.recall,d.warn,d.notify,d.mute,d.mute_seconds,"
    "d.severity,d.global_scope,d.ocr_image_text,d.created_at,d.updated_at"
)


def _def_row(row: Sequence[Any], targets: list[str], count: int) -> dict[str, Any]:
    return {
        "id": int(row[0]), "name": str(row[1] or ""), "enabled": bool(row[2]),
        "recall": bool(row[3]), "warn": bool(row[4]), "notify": bool(row[5]),
        "mute": bool(row[6]), "mute_seconds": int(row[7] or 0),
        "severity": int(row[8] or 0), "global_scope": bool(row[9]),
        "ocr_image_text": bool(row[10]), "created_at": float(row[11] or 0),
        "updated_at": float(row[12] or 0), "targets": list(targets),
        "rule_count": int(count), "detector_type": "regex", "hit_type": "regex",
        "hit_key": f"regex:{int(row[0])}",
    }


class RegexListMixin:
    """``regex_list_*`` 与 ``regex_rules`` 的异步读写。"""

    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover
        raise NotImplementedError

    def _bump_kv(self, conn: Any, key: str) -> None:  # pragma: no cover
        raise NotImplementedError

    async def list_regex_lists(self) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._query_regex_defs, "", ())
        except Exception as exc:
            _log.warning("[N-Guard] 读取自定义正则失败：%s", type(exc).__name__)
            return []

    async def get_regex_list(self, list_id: int) -> dict[str, Any] | None:
        if not self.ready:
            return None
        try:
            rows = await asyncio.to_thread(
                self._query_regex_defs, "WHERE d.id=?", (int(list_id),)
            )
            return rows[0] if rows else None
        except Exception as exc:
            _log.warning("[N-Guard] 读取正则规则组失败：%s", type(exc).__name__)
            return None

    async def regex_lists_for_group(self, group_ref: str) -> list[dict[str, Any]]:
        group = str(group_ref or "").strip()
        if not self.ready or not group:
            return []
        try:
            return await asyncio.to_thread(
                self._query_regex_defs,
                "WHERE d.enabled=1 AND (d.global_scope=1 OR EXISTS ("
                " SELECT 1 FROM regex_list_targets t"
                " WHERE t.list_id=d.id AND t.group_ref=?)) ORDER BY d.id",
                (group,),
            )
        except Exception as exc:
            _log.warning("[N-Guard] 读取群生效自定义正则失败：%s", type(exc).__name__)
            return []

    def _query_regex_defs(self, where: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            f"SELECT {_DEF_COLS} FROM regex_list_defs d {where}", params
        ).fetchall()
        targets: dict[int, list[str]] = {}
        for lid, gref in self._conn.execute(
            "SELECT list_id,group_ref FROM regex_list_targets ORDER BY group_ref"
        ).fetchall():
            targets.setdefault(int(lid), []).append(str(gref))
        counts = {
            int(lid): int(cnt)
            for lid, cnt in self._conn.execute(
                "SELECT list_id,COUNT(*) FROM regex_rules GROUP BY list_id"
            ).fetchall()
        }
        return [
            _def_row(r, targets.get(int(r[0]), []), counts.get(int(r[0]), 0))
            for r in rows
        ]

    async def upsert_regex_list(
        self,
        *,
        list_id: int | None = None,
        name: str,
        enabled: bool = True,
        recall: bool = False,
        warn: bool = False,
        notify: bool = False,
        mute: bool = False,
        mute_seconds: int = 600,
        severity: int = 10,
        global_scope: bool = True,
        ocr_image_text: bool = False,
    ) -> int:
        if not self.ready:
            raise RuntimeError("存储未就绪")
        clean = str(name or "").strip()
        if not clean:
            raise ValueError("规则组名称不能为空")
        if len(clean) > 120:
            raise ValueError("规则组名称不能超过 120 字符")
        try:
            return await asyncio.to_thread(
                self._upsert_regex_list, list_id, clean, bool(enabled), bool(recall),
                bool(warn), bool(notify), bool(mute), max(0, int(mute_seconds)),
                max(0, min(10, int(severity))), bool(global_scope), bool(ocr_image_text),
            )
        except ValueError:
            raise

    def _upsert_regex_list(
        self, list_id: int | None, name: str, enabled: bool, recall: bool,
        warn: bool, notify: bool, mute: bool, mute_seconds: int, severity: int,
        global_scope: bool, ocr_image_text: bool,
    ) -> int:
        now = time.time()
        with self._lock:
            if list_id is None:
                clash = self._conn.execute(
                    "SELECT 1 FROM regex_list_defs WHERE name=?", (name,)
                ).fetchone()
                if clash is not None:
                    raise ValueError(f"规则组名称已存在：{name}")
                cur = self._conn.execute(
                    "INSERT INTO regex_list_defs"
                    " (name,enabled,recall,warn,notify,mute,mute_seconds,severity,"
                    " global_scope,ocr_image_text,created_at,updated_at)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        name, int(enabled), int(recall), int(warn), int(notify),
                        int(mute), mute_seconds, severity, int(global_scope),
                        int(ocr_image_text), now, now,
                    ),
                )
                new_id = int(cur.lastrowid)
            else:
                row = self._conn.execute(
                    "SELECT id FROM regex_list_defs WHERE id=?", (int(list_id),)
                ).fetchone()
                if row is None:
                    raise ValueError(f"规则组不存在：{list_id}")
                clash = self._conn.execute(
                    "SELECT id FROM regex_list_defs WHERE name=? AND id<>?",
                    (name, int(list_id)),
                ).fetchone()
                if clash is not None:
                    raise ValueError(f"规则组名称已存在：{name}")
                self._conn.execute(
                    "UPDATE regex_list_defs SET name=?,enabled=?,recall=?,warn=?,"
                    "notify=?,mute=?,mute_seconds=?,severity=?,global_scope=?,"
                    "ocr_image_text=?,updated_at=? WHERE id=?",
                    (
                        name, int(enabled), int(recall), int(warn), int(notify),
                        int(mute), mute_seconds, severity, int(global_scope),
                        int(ocr_image_text), now, int(list_id),
                    ),
                )
                new_id = int(list_id)
            self._bump_kv(self._conn, KV_WORDLIST_VERSION)
            self._conn.commit()
        return new_id

    async def delete_regex_list(self, list_id: int) -> int:
        if not self.ready:
            return 0

        def work() -> int:
            with self._lock:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM regex_rules WHERE list_id=?", (int(list_id),)
                ).fetchone()
                count = int(row[0] or 0) if row else 0
                self._conn.execute("DELETE FROM regex_rules WHERE list_id=?", (int(list_id),))
                self._conn.execute(
                    "DELETE FROM regex_list_targets WHERE list_id=?", (int(list_id),)
                )
                self._conn.execute(
                    "DELETE FROM regex_list_defs WHERE id=?", (int(list_id),)
                )
                self._bump_kv(self._conn, KV_WORDLIST_VERSION)
                self._conn.commit()
                return count
        return await asyncio.to_thread(work)

    async def set_regex_targets(self, list_id: int, refs: Iterable[str]) -> None:
        if not self.ready:
            return
        clean = sorted({str(x).strip() for x in refs if str(x).strip()})

        def work() -> None:
            with self._lock:
                self._conn.execute(
                    "DELETE FROM regex_list_targets WHERE list_id=?", (int(list_id),)
                )
                self._conn.executemany(
                    "INSERT OR IGNORE INTO regex_list_targets(list_id,group_ref) VALUES (?,?)",
                    [(int(list_id), ref) for ref in clean],
                )
                self._bump_kv(self._conn, KV_WORDLIST_VERSION)
                self._conn.commit()
        await asyncio.to_thread(work)

    async def list_regex_rules(
        self, list_id: int, *, offset: int = 0, limit: int = 100, query: str = ""
    ) -> tuple[list[dict[str, Any]], int]:
        if not self.ready:
            return [], 0
        try:
            return await asyncio.to_thread(
                self._list_regex_rules, int(list_id), max(0, int(offset)),
                max(1, min(500, int(limit))), str(query or "").strip(),
            )
        except Exception as exc:
            _log.warning("[N-Guard] 读取正则规则失败：%s", type(exc).__name__)
            return [], 0

    def _list_regex_rules(
        self, list_id: int, offset: int, limit: int, query: str
    ) -> tuple[list[dict[str, Any]], int]:
        where = "list_id=?"
        params: list[Any] = [list_id]
        if query:
            escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            where += " AND pattern LIKE ? ESCAPE '\\'"
            params.append(f"%{escaped}%")
        with self._lock:
            total = int(self._conn.execute(
                f"SELECT COUNT(*) FROM regex_rules WHERE {where}", params
            ).fetchone()[0])
            rows = self._conn.execute(
                "SELECT id,pattern,enabled,source,created_at,updated_at"
                f" FROM regex_rules WHERE {where} ORDER BY id LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return ([
            {"id": int(r[0]), "pattern": str(r[1]), "enabled": bool(r[2]),
             "source": str(r[3] or ""), "created_at": float(r[4] or 0),
             "updated_at": float(r[5] or 0)}
            for r in rows
        ], total)

    async def list_enabled_regex_rules(self, list_id: int) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        def work() -> list[dict[str, Any]]:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT id,pattern FROM regex_rules WHERE list_id=? AND enabled=1"
                    " ORDER BY id LIMIT ?", (int(list_id), MAX_REGEX_RULES),
                ).fetchall()
            return [{"id": int(r[0]), "pattern": str(r[1])} for r in rows]
        try:
            return await asyncio.to_thread(work)
        except Exception as exc:
            _log.warning("[N-Guard] 读取启用正则失败：%s", type(exc).__name__)
            return []

    async def add_regex_rules(
        self, list_id: int, patterns: Sequence[tuple[str, bool]],
        *, source: str = "manual", max_rules: int | None = None,
    ) -> tuple[int, int]:
        if not self.ready:
            raise RuntimeError("存储未就绪")
        if not patterns:
            return 0, 0
        limit = MAX_REGEX_RULES if max_rules is None else max(1, int(max_rules))
        compiled: list[tuple[str, bool]] = []
        for pattern, enabled in patterns:
            compile_pattern(pattern)  # 非法直接抛 RegexPatternError
            compiled.append((pattern, bool(enabled)))

        def work() -> tuple[int, int]:
            with self._lock:
                if self._conn.execute(
                    "SELECT 1 FROM regex_list_defs WHERE id=?", (int(list_id),)
                ).fetchone() is None:
                    raise ValueError("规则组不存在")
                existing = {
                    str(r[0]) for r in self._conn.execute(
                        "SELECT pattern FROM regex_rules WHERE list_id=?", (int(list_id),)
                    ).fetchall()
                }
                new_rules: list[tuple[str, bool]] = []
                duplicate = 0
                for pattern, enabled in compiled:
                    if pattern in existing:
                        duplicate += 1
                        continue
                    existing.add(pattern)
                    new_rules.append((pattern, enabled))
                total = len(existing)
                if total > limit:
                    raise ValueError(
                        f"每个规则组最多 {limit} 条规则，当前已有 "
                        f"{total - len(new_rules)} 条，本次新增 {len(new_rules)} 条"
                    )
                now = time.time()
                self._conn.executemany(
                    "INSERT INTO regex_rules"
                    " (list_id,pattern,enabled,source,created_at,updated_at)"
                    " VALUES (?,?,?,?,?,?)",
                    [
                        (int(list_id), pattern, int(enabled), str(source or "manual"),
                         now, now)
                        for pattern, enabled in new_rules
                    ],
                )
                added = len(new_rules)
                if added:
                    self._bump_kv(self._conn, KV_WORDLIST_VERSION)
                self._conn.commit()
                return added, duplicate
        return await asyncio.to_thread(work)

    async def update_regex_rule(
        self, rule_id: int, *, pattern: str, enabled: bool | None = None
    ) -> bool:
        if not self.ready:
            return False
        compile_pattern(pattern)

        def work() -> bool:
            with self._lock:
                row = self._conn.execute(
                    "SELECT list_id,enabled FROM regex_rules WHERE id=?", (int(rule_id),)
                ).fetchone()
                if row is None:
                    return False
                new_enabled = int(row[1] if enabled is None else bool(enabled))
                try:
                    self._conn.execute(
                        "UPDATE regex_rules SET pattern=?,enabled=?,updated_at=? WHERE id=?",
                        (pattern, new_enabled, time.time(), int(rule_id)),
                    )
                except Exception as exc:
                    if "UNIQUE" in str(exc).upper():
                        raise ValueError("同一规则组中已存在相同正则") from exc
                    raise
                self._bump_kv(self._conn, KV_WORDLIST_VERSION)
                self._conn.commit()
                return True
        return await asyncio.to_thread(work)

    async def set_regex_rule_enabled(self, rule_id: int, enabled: bool) -> bool:
        if not self.ready:
            return False
        def work() -> bool:
            with self._lock:
                if enabled:
                    row = self._conn.execute(
                        "SELECT pattern FROM regex_rules WHERE id=?", (int(rule_id),)
                    ).fetchone()
                    if row is None:
                        return False
                    compile_pattern(str(row[0] or ""))
                cur = self._conn.execute(
                    "UPDATE regex_rules SET enabled=?,updated_at=? WHERE id=?",
                    (int(bool(enabled)), time.time(), int(rule_id)),
                )
                changed = bool(cur.rowcount)
                if changed:
                    self._bump_kv(self._conn, KV_WORDLIST_VERSION)
                    self._conn.commit()
                return changed
        return await asyncio.to_thread(work)

    async def remove_regex_rule(self, rule_id: int) -> bool:
        if not self.ready:
            return False
        def work() -> bool:
            with self._lock:
                cur = self._conn.execute(
                    "DELETE FROM regex_rules WHERE id=?", (int(rule_id),)
                )
                changed = bool(cur.rowcount)
                if changed:
                    self._bump_kv(self._conn, KV_WORDLIST_VERSION)
                    self._conn.commit()
                return changed
        return await asyncio.to_thread(work)


__all__ = ["MAX_REGEX_RULES", "RegexListMixin"]
