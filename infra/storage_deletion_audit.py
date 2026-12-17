"""删除审计（deletion_audit）：记录“谁/哪个任务在什么时候删了什么、删了多少”。

为什么需要它
------------
2026-11-02 排查用户库时发现：`raw_messages` 在 2026-11-01 01:09 前后少了一整段，
而维护日志里的 `purged_raw_messages` 全是 0。代码里仍有三条删 raw 的路径：

* `_trim_raw`（写入时的条数兜底）—— **不写日志**；
* `purge_raw_messages`（维护任务）—— 维护日志有计数；
* `purge_raw_messages_all`（面板数据清理）—— **不写日志**。

结果是“数据没了，但没有任何线索”。本表把**所有批量删除/清理动作**落成审计行，
至少能回答：时间、来源（maintenance / raw_trim / panel / backfill）、对象、范围、
删除条数、删除前后的量、以及配置/范围说明。

边界
----
* 单条配置增删（改词表、删一条图片、改群配置）不属于“历史数据丢失”，本表**不记录**；
  它们由对应页面自己的可见结果负责。
* 审计写入**永不抛异常**：审计失败绝不能影响真正的删除/审核主流程。
* 审计表不自动清理（避免为了清审计而再产生删除）；它只记录批量动作，增长有限。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from core.log import get_logger

_log = get_logger()

#: 面板/测试读取审计的单页上限（防止误传巨大 limit 把响应撑爆）。
MAX_AUDIT_ROWS = 200


class DeletionAuditMixin:
    """``deletion_audit`` 表的写入与读取。"""

    async def record_deletion_audit(
        self,
        *,
        source: str,
        target: str,
        removed: int,
        scope: str = "",
        before_count: int | None = None,
        after_count: int | None = None,
        group_ref: str = "",
        detail: str | dict[str, Any] | None = None,
        event_key: str = "",
        now: float | None = None,
    ) -> bool:
        """写一条删除审计。**绝不抛异常**，返回是否真的落库。

        Args:
            source: 触发来源（maintenance / raw_trim / panel / backfill / startup 等）。
            target: 逻辑数据类别（raw_messages / violations / judge_calls / …）。
            removed: 本次删除条数。
            scope: 删除范围（retention / max_rows / all / group / older / ttl / …）。
            before_count: 删除前该类数据的总条数（可选）。
            after_count: 删除后该类数据的总条数（可选）。
            group_ref: 按群删除时的群标识（可选）。
            detail: 字符串或可 JSON 序列化的补充说明（上限、保留期、子计数等）。
            event_key: 相同 key 的删除会**合并成一行**（用于逐条滚动裁剪，避免审计表膨胀）。
            now: 注入时间戳（测试用；默认当前时间）。

        Returns:
            是否真的写入/合并了审计行；存储未就绪或写入异常时返回 ``False``。
        """
        if not getattr(self, "ready", False):
            return False
        if isinstance(detail, (dict, list)):
            try:
                detail_text = json.dumps(detail, ensure_ascii=False, sort_keys=True)
            except Exception:
                detail_text = str(detail)
        else:
            detail_text = str(detail or "")
        try:
            await asyncio.to_thread(
                self._insert_deletion_audit,
                float(now if now is not None else time.time()),
                str(source or ""),
                str(target or ""),
                str(scope or ""),
                int(removed or 0),
                None if before_count is None else int(before_count),
                None if after_count is None else int(after_count),
                str(group_ref or ""),
                detail_text,
                str(event_key or ""),
            )
        except Exception as exc:  # noqa: BLE001 - 审计失败绝不能影响删除/审核
            _log.warning("[N-Guard] 删除审计写入失败（本次删除本身已执行）：%s", type(exc).__name__)
            return False
        # 批量/定时删除同时留一条**运行日志**（raw 逐条裁剪用 event_key 合并，避免刷屏）。
        if not event_key:
            _log.info(
                "[N-Guard] 删除操作：source=%s target=%s removed=%s scope=%s group=%s",
                source, target, int(removed or 0), scope or "-", group_ref or "-",
            )
        return True

    def _insert_deletion_audit(
        self,
        ts: float,
        source: str,
        target: str,
        scope: str,
        removed: int,
        before_count: int | None,
        after_count: int | None,
        group_ref: str,
        detail: str,
        event_key: str,
    ) -> None:
        assert self._conn is not None
        with self._lock:
            if event_key:
                self._conn.execute(
                    "INSERT INTO deletion_audit ("
                    " ts, source, target, scope, removed, before_count, after_count,"
                    " group_ref, detail, event_key"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?)"
                    " ON CONFLICT(event_key) WHERE event_key <> '' DO UPDATE SET"
                    " ts=excluded.ts,"
                    " removed=deletion_audit.removed + excluded.removed,"
                    " before_count=COALESCE(deletion_audit.before_count, excluded.before_count),"
                    " after_count=excluded.after_count,"
                    " detail=excluded.detail",
                    (
                        ts, source, target, scope, removed,
                        before_count, after_count, group_ref, detail, event_key,
                    ),
                )
            else:
                self._conn.execute(
                    "INSERT INTO deletion_audit ("
                    " ts, source, target, scope, removed, before_count, after_count,"
                    " group_ref, detail"
                    ") VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        ts, source, target, scope, removed,
                        before_count, after_count, group_ref, detail,
                    ),
                )
            self._conn.commit()

    async def list_deletion_audit(
        self, *, limit: int = 50, offset: int = 0
    ) -> tuple[list[dict[str, Any]], int]:
        """按 id 倒序读删除审计；返回 ``(rows, total)``。

        读失败返回 ``([], 0)``；调用方必须自己区分“读不到”与“确实没有”
        （面板用 ``ready`` 字段区分，见 ``features/webui_purge_view``）。
        """
        if not getattr(self, "ready", False):
            return [], 0
        try:
            return await asyncio.to_thread(
                self._list_deletion_audit,
                max(1, min(MAX_AUDIT_ROWS, int(limit))),
                max(0, int(offset)),
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取删除审计失败：%s", type(exc).__name__)
            return [], 0

    def _list_deletion_audit(self, limit: int, offset: int) -> tuple[list[dict[str, Any]], int]:
        assert self._conn is not None
        with self._lock:
            total = int(
                self._conn.execute("SELECT COUNT(*) FROM deletion_audit").fetchone()[0]
            )
            rows = self._conn.execute(
                "SELECT id, ts, source, target, scope, removed, before_count,"
                " after_count, group_ref, detail FROM deletion_audit"
                " ORDER BY id DESC LIMIT ? OFFSET ?",
                (limit, offset),
            ).fetchall()
        out = [
            {
                "id": int(r[0]),
                "ts": float(r[1] or 0.0),
                "source": str(r[2] or ""),
                "target": str(r[3] or ""),
                "scope": str(r[4] or ""),
                "removed": int(r[5] or 0),
                "before_count": None if r[6] is None else int(r[6]),
                "after_count": None if r[7] is None else int(r[7]),
                "group_ref": str(r[8] or ""),
                "detail": str(r[9] or ""),
            }
            for r in rows
        ]
        return out, total


__all__ = ["DeletionAuditMixin", "MAX_AUDIT_ROWS"]
