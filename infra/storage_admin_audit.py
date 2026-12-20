"""Durable writes and retention maintenance for management operation audits."""

from __future__ import annotations

import asyncio
import time
from typing import Any, Mapping

from core.log import get_logger
from infra.storage_admin_audit_common import (
    MAX_ADMIN_AUDIT_PAGE,
    _STATUSES,
    _bounded_text,
    _checked_id,
    _details_json,
    _finite_timestamp,
)
from infra.storage_admin_audit_read import AdminAuditReadMixin

_log = get_logger()


class AdminAuditMixin(AdminAuditReadMixin):
    """Write, clean up, and expose durable management audit records."""

    async def count_admin_audit(self, *, until: float | None = None) -> int | None:
        """Count current or expired audit rows for the cleanup page."""
        if not getattr(self, "ready", False):
            return None
        try:
            cutoff = None if until is None else _finite_timestamp(until, "until")
            return await asyncio.to_thread(self._count_admin_audit, cutoff)
        except Exception as exc:
            _log.warning("[N-Guard] 管理审计条数读取失败（%s）", type(exc).__name__)
            return None

    def _count_admin_audit(self, cutoff: float | None) -> int:
        assert self._conn is not None
        with self._lock:
            if cutoff is None:
                row = self._conn.execute("SELECT COUNT(*) FROM admin_audit").fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM admin_audit WHERE ts < ?", (cutoff,)
                ).fetchone()
            return int(row[0] or 0)

    async def begin_admin_audit(
        self,
        *,
        source: str,
        action_key: str,
        group_ref: str = "",
        actor_ref: str = "",
        actor_name: str = "",
        actor_role: str = "",
        message_id: str = "",
        now: float | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> int:
        """Commit an in-progress row before executing a managed operation."""
        if not getattr(self, "ready", False):
            return 0
        try:
            values = (
                _finite_timestamp(time.time() if now is None else now, "now"),
                _bounded_text(source, "source", 32, required=True),
                _bounded_text(action_key, "action_key", 120, required=True),
                _bounded_text(group_ref, "group_ref", 512),
                _bounded_text(actor_ref, "actor_ref", 512),
                _bounded_text(actor_name, "actor_name", 160),
                _bounded_text(actor_role, "actor_role", 32),
                _bounded_text(message_id, "message_id", 512),
                _details_json(details),
            )
            return await asyncio.to_thread(self._begin_admin_audit, values)
        except Exception as exc:
            _log.warning("[N-Guard] 管理操作审计开始记录失败（%s）", type(exc).__name__)
            return 0

    def _begin_admin_audit(self, values: tuple[Any, ...]) -> int:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "INSERT INTO admin_audit"
                " (ts, source, action_key, group_ref, actor_ref, actor_name, actor_role,"
                " message_id, status, result_code, details)"
                " VALUES (?,?,?,?,?,?,?,?, 'started', 'started', ?)",
                values,
            )
            self._conn.commit()
            return int(cursor.lastrowid or 0)

    async def finish_admin_audit(
        self,
        audit_id: Any,
        *,
        status: str,
        result_code: str,
        details: Mapping[str, Any] | None = None,
        finished_at: float | None = None,
    ) -> bool:
        """Store the operation outcome without copying message or reply bodies."""
        if not getattr(self, "ready", False):
            return False
        try:
            parsed_id = _checked_id(audit_id, "audit_id")
            outcome = _bounded_text(status, "status", 24, required=True)
            if outcome not in _STATUSES or outcome == "started":
                raise ValueError("invalid final audit status")
            code = _bounded_text(result_code, "result_code", 120, required=True)
            try:
                encoded = _details_json(details)
            except Exception:
                # The result code and terminal status matter more than optional
                # diagnostics. Do not leave the operation falsely in progress.
                _log.warning("[N-Guard] 审计详情无效，已省略辅助字段")
                encoded = "{}"
            ended = _finite_timestamp(
                time.time() if finished_at is None else finished_at, "finished_at"
            )
            return await asyncio.to_thread(
                self._finish_admin_audit, parsed_id, outcome, code, encoded, ended
            )
        except Exception as exc:
            _log.warning("[N-Guard] 管理操作审计结果写入失败（%s）", type(exc).__name__)
            return False

    def _finish_admin_audit(
        self, audit_id: int, status: str, result_code: str, details: str, ended: float
    ) -> bool:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE admin_audit SET status=?, result_code=?, details=?, finished_at=? ,"
                " duration_ms=MAX(0, CAST((? - ts) * 1000 AS INTEGER))"
                " WHERE id=? AND status='started'",
                (status, result_code, details, ended, ended, audit_id),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    async def set_admin_audit_reply(self, audit_id: Any, reply_code: str) -> bool:
        """Attach the platform delivery result after a command handler returns."""
        if not getattr(self, "ready", False):
            return False
        try:
            parsed_id = _checked_id(audit_id, "audit_id")
            code = _bounded_text(reply_code, "reply_code", 160)
            return await asyncio.to_thread(
                self._set_admin_audit_reply, parsed_id, code
            )
        except Exception as exc:
            _log.warning("[N-Guard] 命令回复审计写入失败（%s）", type(exc).__name__)
            return False

    def _set_admin_audit_reply(self, audit_id: int, reply_code: str) -> bool:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE admin_audit SET reply_code=? WHERE id=?",
                (reply_code, audit_id),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    async def purge_admin_audit(self, *, before: float, batch_size: int = 5000) -> int:
        """Delete expired rows in short transactions so reads can interleave."""
        if not getattr(self, "ready", False):
            return 0
        try:
            cutoff = _finite_timestamp(before, "before")
            size = max(100, min(10000, int(batch_size)))
            return await asyncio.to_thread(self._purge_admin_audit, cutoff, size)
        except Exception as exc:
            _log.warning("[N-Guard] 管理操作审计清理失败（%s）", type(exc).__name__)
            return 0

    async def clear_admin_audit(self, *, batch_size: int = 5000) -> int:
        """Delete every audit row in bounded transactions after explicit UI confirmation."""
        if not getattr(self, "ready", False):
            return 0
        try:
            size = max(100, min(10000, int(batch_size)))
            return await asyncio.to_thread(self._clear_admin_audit, size)
        except Exception as exc:
            _log.warning("[N-Guard] 清空管理操作审计失败（%s）", type(exc).__name__)
            return 0

    def _purge_admin_audit(self, cutoff: float | None, batch_size: int) -> int:
        assert self._conn is not None
        removed = 0
        while True:
            with self._lock:
                cursor = self._conn.execute(
                    "DELETE FROM admin_audit WHERE id IN ("
                    " SELECT id FROM admin_audit WHERE ts < ? ORDER BY ts, id LIMIT ?)",
                    (cutoff, batch_size),
                )
                count = int(cursor.rowcount or 0)
                self._conn.commit()
            removed += count
            if count < batch_size:
                return removed

    def _clear_admin_audit(self, batch_size: int) -> int:
        assert self._conn is not None
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(id),0) FROM admin_audit").fetchone()
            snapshot_id = int(row[0] or 0)
        removed = 0
        while True:
            with self._lock:
                cursor = self._conn.execute(
                    "DELETE FROM admin_audit WHERE id IN ("
                    " SELECT id FROM admin_audit WHERE id <= ? ORDER BY id LIMIT ?)",
                    (snapshot_id, batch_size),
                )
                count = int(cursor.rowcount or 0)
                self._conn.commit()
            removed += count
            if count < batch_size:
                return removed

    async def interrupt_stale_admin_audit(
        self,
        *,
        before: float,
        finished_at: float | None = None,
        batch_size: int = 5000,
    ) -> int:
        """Mark abandoned in-flight records after a process stop or long hang."""
        if not getattr(self, "ready", False):
            return 0
        try:
            cutoff = _finite_timestamp(before, "before")
            ended = _finite_timestamp(
                time.time() if finished_at is None else finished_at, "finished_at"
            )
            size = max(100, min(10000, int(batch_size)))
            return await asyncio.to_thread(
                self._interrupt_stale_admin_audit, cutoff, ended, size
            )
        except Exception as exc:
            _log.warning("[N-Guard] 未完成管理审计收尾失败（%s）", type(exc).__name__)
            return 0

    def _interrupt_stale_admin_audit(
        self, cutoff: float, ended: float, batch_size: int
    ) -> int:
        assert self._conn is not None
        changed = 0
        while True:
            with self._lock:
                cursor = self._conn.execute(
                    "UPDATE admin_audit SET status='interrupted',"
                    " result_code='stale_operation', finished_at=?,"
                    " duration_ms=MAX(0, CAST((? - ts) * 1000 AS INTEGER))"
                    " WHERE id IN ("
                    " SELECT id FROM admin_audit WHERE status='started' AND ts < ?"
                    " ORDER BY ts,id LIMIT ?)",
                    (ended, ended, cutoff, batch_size),
                )
                count = int(cursor.rowcount or 0)
                self._conn.commit()
            changed += count
            if count < batch_size:
                return changed

__all__ = ["AdminAuditMixin", "MAX_ADMIN_AUDIT_PAGE"]
