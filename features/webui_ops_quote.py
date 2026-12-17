"""操作台的「引用哪条消息」候选 —— 把**可引用消息**整理成下拉项。

用户连报三次「引用回复没有引用」，根因一次比一次靠外：

1. 第一次：发送时**根本没发** ``message_reference`` 字段（代码问题）；
2. 第二次：新增的一键入口所在的**前端是缓存里的旧版**（发布问题）；
3. 第三次：自证日志显示 ``引用=无`` —— **ID 根本没填进去**。

第三次最值得记：我上一版加了「原始记录 → 引用回复」的一键入口，
以为"不必复制长串"这件事解决了 —— 但**用户没找到那个按钮**，
而在操作台里手填一个 135 字符、含 ``+`` ``/`` 的 ID 是**做不到的**。

⇒ 结论：**"提供另一个入口"不等于解决问题。要让这件事在用户本来就在的那个
页面里直接可完成。** 所以这里把候选消息直接送到操作台的「引用哪条消息」下面，
他点开下拉、挑一条即可，一个字符都不用碰。

### 为什么格式化放在后端

``label``（"3 分钟前 · 张三：绷不住了"）是给下拉显示的文案，
但它同时携带**语义**（多久前 = 还能不能被动回复）。
放后端的好处：能脱离浏览器单测，且前端只做渲染、不做时间/文案判断 ——
本项目踩过太多次"同一件事两处各算一遍，然后漂移"。
"""

from __future__ import annotations

import re
import time
from typing import Any, Mapping

from core.log import get_logger

_log = get_logger()

#: 下拉里最多列几条。20 条够"最近刚说过的话"，再往前用户本来就该去原始记录找。
DEFAULT_QUOTABLE_LIMIT = 20

#: 平台对被动回复的时限（秒）。官方文档：群聊 **5 分钟**、每条最多回 5 次。
#: 引用通常需要它（引用靠 `message_reference`，而它一般搭被动回复一起发），
#: 所以这里用同一个窗口判定"能不能一条龙搞定"。
PASSIVE_WINDOW_SECONDS = 300
#: 留一点余量：299 秒时点下去、请求到平台时可能已经过线。
_WINDOW_MARGIN_SECONDS = 5


def relative_time(age_seconds: float) -> str:
    """把"多久以前"说成人话。负数/未知一律当"刚刚"（**不编造时间**）。"""
    try:
        age = float(age_seconds)
    except (TypeError, ValueError):
        return "时间未知"
    if age < 0:
        return "时间未知"
    if age < 60:
        return "刚刚"
    if age < 3600:
        return f"{int(age // 60)} 分钟前"
    if age < 86400:
        return f"{int(age // 3600)} 小时前"
    return f"{int(age // 86400)} 天前"


def summarize(text: Any, *, limit: int = 60) -> str:
    """一行摘要：换行/连续空白压成单空格，再按字数截断并标注。

    ⚠️ 截断了要**标出来**（``…``）—— 不标会让人以为消息就这么长。
    """
    raw = str(text or "")
    #: 换行与制表符会破坏下拉的单行排版，统一压成空格。
    flat = " ".join(raw.split())
    if len(flat) <= limit:
        return flat
    return flat[:limit] + "…"


#: 短句柄：纯数字（``1`` … ``99``）= 该群最近第 N 条可引用消息（**1 = 最近一条**）。
#: 带 ``#`` 前缀（``#2926``）= 「原始记录」里的记录号。
#:
#: ### 为什么必须有它（2026-10-05，用户第三次反馈）
#:
#: 让用户填一个 135 字符、含 ``+`` ``/`` 的值，**三版都没解决**：
#: ① 加了一键按钮，用户没找到；② 加了缓存破坏，用户浏览器仍可能是旧前端
#: （他看到的界面上那个按钮/下拉**根本不存在**）。
#:
#: ⇒ 根本问题不是"入口不够多"，而是**我把成功条件压在了一个长 ID 上**。
#:   现在后端接受一个**小数字**：``1`` 就是"引用最近一条"。
#:   这对**任何版本的前端都成立** —— 因为输入框的 label / placeholder 是
#:   **后端**下发的，老前端也会显示新的提示文字。
#: 放宽到 9 位：``#1234567`` 这类记录号要能进来，好给出**准确的**"没这条"提示
#: （而不是笼统的"不合法"）。序号形态另在下面用 `_MAX_HANDLE_INDEX` 卡住。
_HANDLE_RE = re.compile(r"(#?)(\d{1,9})")
#: 纯数字句柄允许的最大序号。
#:
#: ⚠️ **绝不能超过存储侧一次能返回的条数上限**（``storage_raw`` 里那个
#: ``min(50, limit)``）。2026-10-06 在**真实数据**上量出来的问题：
#: 这里原本写 99，而存储侧最多给 50 条 ⇒ 填 51…99 时
#: ``len(candidates) < index`` 恒真，于是报
#: 「这个群最近只有 **50** 条可引用消息」—— 而那个群当时有 **723** 条。
#: **一个会低估事实的报错**，比不报错更糟：用户会以为"这功能只能引用 50 条"。
#: 改成与存储侧同口径之后，51 以上会走"**最多支持到 50**"那条 —— 准确，
#: 并且直接给出替代方案（用「原始记录」里的 ``#记录号``）。
#: 这个耦合由 ``e2e_quote_reply.py`` 机械守着（两边任一改动不一致就变红）。
_MAX_HANDLE_INDEX = 50


