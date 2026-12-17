"""Share the exact-count selection rules across the three record readers."""

from __future__ import annotations

from typing import Any

from infra.storage_pagination_stats import cached_count, count_unfiltered


def exact_page_count(
    store: Any, conn: Any, *, table: str, where: str, params: tuple[Any, ...],
    group_ref: str = "", snapshot_id: int | None = None,
    unfiltered: bool = False, cancel_event: Any = None,
) -> int:
    """Count in the caller's read transaction and reuse only exact versions."""
    if table not in {"raw_messages", "violations", "action_evidence"}:
        raise ValueError("unsupported pagination table")
    if unfiltered:
        return count_unfiltered(conn, table, group_ref, snapshot_id)

    def compute() -> int:
        row = conn.execute(f"SELECT COUNT(*) FROM {table}{where}", params).fetchone()
        if row is None or isinstance(row[0], bool) or not isinstance(row[0], int) or row[0] < 0:
            raise RuntimeError("database returned an invalid count")
        return row[0]

    return cached_count(
        store, conn, table, (where, params), compute, cancel_event=cancel_event
    )
