"""操作台「＠某人」：候选成员 + **出站 @ 标签的唯一构造处**。

## 平台事实（依据 QQ 开放平台《文本交互》文档）

* **群聊 @ 指定成员仅支持 Markdown 消息**：标签写在
  ``markdown.content`` 中，使用 ``member_openid``。发送接口没有独立的"提及"字段。
* 官方给的格式：``<qqbot-at-user id="" />``；旧的 ``<@userid>`` 官方标注
  **即将弃用**。⇒ 只用新格式，且**不同时发两种**（否则会重复 @）。
* @ 全体成员使用另一种标签，并受群管理员权限和每日发送次数限制。本操作不提供该入口。

## 为什么需要它（用户 2026-10-10 反馈）

*「当前 bot 没有办法艾特群内的人发送消息……至少要在控制台可用」*

这项功能最初缺少出站 @ 能力。当前模块负责构造并校验操作台发出的成员 @ 标签。

## 面板行为

1. 下拉列表根据 NGuard 记录的群成员生成，只展示机器人已经见过的成员。
   手动填写成员 openid 不要求它已经出现在本地名录中。
2. @ 标签占用 Markdown 正文字数，最终消息仍受正文长度限制。

## 为什么用 ``clean_ref`` 而不是 ``clean_message_id``

被 @ 的值是 ``member_openid``，与 ``group_members.sender_ref``
**是同一个值**。它进入请求体正文，窄白名单即可；
``clean_message_id`` 认的是 ``ROBOT1.0_…``（含 ``-``）—— 两者是不同的东西。
"合并成一个通用标识校验"在本项目已经是多次事故的成因，不许再来一次。
"""

from __future__ import annotations

import re
from typing import Any, Mapping

from core.log import get_logger
from features.webui_ops_platform import MAX_TEXT_CHARS, clean_ref, service_of

_log = get_logger()

#: 出站 @ 标签（官方新格式）。**只有这一处构造** —— 多处各写一遍必然漂移。
#: 旧格式 ``<@userid>`` 官方已标"即将弃用"，不发。
TAG_TEMPLATE = '<qqbot-at-user id="{}" />'

#: 候选成员最多送多少个到面板（下拉太长反而难挑）。
MAX_CANDIDATES = 100


def parse_mention_refs(value: Any) -> tuple[tuple[str, ...], str]:
    """解析多个成员标识，支持一行一个、逗号、中文逗号、分号和空白分隔。

    这里只校验标识形态，不要求成员已经出现在本地名录中。用户可能从原始记录
    取得一个尚未进入名录的成员标识，QQ 平台是否属于当前群由平台最终判断。
    """
    raw = str(value or "").strip()
    if not raw:
        return (), ""
    tokens = [item for item in re.split(r"[\s,，;；]+", raw) if item]
    out: list[str] = []
    invalid: list[str] = []
    for token in tokens:
        ref = clean_ref(token)
        if not ref:
            invalid.append(token[:64])
            continue
        if ref not in out:
            out.append(ref)
    if invalid:
        return (), "成员标识格式不合法：" + "、".join(invalid[:3])
    return tuple(out), ""


def build_at_tag(member_ref: str) -> str:
    """把成员 openid 变成出站 @ 标签；**空/非法 ⇒ 空串**（不加任何东西）。

    返回空串而不是抛异常：调用方拿到空串就知道"这次没有 @"，
    输入值由 :func:`parse_mention_refs` 预先校验格式。
    """
    ref = clean_ref(member_ref)
    return TAG_TEMPLATE.format(ref) if ref else ""


async def mentionable_members(
    services: Mapping[str, Any], *, group_ref: str = "", limit: int = MAX_CANDIDATES
) -> list[dict[str, Any]]:
    """操作台「＠某人」的候选：本群**见过的**成员（最近活跃优先）。

    候选只用于让用户识别并选择本地已有成员。它不会限制手动输入，
    也不代表当前群的完整成员列表。
    """
    group = str(group_ref or "").strip()
    if not group:
        return []
    registry = service_of(services, "members")
    if registry is None:
        return []
    try:
        rows = await registry.members(
            group_ref=group, limit=max(1, min(MAX_CANDIDATES, int(limit))), offset=0,
            query="",
        )
    except Exception as exc:  # noqa: BLE001
        _log.warning("[N-Guard] 读取可 @ 成员候选失败：%s", type(exc).__name__)
        return []
    out: list[dict[str, Any]] = []
    for r in rows or ():
        ref = str(r.get("sender_ref") or "").strip()
        if not ref:
            continue
        out.append({
            "ref": ref,
            "name": str(r.get("sender_name") or "").strip() or "（无昵称）",
            "role": str(r.get("last_role") or "").strip(),
            "messages": int(r.get("messages") or 0),
        })
    return out


def prepend_tag(text: str, tag: str, *, is_markdown: bool = False) -> tuple[str, str]:
    """把 @ 标签拼到正文**前面**；返回 ``(要发送的正文, 错误说明)``。

    ⚠️ 必须在 ``clean_text`` **之后**调用：``params_of`` 已经把正文
    ``strip()`` 并截到 :data:`MAX_TEXT_CHARS`，这里再拼才能保证标签**不被截掉**。

    ★ ★ 装不下时**拒绝发送**，而不是把正文砍一截（2026-10-10 质量门神查出）：

    * 砍正文看起来"贴心"，但会造出**半截内容** —— 在 Markdown 里尤其糟：
      正文末尾的 ``![说明](https://…)`` 被砍一半，平台会把剩下那半截当**纯文字**
      发进群（垃圾），而动作层的 ``has_image`` 又是在**拼接之后**算的 ⇒
      连"含图不降级"那道防线也会被绕过；
    * ⇒ 本项目的硬纪律是"截断必须有信号"，但**更硬的一条是别发半截东西**。
      这里选择**如实拒绝 + 告诉用户该缩短多少**，让他自己决定。
    """
    if not tag:
        return text, ""
    sep = "\n" if is_markdown else " "
    body = str(text or "")
    need = len(tag) + len(sep) + len(body)
    if need <= MAX_TEXT_CHARS:
        return tag + sep + body, ""
    return "", (
        f"正文太长，装不下 @ 标签：正文 {len(body)} 字 + 标签 {len(tag) + len(sep)} 字"
        f" = {need} 字，超过上限 {MAX_TEXT_CHARS} 字。"
        f"请把正文**缩短至少 {need - MAX_TEXT_CHARS} 字**后重试；"
        "或者先不 @ 人、把这条消息发出去。"
    )


__all__ = [
    "MAX_CANDIDATES",
    "TAG_TEMPLATE",
    "build_at_tag",
    "mentionable_members",
    "parse_mention_refs",
    "prepend_tag",
]
