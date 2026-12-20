"""Read-only route for management audit pages."""

from __future__ import annotations

from typing import Any, Mapping

from features.webui_admin_audit import build_admin_audit
from features.webui_io import json_err, json_ok, query_param
from features.webui_read_jobs import (
    InvalidReadRequestId,
    request_id_from,
    run_read_request,
)


def build_admin_audit_handlers(
    services: Mapping[str, Any], *, param: Any = None
) -> dict[str, Any]:
    get_param = param or query_param
    jobs = services.get("webui_read_jobs")

    async def page(**kw: Any) -> Any:
        try:
            request_id = request_id_from(kw, fallback=get_param)
        except InvalidReadRequestId as exc:
            return json_err(str(exc), 400)

        def value(name: str, default: Any = "") -> Any:
            found = kw.get(name)
            if found in (None, ""):
                found = get_param(name, default)
            return default if found is None else found

        async def work(cancel_event: Any) -> Any:
            return await build_admin_audit(
                services,
                group_ref=value("group_ref"),
                source=value("source"),
                action_key=value("action_key"),
                actor_ref=value("actor_ref"),
                status=value("status"),
                since=value("since"),
                until=value("until"),
                limit=value("limit", 50),
                snapshot_id=value("snapshot_id") or None,
                before_ts=value("before_ts") or None,
                before_id=value("before_id") or None,
                include_summary=str(value("include_summary", "1")).lower()
                not in {"0", "false", "no"},
                cancel_event=cancel_event,
            )

        try:
            result = await run_read_request(jobs, request_id, work)
        except ValueError as exc:
            return json_err(str(exc), 400)
        except Exception as exc:
            return json_err(f"读取管理操作审计失败（{type(exc).__name__}）")
        if result is None:
            return json_err("审计存储不可用", 503)
        return json_ok(result)

    async def groups(**kw: Any) -> Any:
        try:
            request_id = request_id_from(kw, fallback=get_param)
        except InvalidReadRequestId as exc:
            return json_err(str(exc), 400)

        prefix = kw.get("prefix")
        if prefix in (None, ""):
            prefix = get_param("prefix", "")
        limit = kw.get("limit")
        if limit in (None, ""):
            limit = get_param("limit", 100)
        include_group_ref = kw.get("include_group_ref")
        if include_group_ref in (None, ""):
            include_group_ref = get_param("include_group_ref", "")

        async def work(cancel_event: Any) -> Any:
            store = services.get("store")
            lister = getattr(store, "list_admin_audit_groups", None)
            if not callable(lister):
                return None
            return await lister(
                prefix=str(prefix or ""),
                include_group_ref=str(include_group_ref or ""),
                limit=limit,
                cancel_event=cancel_event,
            )

        try:
            result = await run_read_request(jobs, request_id, work)
        except ValueError as exc:
            return json_err(str(exc), 400)
        except Exception as exc:
            return json_err(f"读取历史群候选失败（{type(exc).__name__}）")
        if result is None:
            return json_err("审计存储不可用", 503)
        return json_ok({"groups": result})

    return {"admin-audit/page": page, "admin-audit/groups": groups}


__all__ = ["build_admin_audit_handlers"]