async def resolve_quote_handle(
    services: Mapping[str, Any], *, group_ref: str, token: str,
) -> tuple[str, str]:
    """把短句柄解析成完整的可引用 ID。返回 ``(引用ID, 错误说明)``。

    * ``1``…``99`` → 该群**最近第 N 条**可引用消息（1 = 最近一条）；
    * ``#<记录号>`` → 「原始记录」里那一行（必须是本群、且带可引用 ID）；
    * 其它 → 当作错误返回**可操作的**说明（不静默丢弃）。

    **解析不了就把话说清楚**，绝不当成"没填"（那正是用户第三次反馈的形态：
    他填了东西、我们没识别、然后当成空值发出去，结果他还以为引用生效了）。
    """
    text = str(token or "").strip()
    if not text:
        return "", ""
    match = _HANDLE_RE.fullmatch(text)
    if match is None:
        return "", (
            "要引用的消息 ID 不合法。最省事的填法：**填一个数字** —— "
            "1 = 引用本群最近一条消息，2 = 倒数第二条，依此类推；"
            "也可以填「原始记录」里的记录号（形如 #2926）；"
            "或者粘贴完整的 REFIDX_… 。"
        )
    if text.startswith("#"):
        row_id = int(match.group(2))
        store = services.get("store")
        getter = getattr(store, "get_raw_message", None) if store is not None else None
        if not callable(getter):
            return "", "存储未就绪，无法按记录号查找。请改填数字序号（1 = 最近一条）。"
        try:
            row = await getter(row_id)
        except Exception:
            row = None
        if not row:
            return "", f"「原始记录」里没有 #{row_id} 这条（可能已被清理）。"
        if str(row.get("group_ref") or "") != str(group_ref or ""):
            return "", f"#{row_id} 不属于当前选中的群，不能引用。"
        ref = str(row.get("quote_ref") or "")
        if not ref:
            return "", (
                f"#{row_id} 这条没有可引用 ID（v0.45.0 之前落盘的记录都没有），"
                "请换一条较新的，或改填数字序号。"
            )
        return ref, ""

    if not str(group_ref or "").strip():
        # 没选群就不知道该数哪一群 —— 必须说清楚，否则会变成
        # "这个群最近只有 0 条可引用消息"（让人以为是数据问题）。
        return "", "请先在上面的「选择群」里选一个群，再填引用的序号。"
    index = int(match.group(2))
    if index < 1:
        return "", "序号要从 1 开始：1 = 最近一条消息。"
    if index > _MAX_HANDLE_INDEX:
        return "", (
            f"序号最多支持到 {_MAX_HANDLE_INDEX}；"
            "更早的消息请填「原始记录」里的记录号（形如 #2926）。"
        )
    if not quotable_source_ready(services):
        # ⚠️ 必须先问这一句：``quotable_messages`` 对"存储没就绪"和
        # "这个群确实没有可引用消息"**都返回空列表**（那是对的 —— 面板少一块
        # 不该白屏）。但**报错不能合并**：合并了就会把"存储还没就绪"
        # 说成"这个群最近只有 0 条"，把一个能修的问题说成"数据就是这样"。
        # 本项目对"根因报错不许合并"的纪律，同样适用于这里。
        return "", (
            "存储尚未就绪，暂时读不到可引用消息 —— 稍候再试，"
            "或直接粘贴完整的 `REFIDX_…` 到这一格。"
        )
    candidates = await quotable_messages(services, group_ref=group_ref, limit=index)
    if len(candidates) < index:
        return "", (
            f"这个群最近只有 {len(candidates)} 条可引用消息，填 {index} 超出范围"
            "（序号 1 = 最近一条）。更早的请填「原始记录」里的记录号（形如 #2926）。"
        )
    return str(candidates[index - 1].get("quote_ref") or ""), ""


