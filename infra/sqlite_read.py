"""Short-lived, bounded SQLite read connections for web-panel queries.

The main storage connection is intentionally protected by a process-wide
thread lock. Long-running dashboard reads must not hold that lock, since it is
also used by message-processing and persistence paths. This helper opens an
independent read-only connection for on-disk databases and installs a
per-connection progress callback so a departed page or elapsed query budget can
stop the SQL safely.

In-memory SQLite stores are a test/embedding compatibility path. They keep the
existing connection and lock because a second connection would refer to a
different database. Cancellation is checked before entry, while SQLite-level
cancellation is unavailable on that shared connection.
"""

from __future__ import annotations

import sqlite3
import math
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from typing import Any, Iterator
from urllib.parse import quote


class ReadCancelled(Exception):
    """Raised when a web read was cancelled before its SQL completed."""


class ReadBudgetExceeded(Exception):
    """Raised when a web read exceeded its maximum SQL execution time."""


@contextmanager
def read_connection(
    store: Any,
    *,
    cancel_event: Event | None = None,
    timeout_seconds: float = 30.0,
) -> Iterator[sqlite3.Connection]:
    """Yield a read-only connection with cooperative cancellation and a budget.

    The store must be initialized. ``cancel_event`` must be a thread-safe event
    owned by the web read request manager. The callback is installed only on
    this query's private connection, so concurrent reads cannot replace one
    another's handler.
    """

    if cancel_event is not None and not isinstance(cancel_event, Event):
        raise ValueError("cancel_event must be a threading.Event")
    if isinstance(timeout_seconds, bool):
        raise ValueError("timeout_seconds must be finite and positive")
    budget = float(timeout_seconds)
    if not math.isfinite(budget) or budget <= 0 or budget > 120:
        raise ValueError("timeout_seconds must be between 0 and 120 seconds")
    if cancel_event is not None and cancel_event.is_set():
        raise ReadCancelled("read cancelled before execution")

    path_value = getattr(store, "_path", None)
    path_text = str(path_value) if path_value is not None else ""
    if path_text and path_text != ":memory:":
        path = Path(path_text).resolve()
        # SQLite URI paths use forward slashes and percent-escaped spaces,
        # hashes, and other URI-significant characters. Keep drive separators.
        uri_path = quote(path.as_posix(), safe="/:")
        conn = sqlite3.connect(
            "file:" + uri_path + "?mode=ro",
            uri=True,
            timeout=10.0,
        )
        conn.row_factory = sqlite3.Row
        deadline = time.monotonic() + budget
        timed_out = False

        def should_interrupt() -> int:
            nonlocal timed_out
            if cancel_event is not None and cancel_event.is_set():
                return 1
            if time.monotonic() >= deadline:
                timed_out = True
                return 1
            return 0

        try:
            conn.execute("PRAGMA query_only=ON")
            conn.set_progress_handler(should_interrupt, 10_000)
            yield conn
            if cancel_event is not None and cancel_event.is_set():
                raise ReadCancelled("read cancelled during execution")
            if time.monotonic() >= deadline:
                raise ReadBudgetExceeded("read exceeded its execution budget")
        except sqlite3.OperationalError as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise ReadCancelled("read cancelled during execution") from exc
            if timed_out:
                raise ReadBudgetExceeded("read exceeded its execution budget") from exc
            raise
        finally:
            try:
                conn.set_progress_handler(None, 0)
            finally:
                conn.close()
        return

    # Compatibility for in-memory stores used by tests and embedding callers.
    # Do not install a progress handler on the shared connection, because that
    # handler would affect unrelated operations using the same SQLite handle.
    conn = getattr(store, "_conn", None)
    lock = getattr(store, "_lock", None)
    if conn is None or lock is None:
        raise RuntimeError("storage is not ready for a read")
    with lock:
        if cancel_event is not None and cancel_event.is_set():
            raise ReadCancelled("read cancelled before execution")
        previous_factory = conn.row_factory
        was_in_transaction = conn.in_transaction
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            if not was_in_transaction and conn.in_transaction:
                conn.rollback()
            conn.row_factory = previous_factory


__all__ = ["ReadBudgetExceeded", "ReadCancelled", "read_connection"]


@contextmanager
def read_snapshot(store: Any, *, cancel_event: Event | None = None) -> Iterator[sqlite3.Connection]:
    """Keep version checks and selected data in one short read transaction."""
    with read_connection(store, cancel_event=cancel_event) as conn:
        nested = conn.in_transaction
        conn.execute("SAVEPOINT pagination_read_snapshot" if nested else "BEGIN")
        try:
            yield conn
        finally:
            if nested:
                conn.execute("ROLLBACK TO pagination_read_snapshot")
                conn.execute("RELEASE pagination_read_snapshot")
            elif conn.in_transaction:
                conn.rollback()


__all__.append("read_snapshot")
