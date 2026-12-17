"""Locate a bounded page through narrow row ids, including the older end."""

from __future__ import annotations

from typing import Any, Callable


def page_id_query(
    conn: Any, *, table: str, where: str, params: tuple[Any, ...],
    limit: int, offset: int, order: str = "DESC", known_count: Any = None,
    count: Callable[[], int] | None = None,
) -> tuple[list[int], bool, bool]:
    """Return ids in display order and flags for older/newer pages.

    A client total is never trusted. Direct page-number requests obtain the
    actual total from the same database transaction before scanning the narrow
    id index. This makes out-of-range offsets cheap and enables near-end
    positioning after deletes. Internal SQL identifiers have a fixed allowlist
    and all values are bound.
    """
    if table not in {"raw_messages", "violations", "action_evidence"}:
        raise ValueError("unsupported pagination table")
    if order not in {"ASC", "DESC"}:
        raise ValueError("unsupported page order")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 501:
        raise ValueError("invalid page size")
    if isinstance(offset, bool) or not isinstance(offset, int) or not 0 <= offset <= 9_007_199_254_740_991:
        raise ValueError("invalid page offset")
    total = None
    take = limit + 1
    reverse_from_end = False
    query_offset = offset
    if offset and order == "DESC" and count is not None:
        total = count()
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            raise ValueError("invalid database count")
        if offset >= total:
            return [], False, False
        if offset > total // 2:
            order = "ASC"
            query_offset = max(0, total - offset - limit)
            take = min(limit, total - offset)
            reverse_from_end = True
    rows = conn.execute(
        f"SELECT id FROM {table}{where} ORDER BY id {order} LIMIT ? OFFSET ?",
        params + (take, query_offset),
    ).fetchall()
    extra = len(rows) > limit
    ids = [int(row[0]) for row in rows[:limit]]
    if reverse_from_end:
        ids.reverse()
    if total is not None:
        return ids, offset + len(ids) < total, offset > 0 and bool(ids)
    return ids, extra, offset > 0 and bool(ids)
