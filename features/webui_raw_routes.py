"""面板「原始记录」页的三个路由 handler —— 按群 / 时间翻看与导出。

从 ``features/webui_feature.py`` 拆出：那支拆前已到 395 行，**贴着 400 行预算**，
再往里塞三个 handler 就必然超。按项目纪律「逻辑膨胀要拆分，不抬预算」，
把它们挪到这里，与 ``features/webui_actions.py``（写操作集中一处）的做法一致。

依赖方向：本模块 import ``webui_io``（框架信封）与 ``webui_raw_view``（纯数据构造），
**不反向依赖** ``webui_feature`` —— 注册权仍留在那边，这里只提供 `route → handler`。

参数只有一处解析（``_filters``）：列表、详情、导出三处筛选口径必须一致，
否则"列表能筛、导出筛不了"这类不一致会静默存在，而用户只会觉得"导出好像不全"。
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from features.webui_io import (
    json_err,
    json_ok,
    pick_param,
    query_param,
)
from features.webui_raw_view import (
    MAX_EXPORT,
    build_raw_detail,
    build_raw_export_for,
    build_raw_groups,
    build_raw_count,
    build_raw_page,
)
from features.webui_read_jobs import (
    InvalidReadRequestId,
    request_id_from,
    run_read_request,
)


def build_raw_handlers(
    services: Mapping[str, Any],
    *,
    param: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """构造原始记录的三个 GET handler（路由名 → 协程函数）。"""
    get_param = param or query_param
    read_jobs = services.get("webui_read_jobs") if isinstance(services, Mapping) else None

    async def _managed_read(kw: Mapping[str, Any], label: str, work: Any) -> Any:
        try:
            request_id = request_id_from(kw, fallback=get_param)
        except InvalidReadRequestId as exc:
            return json_err(str(exc), 400)
        try:
            return json_ok(await run_read_request(read_jobs, request_id, work))
        except ValueError as exc:
            return json_err(str(exc), 400)
        except Exception as exc:
            return json_err(f"{label}失败：{type(exc).__name__}")

    def _pick(kw: Mapping[str, Any], name: str, default: Any = "") -> Any:
        """薄封装：把（可注入的）查询串取值函数交给共用的 ``pick_param``。

        为什么不再自己实现一遍：这份逻辑原先在本文件与
        ``webui_members_routes`` **各有一份**，于是新增 GET 路由时
        ``webui_ops_routes`` 漏了一份 —— 用户报「选群后跳回未选择」。
        抽成共用实现后，"读参数"只有一个正确写法（详见 ``webui_io.pick_param``）。
        """
        return pick_param(kw, name, default, get_param=get_param)

    def _filters(kw: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "group_ref": _pick(kw, "group_ref"),
            "since": _pick(kw, "since", ""),
            "until": _pick(kw, "until", ""),
            "query": _pick(kw, "q"),
        }

    async def raw_list(**kw: Any) -> Any:
        """原始记录列表（**不含正文**，正文按条取）。"""
        f = _filters(kw)
        async def work(cancel_event):
            return await build_raw_page(
                    services,
                    group_ref=f["group_ref"], since=f["since"], until=f["until"],
                    query=f["query"],
                    offset=_pick(kw, "offset", 0),
                    limit=_pick(kw, "limit", 50),
                    snapshot_id=_pick(kw, "snapshot_id", ""),
                    before_id=_pick(kw, "before_id", ""),
                    after_id=_pick(kw, "after_id", ""),
                    known_count=_pick(kw, "known_count", None),
                    cancel_event=cancel_event,
                )

        return await _managed_read(kw, "读取原始记录", work)

    async def raw_count(**kw: Any) -> Any:
        """按列表的完整筛选快照统计总量。"""
        f = _filters(kw)

        async def work(cancel_event):
            return await build_raw_count(
                services,
                group_ref=f["group_ref"], since=f["since"], until=f["until"],
                query=f["query"], snapshot_id=_pick(kw, "snapshot_id", ""),
                cancel_event=cancel_event,
            )

        return await _managed_read(kw, "统计原始记录", work)

    async def raw_detail(**kw: Any) -> Any:
        """取单条完整内容（含平台原始结构与送审全文）。"""
        try:
            return json_ok(
                await build_raw_detail(services, row_id=_pick(kw, "id", ""))
            )
        except Exception as exc:
            return json_err(f"读取原始记录详情失败：{type(exc).__name__}")

    async def raw_groups(**_kw: Any) -> Any:
        """群筛选项在原始记录首屏显示后单独读取。"""
        async def work(cancel_event):
            return await build_raw_groups(services, cancel_event=cancel_event)

        return await _managed_read(_kw, "读取原始记录群列表", work)

    async def raw_export(**kw: Any) -> Any:
        """导出为 json / jsonl / txt。

        返回**文本**而不是文件流：面板在沙箱 iframe 里，用 Blob + ``<a download>``
        落盘最省事（沙箱已允许 ``allow-downloads``），也不需要后端去猜
        下载响应的头怎么设。

        ⚠️ 导出必须能说明自己的口径：返回体带 ``filters`` 与 ``truncated``，
        文件头也写进去 —— 一个不知来路的导出文件三天后毫无价值。
        """
        f = _filters(kw)
        fmt = str(_pick(kw, "format", "json") or "json")
        limit = _pick(kw, "limit", "") or MAX_EXPORT
        try:
            return json_ok(
                await build_raw_export_for(
                    services,
                    group_ref=f["group_ref"], since=f["since"], until=f["until"],
                    query=f["query"], fmt=fmt, limit=limit,
                )
            )
        except Exception as exc:
            return json_err(f"导出原始记录失败：{type(exc).__name__}")

    return {
        "raw/list": raw_list,
        "raw/count": raw_count,
        "raw/groups": raw_groups,
        "raw/detail": raw_detail,
        "raw/export": raw_export,
    }


__all__ = ["build_raw_handlers"]
