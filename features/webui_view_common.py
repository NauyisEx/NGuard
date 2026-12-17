"""面板视图的**公共小工具**（纯函数，无框架依赖）。

从 ``features/webui_views.py`` 拆出：那支已贴着 400 行上限，而 400 行里
有一块是"多个视图共用的显示助手"（截断、状态中文名、值渲染）。

拆出来的直接理由：新增「同群多条绑定」提示要给 ``build_groups`` 加逻辑，
而它所在的文件不能再长一行（本项目纪律：**逻辑膨胀要拆文件，不抬预算**）。
把这些助手放到独立模块后，``build_groups`` 可以整体搬进
:mod:`features.webui_groups_view`，两个视图模块共用同一份实现，不会各写一套。

**这里只有显示逻辑**：任何"这个群到底算不算配置过"之类的判断都不在这里 ——
那属于服务层，不能靠字符串拼出来。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.log import get_logger
from infra.storage_pairings import STATUS_BOUND, STATUS_PENDING, STATUS_REVOKED

_log = get_logger()

#: 绑定状态 → 界面文案。**只做显示**；一切判断用原始 ``status`` 值。
STATUS_LABELS: dict[str, str] = {
    STATUS_PENDING: "待绑定",
    STATUS_BOUND: "已绑定",
    STATUS_REVOKED: "已撤销",
}


def service_of(services: Mapping[str, Any], name: str) -> Any:
    return services.get(name)


def short_ref(ref: str) -> str:
    """把长串截成``前 8…后 4``。太短则原样返回。

    ⚠️ **只用于图片哈希这类"给人一眼认出是哪一条"的场景**，
    **不要用于 QQ 平台标识**（群标识 / 成员标识）。

    为什么标识不能用它（2026-10-05 用户点名要求）：
    面板上的标识是拿来**复制**的 —— 粘贴进「管理员名单」「本群免审名单」，
    或拿去核对"这条记录属于哪个群"。截断之后它就**不可用**了：
    复制出去是一个带省略号的假值，写进配置永远不会匹配。
    这是最典型的"展示了但不能用"的陷阱（同样的坑在 ``hash_short``
    与 ``hash_prefix`` 上已经踩过一次，见 :mod:`features.webui_views`）。

    那为什么日志侧还截断？因为**日志会被贴到群里/提给第三方排查**，
    而面板是**私有的管理员界面** —— 两边风险不同，口径就该不同。
    """
    if len(ref) <= 14:
        return ref
    return f"{ref[:8]}…{ref[-4:]}"


def hex_prefix(digest: str, length: int = 12) -> str:
    """取一段**纯十六进制**的哈希前缀（给写操作用，不能含省略号）。

    非十六进制字符一律剔除；结果不足 8 位就返回空串 —— 宁可让面板
    显示"这条没法移除"，也不要递一个注定匹配不到的串过去。
    """
    cleaned = "".join(ch for ch in str(digest).lower() if ch in "0123456789abcdef")
    if len(cleaned) < 8:
        return ""
    return cleaned[:length]


def render_value(value: Any) -> str:
    """把群配置的值渲染成界面字符串（布尔转中文、动作枚举取值）。"""
    from core.models import ActionKind

    if isinstance(value, bool):
        return "开启" if value else "关闭"
    if isinstance(value, ActionKind):
        return value.value
    if isinstance(value, (tuple, list)):
        return ",".join(
            item.value if isinstance(item, ActionKind) else str(item) for item in value
        )
    return str(value)


async def group_name_maps(
    services: Mapping[str, Any],
) -> tuple[dict[str, str], dict[str, str]]:
    """群标识 → （备注, 平台群名）—— 面板上把群标识显示成人能认的名字**只有这一份**。

    各页各写一遍必然漂移（"同一个群在 A 页有名字、在 B 页还是一串 openid"，
    而没人会想到那是两处取数）。四个视图（members / images / violations / ops）
    共用本函数。

    * 备注 = 绑定记录 ``label``（建绑定时管理员自己填的）；
    * 群名 = ``group_meta`` 的 ``name``（平台 ``/info`` 取回的真名）。

    取不到时对应键**缺席**（调用方用空串兜底）；任何异常一律吞掉退回空表 ——
    可读性不该因为一个可选服务没装配而让整页失败。
    """
    labels: dict[str, str] = {}
    bindings = service_of(services, "bindings")
    lister = getattr(bindings, "list_records", None) if bindings is not None else None
    if callable(lister):
        try:
            for row in await lister():
                ref = str(row.get("group_ref") or "").strip()
                label = str(row.get("label") or "").strip()
                if str(row.get("status") or "") == STATUS_BOUND and ref and label:
                    labels.setdefault(ref, label)
        except Exception as exc:
            _log.warning("[N-Guard] 读取群备注失败（按无名处理）：%s", type(exc).__name__)
            labels = {}
    names: dict[str, str] = {}
    meta = service_of(services, "group_meta")
    snapshotter = getattr(meta, "snapshot", None) if meta is not None else None
    if callable(snapshotter):
        try:
            for ref, record in dict(await snapshotter()).items():
                name = str((record or {}).get("name") or "").strip()
                if name:
                    names[str(ref)] = name
        except Exception as exc:
            _log.warning("[N-Guard] 读取群资料失败（按无名处理）：%s", type(exc).__name__)
            names = {}
    return labels, names


def group_display_name(
    ref: Any, labels: Mapping[str, str], names: Mapping[str, str]
) -> str:
    """一个群标识的**可读名**：备注优先，其次平台群名，都没有则空串。"""
    token = str(ref or "").strip()
    return labels.get(token, "") or names.get(token, "")


__all__ = [
    "STATUS_LABELS",
    "group_display_name",
    "group_name_maps",
    "hex_prefix",
    "render_value",
    "service_of",
    "short_ref",
]
