"""从平台给的群成员数据里**尽力**推导发送者的群角色。

为什么需要它
------------
* AstrBot 把 ``event.role`` **写死为 ``"member"``**
  （``astrbot/core/platform/astr_message_event.py:51``），适配器只有覆盖它
  才能变成 ``"admin"``；
* 全框架**只有一处**会覆盖 —— ``astrbot/core/pipeline/waking_check/stage.py:110``，
  它拿的是 **AstrBot 自己的 ``admins_id`` 配置**，不是群里的真实群主 / 管理员；
* QQ 官方适配器**不把角色映射到 ``event.role``**（grep ``role`` 零命中）—— 因此在
  QQ 开放平台上 ``event.role`` 恒为 ``member``。

**但这不等于"平台不提供群角色"** —— 这是本项目上一轮判断错的地方，已纠正：

* QQ 开放平台的事件体里**本来就有** ``author.member_role``
  （``member`` / ``admin`` / ``owner``，来源：官方 api-v2 事件体定义，查证 2026-10-03）。
  真相在 **``message_obj.raw_message.raw_data``** 里，AstrBot 只是没把它映射到
  ``event.role``；本模块的 :func:`role_from_raw_data` 就从这里取。
* 另有 **aiocqhttp（OneBot）适配器**会把群成员角色填进
  ``group.group_owner`` / ``group.group_admins``（注意：填的是 **Group 对象**，
  不是 ``event.role``）。本模块的 :func:`role_from_group` 从这两个字段里
  **尽力**推导 —— 它对 aiocqhttp 仍有用，保留。

:func:`resolve_role` 负责按**平台真相优先**的顺序把上面几种来源串起来
（顺序与其理由见该函数文档）。

零信任（这是本模块存在的另一半理由）
------------------------------------
``group_owner`` / ``group_admins`` 是**平台来的不可信输入**，且直接决定权限判定：

* 先校验**类型**（字符串 / 列表），再校验每个标识的**字符集与长度**；
* ``group_admins`` 是列表，但**不能**因为它是 list 就直接 ``in`` ——
  一条超长列表能把比对拖成拒绝服务面，因此有长度上限；
* 任何解析异常都收敛成"取不到"（返回 ``None``）并**留痕**，绝不外抛，
  也绝不静默丢（本项目「跳过必须留痕」纪律）。

取不到时返回 ``None``，由调用方回退到框架给的 ``event.role``（通常是 ``member``）——
**不伪造角色**。这就是"能从框架拿到角色就拿到"的补偿路径。
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from adapters.qq_content import RICH_SOURCE_PATHS, walk_path
from core.log import get_logger

_log = get_logger()

#: 成员标识白名单。与 ``core/collect_mention.py`` 同口径：这个值会参与权限判定，
#: 只接受 1–64 位 ASCII 字母 / 数字 / 下划线 / 连字符。
_MEMBER_ID_RE = re.compile(r"[A-Za-z0-9_\-]{1,64}")

#: ``group_admins`` 的长度上限。
#:
#: 列表来自平台，但**长度不可信**：无上限时，一条超大列表会让集合构造与比对
#: 变成拒绝服务面。超出上限即整体视为"取不到"（宁可不认，也不被拖垮）。
#: 取 512：远超任何真实群的管理员数量，不会造成正常的漏判。
MAX_GROUP_ADMINS = 512

#: 平台 ``author.member_role`` 的**白名单**：文档字面量，大小写敏感，
#: 比对前 casefold 后再查表。其余取值一律当"取不到"。
_MEMBER_ROLE_TOKENS: dict[str, str] = {
    "member": "member",
    "admin": "admin",
    "owner": "owner",
}

#: ``member_role`` 的长度上限。平台最长也就 5 个字符，给足余量但仍拦截超长填充。
_MAX_MEMBER_ROLE_CHARS = 32


def role_from_raw_data(raw_data: Any) -> str | None:
    """从平台事件体的 ``author.member_role`` 取发送者群角色。

    **这是平台给的真相**，优先级高于框架的 ``event.role``（后者被 AstrBot 写死为
    ``member``）。事件体里的 ``author.member_role`` 取值为 ``member`` / ``admin`` /
    ``owner``（来源：QQ 开放平台官方 api-v2 事件体定义，查证 2026-10-03）。

    零信任：``member_role`` 是**平台来的不可信输入** —— 只接受上述三个字面量
    （casefold 后白名单比对），非字符串 / 超长 / 嵌套结构一律当"取不到"并**留痕**。
    取不到返回 ``None``，由 :func:`resolve_role` 回退到下一个来源，**绝不伪造角色**。

    **永不抛异常。**
    """
    try:
        if not isinstance(raw_data, Mapping):
            return None
        author = raw_data.get("author")
        if isinstance(author, Mapping):
            value = author.get("member_role")
        else:
            value = getattr(author, "member_role", None)
        if value is None:
            return None
        if not isinstance(value, str):
            # 嵌套结构 / 数字等：不能猜，如实按取不到处理并留痕（禁止静默）
            _log.warning(
                "[N-Guard] author.member_role 类型非法（已忽略）：%s",
                type(value).__name__,
            )
            return None
        if len(value) > _MAX_MEMBER_ROLE_CHARS:
            _log.warning(
                "[N-Guard] author.member_role 超长（已忽略）：%d 字符", len(value)
            )
            return None
        mapped = _MEMBER_ROLE_TOKENS.get(value.casefold())
        if mapped is None:
            # 看到了候选值却不在白名单 —— 必须留痕，否则就是一次静默丢弃
            _log.warning(
                "[N-Guard] author.member_role 取值不在白名单（已忽略）：%r", value[:32]
            )
            return None
        return mapped
    except Exception as exc:  # 平台对象行为不可信，任何异常都收敛为"取不到"
        _log.warning(
            "[N-Guard] 读取 author.member_role 异常（按取不到处理）：%s",
            type(exc).__name__,
        )
        return None


def _raw_data_of(event: Any) -> Any:
    """从事件对象上按已核实的点分路径找到原始 payload（首个 Mapping）。"""
    for path in RICH_SOURCE_PATHS:
        candidate = walk_path(event, path)
        if isinstance(candidate, Mapping):
            return candidate
    return None


def resolve_role(event: Any, message_obj: Any, sender_ref: Any) -> Any:
    """按**平台真相优先**的顺序解析发送者群角色，取不到返回 ``None``。

    取值优先级（**顺序不可颠倒，理由写在每一条里**）：

    1. **``raw_data.author.member_role``（最高）** —— 平台事件体里给的真相。
       为什么它必须优先于 :func:`role_from_group`：后者只对 aiocqhttp 有效
       （QQ 开放平台上 ``message_obj.group`` 不存在），而本平台只有事件体这条路。
    2. ``message_obj.group.group_owner / group_admins``（aiocqhttp）；
    3. ``event.role`` / ``message_obj.sender.role``（框架兜底，**最后**）。

    ⚠️ 为什么 **``event.role`` 必须排在最后**：AstrBot 把 ``event.role``
    **写死为 ``"member"``**（``astrbot/core/platform/astr_message_event.py:51``），
    QQ 官方适配器又不覆盖它。若先读 ``event.role``，它非 ``None``，
    平台真相那条分支**永远轮不到** —— 群主会被判成普通成员，用户报的
    「我是群主，结果拒绝我说不是管理员」就会复发。

    **永不抛异常**：任何一步异常都收敛为"取不到"（返回 ``None``），由调用方兜底。
    """
    try:
        role = role_from_raw_data(_raw_data_of(event))
        if role is not None:
            return role
        role = role_from_group(message_obj, sender_ref)
        if role is not None:
            return role
        role = getattr(event, "role", None)
        if role is None and message_obj is not None:
            sender = getattr(message_obj, "sender", None)
            role = getattr(sender, "role", None)
        return role
    except Exception as exc:  # 平台对象行为不可信，任何异常都收敛为"取不到"
        _log.warning(
            "[N-Guard] 解析群角色异常（按取不到处理）：%s", type(exc).__name__
        )
        return None


def _valid_member_id(value: Any) -> str:
    """返回合法成员标识；非法（非字符串 / 空 / 超长 / 字符集不符）返回空串。"""
    if not isinstance(value, str):
        return ""
    return value if _MEMBER_ID_RE.fullmatch(value) else ""


def role_from_group(message_obj: Any, sender_ref: Any) -> str | None:
    """尽力从 ``message_obj.group`` 推导发送者的群角色。

    顺序：先看 ``group_owner``（群主优先），再看 ``group_admins``。

    Args:
        message_obj: AstrBot 事件上的 ``message_obj``（可能为 ``None``）。
        sender_ref: 发送者标识（``event.get_sender_id()`` 的原始值，不可信）。

    Returns:
        ``"owner"`` / ``"admin"``；取不到（无 group、无匹配、输入畸形）返回 ``None``。

    **永不抛异常。**
    """
    try:
        group = getattr(message_obj, "group", None)
        if group is None:
            return None

        sender = _valid_member_id(sender_ref)
        if not sender:
            # 发送者标识本身非法 → 无法做可信比对，如实回退（绝不猜测相等）
            return None

        if _valid_member_id(getattr(group, "group_owner", None)) == sender:
            return "owner"

        admins = getattr(group, "group_admins", None)
        if admins is None:
            return None
        if not isinstance(admins, (list, tuple)):
            # 字符串也是可迭代的 —— 若不拦类型，"U2" 会被逐字符当成管理员。
            _log.warning(
                "[N-Guard] 群管理员名单类型非法（已忽略）：%s", type(admins).__name__
            )
            return None
        if len(admins) > MAX_GROUP_ADMINS:
            _log.warning(
                "[N-Guard] 群管理员名单超长（%d > %d，已忽略）",
                len(admins),
                MAX_GROUP_ADMINS,
            )
            return None

        cleaned = {mid for mid in (_valid_member_id(admin) for admin in admins) if mid}
        if len(cleaned) != len(admins):
            # 看到了候选值却没过白名单 —— 必须留痕，否则就是一次静默丢弃
            _log.warning(
                "[N-Guard] 群管理员名单有 %d 项未通过白名单校验，已丢弃",
                len(admins) - len(cleaned),
            )
        return "admin" if sender in cleaned else None
    except Exception as exc:  # 平台对象行为不可信，任何异常都收敛为"取不到"
        _log.warning(
            "[N-Guard] 读取群角色异常（按取不到处理）：%s", type(exc).__name__
        )
        return None


__all__ = [
    "MAX_GROUP_ADMINS",
    "resolve_role",
    "role_from_group",
    "role_from_raw_data",
]
