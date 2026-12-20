"""Bounded, snapshot-consistent reads for management audit pages."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from core.log import get_logger
from infra.sqlite_read import ReadBudgetExceeded, ReadCancelled, read_snapshot
from infra.storage_admin_audit_common import (
    MAX_ADMIN_AUDIT_PAGE,
    MAX_ADMIN_AUDIT_RANGE_SECONDS,
    _STATUSES,
    _bounded_text,
    _checked_id,
    _finite_timestamp,
)

_log = get_logger()


class AdminAuditReadMixin:
    """Validate and read bounded audit pages with optional aggregates."""

    async def list_admin_audit_groups(
        self,
        *,
        prefix: str = "",
        include_group_ref: str = "",
        limit: int = 100,
        cancel_event: Any = None,
    ) -> list[dict[str, Any]] | None:
        """List historical audit groups, independent of current bindings."""
        if not getattr(self, "ready", False):
            return None
        try:
            token = _bounded_text(prefix, "prefix", 512)
            selected = _bounded_text(include_group_ref, "include_group_ref", 512)
            if isinstance(limit, bool):
                raise ValueError("limit must be an integer")
            count = max(1, min(200, int(limit)))
            escaped = token.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            return await asyncio.to_thread(
                self._list_admin_audit_groups, escaped, selected, count, cancel_event
            )
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            if isinstance(exc, ValueError):
                raise
            _log.warning("[N-Guard] 管理审计群候选读取失败（%s）", type(exc).__name__)
            return None

    def _list_admin_audit_groups(
        self, escaped_prefix: str, include_group_ref: str, limit: int, cancel_event: Any
    ) -> list[dict[str, Any]]:
        with read_snapshot(self, cancel_event=cancel_event) as conn:
            clauses = ["group_ref <> ''"]
            params: list[Any] = []
            if escaped_prefix:
                clauses.append("group_ref LIKE ? ESCAPE '\\'")
                params.append(escaped_prefix + "%")
            rows = conn.execute(
                "WITH recent_groups AS ("
                " SELECT group_ref, MAX(ts) AS last_seen FROM admin_audit "
                " INDEXED BY idx_admin_audit_group_time WHERE "
                + " AND ".join(clauses)
                + " GROUP BY group_ref ORDER BY CASE WHEN group_ref=? THEN 0 ELSE 1 END,"
                " last_seen DESC, group_ref LIMIT ?"
                ") SELECT recent.group_ref, recent.last_seen,"
                " COALESCE(NULLIF((SELECT binding.label FROM group_bindings AS binding"
                " WHERE binding.group_ref=recent.group_ref AND binding.status='bound'"
                " AND binding.label<>'' ORDER BY binding.bound_at DESC,"
                " binding.created_at DESC, binding.code_hash DESC LIMIT 1), ''),"
                " NULLIF((SELECT historical.label FROM group_bindings AS historical"
                " WHERE historical.group_ref=recent.group_ref AND historical.label<>''"
                " ORDER BY historical.created_at DESC, historical.code_hash DESC LIMIT 1), ''), '') AS label,"
                " COALESCE(NULLIF(meta.name, ''), '') AS name"
                " FROM recent_groups AS recent"
                " LEFT JOIN group_meta AS meta ON meta.group_ref=recent.group_ref"
                " ORDER BY recent.last_seen DESC, recent.group_ref",
                (*params, include_group_ref, limit),
            ).fetchall()
        return [
            {
                "group_ref": str(row[0] or ""),
                "last_seen": float(row[1] or 0),
                "label": str(row[2] or ""),
                "name": str(row[3] or ""),
            }
            for row in rows
        ]

    async def read_admin_audit(
        self,
        *,
        group_ref: str = "",
        source: str = "",
        action_key: str = "",
        actor_ref: str = "",
        status: str = "",
        since: float | None = None,
        until: float | None = None,
        limit: int = 50,
        include_summary: bool = True,
        snapshot_id: Any = None,
        before_ts: Any = None,
        before_id: Any = None,
        cancel_event: Any = None,
    ) -> dict[str, Any] | None:
        """Read one bounded keyset page and range-limited aggregates."""
        if not getattr(self, "ready", False):
            return None
        try:
            group = _bounded_text(group_ref, "group_ref", 512)
            origin = _bounded_text(source, "source", 32)
            action = _bounded_text(action_key, "action_key", 120)
            actor = _bounded_text(actor_ref, "actor_ref", 512)
            status_filter = _bounded_text(status, "status", 24)
            if status_filter and status_filter not in _STATUSES:
                raise ValueError("unknown audit status")
            if isinstance(limit, bool):
                raise ValueError("limit must be an integer")
            page_limit = max(1, min(MAX_ADMIN_AUDIT_PAGE, int(limit)))
            end = _finite_timestamp(time.time() if until is None else until, "until")
            start = _finite_timestamp(
                end - 30 * 86400.0 if since is None else since, "since"
            )
            if start > end:
                raise ValueError("since must not be after until")
            if end - start > MAX_ADMIN_AUDIT_RANGE_SECONDS + 7200:
                raise ValueError("audit query range is limited to 366 days")
            frozen_id = _checked_id(
                snapshot_id, "snapshot_id", optional=True, allow_zero=True
            )
            cursor_ts = None if before_ts in (None, "") else _finite_timestamp(before_ts, "before_ts")
            cursor_id = _checked_id(before_id, "before_id", optional=True)
            if (cursor_ts is None) != (cursor_id is None):
                raise ValueError("before_ts and before_id must be provided together")
            return await asyncio.to_thread(
                self._read_admin_audit,
                group, origin, action, actor, status_filter, start, end, page_limit,
                frozen_id, cursor_ts, cursor_id, cancel_event, bool(include_summary),
            )
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            if isinstance(exc, ValueError):
                raise
            _log.warning("[N-Guard] 管理操作审计读取失败（%s）", type(exc).__name__)
            return None

    def _read_admin_audit(
        self,
        group_ref: str,
        source: str,
        action_key: str,
        actor_ref: str,
        status: str,
        since: float,
        until: float,
        limit: int,
        snapshot_id: int | None,
        before_ts: float | None,
        before_id: int | None,
        cancel_event: Any,
        include_summary: bool,
    ) -> dict[str, Any]:
        with read_snapshot(self, cancel_event=cancel_event) as conn:
            if snapshot_id is None:
                snapshot_id = int(
                    conn.execute("SELECT COALESCE(MAX(id),0) FROM admin_audit").fetchone()[0]
                    or 0
                )
            clauses = ["id <= ?", "ts >= ?", "ts <= ?"]
            params: list[Any] = [snapshot_id, since, until]
            for column, value in (
                ("group_ref", group_ref),
                ("source", source),
                ("action_key", action_key),
                ("actor_ref", actor_ref),
                ("status", status),
            ):
                if value:
                    clauses.append(f"{column} = ?")
                    params.append(value)
            page_clauses = list(clauses)
            page_params = list(params)
            if before_ts is not None and before_id is not None:
                page_clauses.append("(ts, id) < (?, ?)")
                page_params.extend((before_ts, before_id))
            where = " AND ".join(page_clauses)
            fetched = conn.execute(
                "SELECT id, ts, finished_at, source, action_key, group_ref, actor_ref,"
                " actor_name, actor_role, message_id, status, result_code, reply_code,"
                " duration_ms, details,"
                " COALESCE(NULLIF((SELECT binding.label FROM group_bindings AS binding"
                " WHERE binding.group_ref=admin_audit.group_ref AND binding.status='bound'"
                " AND binding.label<>'' ORDER BY binding.bound_at DESC,"
                " binding.created_at DESC, binding.code_hash DESC LIMIT 1), ''),"
                " NULLIF((SELECT historical.label FROM group_bindings AS historical"
                " WHERE historical.group_ref=admin_audit.group_ref AND historical.label<>''"
                " ORDER BY historical.created_at DESC, historical.code_hash DESC LIMIT 1), ''), '') AS group_label,"
                " COALESCE(NULLIF((SELECT meta.name FROM group_meta AS meta"
                " WHERE meta.group_ref=admin_audit.group_ref), ''), '') AS group_name"
                " FROM admin_audit WHERE " + where
                + " ORDER BY ts DESC, id DESC LIMIT ?",
                (*page_params, limit + 1),
            ).fetchall()
            has_more = len(fetched) > limit
            rows = [self._admin_audit_row(row) for row in fetched[:limit]]

            if not include_summary:
                return {
                    "rows": rows,
                    "snapshot_id": snapshot_id,
                    "has_more": has_more,
                    "limit": limit,
                    "summary": None,
                }

            summary_clauses = list(clauses)
            summary_params = list(params)
            summary_where = " AND ".join(summary_clauses)
            counts = conn.execute(
                "SELECT COUNT(*),"
                " SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END),"
                " SUM(CASE WHEN status='failed' OR status='timeout' OR status='interrupted' THEN 1 ELSE 0 END),"
                " SUM(CASE WHEN status='denied' THEN 1 ELSE 0 END),"
                " SUM(CASE WHEN status='skipped' THEN 1 ELSE 0 END),"
                " SUM(CASE WHEN status='started' THEN 1 ELSE 0 END)"
                " FROM admin_audit WHERE " + summary_where,
                tuple(summary_params),
            ).fetchone()

            daily_rows = conn.execute(
                "SELECT strftime('%Y-%m-%d', ts, 'unixepoch', 'localtime') AS day, COUNT(*)"
                " FROM admin_audit WHERE " + summary_where
                + " GROUP BY day ORDER BY day",
                tuple(summary_params),
            ).fetchall()
            summary = {
                "total": int(counts[0] or 0),
                "completed": int(counts[1] or 0),
                "failed": int(counts[2] or 0),
                "denied": int(counts[3] or 0),
                "skipped": int(counts[4] or 0),
                "started": int(counts[5] or 0),
                "daily": [{"day": str(row[0] or ""), "count": int(row[1] or 0)} for row in daily_rows],
            }
        return {
            "rows": rows,
            "snapshot_id": snapshot_id,
            "has_more": has_more,
            "limit": limit,
            "summary": summary,
        }

    @staticmethod
    def _admin_audit_row(row: Any) -> dict[str, Any]:
        try:
            details = json.loads(str(row[14] or "{}"))
        except (TypeError, ValueError):
            details = {}
        return {
            "id": int(row[0]),
            "ts": float(row[1] or 0),
            "finished_at": float(row[2] or 0),
            "source": str(row[3] or ""),
            "action_key": str(row[4] or ""),
            "group_ref": str(row[5] or ""),
            "actor_ref": str(row[6] or ""),
            "actor_name": str(row[7] or ""),
            "actor_role": str(row[8] or ""),
            "message_id": str(row[9] or ""),
            "status": str(row[10] or ""),
            "result_code": str(row[11] or ""),
            "reply_code": str(row[12] or ""),
            "duration_ms": int(row[13] or 0),
            "details": details if isinstance(details, dict) else {},
            "group_label": str(row[15] or ""),
            "group_name": str(row[16] or ""),
        }


__all__ = ["AdminAuditReadMixin"]
