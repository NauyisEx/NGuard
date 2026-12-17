"""Transactional totals and bounded exact-count reuse for record pagination.

Install the counters after the three source tables have been migrated. SQLite
triggers maintain totals and mutation versions in the source write transaction,
including deletes made by retention, trimming, and maintenance tools. A browse
snapshot can subtract newer IDs from the current total without scanning its
entire history. Filtered counts still execute their original exact predicate.

The in-process cache is bounded and keyed by the source table's mutation
version. Its caller must keep version lookup and SQL count in one read
transaction. A cancelled or failed computation never becomes a cached zero.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator

from infra.sqlite_read import ReadBudgetExceeded, ReadCancelled


_TABLES = ("raw_messages", "violations", "action_evidence")
_SCHEMA_VERSION = 1
_SQLITE_MAX_INTEGER = 9_223_372_036_854_775_807
_CACHE_CAPACITY = 128
_INFLIGHT_CAPACITY = 32
_CACHE_SETUP_LOCK = threading.Lock()


def _checked_table(table: Any) -> str:
    if not isinstance(table, str) or table not in _TABLES:
        raise ValueError("unsupported pagination table")
    return table


def _checked_count(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise RuntimeError("count query must return an integer")
    if value < 0 or value > _SQLITE_MAX_INTEGER:
        raise RuntimeError("count query returned an out-of-range value")
    return value


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None:
        if not isinstance(cancel_event, threading.Event):
            raise ValueError("cancel_event must be a threading.Event")
        if cancel_event.is_set():
            raise ReadCancelled("count request was cancelled")


@contextmanager
def _write_transaction(conn: sqlite3.Connection) -> Iterator[None]:
    # Migration callers may already own a write transaction. A savepoint keeps
    # their preceding changes and lets their final commit include installation.
    nested = conn.in_transaction
    conn.execute("SAVEPOINT pagination_stats_install" if nested else "BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if nested:
            conn.execute("ROLLBACK TO pagination_stats_install")
            conn.execute("RELEASE pagination_stats_install")
        else:
            conn.rollback()
        raise
    else:
        if nested:
            conn.execute("RELEASE pagination_stats_install")
        else:
            conn.commit()


def _trigger_names(table: str) -> tuple[str, str, str]:
    return tuple(f"pagination_stats_{table}_{kind}" for kind in ("insert", "delete", "update"))


def _create_triggers(conn: sqlite3.Connection, table: str) -> None:
    insert_name, delete_name, update_name = _trigger_names(table)
    conn.execute(f"""
        CREATE TRIGGER {insert_name} AFTER INSERT ON {table} BEGIN
            UPDATE pagination_stats_meta SET version = version + 1
                WHERE table_name = '{table}';
            UPDATE pagination_stats_counts SET total = total + 1
                WHERE table_name = '{table}' AND scope = 0 AND group_ref = '';
            INSERT INTO pagination_stats_counts (table_name,scope,group_ref,total)
                VALUES ('{table}',1,COALESCE(NEW.group_ref,''),1)
                ON CONFLICT (table_name,scope,group_ref)
                DO UPDATE SET total = total + 1;
        END
    """)
    conn.execute(f"""
        CREATE TRIGGER {delete_name} AFTER DELETE ON {table} BEGIN
            UPDATE pagination_stats_meta SET version = version + 1
                WHERE table_name = '{table}';
            UPDATE pagination_stats_counts SET total = total - 1
                WHERE table_name = '{table}' AND scope = 0 AND group_ref = '';
            UPDATE pagination_stats_counts SET total = total - 1
                WHERE table_name = '{table}' AND scope = 1
                    AND group_ref = COALESCE(OLD.group_ref,'');
            DELETE FROM pagination_stats_counts
                WHERE table_name = '{table}' AND scope = 1
                    AND group_ref = COALESCE(OLD.group_ref,'') AND total = 0;
        END
    """)
    conn.execute(f"""
        CREATE TRIGGER {update_name} AFTER UPDATE ON {table} BEGIN
            UPDATE pagination_stats_meta SET version = version + 1
                WHERE table_name = '{table}';
            UPDATE pagination_stats_counts SET total = total - 1
                WHERE table_name = '{table}' AND scope = 1
                    AND group_ref = COALESCE(OLD.group_ref,'')
                    AND COALESCE(OLD.group_ref,'') IS NOT COALESCE(NEW.group_ref,'');
            INSERT INTO pagination_stats_counts (table_name,scope,group_ref,total)
                SELECT '{table}',1,COALESCE(NEW.group_ref,''),1
                WHERE COALESCE(OLD.group_ref,'') IS NOT COALESCE(NEW.group_ref,'')
                ON CONFLICT (table_name,scope,group_ref)
                DO UPDATE SET total = total + 1;
            DELETE FROM pagination_stats_counts
                WHERE table_name = '{table}' AND scope = 1
                    AND group_ref = COALESCE(OLD.group_ref,'') AND total = 0;
        END
    """)


def initialize_pagination_stats(
    conn: sqlite3.Connection, *, rebuild: bool = False
) -> bool:
    """Install atomic counters, returning whether any table was rebuilt.

    Existing correct installations only inspect three metadata rows and nine
    trigger names. An explicit rebuild or missing trigger refills totals while
    holding the same SQLite write transaction that installs the triggers.
    """
    if not isinstance(conn, sqlite3.Connection):
        raise TypeError("conn must be a SQLite connection")
    if not isinstance(rebuild, bool):
        raise ValueError("rebuild must be a boolean")
    rebuilt = False
    with _write_transaction(conn):
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pagination_stats_meta (
                table_name TEXT PRIMARY KEY,
                schema_version INTEGER NOT NULL,
                version INTEGER NOT NULL CHECK (version >= 0)
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS pagination_stats_counts (
                table_name TEXT NOT NULL,
                scope INTEGER NOT NULL CHECK (scope IN (0,1)),
                group_ref TEXT NOT NULL,
                total INTEGER NOT NULL CHECK (total >= 0),
                PRIMARY KEY (table_name,scope,group_ref),
                CHECK (scope = 1 OR group_ref = '')
            ) WITHOUT ROWID
        """)
        for table in _TABLES:
            meta = conn.execute(
                "SELECT schema_version,version FROM pagination_stats_meta WHERE table_name = ?",
                (table,),
            ).fetchone()
            triggers = set(row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = ?",
                (table,),
            ))
            global_row = conn.execute(
                "SELECT total FROM pagination_stats_counts"
                " WHERE table_name = ? AND scope = 0 AND group_ref = ''",
                (table,),
            ).fetchone()
            if (not rebuild and meta is not None and meta[0] == _SCHEMA_VERSION
                    and global_row is not None and set(_trigger_names(table)) <= triggers):
                continue
            # Changing a version during rebuild invalidates existing cached
            # filtered counts even if no source row was modified meanwhile.
            version = _checked_count(meta[1]) + 1 if meta is not None else 1
            _checked_count(version)
            for name in _trigger_names(table):
                conn.execute(f"DROP TRIGGER IF EXISTS {name}")
            conn.execute("DELETE FROM pagination_stats_counts WHERE table_name = ?", (table,))
            conn.execute(
                "INSERT INTO pagination_stats_counts (table_name,scope,group_ref,total)"
                f" SELECT ?,0,'',COUNT(*) FROM {table}", (table,),
            )
            conn.execute(
                "INSERT INTO pagination_stats_counts (table_name,scope,group_ref,total)"
                f" SELECT ?,1,COALESCE(group_ref,''),COUNT(*) FROM {table}"
                " GROUP BY COALESCE(group_ref,'')", (table,),
            )
            conn.execute(
                "INSERT INTO pagination_stats_meta (table_name,schema_version,version) VALUES (?,?,?)"
                " ON CONFLICT(table_name) DO UPDATE SET"
                " schema_version=excluded.schema_version,version=excluded.version",
                (table, _SCHEMA_VERSION, version),
            )
            _create_triggers(conn, table)
            rebuilt = True
    return rebuilt