def as_option(row: Mapping[str, Any], *, now: float) -> dict[str, Any]:
    """把存储层的一行转成下拉项。**不知道的信息一律留空，不编造。**"""
    at = float(row.get("at") or 0)
    age = (now - at) if at > 0 else -1.0
    sender = str(row.get("sender_name") or "").strip() or "（未知发送者）"
    excerpt = summarize(row.get("excerpt")) or "（无文本内容）"
    #: 能不能"引用 + 被动回复"一次搞定。false 时前端会提示
    #: "仍可引用，但可能不显示 —— 优先挑新的"。
    passive_ok = 0 <= age <= (PASSIVE_WINDOW_SECONDS - _WINDOW_MARGIN_SECONDS)
    return {
        "quote_ref": str(row.get("quote_ref") or ""),
        "message_id": str(row.get("message_id") or ""),
        "label": f"{_time_label(age, passive_ok=passive_ok)} · {sender}：{excerpt}",
        "age_seconds": int(age) if age >= 0 else -1,
        "passive_ok": passive_ok,
    }


def _time_label(age: float, *, passive_ok: bool) -> str:
    """下拉里那一格的时间文案。

    ⚠️ 为什么不能直接用 :func:`relative_time`（2026-10-06 在真实数据上发现的）：
    分钟粒度**恰好把窗口边界埋进了同一个说法里** ——
    ``relative_time(295)`` 与 ``relative_time(340)`` 都是「5 分钟前」，
    但前者还能一并发被动回复、后者已经过线。
    于是用户看到的是「写着 5 分钟前，为什么标『较旧，可能不显示』？」——
    下拉里那句提示本来是给"能不能引用"用的，时间却说不清，等于没提示。

    ⇒ 在**窗口刚过线的那一小段**里改说「刚过 5 分钟」：
    既准确，又直接解释了后面那个标记。
    """
    if not passive_ok and 0 <= age <= (PASSIVE_WINDOW_SECONDS + 120):
        return "刚过 5 分钟"
    return relative_time(age)


def quotable_source_ready(services: Mapping[str, Any]) -> bool:
    """存储是否具备「查可引用消息」的能力（**与"这个群有没有"是两件事**）。

    为什么要单独问一句：:func:`quotable_messages` 对"存储没就绪"和
    "这个群确实没有可引用消息"**都返回空列表** —— 那是对的（面板少一块不该白屏）。
    但**报错文案必须区分**：合并了就会把"存储还没就绪"说成
    "这个群最近只有 0 条可引用消息"，把一个**可以修**的问题说成
    "数据就是这样"。**根因报错不许合并** —— 这是本项目一路踩出来的纪律。
    """
    store = services.get("store")
    return callable(getattr(store, "list_quotable", None))


async def quotable_messages(
    services: Mapping[str, Any], *, group_ref: str = "",
    limit: int = DEFAULT_QUOTABLE_LIMIT, now: float | None = None,
) -> list[dict[str, Any]]:
    """取该群的可引用消息候选。**永不抛异常**（面板里少一块不该白屏）。"""
    target = str(group_ref or "").strip()
    if not target:
        return []
    store = services.get("store")
    lister = getattr(store, "list_quotable", None) if store is not None else None
    if not callable(lister):
        # 存储未就绪 / 老版本存储：如实返回空，由前端显示"读不到候选，可去原始记录页挑"。
        return []
    try:
        rows = await lister(group_ref=target, limit=limit)
    except Exception as exc:
        _log.warning("[N-Guard] 读取可引用消息失败：%s", type(exc).__name__)
        return []
    stamp = float(now) if now is not None else time.time()
    return [as_option(row, now=stamp) for row in rows if row.get("quote_ref")]


__all__ = [
    "DEFAULT_QUOTABLE_LIMIT",
    "PASSIVE_WINDOW_SECONDS",
    "as_option",
    "quotable_messages",
    "quotable_source_ready",
    "relative_time",
    "resolve_quote_handle",
    "summarize",
]
