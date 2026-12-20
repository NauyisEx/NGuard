"""Bounded, snapshot-consistent reads for the web-panel data-cleanup page."""

from __future__ import annotations

import asyncio
import math
from threading import Event
from typing import Any

from infra.sqlite_read import read_snapshot
from infra.storage_pagination_stats import count_unfiltered


_GROUP_LIMIT = 500


def _checked_cutoff(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("cutoff must be a finite number")
    try:
        cutoff = float(value)
    except (OverflowError, TypeError, ValueError) as exc:
        raise ValueError("cutoff must be a finite number") from exc
    if not math.isfinite(cutoff):
        raise ValueError("cutoff must be a finite number")
    return cutoff


def _group_rows(
    conn: Any, *, table: str, group_index: str, ts_column: str = "ts"
) -> list[dict[str, Any]]:
    """Return the latest 500 nonempty groups with transactionally exact counts."""
    if not isinstance(table, str) or table not in {"raw_messages", "violations"}:
        raise ValueError("unsupported purge group table")
    if not isinstance(group_index, str) or group_index not in {
        "idx_raw_messages_group_ts", "idx_violations_group_ts",
    }:
        raise ValueError("unsupported purge group index")
    if ts_column != "ts":
        raise ValueError("unsupported purge group timestamp")

    try:
        rows = conn.execute(
            "SELECT counts.group_ref, counts.total,"
            f" (SELECT MAX(source.ts) FROM {table} AS source INDEXED BY {group_index}"
            " WHERE source.group_ref = counts.group_ref) AS last_ts"
            " FROM pagination_stats_counts AS counts"
            " WHERE counts.table_name = ? AND counts.scope = 1 AND counts.group_ref <> ''"
            " ORDER BY last_ts DESC, counts.group_ref LIMIT ?",
            (table, _GROUP_LIMIT),
        ).fetchall()
        return [
            {"group_ref": str(row[0]), "count": int(row[1]), "last_ts": row[2]}
            for row in rows
        ]
    except Exception as exc:
        # Older embedded test schemas may not have the pagination counter table
        # or the added raw timestamp index. Preserve the exact legacy query there.
        message = str(exc).lower()
        if "no such table: pagination_stats_counts" not in message and "no such index" not in message:
            raise
        legacy = conn.execute(
            f"SELECT group_ref, COUNT(*), MAX(ts) FROM {table}"
            " WHERE group_ref <> '' GROUP BY group_ref ORDER BY MAX(ts) DESC LIMIT ?",
            (_GROUP_LIMIT,),
        ).fetchall()
        return [
            {"group_ref": str(row[0]), "count": int(row[1]), "last_ts": row[2]}
            for row in legacy
        ]


def _read_purge_snapshot(
    store: Any,
    cutoff: float,
    *,
    admin_audit_cutoff: float,
    include_details: bool,
    cancel_event: Event | None,
) -> dict[str, Any]:
    if getattr(store, "ready", False) is not True:
        raise RuntimeError("storage is not ready")
    cutoff = _checked_cutoff(cutoff)
    admin_audit_cutoff = _checked_cutoff(admin_audit_cutoff)
    with read_snapshot(store, cancel_event=cancel_event) as conn:
        counts: dict[str, dict[str, Any]] = {
            "violations": {
                "total": count_unfiltered(conn, "violations"),
                "older": None,
                "dry_run": None,
            },
            "raw_messages": {
                "total": count_unfiltered(conn, "raw_messages"),
                "older": None,
            },
            "group_members": {
                "total": int(conn.execute("SELECT COUNT(*) FROM group_members").fetchone()[0]),
                "older": None,
            },
            "admin_audit": {
                "total": int(conn.execute("SELECT COUNT(*) FROM admin_audit").fetchone()[0]),
                "older": None,
            },
        }

        if include_details:
            counts["violations"]["older"] = int(conn.execute(
                "SELECT COUNT(*) FROM violations WHERE ts < ?", (cutoff,)
            ).fetchone()[0])
            counts["violations"]["dry_run"] = int(conn.execute(
                "SELECT COUNT(*) FROM violations WHERE dry_run = 1"
            ).fetchone()[0])
            counts["raw_messages"]["older"] = int(conn.execute(
                "SELECT COUNT(*) FROM raw_messages"
                " WHERE COALESCE(NULLIF(message_ts, 0), ts) < ?",
                (cutoff,),
            ).fetchone()[0])
            counts["group_members"]["older"] = int(conn.execute(
                "SELECT COUNT(*) FROM group_members WHERE last_seen < ?", (cutoff,)
            ).fetchone()[0])
            counts["admin_audit"]["older"] = int(conn.execute(
                "SELECT COUNT(*) FROM admin_audit WHERE ts < ?", (admin_audit_cutoff,)
            ).fetchone()[0])

        violation_groups = _group_rows(
            conn, table="violations", group_index="idx_violations_group_ts"
        )
        raw_groups = _group_rows(
            conn, table="raw_messages", group_index="idx_raw_messages_group_ts"
        )
        binding_rows = conn.execute(
            "SELECT group_ref, label, status FROM group_bindings"
            " ORDER BY created_at DESC LIMIT 500"
        ).fetchall()
        group_meta_rows = conn.execute(
            "SELECT group_ref, name FROM group_meta"
        ).fetchall()
        recent_rows = conn.execute(
            "SELECT id, ts, source, target, scope, removed, before_count, after_count,"
            " group_ref, detail FROM deletion_audit ORDER BY id DESC LIMIT 20"
        ).fetchall()
        audit_total = int(conn.execute("SELECT COUNT(*) FROM deletion_audit").fetchone()[0])

    recent_deletions = [
        {
            "id": int(row[0]),
            "ts": float(row[1] or 0.0),
            "source": str(row[2] or ""),
            "target": str(row[3] or ""),
            "scope": str(row[4] or ""),
            "removed": int(row[5] or 0),
            "before_count": None if row[6] is None else int(row[6]),
            "after_count": None if row[7] is None else int(row[7]),
            "group_ref": str(row[8] or ""),
            "detail": str(row[9] or ""),
        }
        for row in recent_rows
    ]
    labels: dict[str, str] = {}
    for row in binding_rows:
        ref = str(row[0] or "").strip()
        label = str(row[1] or "").strip()
        if str(row[2] or "") == "bound" and ref and label:
            labels.setdefault(ref, label)
    names = {
        str(row[0]): str(row[1] or "").strip()
        for row in group_meta_rows
        if row[1]
    }
    return {
        "counts": counts,
        "violation_groups": violation_groups,
        "raw_groups": raw_groups,
        "labels": labels,
        "names": names,
        "recent_deletions": recent_deletions,
        "deletion_audit_total": audit_total,
        "details_ready": include_details,
    }


async def read_purge_snapshot(
    store: Any,
    cutoff: float,
    *,
    admin_audit_cutoff: float,
    include_details: bool,
    cancel_event: Event | None = None,
) -> dict[str, Any]:
    """Read exact cleanup totals, groups, and audit rows from one bounded snapshot."""
    if not isinstance(include_details, bool):
        raise ValueError("include_details must be a boolean")
    return await asyncio.to_thread(
        _read_purge_snapshot,
        store,
        cutoff,
        admin_audit_cutoff=admin_audit_cutoff,
        include_details=include_details,
        cancel_event=cancel_event,
    )


def _read_purge_count(store: Any, target: str, cancel_event: Event | None) -> int:
    if not isinstance(target, str) or target not in {
        "violations", "raw_messages", "group_members", "admin_audit",
    }:
        raise ValueError("unsupported purge target")
    if getattr(store, "ready", False) is not True:
        raise RuntimeError("storage is not ready")
    with read_snapshot(store, cancel_event=cancel_event) as conn:
        if target == "group_members":
            return int(conn.execute("SELECT COUNT(*) FROM group_members").fetchone()[0])
        if target == "admin_audit":
            return int(conn.execute("SELECT COUNT(*) FROM admin_audit").fetchone()[0])
        return count_unfiltered(conn, target)


async def read_purge_count(
    store: Any, target: str, *, cancel_event: Event | None = None
) -> int:
    """Read one exact target total without scanning unrelated tables."""
    return await asyncio.to_thread(_read_purge_count, store, target, cancel_event)


__all__ = ["read_purge_count", "read_purge_snapshot"]
