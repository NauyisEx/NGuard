"""操作台「＠某人」：候选成员 + **出站 @ 标签的唯一构造处**。

## 平台事实（2026-10-10 查证，官方《文本交互》文档原文）

* **群聊支持 @ 某人**：标签**写在消息正文里**（纯文本的 ``content``、
  或 markdown 的 ``markdown.content``）—— 发送接口**没有**独立的"提及"字段。
* 官方给的格式：``<qqbot-at-user id="" />``；旧的 ``<@userid>`` 官方标注
  **即将弃用**。⇒ 只用新格式，且**不同时发两种**（否则会重复 @）。
* **@ 全体成员在群聊不可用**（仅文字子频道）—— 所以这里**只做单人**，
  不给"全体"，免得给一个平台必然拒绝的按钮。

## 为什么需要它（用户 2026-10-10 反馈）

*「当前 bot 没有办法艾特群内的人发送消息……至少要在控制台可用」*

查证后有一个要点：插件里 **@ 的"收"很完整、"发"一处都没有** ——
``core/ports.py`` 的发送接口只有 ``quote_ref``，全片没有出站 @。
所以这是**缺能力**，不是"入口没找到"（我一开始就是这么误判的）。

## 两个必须印在用户看得见的地方的限制

1. **只能 @「见过的」成员**：平台没有"列全量群成员"的开放接口
   （``features/webui_ops_unavailable.py`` 有记录），候选只能来自
   ``group_members`` 名录 —— 也就是**发过言的人**。
   ⇒ 候选列表 ≠ 群成员列表，这句话必须出现在面板的 hint 里。
2. **@ 全体成员群聊不可用**（文档原文）。

## 为什么用 ``clean_ref`` 而不是 ``clean_message_id``

被 @ 的值是 ``member_openid``（32 位十六进制），与 ``group_members.sender_ref``
**是同一个值**（本轮已核对）。它进请求体正文，窄白名单即可；
``clean_message_id`` 认的是 ``ROBOT1.0_…``（含 ``-``）—— 两者是不同的东西。
"合并成一个通用标识校验"在本项目已经是多次事故的成因，不许再来一次。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.log import get_logger
from features.webui_ops_platform import MAX_TEXT_CHARS, clean_ref, service_of

_log = get_logger()

#: 出站 @ 标签（官方新格式）。**只有这一处构造** —— 多处各写一遍必然漂移。
#: 旧格式 ``<@userid>`` 官方已标"即将弃用"，不发。
TAG_TEMPLATE = '<qqbot-at-user id="{}" />'

#: 候选成员最多送多少个到面板（下拉太长反而难挑）。
MAX_CANDIDATES = 100


def build_at_tag(member_ref: str) -> str:
    """把成员 openid 变成出站 @ 标签；**空/非法 ⇒ 空串**（不加任何东西）。

    返回空串而不是抛异常：调用方拿到空串就知道"这次没有 @"，
    与"填了但填错"由 :func:`check_mention_ref` 分开负责（两种情形话术不同）。
    """
    ref = clean_ref(member_ref)
    return TAG_TEMPLATE.format(ref) if ref else ""


async def mentionable_members(
    services: Mapping[str, Any], *, group_ref: str = "", limit: int = MAX_CANDIDATES
) -> list[dict[str, Any]]:
    """操作台「＠某人」的候选：本群**见过的**成员（最近活跃优先）。

    与「引用哪条消息」的候选同一套路（``webui_ops_view`` 把它们一起送进面板）：
    **让用户在本来就在的页面里点一下即可**，不必手抄 32 位 openid
    （项目教训：手抄长串不可读字符 = 做不到；"再提供一个入口" ≠ 解决问题）。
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


async def check_mention_ref(
    services: Mapping[str, Any], *, group_ref: str, member_ref: str
) -> str:
    """校验要 @ 的人；通过返回空串，否则返回**能照着做**的错误说明。

    为什么要对着名录校验：平台侧 @ 一个不存在/写错的 openid **不会报错**，
    只会把标签当普通文字发出去（甚至原样显示）—— 那就是一次
    "看起来发了、其实没 @ 上"的静默失效。宁可在这里明确拒掉。

    ★ ★ 为什么必须**定向查**、不能拿候选列表来判（2026-10-10 质量门神查出来的）：
    候选列表是"送给面板下拉用的"，有 :data:`MAX_CANDIDATES` 上限（100 条）；
    而生产群的名录有 413 人 ⇒ 若拿候选判，"排在 100 名之后"的 **313 人（76%）**
    会被拒，**而拒绝语还会说"不在本群见过的成员里"—— 那是谎报**，
    会把用户引到完全错的方向（本项目最忌的形态）。
    ⇒ 用 ``query=ref`` 走一次**全表**定向查询（``storage_members._member_where``
    对 ``sender_ref`` 做 ``LIKE``），命中才算"名录里确实有这个人"。
    """
    ref = clean_ref(member_ref)
    if not ref:
        return ("要 @ 的人不合法（应是 32 位十六进制成员标识）。"
                "请在右侧下拉里挑一个人；也可以到「群成员」页复制他的成员标识。")
    registry = service_of(services, "members")
    if registry is None:
        return "群成员名录未装配（插件可能未启用对应功能），无法校验要 @ 的人。"
    try:
        rows = await registry.members(group_ref=str(group_ref or ""), limit=20,
                                      offset=0, query=ref)
    except Exception as exc:  # noqa: BLE001
        _log.warning("[N-Guard] 校验要 @ 的成员失败：%s", type(exc).__name__)
        return "读取群成员名录失败，暂时无法校验要 @ 的人（请稍后重试）。"
    #: ``query`` 同时命中昵称与标识，所以要**认准 sender_ref 完全相等**。
    if any(str(r.get("sender_ref") or "").strip() == ref for r in rows or ()):
        return ""
    return ("这个成员标识不在本群**见过的成员**里。"
            "⚠️ 平台没有「列全量群成员」的接口，能 @ 的人只能是本插件见过的人"
            "（在本群发过言的）—— 请到「群成员」页确认他在名录里，"
            "或直接在下拉里挑一个。")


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
    "check_mention_ref",
    "mentionable_members",
    "prepend_tag",
]
