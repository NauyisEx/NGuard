"""面板「入群申请」+「本群管理员」的**路由 handler**。

五条路由（**必须**在 ``features/webui_route_methods.py`` 显式登记，否则拒绝注册）：

* ``GET  join/list``         —— 只读：库里的申请 + 计数 + 开关状态；
* ``POST join/refresh``      —— 拉平台 → 落库；
* ``POST join/decide``       —— 同意 / 拒绝（幂等靠库里的 claim）；
* ``GET  group_admins/list`` —— 只读：本群名单 + 全局名单；
* ``POST group_admins/save`` —— 整份替换本群名单（可并入/清空全局名单）。

⚠️ 错误分层（与 ``webui_ops_routes`` 同口径）
--------------------------------------------
* **参数**缺失/非法 ⇒ ``json_err(msg, 400)`` —— 是调用方的问题；
* **执行结果**失败（平台未开通、不是管理员、这条已被处理…）⇒ ``200 + ok:false``
  —— 那是"操作没成功"这个**正常结果**，用 4xx 表示会让前端丢掉 ``code``，
  而 ``code`` 正是用户唯一能据以判断下一步的东西。

⚠️ ``join/refresh`` 失败**绝不能显示成"没有新申请"**：``code`` / ``detail``
必须原样带出去（平台侧失败与"真的没人申请"是两件完全不同的事）。

⚠️ GET 路由的参数一律经 :func:`features.webui_io.pick_param` 读（查询串不在
kwargs 里 —— 2026-10-05 的真机事故）。
"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from core.ports import JOIN_OP_APPROVE, JOIN_OP_DECLINE
from features.webui_groups_view import (
    build_group_admins,
    global_admins,
    group_admin_max_of,
    save_group_admins,
)
from features.webui_io import (
    json_body,
    json_err,
    json_ok,
    merge_payload,
    pick_param,
)
from features.webui_join_view import (
    build_join_page,
    decide_join,
    purge_join_history,
    refresh_join,
)
from features.webui_ops_platform import MAX_REF_CHARS, clean_ref

#: ``op`` 的两种合法取值（与平台字段逐字一致）。
VALID_OPS = (JOIN_OP_APPROVE, JOIN_OP_DECLINE)

#: ``senders`` 文本的分隔符（半角/全角逗号、分号、换行）。
SENDER_SEPARATORS = ",;，；\r\n\t"


def parse_senders(text: Any) -> list[str]:
    """把界面文本切成名单：``,`` ``;`` ``，`` ``；`` 换行都算分隔，去空去重（保序）。"""
    normalized = str(text or "")
    for sep in SENDER_SEPARATORS:
        normalized = normalized.replace(sep, ",")
    out: list[str] = []
    for part in normalized.split(","):
        token = part.strip()
        if token and token not in out:
            out.append(token)
    return out


def merge_with_global(services: Mapping[str, Any], senders: Sequence[str]) -> list[str]:
    """把全局名单**并入**本群名单（本群在前，全局在后，去重）。"""
    return parse_senders(",".join([*senders, *global_admins(services)]))


def _flag(value: Any) -> bool:
    """表单里的布尔：认 ``true/1/on/yes``，其余为假（**不猜**）。"""
    token = str(value if value is not None else "").strip().lower()
    return token in ("1", "true", "on", "yes")


def _group_or_empty(data: Mapping[str, Any], kw: Mapping[str, Any]) -> str:
    """群标识：优先请求体，其次查询串（GET），最后过零信任白名单。"""
    raw = str(data.get("group_ref") or "").strip() or str(
        pick_param(kw, "group_ref") or ""
    ).strip()
    return clean_ref(raw)


def build_join_handlers(services: Mapping[str, Any]) -> dict[str, Any]:
    """构造五条路由的 handler（路由名 → 协程函数）。"""

    async def join_list(**kw: Any) -> Any:
        """只读：本群入群申请。**总开关关时不冒充"没有申请"**（见 view 的 notice）。"""
        try:
            data = merge_payload(await json_body(default={}), kw)
            group = _group_or_empty(data, kw)
            if not group:
                return json_err(
                    f"group_ref 不能为空（要看哪个群的入群申请；需非空、ASCII、"
                    f"≤{MAX_REF_CHARS} 字的平台群标识）", 400,
                )
            return json_ok(await build_join_page(services, group_ref=group))
        except Exception as exc:  # noqa: BLE001
            return json_err(f"读取入群申请失败：{type(exc).__name__}", 503)

    async def join_refresh(**kw: Any) -> Any:
        """拉平台 → 落库。执行失败一律 **200 + ok:false + code + detail**。"""
        try:
            data = merge_payload(await json_body(default={}), kw)
            group = _group_or_empty(data, kw)
            if not group:
                return json_err("group_ref 不能为空（要拉哪个群的入群申请）", 400)
            return json_ok(await refresh_join(services, group_ref=group))
        except Exception as exc:  # noqa: BLE001
            return json_ok({
                "ok": False, "code": "internal_error", "pulled": 0,
                "detail": f"拉取入群申请时出错：{type(exc).__name__}",
            })

    async def join_decide(**kw: Any) -> Any:
        """同意 / 拒绝。**只认行 id**（``row_id``）。

        ⚠️ v0.67.1 起不再接受 ``join_request_id`` 作为行定位：
        平台令牌每次拉取都会变（见 ``infra/storage_join`` 模块 docstring），
        拿它定位会在"刷新之后"找不到那条其实还待处理的行。
        旧前端缓存若仍传 ``join_request_id`` ⇒ **显式 400 并让用户刷新页面**，
        绝不"猜一个行"——那会批到别人的申请。
        """
        data = merge_payload(await json_body(default={}), kw)
        group = _group_or_empty(data, kw)
        if not group:
            return json_err("group_ref 不能为空（要处理哪个群的申请）", 400)
        raw_id = data.get("row_id")
        if raw_id in (None, ""):
            if str(data.get("join_request_id") or "").strip():
                return json_err(
                    "面板已升级：请**刷新页面**后重试（提交参数从 join_request_id "
                    "改成了 row_id —— 平台那个 id 每次拉取都会变，不能用来定位行）。", 400,
                )
            return json_err("row_id 不能为空（要处理列表里的哪一条）", 400)
        try:
            row_id = int(raw_id)
        except (TypeError, ValueError):
            return json_err("row_id 必须是整数（列表里那一行的 id）", 400)
        if row_id <= 0:
            return json_err("row_id 必须是正整数", 400)
        op = str(data.get("op") or "").strip().lower()
        if op not in VALID_OPS:
            return json_err("op 只能是 approve（同意）或 decline（拒绝）", 400)
        try:
            return json_ok(await decide_join(
                services,
                group_ref=group,
                row_id=row_id,
                op=op,
                reason=str(data.get("reason") or "")[:64],
                blacklist=_flag(data.get("blacklist")),
            ))
        except Exception as exc:  # noqa: BLE001
            return json_ok({
                "ok": False, "code": "internal_error",
                "detail": f"处理入群申请时出错：{type(exc).__name__}",
            })

    async def join_purge(**kw: Any) -> Any:
        """清理本群的审批记录。**必须显式确认**（``confirm=purge``）才动数据。"""
        data = merge_payload(await json_body(default={}), kw)
        group = _group_or_empty(data, kw)
        if not group:
            return json_err("group_ref 不能为空（要清哪个群的记录）", 400)
        scope = str(data.get("scope") or "").strip().lower()
        if scope not in ("handled", "all"):
            return json_err("scope 只能是 handled（只清已处理）或 all（全清）", 400)
        if str(data.get("confirm") or "").strip().lower() != "purge":
            return json_err(
                "缺少确认：真的要清理请带 confirm=purge"
                "（这是删除操作，不接受「顺手调一下」）。", 400,
            )
        try:
            return json_ok(await purge_join_history(
                services, group_ref=group, scope=scope
            ))
        except Exception as exc:  # noqa: BLE001
            return json_ok({
                "ok": False, "code": "internal_error",
                "detail": f"清理入群记录时出错：{type(exc).__name__}",
            })

    async def group_admins_list(**kw: Any) -> Any:
        """只读：本群名单 + 全局名单。"""
        try:
            data = merge_payload(await json_body(default={}), kw)
            group = _group_or_empty(data, kw)
            if not group:
                return json_err("group_ref 不能为空（要看哪个群的管理员）", 400)
            return json_ok(await build_group_admins(services, group_ref=group))
        except Exception as exc:  # noqa: BLE001
            return json_err(f"读取本群管理员失败：{type(exc).__name__}", 503)

    async def group_admins_save(**kw: Any) -> Any:
        """整份替换本群名单（可并入 / 清空全局名单）。

        ``senders`` **必须显式给出**（清空请传空串）—— 缺这个键更像前端 bug，
        静默当成"清空"会把用户的名单一次抹掉。
        """
        data = merge_payload(await json_body(default={}), kw)
        group = _group_or_empty(data, kw)
        if not group:
            return json_err("group_ref 不能为空（要保存哪个群的名单）", 400)
        if "senders" not in data:
            return json_err(
                "senders 不能为空（要保存的名单；清空请显式传空字符串）", 400
            )

        senders = parse_senders(data.get("senders"))
        if _flag(data.get("from_global")):
            senders = merge_with_global(services, senders)
        cap = group_admin_max_of(services)
        if len(senders) > cap:
            return json_err(
                f"名单最多 {cap} 条，这次提交了 {len(senders)} 条 —— "
                "已拒绝保存（不静默截断）。请分批或精简后再存；"
                "上限可在「设置 → 生效范围与豁免 → 本群管理员名单上限」调大。", 400,
            )
        try:
            return json_ok(await save_group_admins(
                services,
                group_ref=group,
                senders=senders,
                clear_global=_flag(data.get("clear_global")),
            ))
        except Exception as exc:  # noqa: BLE001
            return json_ok({
                "ok": False, "code": "internal_error",
                "detail": f"保存本群管理员失败：{type(exc).__name__}",
            })

    return {
        "join/list": join_list,
        "join/refresh": join_refresh,
        "join/decide": join_decide,
        "join/purge": join_purge,
        "group_admins/list": group_admins_list,
        "group_admins/save": group_admins_save,
    }


__all__ = ["VALID_OPS", "build_join_handlers"]
