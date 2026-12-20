"""Bounded, cancellable work manager for read-only dashboard queries."""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from threading import Event
from typing import Any, Awaitable, Callable

from infra.sqlite_read import ReadBudgetExceeded, ReadCancelled
from core.log import get_logger


_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,96}$")
_log = get_logger()


class ReadQueueFull(Exception):
    """Raised when the bounded dashboard read queue is full."""


class InvalidReadRequestId(ValueError):
    """Raised when a caller supplied an invalid read request identifier."""


def checked_request_id(value: Any) -> str:
    """Validate a caller-provided identifier before using it as a map key."""

    if not isinstance(value, str) or not _REQUEST_ID_RE.fullmatch(value):
        raise InvalidReadRequestId("request_id must be 1–96 safe characters")
    return value


def request_id_from(
    params: Any, *, fallback: Callable[..., Any] | None = None
) -> str | None:
    """Read and validate the optional id from route kwargs or query string."""

    value = params.get("request_id") if hasattr(params, "get") else None
    if value in (None, "") and callable(fallback):
        value = fallback("request_id", "")
    if value in (None, ""):
        return None
    return checked_request_id(value)


@dataclass
class _ReadJob:
    event: Event
    task: asyncio.Task[Any]
    state: str = "queued"


class WebReadJobs:
    """Limit active SQL reads and let the page invalidate pending/active reads.

    The manager is created per web-route registration and used only from the
    framework's asyncio event loop. Worker threads receive a threading.Event,
    which `infra.sqlite_read.read_connection` observes through SQLite's
    connection-local progress callback.
    """

    def __init__(self, *, max_active: int = 2, max_pending: int = 12) -> None:
        self._max_pending = max(1, int(max_pending))
        self._semaphore = asyncio.Semaphore(max(1, int(max_active)))
        self._jobs: dict[str, _ReadJob] = {}
        self._cancelled: OrderedDict[str, float] = OrderedDict()
        self._cancelled_ttl = 60.0
        self._cancelled_capacity = 512

    def _prune_cancelled(self) -> None:
        now = time.monotonic()
        while self._cancelled:
            _request_id, created = next(iter(self._cancelled.items()))
            if now - created <= self._cancelled_ttl:
                break
            self._cancelled.popitem(last=False)
        while len(self._cancelled) > self._cancelled_capacity:
            self._cancelled.popitem(last=False)

    async def run(
        self,
        request_id: str | None,
        work: Callable[[Event], Awaitable[Any]],
    ) -> Any:
        """Run one asynchronous read builder with a bounded worker slot."""

        if request_id is not None:
            request_id = checked_request_id(request_id)
            self._prune_cancelled()
            if request_id in self._cancelled:
                self._cancelled.pop(request_id, None)
                raise ReadCancelled("read cancelled before it reached the server")
            if request_id in self._jobs:
                raise InvalidReadRequestId("request_id is already in use")
        if len(self._jobs) >= self._max_pending:
            raise ReadQueueFull("dashboard read queue is full")

        job_key = request_id or ("legacy-" + secrets.token_hex(16))
        event = Event()
        task = asyncio.current_task()
        if task is None:
            raise RuntimeError("web read must run inside an asyncio task")
        job = _ReadJob(event=event, task=task)
        self._jobs[job_key] = job

        acquired = False
        queued_at = time.monotonic()
        started_at = None
        worker_task: asyncio.Task[Any] | None = None
        try:
            try:
                await asyncio.wait_for(self._semaphore.acquire(), timeout=30.0)
            except asyncio.TimeoutError as exc:
                raise ReadBudgetExceeded("read exceeded its queue wait budget") from exc
            acquired = True
            started_at = time.monotonic()
            if event.is_set():
                raise ReadCancelled("read cancelled while queued")
            job.state = "running"
            worker_task = asyncio.create_task(work(event))
            try:
                result = await asyncio.shield(worker_task)
                if event.is_set():
                    raise ReadCancelled("read was invalidated before its response")
                return result
            except asyncio.CancelledError as exc:
                # Cancelling the HTTP coroutine does not stop a running thread.
                # Ask its SQLite progress callback to interrupt, then retain the
                # concurrency slot until the worker has actually exited.
                event.set()
                try:
                    await asyncio.shield(worker_task)
                except BaseException:
                    pass
                raise ReadCancelled("read request task was cancelled") from exc
        except asyncio.CancelledError as exc:
            # A queued task has no worker yet, so it can leave immediately.
            event.set()
            raise ReadCancelled("read cancelled while queued") from exc
        finally:
            finished_at = time.monotonic()
            _log.debug(
                "[N-Guard] web read id=%s queued_ms=%.2f run_ms=%.2f cancelled=%s",
                job_key,
                ((started_at or finished_at) - queued_at) * 1000,
                (finished_at - started_at) * 1000 if started_at is not None else 0,
                event.is_set(),
            )
            if acquired:
                self._semaphore.release()
            self._jobs.pop(job_key, None)

    def cancel(self, request_id: str) -> bool:
        """Mark one request obsolete, including a cancellation racing its GET."""

        request_id = checked_request_id(request_id)
        self._prune_cancelled()
        job = self._jobs.get(request_id)
        if job is None:
            self._cancelled[request_id] = time.monotonic()
            self._cancelled.move_to_end(request_id)
            self._prune_cancelled()
            return False
        job.event.set()
        if job.state == "queued" and not job.task.done():
            job.task.cancel()
        return True

    async def cancel_and_wait(self, request_id: str) -> bool:
        """Cancel one read and wait until it has left the bounded read queue.

        SQLite cancellation is cooperative. A running worker needs to observe
        its progress callback and close its private connection before releasing
        the semaphore, so an HTTP cancellation acknowledgment alone cannot be
        used as a barrier before starting another expensive page read.
        """

        request_id = checked_request_id(request_id)
        self._prune_cancelled()
        job = self._jobs.get(request_id)
        if job is None:
            self._cancelled[request_id] = time.monotonic()
            self._cancelled.move_to_end(request_id)
            self._prune_cancelled()
            return False

        job.event.set()
        if job.state == "queued" and not job.task.done():
            job.task.cancel()
        try:
            await asyncio.shield(job.task)
        except asyncio.CancelledError:
            if not job.task.cancelled():
                raise
        except Exception:
            # Cancelled reads can finish through their route's normal error
            # envelope. The task is still done, so its worker slot is free.
            pass
        return True


async def run_read_request(
    jobs: WebReadJobs | None,
    request_id: str | None,
    work: Callable[[Event | None], Awaitable[Any]],
) -> dict[str, Any]:
    """Normalize cancellation, timeout, and capacity outcomes for view routes.

    A missing manager is useful for isolated builder tests and embedding
    callers. The store still provides a private read connection and SQL budget,
    but the work cannot be invalidated by another route.
    """

    try:
        if jobs is None:
            return await work(None)
        return await jobs.run(request_id, work)
    except ReadCancelled:
        return {"ready": False, "status": "cancelled", "message": "读取已取消。"}
    except ReadBudgetExceeded:
        return {
            "ready": False,
            "status": "timeout",
            "message": "读取超过时间上限，请缩小筛选范围后重试。",
        }
    except ReadQueueFull:
        return {
            "ready": False,
            "status": "busy",
            "message": "当前读取任务较多，请稍后重试。",
        }


__all__ = [
    "InvalidReadRequestId",
    "ReadQueueFull",
    "WebReadJobs",
    "checked_request_id",
    "request_id_from",
    "run_read_request",
]
