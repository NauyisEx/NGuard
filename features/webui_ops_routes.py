"""面板「操作台」的路由 handler。

两个接口：

* ``GET  ops/page`` —— **只读**：可选群、操作清单、平台连接状态、做不到的事；
* ``POST ops/run``  —— 执行一个操作（可批量）。

⚠️ 防线**在后端**（``webui_ops_view.run_op`` / ``run_batch``），不在前端。
谁都能直接 curl 这个接口，所以：

* 高风险操作的**二次确认由后端校验**（前端的两步按钮只是"少误点"，不是安全边界）；
* 群标识、成员标识、文本一律过零信任校验（面板来的值同样是不可信输入）；
* 参数本身错 → **400**；执行失败 → **200 + ``ok:false``**。

最后这条是刻意的：**"平台拒绝了这次操作"是一个正常结果，不是接口错误**。
用 400/503 表示它，会让面板把它渲染成一个错误横幅，
从而丢掉 ``code``（`permission_denied` / `expired` / `not_enabled`）
——而那正是用户唯一能据以判断"该去做什么"的东西。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.log import get_logger
from features.webui_io import (
    json_body,
    json_err,
    json_ok,
    merge_payload,
    pick_param,
)
from features.webui_ops_health import recover_models
from features.webui_ops_platform import MAX_REF_CHARS, clean_ref
from features.webui_ops_quote import DEFAULT_QUOTABLE_LIMIT, quotable_messages
from features.webui_ops_view import build_ops_page, run_batch, run_op

_log = get_logger()


def build_ops_handlers(services: Mapping[str, Any]) -> dict[str, Any]:
    """构造操作台的 handler（路由名 → 协程函数）。

    ``ops/page`` / ``ops/quotable`` 只读（GET）；``ops/run`` / ``ops/recover`` 写（POST）。
    """

    async def ops_page(**kw: Any) -> Any:
        """只读：操作台所需的一切。"""
        # ⚠️ **必须走 pick_param 读查询串**（2026-10-05 修的真机 bug）。
        #    框架只把**路径参数**注入 kwargs，而前端 ``apiGet`` 的参数在
        #    **查询串**里。原先这里只读了 ``merge_payload(json_body, kw)`` ⇒
        #    ``group_ref`` 永远为空 ⇒ 后端照实回显空串 ⇒ 前端把它当"未选择" ⇒
        #    **选群后立刻跳回未选择**（用户报的就是这个）。
        #    单测里直接传 kwargs 一切正常，所以它能溜过测试 ——
        #    这也是本次补"伪造框架 request"测试的原因。
        data = merge_payload(await json_body(default={}), kw)
        group = str(data.get("group_ref") or "").strip() or str(
            pick_param(kw, "group_ref") or ""
        ).strip()
        try:
            return json_ok(await build_ops_page(services, group_ref=group))
        except Exception as exc:
            return json_err(f"读取操作台失败：{type(exc).__name__}")

    async def ops_run(**kw: Any) -> Any:
        """执行操作。**未知操作/缺参数 → 400；执行结果一律 200 + ok 字段。**"""
        data = merge_payload(await json_body(default={}), kw)
        op_id = str(data.get("op_id") or "").strip()
        if not op_id:
            return json_err("op_id 不能为空（要执行哪个操作）", 400)

        params = data.get("params")
        if params is not None and not isinstance(params, Mapping):
            return json_err("params 必须是对象", 400)
        confirm = str(data.get("confirm") or "")
        confirm_text = str(data.get("confirm_text") or "")

        # 给了 group_refs 就是批量 —— 用**同一个** run_op 逐个执行，
        # 保证批量与单发的校验/确认/审计完全一致。
        batch = data.get("group_refs")
        try:
            if batch is not None:
                out = await run_batch(
                    services, op_id=op_id, group_refs=batch,
                    params=params, confirm=confirm, confirm_text=confirm_text,
                )
            else:
                out = await run_op(
                    services, op_id=op_id,
                    group_ref=str(data.get("group_ref") or ""),
                    params=params, confirm=confirm, confirm_text=confirm_text,
                )
        except Exception as exc:
            # run_op/run_batch 自己已经兜住异常了；真漏到这里也只是环境问题
            return json_err(f"操作执行失败：{type(exc).__name__}", 503)

        if not out.get("ok") and out.get("code") == "not_supported" and out.get("detail"):
            # 「未知操作」与「平台不支持」都是参数/能力问题 → 400，
            # 让面板把它当"你给的参数不对"处理，而不是"服务器坏了"。
            if str(out["detail"]).startswith("未知操作"):
                return json_err(str(out["detail"]), 400)
        return json_ok(out)

    async def ops_recover(**kw: Any) -> Any:
        """手动恢复被停用的模型。``provider_id`` 留空 = 全部恢复。

        **不需要二次确认** —— 理由见 ``webui_ops_health.recover_models``：
        它只清一个本地计数器，最坏后果是"下次失败时多试一次"，
        而那正是用户点它的目的。过严的确认会训练人绕过确认。
        """
        data = merge_payload(await json_body(default={}), kw)
        provider_id = str(data.get("provider_id") or "").strip()
        try:
            return json_ok(recover_models(services, provider_id))
        except Exception as exc:
            return json_err(f"恢复模型失败：{type(exc).__name__}", 503)

    async def ops_quotable(**kw: Any) -> Any:
        """只读：某个群的「可引用消息」候选 —— 供「引用哪条消息」下拉**按需刷新**。

        ⚠️ 为什么要有它（2026-10-16）：用户报「引用消息下拉不会自动刷新，
        每次都要自己点刷新之后才能引用新发出来的消息」。原来候选只在
        ``ops/page``（整页渲染时）取一次；发完一条新消息后**不会重取**。
        这个接口让下拉在**点开时**再拉一次最新候选，不必重渲染整页。

        与 ``ops/page`` 里那份候选**同源**：本函数**只**调
        :func:`features.webui_ops_quote.quotable_messages`，
        **绝不另写一份 SQL 或过滤逻辑**（两处各写一份必然漂移）。

        ⚠️ 参数走**查询串**（GET）—— 见 :func:`features.webui_io.pick_param` 的说明：
        框架只把路径参数注入 kwargs，查询串要自己读。

        ⚠️ **永不抛异常**（面板少一块不该白屏）：任何失败都包成 ``ok:false``。
        参数非法（群标识非 ASCII / 超长 / 非平台形态，``limit`` 越界）同样
        返回 ``ok:false`` 而不是 4xx —— 这是"面板上的一个下拉刷新失败"，
        不是接口错误，前端据此显示一句"读不到候选"即可。
        """
        #: ``limit`` 的上限与存储侧一次能返回的条数**同口径**（``min(50, limit)``）。
        #: 越界**不静默钳** —— 钳了会让调用方以为"拉到 100 条其实只有 50"。
        limit_max = 50
        data = merge_payload(await json_body(default={}), kw)
        raw_group = str(data.get("group_ref") or "").strip() or str(
            pick_param(kw, "group_ref", "") or ""
        ).strip()
        #: 零信任：群标识必须是平台下发的 openid 形态（非空 / ASCII / ≤128 / 白名单）。
        #: 复用 :func:`clean_ref` —— 与 ``build_ops_page`` 对同一个值的口径一致。
        group = clean_ref(raw_group)
        if not group:
            return json_ok({
                "ok": False,
                "group_ref": "",
                "limit": DEFAULT_QUOTABLE_LIMIT,
                "quotable": [],
                "error": f"group_ref 非法（需非空、ASCII、≤{MAX_REF_CHARS} 字的平台群标识）",
            })

        raw_limit = data.get("limit")
        if raw_limit in (None, ""):
            raw_limit = pick_param(kw, "limit", "")
        limit = DEFAULT_QUOTABLE_LIMIT
        if raw_limit not in (None, ""):
            try:
                limit = int(str(raw_limit).strip())
            except (TypeError, ValueError):
                return json_ok({
                    "ok": False, "group_ref": group,
                    "limit": DEFAULT_QUOTABLE_LIMIT, "quotable": [],
                    "error": f"limit 必须是 1–{limit_max} 的整数",
                })
            if not (1 <= limit <= limit_max):
                return json_ok({
                    "ok": False, "group_ref": group,
                    "limit": DEFAULT_QUOTABLE_LIMIT, "quotable": [],
                    "error": f"limit 超出范围（1–{limit_max}）",
                })

        try:
            rows = await quotable_messages(services, group_ref=group, limit=limit)
        except Exception as exc:                       # noqa: BLE001 —— 永不抛
            _log.warning("[N-Guard] 读取可引用消息候选失败：%s", type(exc).__name__)
            return json_ok({
                "ok": False, "group_ref": group, "limit": limit,
                "quotable": [], "error": f"读取候选失败：{type(exc).__name__}",
            })
        return json_ok({
            "ok": True, "group_ref": group, "limit": limit,
            "quotable": [dict(row) for row in rows],
        })

    #: ⚠️ 2026-10-22 用户决定**不做**「Markdown 插图免公网地址」了
    #: （`ops/md_image` 已随 `infra/qq_media.py` 一并删除）：那条路依赖一个
    #: 查不到任何公开依据的接口，真机回 400；平台真正有的富媒体上传
    #: （`msg_type=7`）与 Markdown 互斥，没法把图塞进正文。操作台只保留基础能力。
    return {"ops/page": ops_page, "ops/run": ops_run, "ops/recover": ops_recover,
            "ops/quotable": ops_quotable}


__all__ = ["build_ops_handlers"]
