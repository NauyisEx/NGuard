"""群资料 → 面板文案的适配层。

为什么单列
----------
``build_groups`` 必须容忍「``group_meta`` 服务没装配」这一种情况：
功能被配置关掉、或上游端口缺失时，群列表本身仍要出得来。
把"服务可能不存在 / describe 可能出错 → 退回可读默认值"这件事收在一处，
面板视图那边就只剩拼装，``webui_views.py`` 也能守住行数预算。
"""

from __future__ import annotations

from typing import Any, Mapping

#: 没取过群资料时的可读默认值。
META_DEFAULTS: dict[str, str] = {
    "code": "",
    "hint": "还没取过群信息（点「取群信息」）",
    "recv_hint": "",
}


def describe_meta(service: Any, meta: Mapping[str, Any] | None) -> dict[str, str]:
    """用 ``group_meta`` 服务把记录翻成面板文案；服务缺失或出错时退回默认值。

    **绝不抛异常**：群列表的可读性不该被一个可选服务绑死。
    """
    if service is None:
        return dict(META_DEFAULTS)
    describe = getattr(service, "describe", None)
    if not callable(describe):
        return dict(META_DEFAULTS)
    try:
        out = describe(meta)
    except Exception:
        return dict(META_DEFAULTS)
    if not isinstance(out, Mapping):
        return dict(META_DEFAULTS)
    return {key: str(out.get(key) or "") for key in META_DEFAULTS}


__all__ = ["META_DEFAULTS", "describe_meta"]
