"""面板「数据清理」的路由 handler。

从 ``features/webui_feature.py`` 拆出（与 ``webui_raw_routes`` 同一个理由：
那支贴着 400 行预算，新东西必须拆出去）。

两个接口：

* ``GET  purge/page`` —— **只读**，列出各类数据现有多少条（含"保留期外"预估）；
  ``details=0`` 先返回精确总量，随后 ``details=1`` 补齐保留期统计；
* ``POST purge/run``  —— 执行清除，是**破坏性**操作。

⚠️ 破坏性操作的防线**在后端**（``webui_purge_view.run_purge`` 里校验范围与确认词），
不在前端。前端的两步确认只是"少误点"，不是安全边界 ——
谁都能直接 curl 这个接口。所以：
* 范围必须显式（内存缓存只能 all，数据库三类都要说清）；
* ``scope=all`` 必须带确认词 ``DELETE``；
* 校验不通过返回 **400 且如实说明缺什么**，而不是默默按"全部"执行。
"""

from __future__ import annotations

from typing import Any, Mapping

from features.webui_io import json_body, json_err, json_ok, merge_payload, pick_param, query_param
from features.webui_purge_view import build_purge_page, run_purge
from features.webui_read_jobs import (
    InvalidReadRequestId,
    request_id_from,
    run_read_request,
)


def build_purge_handlers(services: Mapping[str, Any]) -> dict[str, Any]:
    """构造数据清理的两个 handler（路由名 → 协程函数）。"""
    read_jobs = services.get("webui_read_jobs") if isinstance(services, Mapping) else None

    async def purge_page(**kw: Any) -> Any:
        """读取清理统计，纳入面板读任务队列并支持取消。"""
        try:
            request_id = request_id_from(kw, fallback=query_param)
        except InvalidReadRequestId as exc:
            return json_err(str(exc), 400)

        raw_details = pick_param(kw, "details", "1")
        if isinstance(raw_details, bool):
            details = raw_details
        elif isinstance(raw_details, int) and raw_details in (0, 1):
            details = bool(raw_details)
        elif isinstance(raw_details, str) and raw_details.strip().lower() in {
            "0", "1", "false", "true",
        }:
            details = raw_details.strip().lower() in {"1", "true"}
        else:
            return json_err("details 必须为 0 或 1", 400)

        async def work(cancel_event: Any) -> dict[str, Any]:
            return await build_purge_page(
                services, details=details, cancel_event=cancel_event
            )

        try:
            return json_ok(await run_read_request(read_jobs, request_id, work))
        except ValueError as exc:
            return json_err(str(exc), 400)
        except Exception as exc:
            return json_err(f"读取数据统计失败：{type(exc).__name__}")

    async def purge_run(**kw: Any) -> Any:
        """执行清除。参数不合法 → 400，并说清缺什么。"""
        data = merge_payload(await json_body(default={}), kw)
        target = str(data.get("target") or "").strip()
        scope = str(data.get("scope") or "").strip() or "all"
        group_ref = str(data.get("group_ref") or "").strip()
        confirm = str(data.get("confirm") or "")
        if not target:
            return json_err("target 不能为空（要清哪一类数据）", 400)
        try:
            result = await run_purge(
                services, target=target, scope=scope,
                group_ref=group_ref, confirm=confirm,
            )
        except Exception as exc:
            return json_err(f"清除失败：{type(exc).__name__}", 503)
        if not result.get("ok"):
            # 校验类失败用 400（参数问题），执行类失败用 503（环境问题）——
            # 面板据此决定"让我改参数"还是"让我看日志"，混成一个码就分不清了
            status = 400 if result.get("removed") is None else 503
            return json_err(
                str(result.get("error") or "清除未执行")
                + (f"（{result.get('hint')}）" if result.get("hint") else ""),
                status,
            )
        return json_ok(result)

    return {"purge/page": purge_page, "purge/run": purge_run}


__all__ = ["build_purge_handlers"]
