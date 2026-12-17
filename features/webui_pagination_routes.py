"""Read routes for the three paginated audit pages."""

from __future__ import annotations

from typing import Any, Mapping

from features.webui_io import json_err, json_ok, query_param
from features.webui_read_jobs import (
    InvalidReadRequestId,
    request_id_from,
    run_read_request,
)
from features.webui_views import build_evidence_count, build_evidence_list
from features.webui_violation_view import (
    build_violation_count,
    build_violation_groups,
    build_violations,
)


def build_pagination_handlers(
    services: Mapping[str, Any], *, param: Any = None
) -> dict[str, Any]:
    """Build list/count/group handlers with shared parameter and cancellation rules."""

    get_param = param or query_param
    jobs = services.get("webui_read_jobs") if isinstance(services, Mapping) else None

    def filters(kw: Mapping[str, Any]) -> dict[str, Any]:
        # Keep the original values until the strict view boundary validates
        # them. Coercion here could turn invalid input into an unfiltered query.
        return {
            "group_ref": get_param_value(kw, "group_ref", "", get_param),
            "since": get_param_value(kw, "since", "", get_param),
            "until": get_param_value(kw, "until", "", get_param),
            "query": get_param_value(kw, "q", "", get_param),
        }

    async def _read(kw: Mapping[str, Any], work: Any, *, label: str) -> Any:
        try:
            request_id = request_id_from(kw, fallback=get_param)
        except InvalidReadRequestId as exc:
            return json_err(str(exc), 400)
        try:
            return json_ok(await run_read_request(jobs, request_id, work))
        except ValueError as exc:
            return json_err(str(exc), 400)
        except Exception as exc:
            return json_err(f"{label}失败：{type(exc).__name__}")

    async def violations(**kw: Any) -> Any:
        f = filters(kw)

        async def work(cancel_event):
            return await build_violations(
                services,
                limit=get_param_value(kw, "limit", 50, get_param),
                offset=get_param_value(kw, "offset", 0, get_param),
                group_ref=f["group_ref"], since=f["since"], until=f["until"],
                query=f["query"], snapshot_id=get_param_value(kw, "snapshot_id", "", get_param),
                before_id=get_param_value(kw, "before_id", "", get_param),
                after_id=get_param_value(kw, "after_id", "", get_param),
                known_count=get_param_value(kw, "known_count", None, get_param),
                include_count=False, include_groups=False, cancel_event=cancel_event,
            )

        return await _read(kw, work, label="读取违规记录")

    async def violations_count(**kw: Any) -> Any:
        f = filters(kw)

        async def work(cancel_event):
            return await build_violation_count(
                services,
                group_ref=f["group_ref"], since=f["since"], until=f["until"],
                query=f["query"], snapshot_id=get_param_value(kw, "snapshot_id", "", get_param),
                cancel_event=cancel_event,
            )

        return await _read(kw, work, label="统计违规记录")

    async def violations_groups(**kw: Any) -> Any:
        async def work(cancel_event):
            return await build_violation_groups(services, cancel_event=cancel_event)

        return await _read(kw, work, label="读取违规群清单")

    async def evidence_list(**kw: Any) -> Any:
        try:
            group_ref = normalized_group(kw, get_param)
        except ValueError as exc:
            return json_err(str(exc), 400)

        async def work(cancel_event):
            return await build_evidence_list(
                services,
                group_ref=group_ref,
                limit=get_param_value(kw, "limit", 50, get_param),
                offset=get_param_value(kw, "offset", 0, get_param),
                snapshot_id=get_param_value(kw, "snapshot_id", "", get_param),
                before_id=get_param_value(kw, "before_id", "", get_param),
                after_id=get_param_value(kw, "after_id", "", get_param),
                known_count=get_param_value(kw, "known_count", None, get_param),
                cancel_event=cancel_event,
            )

        return await _read(kw, work, label="读取动作证据")

    async def evidence_count(**kw: Any) -> Any:
        try:
            group_ref = normalized_group(kw, get_param)
        except ValueError as exc:
            return json_err(str(exc), 400)

        async def work(cancel_event):
            return await build_evidence_count(
                services, group_ref=group_ref,
                snapshot_id=get_param_value(kw, "snapshot_id", "", get_param),
                cancel_event=cancel_event,
            )

        return await _read(kw, work, label="统计动作证据")

    return {
        "violations": violations,
        "violations/count": violations_count,
        "violations/groups": violations_groups,
        "evidence/list": evidence_list,
        "evidence/count": evidence_count,
    }


def get_param_value(kw: Mapping[str, Any], name: str, default: Any, get_param: Any) -> Any:
    """Prefer injected route kwargs, then query-string input, without truthiness traps."""

    value = kw.get(name)
    if value in (None, ""):
        value = get_param(name, default)
    return default if value is None else value


def normalized_group(kw: Mapping[str, Any], get_param: Any) -> str:
    value = kw.get("group_ref")
    if value in (None, ""):
        value = get_param("group_ref", "")
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        raise ValueError("group_ref must be a string")
    token = value.strip()
    if len(token) > 512:
        raise ValueError("group_ref is too long")
    return token


__all__ = ["build_pagination_handlers"]