def rebuild_pagination_stats(conn: sqlite3.Connection) -> None:
    """Repair totals from source rows and invalidate previously cached counts."""
    initialize_pagination_stats(conn, rebuild=True)


def verify_pagination_stats(conn: sqlite3.Connection) -> dict[str, bool]:
    """Compare every stored total with exact source counts in one snapshot."""
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    try:
        result: dict[str, bool] = {}
        for table in _TABLES:
            expected = {(0, ""): int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])}
            expected.update({
                (1, str(group)): int(total)
                for group, total in conn.execute(
                    f"SELECT COALESCE(group_ref,''),COUNT(*) FROM {table} GROUP BY COALESCE(group_ref,'')"
                )
            })
            stored = {(int(scope), str(group)): int(total) for scope, group, total in conn.execute(
                "SELECT scope,group_ref,total FROM pagination_stats_counts WHERE table_name = ?", (table,)
            )}
            result[table] = stored == expected
        return result
    finally:
        if own_transaction:
            conn.rollback()


def count_unfiltered(
    conn: sqlite3.Connection, table: str, group_ref: str = "", snapshot_id: int | None = None
) -> int:
    """Read the exact current global/group total restricted to a maximum ID.

    Empty ``group_ref`` follows the public list API's all-groups semantics.
    Actual source rows whose group is empty still receive their own scope-1
    counter, so their presence cannot collide with the global counter.
    The total and newer-row subtraction belong to a single SQL statement.
    """
    table = _checked_table(table)
    if not isinstance(group_ref, str) or len(group_ref) > 512:
        raise ValueError("group_ref must be text of at most 512 characters")
    if snapshot_id is not None:
        if isinstance(snapshot_id, bool) or not isinstance(snapshot_id, int):
            raise ValueError("snapshot_id must be an integer")
        if not 0 <= snapshot_id <= _SQLITE_MAX_INTEGER:
            raise ValueError("snapshot_id is out of range")
    scope = 1 if group_ref else 0
    count_sql = "SELECT total FROM pagination_stats_counts WHERE table_name=? AND scope=? AND group_ref=?"
    params: tuple[Any, ...] = (table, scope, group_ref)
    try:
        if snapshot_id is None:
            row = conn.execute(count_sql, params).fetchone()
            if row is None and scope == 1:
                # A genuine missing-group zero requires the global marker.
                marker = conn.execute(
                    "SELECT 1 FROM pagination_stats_counts WHERE table_name=? AND scope=0 AND group_ref=''",
                    (table,),
                ).fetchone()
                if marker is not None:
                    return 0
            if row is None:
                raise RuntimeError("pagination totals are not initialized")
            return _checked_count(row[0])
        group_sql = " AND group_ref=?" if group_ref else ""
        sql = (
            "SELECT CASE WHEN EXISTS(SELECT 1 FROM pagination_stats_counts"
            " WHERE table_name=? AND scope=0 AND group_ref='') THEN "
            f"COALESCE(({count_sql}),0) - (SELECT COUNT(*) FROM {table} WHERE id>?{group_sql}) END"
        )
        values = (table,) + params + (snapshot_id,) + ((group_ref,) if group_ref else ())
        row = conn.execute(sql, values).fetchone()
        if row is None or row[0] is None:
            raise RuntimeError("pagination totals are not initialized")
        return _checked_count(row[0])
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: pagination_stats_counts":
            raise
        # Embedders and older test schemas may create only the source table.
        # Keep their result exact without hiding other database failures.
        clauses: list[str] = []
        values_list: list[Any] = []
        if group_ref:
            clauses.append("group_ref=?")
            values_list.append(group_ref)
        if snapshot_id is not None:
            clauses.append("id<=?")
            values_list.append(snapshot_id)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        return _checked_count(conn.execute(f"SELECT COUNT(*) FROM {table}{where}", values_list).fetchone()[0])


