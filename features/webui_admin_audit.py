"""Bounded page and summary queries for management operation audits."""

from __future__ import annotations

import time
import re
from datetime import datetime, timedelta
from typing import Any, Mapping

from features.webui_filter import as_ts, int_param


async def build_admin_audit(
    services: Mapping[str, Any],
    *,
    group_ref: Any = "",
    source: Any = "",
    action_key: Any = "",
    actor_ref: Any = "",
    status: Any = "",
    since: Any = "",
    until: Any = "",
    limit: Any = 50,
    snapshot_id: Any = None,
    before_ts: Any = None,
    before_id: Any = None,
    include_summary: bool = True,
    cancel_event: Any = None,
) -> dict[str, Any] | None:
    store = services.get("store")
    reader = getattr(store, "read_admin_audit", None)
    if not callable(reader):
        return None

    now = time.time()
    since_ts = as_ts(since) if since not in (None, "") else now - 30 * 86400
    until_ts = as_ts(until) if until not in (None, "") else now
    if since not in (None, "") and since_ts is None:
        raise ValueError("起始时间格式无效")
    if until not in (None, "") and until_ts is None:
        raise ValueError("结束时间格式无效")
    if isinstance(until, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", until.strip()):
        # Date inputs represent a whole local calendar day. Use the next local
        # midnight so daylight saving transitions keep the right day boundary.
        end_day = datetime.fromtimestamp(until_ts).date()
        until_ts = time.mktime((end_day + timedelta(days=1)).timetuple()) - 1
    return await reader(
        group_ref=str(group_ref or "").strip(),
        source=str(source or "").strip(),
        action_key=str(action_key or "").strip(),
        actor_ref=str(actor_ref or "").strip(),
        status=str(status or "").strip(),
        since=since_ts,
        until=until_ts,
        limit=int_param(limit, 50, minimum=1, maximum=100),
        snapshot_id=snapshot_id,
        before_ts=before_ts,
        before_id=before_id,
        include_summary=bool(include_summary),
        cancel_event=cancel_event,
    )


__all__ = ["build_admin_audit"]
