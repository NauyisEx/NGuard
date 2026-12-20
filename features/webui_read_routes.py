"""Routes for invalidating obsolete, read-only panel requests."""

from __future__ import annotations

import asyncio
from typing import Any

from features.webui_io import json_err, json_ok, json_body, merge_payload
from features.webui_read_jobs import (
    InvalidReadRequestId,
    WebReadJobs,
    checked_request_id,
)


def build_read_cancel_handler(jobs: WebReadJobs):
    """Build the single POST endpoint used to cancel obsolete dashboard GETs."""

    async def cancel_reads(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        raw_ids = data.get("request_ids")
        if not isinstance(raw_ids, list) or not 1 <= len(raw_ids) <= 32:
            return json_err("request_ids 必须是 1 到 32 项的数组", 400)
        ids: list[str] = []
        try:
            for item in raw_ids:
                ids.append(checked_request_id(item))
        except InvalidReadRequestId as exc:
            return json_err(str(exc), 400)
        # De-duplicate without changing order. Cancellation is idempotent and
        # the manager bounds its remembered pre-arrival cancellations.
        unique = list(dict.fromkeys(ids))
        # Set cancellation flags concurrently, then acknowledge only after
        # workers have left their slots. The next page read can then start
        # without stacking behind stale database work.
        results = await asyncio.gather(
            *(jobs.cancel_and_wait(item) for item in unique)
        )
        active = sum(1 for item in results if item)
        return json_ok({"requested": len(unique), "active": active})

    return cancel_reads


__all__ = ["build_read_cancel_handler"]