@dataclass
class _CountCache:
    generation: Any
    condition: threading.Condition = field(default_factory=threading.Condition)
    values: OrderedDict[tuple[Any, ...], int] = field(default_factory=OrderedDict)
    in_flight: set[tuple[Any, ...]] = field(default_factory=set)


def _cache_for(store: Any) -> _CountCache:
    with _CACHE_SETUP_LOCK:
        generation = getattr(store, "_conn", None)
        cache = getattr(store, "_pagination_count_cache", None)
        if not isinstance(cache, _CountCache) or cache.generation is not generation:
            cache = _CountCache(generation=generation)
            setattr(store, "_pagination_count_cache", cache)
        return cache


def cached_count(
    store: Any,
    conn: sqlite3.Connection,
    table: str,
    key: tuple[Any, ...],
    compute: Callable[[], int],
    cancel_event: threading.Event | None = None,
) -> int:
    """Reuse one exact filtered count per mutation version and filter snapshot.

    Call ``BEGIN`` before this helper. The caller's private read connection must
    observe the same source-table snapshot for the version and ``compute``.
    The key must include all normalized predicates, including maximum record ID.
    Same-key workers wait cooperatively for one computation. A failed owner
    wakes its waiters so another uncancelled reader may compute its own result.
    """
    table = _checked_table(table)
    _check_cancelled(cancel_event)
    if not isinstance(key, tuple):
        raise ValueError("count cache key must be a tuple")
    try:
        hash(key)
    except TypeError as exc:
        raise ValueError("count cache key must contain hashable values") from exc
    if not callable(compute):
        raise ValueError("compute must be callable")
    if not conn.in_transaction:
        raise ValueError("count cache requires an explicit read transaction")
    try:
        row = conn.execute(
            "SELECT version FROM pagination_stats_meta WHERE table_name=?", (table,)
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: pagination_stats_meta":
            raise
        value = _checked_count(compute())
        _check_cancelled(cancel_event)
        return value
    if row is None:
        raise RuntimeError("pagination mutation version is missing")
    cache_key = (table, _checked_count(row[0]), key)
    cache = _cache_for(store)
    deadline = time.monotonic() + 30.0
    owner = False
    bypass = False
    while True:
        _check_cancelled(cancel_event)
        with cache.condition:
            if cache_key in cache.values:
                value = cache.values[cache_key]
                cache.values.move_to_end(cache_key)
                return value
            if cache_key not in cache.in_flight:
                bypass = len(cache.in_flight) >= _INFLIGHT_CAPACITY
                if not bypass:
                    cache.in_flight.add(cache_key)
                    owner = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ReadBudgetExceeded("count waited too long for a matching query")
            cache.condition.wait(min(remaining, 0.05))
    try:
        value = _checked_count(compute())
        _check_cancelled(cancel_event)
        if not bypass:
            with cache.condition:
                cache.values[cache_key] = value
                cache.values.move_to_end(cache_key)
                while len(cache.values) > _CACHE_CAPACITY:
                    cache.values.popitem(last=False)
        return value
    finally:
        if owner:
            with cache.condition:
                cache.in_flight.discard(cache_key)
                cache.condition.notify_all()


__all__ = [
    "cached_count", "count_unfiltered", "initialize_pagination_stats",
    "rebuild_pagination_stats", "verify_pagination_stats",
]
