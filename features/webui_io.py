"""面板后端的框架 I/O —— 请求读取与响应信封。

从 ``features/webui_feature.py`` 拆出（那支超出行数预算）。
拆分边界按「**跟框架打交道**」与「**挂路由 / 取数据**」划：

* 本模块：读请求体 / 读查询参数 / 包响应信封 —— 全部依赖 AstrBot 的
  ``astrbot.api.web``，且都做**降级兜底**（单测环境没有框架也能跑）；
* ``webui_feature.py``：路由注册与装配；
* ``webui_views.py``：纯数据构造。

⚠️ 这里封着两个真机踩到的坑（见各函数文档）：
1. 请求体**不在 kwargs 里**，必须 ``await request.json()`` 自己读；
2. ``json_response`` 的 ``status_code`` 是**关键字专属**，位置传参会丢状态码。
"""

from __future__ import annotations

from typing import Any, Callable, Mapping


# ---------------------------------------------------------------------------
# 响应工具（坑 1 与坑 2 的处理都集中在这里）
# ---------------------------------------------------------------------------


def json_ok(payload: Any, status: int = 200) -> Any:
    """统一成功响应。``status_code`` **必须关键字传参**，否则状态码会丢。"""
    try:
        from astrbot.api.web import json_response  # 延迟导入：单测环境没有它
    except Exception:
        return payload, status
    try:
        return json_response(payload, status_code=status)
    except Exception:
        # 任何异常都不得抛出，且必须保住状态码
        return payload, status


def json_err(message: str, status: int = 400) -> Any:
    """统一错误响应。形状必须与框架信封一致，否则前端认不出。"""
    try:
        from astrbot.api.web import error_response
    except Exception:
        return {"status": "error", "message": message, "data": None}, status
    try:
        return error_response(message, status_code=status)
    except Exception:
        return {"status": "error", "message": message, "data": None}, status


async def json_body(default: Any = None) -> Any:
    """读取 POST **请求体**。

    ⚠️ 这是一个真机踩到的坑：AstrBot 的 ``register_web_api`` 只把
    **路径参数**（形如 ``<name>``）作为**关键字参数**注入 handler，
    **请求体不在 kwargs 里，必须自己读**。

    我一开始把 ``label`` / ``word`` 当 kwargs 取，结果永远拿到空值 ——
    面板上表现为"生成失败：请求异常：备注不能为空"。

    读不到（例如单测环境没有 astrbot）时返回 ``default``，调用方自行兜底。
    """
    try:
        from astrbot.api.web import request  # 延迟 import：单测环境没有它
    except Exception:
        return default
    try:
        return await request.json(default=default)
    except Exception:
        return default


def query_param(name: str, default: Any = None) -> Any:
    """读取 URL **查询参数**（同样不在 kwargs 里）。"""
    try:
        from astrbot.api.web import request
    except Exception:
        return default
    try:
        return request.query.get(name, default)
    except Exception:
        return default


def pick_param(
    kw: Mapping[str, Any], name: str, default: Any = "",
    *, get_param: Callable[[str, Any], Any] | None = None,
) -> Any:
    """从 **kwargs** 或 **查询串** 里取一个参数。

    ⚠️ **GET 路由的参数必须经这里（或直接经 ``query_param``）读取。**
    这是 2026-10-05 的一次真机事故换来的：

    用户报「操作台里选一个群，一选就跳回未选择」。查下来是新增的
    ``webui_ops_routes`` **只读了请求体与 kwargs** —— 而前端走的是**查询串**。
    于是 ``group_ref`` 从未到达后端，后端照实回显空串，
    前端把它当成"未选择"，**选择就被清掉了**，且全程没有任何报错。

    框架事实（见 :func:`json_body` / :func:`query_param` 的文档）：
    ``register_web_api`` 只把**路径参数**（``<name>``）注入 kwargs，
    **查询串不在 kwargs 里**。所以只认 kwargs 的 handler 在真实环境里
    永远取不到值 —— 而在单测里直接传 kwargs 却一切正常，
    **这正是它能溜过测试的原因**。

    为什么做成共用函数而不是各模块各写一份 ``_pick``：此前
    ``webui_raw_routes`` 与 ``webui_members_routes`` 已各有一份**同名同逻辑**的
    私有实现，新增路由时很自然就**再抄一份**（或者干脆忘了写）。
    抽成一处之后，"读取参数"只有一个正确写法。

    Args:
        kw: handler 收到的关键字参数（框架注入的路径参数）。
        name: 参数名。
        default: 两处都取不到时的返回值。
        get_param: 查询串取值函数，默认 :func:`query_param`；
            测试可注入替身（如 ``webui_raw_routes`` 的 ``param=`` 参数）。

    Returns:
        优先 kwargs，其次查询串；两者都空则返回 ``default``。
        **kwargs 优先是刻意的**：路径参数是框架解析出来的，比手工拼的查询串更可信。
    """
    getter = get_param or query_param
    value = (kw or {}).get(name)
    if value in (None, ""):
        try:
            value = getter(name, default)
        except Exception:
            value = default
    return default if value is None else value


def merge_payload(body: Any, kw: Mapping[str, Any]) -> dict[str, Any]:
    """把「请求体」与「路径参数」合并成一份取值表。

    合并而不是只取其一，是为了让 handler 在**单测里也能直接调用**
    （单测没有框架的 request 对象，只能传 kwargs）。
    请求体优先 —— 它才是真正的业务输入。
    """
    merged: dict[str, Any] = dict(kw or {})
    if isinstance(body, Mapping):
        merged.update(body)
    return merged


__all__ = [
    "json_body",
    "json_err",
    "json_ok",
    "merge_payload",
    "pick_param",
    "query_param",
]
