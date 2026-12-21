"""``msg_elements`` 的递归摊平 —— 引用 / 聊天记录 / 并行消息的文本提取。

为什么单独一个文件
------------------
``core/collect.py`` 已贴着 400 行预算上限，而「递归遍历 + 限深限条数限预算」
是一块**边界清晰的独立职责**。按项目纪律「逻辑膨胀要拆分，不抬预算」，
把 ``parse_msg_elements`` 与递归遍历器搬到本模块。``collect.py`` 会**再导出**
``parse_msg_elements`` / ``DEFAULT_MAX_QUOTED`` / ``DEFAULT_MAX_NEST_DEPTH``，
因此调用方（``core/collect_quote.py`` 与既有测试）**一行都不用改**。

为什么还要报告「有没有丢内容」
------------------------------
超限时静默丢弃会让模型**以为它看到的就是全部**，于是基于片段给出「没问题」——
**那个结论本身是错的**，比漏审更危险，因为它看起来是有依据的。
图片那条路已经做了披露（``features/image_feature.py`` 的 ``render_disclosure``），
引用 / 聊天记录这条也必须做，否则就是本项目最忌讳的「静默失效」。
所以 :func:`parse_msg_elements_ex` 在返回文本的同时返回一个布尔 ``truncated``，
明确区分「读完了」与「因为上限没读完」。

五种丢内容的情形（缺一不可，逐条报告）
--------------------------------------
1. **深度**：到了 ``max_depth`` 那一层，下面还有**确实带内容**的嵌套没读；
2. **条数**：产出的文本段数已达 ``max_items``，却还有节点没处理；
3. **访问预算**：遍历节点总数耗尽而遍历并未结束（防 O(W^D) 空节点树打爆）；
4. **单段过长**：单段文本被 ``text_len`` 截短（尾部没了）；
5. **产出超上限**：附件文本把产出顶出 ``max_items``，末尾被切掉。

⚠️ 为什么这五种必须**分别报告**（2026-10-07 的真缺陷）：一个压扁的布尔
说不清是哪一种，上层给管理员的告警邮件便把"单段超长"误写成"段数 / 层数超限"，
管理员看到"1（上限 20）"却收到告警 ⇒ 直接判定成误报。
所以 :func:`parse_msg_elements_detailed` 返回**细分原因集合**，
:func:`parse_msg_elements_ex` 保留为它的薄包装（行为对既有调用方逐字节等价）。

媒体直链的剔除
--------------
:func:`strip_platform_media_urls` 在**量长度之前**剔掉平台自己生成的图片 / 视频
下载链接（见 :data:`PLATFORM_MEDIA_HOSTS`）—— 那是机器生成的、对审核无信息量的字符，
却会吃掉"可审核内容长度"。只作用于引用内容，绝不剔用户自己贴的链接。
"""

from __future__ import annotations
from . import review_defaults as defaults
from . import collect_fields

from typing import Any, Mapping

# 媒体直链剔除按项目纪律拆到 ``core/media_urls.py``（本文件已贴着 400 行预算）。
# 这里**再导出** ``strip_platform_media_urls``，调用方与既有测试不用改导入路径。
from .media_urls import (  # noqa: F401
    PLATFORM_MEDIA_HOSTS,
    strip_platform_media_urls,
)

#: 一条消息里最多提取多少段引用 / 聊天记录文本。
#: 从 6 提到 20：实测一条 30 条的聊天记录此前只看得到前 5 条，
#: 会误导模型「这就是全部」。提高上限只是缓解，关键在于**超出时如实披露**。
DEFAULT_MAX_QUOTED = defaults.QUOTED_ITEMS
#: 嵌套消息元素的递归深度上限（拒绝服务防线）。
DEFAULT_MAX_NEST_DEPTH = 5

#: 探测「被深度上限挡住的子树里到底有没有可读内容」时用的上限。
#: **不能无限探** —— 那等于把 ``max_depth`` 这道拒绝服务防线自己拆掉。
_PROBE_MAX_DEPTH = 8
_PROBE_BUDGET = 96

#: 渲染到引用内容里的作者昵称上限（平台输入不可信，必须限长）。
MAX_AUTHOR_LABEL = 32


def _author_label(item: Mapping) -> str:
    """取元素作者昵称（``author.username``；缺失用 ``id`` 短前缀；**绝不编造**）。"""
    # 引用/聊天记录常并排多段不同来源的话，只送 content 会让模型分不清"谁说的"。
    author = item.get(collect_fields.AUTHOR)
    if not isinstance(author, Mapping):
        return ""
    name = author.get(collect_fields.USERNAME)
    if not isinstance(name, str) or not name.strip():
        ident = author.get("id")
        name = ident[:8] if isinstance(ident, str) and ident.strip() else ""
    return " ".join(name.split())[:MAX_AUTHOR_LABEL].strip()


def _collect_helpers() -> tuple[Any, Any]:
    """延迟导入 ``collect`` 里的低层工具（文本截断 / 附件解析）。

    为什么延迟：``collect.py`` 会**再导出**本模块的名字。若在顶层互相 import
    就成了循环导入，且会因为「先 import 哪一边」而时好时坏 —— 延迟到调用时
    导入，无论先 import 哪一边都不会炸（此时 ``collect`` 必定已加载完）。
    """
    from .collect import _clip, parse_attachments

    return _clip, parse_attachments


#: 「因为上限丢了内容」的**细分原因**键。为什么要分这么细：一个压扁的布尔
#: 说不清是"单段超长被截"还是"段数 / 嵌套层数超限"，而上层给管理员的告警邮件
#: 必须说对归因 —— 把"单段超长"写成"段数超限"，管理员会看到"1（上限 20）"
#: 却收到告警，直接判定成误报（2026-10-07 用户报的真实缺陷）。
REASON_DEPTH = "depth"        # 到了嵌套深度上限，且子树里确实还有内容
REASON_COUNT = "count"        # 产出段数达到 max_items，还有节点没处理
REASON_BUDGET = "budget"      # 访问节点总预算耗尽而遍历未结束
REASON_TEXT = "text"          # 单段文本被 text_len 截短（尾部没了）
REASON_OVER_CAP = "over_cap"  # 附件文本把产出顶出 max_items，末尾被切掉

#: 状态位对应的原因名（顺序固定，便于测试与日志逐字对照）。
_STATE_REASONS: tuple[str, ...] = (REASON_DEPTH, REASON_COUNT, REASON_BUDGET, REASON_TEXT)


def parse_msg_elements_detailed(
    raw: Any,
    *,
    max_items: int = DEFAULT_MAX_QUOTED,
    max_depth: int = DEFAULT_MAX_NEST_DEPTH,
    text_len: int = 512,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """同 :func:`parse_msg_elements_ex`，但返回**细分原因**而非一个布尔。

    返回 ``(文本段, 原因集合)``：原因取自 :data:`_STATE_REASONS` 加上
    :data:`REASON_OVER_CAP`（空元组 = 读全了）。为什么新增名字而不改老签名 ——
    新增能力用新名字，:func:`parse_msg_elements_ex` 保持既有行为**逐字节等价**。
    """
    clip, parse_attachments = _collect_helpers()
    items_cap = max(0, int(max_items))
    depth_cap = max(0, int(max_depth))
    collected: list[str] = []
    # 只限「产出条数」挡不住**空节点树**：每个节点都没有文本时 len(out) 不增长，
    # 遍历可无限展开（宽 W 深 D 的空树访问量是 O(W^D)）。故额外限**访问节点总数**。
    budget = [max(1, items_cap) * (depth_cap + 2)]
    # ``text`` 是"**单段文本被 text_len 截短**"。为什么它必须单列一项：
    # 之前 truncated 只看深度/条数/预算，于是"一段超长的聊天记录被切成 2000 字"
    # 会被判成"读全了" —— 上层于是告诉管理员"内容完整"，而事实是尾部没了。
    # 这类**静默的半截内容**正是本项目最忌讳的：它看起来是有依据的结论。
    state = {"depth": False, "count": False, "budget": False, "text": False}
    _walk_elements(
        raw,
        collected,
        depth=0,
        max_depth=depth_cap,
        max_items=items_cap,
        text_len=text_len,
        budget=budget,
        state=state,
        clip=clip,
        parse_attachments=parse_attachments,
    )
    reasons = [name for name in _STATE_REASONS if state.get(name)]
    # 附件文本可能把产出顶出上限，末尾切片会把多出来的丢掉 —— 也是丢内容。
    if len(collected) > items_cap:
        reasons.append(REASON_OVER_CAP)
    return tuple(collected[:items_cap]), tuple(reasons)


def parse_msg_elements_ex(
    raw: Any,
    *,
    max_items: int = DEFAULT_MAX_QUOTED,
    max_depth: int = DEFAULT_MAX_NEST_DEPTH,
    text_len: int = 512,
) -> tuple[tuple[str, ...], bool]:
    """摊平嵌套元素，返回 ``(文本段, 是否因为上限丢掉了内容)``。

    为什么要这个布尔：超限时静默丢弃会让调用方**以为它看到的就是全部**，
    于是一条被截断的消息会被当成"读完了"来判定。调用方据此**如实报告**
    这次送审不完整（见 ``core/collect.py::compose_audit_text_ex`` 的原因码）——
    ⚠️ 报告的对象是**管理员**（未被完整审核，请人工看一眼），不再是模型：
    模型看不到的部分它本来就没法判断。

    本函数现为 :func:`parse_msg_elements_detailed` 的**薄包装**：``bool(原因)``
    与拆分前沿用的"五条件取或"逐字节等价，既有调用方行为不变；需要区分
    "单段超长 / 段数 / 层数"的调用方改用 ``_detailed``。
    """
    texts, reasons = parse_msg_elements_detailed(
        raw, max_items=max_items, max_depth=max_depth, text_len=text_len
    )
    return texts, bool(reasons)


def parse_msg_elements(
    raw: Any,
    *,
    max_items: int = DEFAULT_MAX_QUOTED,
    max_depth: int = DEFAULT_MAX_NEST_DEPTH,
    text_len: int = 512,
) -> tuple[str, ...]:
    """递归摊平 ``msg_elements``，只返回文本段。

    行为与拆分前**完全一致**（内部走 :func:`parse_msg_elements_ex` 取第一项）；
    需要知道「有没有因为上限丢内容」的调用方请直接用 ``_ex``。
    """
    texts, _truncated = parse_msg_elements_ex(
        raw, max_items=max_items, max_depth=max_depth, text_len=text_len
    )
    return texts


def _walk_elements(
    raw: Any,
    out: list[str],
    *,
    depth: int,
    max_depth: int,
    max_items: int,
    text_len: int,
    budget: list[int],
    state: dict[str, bool],
    clip: Any,
    parse_attachments: Any,
) -> None:
    """递归遍历。边收集文本，边把「因上限丢内容」写进 ``state``。"""
    if not isinstance(raw, (list, tuple)):
        return
    for item in raw:
        if len(out) >= max_items:
            # 产出已达上限，而这个节点（及其后）还没处理 —— 确定丢了内容
            state["count"] = True
            return
        if budget[0] <= 0:
            # 访问预算耗尽而遍历未结束 —— 无法保证完整性，如实报告
            state["budget"] = True
            return
        if isinstance(item, str):
            budget[0] -= 1
            # 先剔平台媒体直链，**再**量长度 —— 否则机器生成的下载地址会吃掉
            # "可审核内容长度"，把真正的话挤到上限之外（见 PLATFORM_MEDIA_HOSTS）。
            raw_text = strip_platform_media_urls(item).strip()
            if text_len > 0 and len(raw_text) > text_len:
                # 真的被切了 —— 如实记下（_clip 只切片、不压行，长度比较可靠）
                state["text"] = True
            text = raw_text[:text_len]
            if text:
                out.append(text)
            continue
        if not isinstance(item, Mapping):
            budget[0] -= 1
            continue
        budget[0] -= 1
        # 同 string 分支：先剔平台媒体直链，长度计算与产出用**同一份**剔除后的文本
        # （只减长度不剔文本 = 静默截断，本项目红线）。
        raw_content = strip_platform_media_urls(item.get("content"))
        text = clip(raw_content, text_len)
        if isinstance(raw_content, str) and text_len > 0 and len(raw_content.strip()) > text_len:
            state["text"] = True
        if text:
            label = _author_label(item)  # 昵称只进"引用内容"，不混进待审正文
            if label:
                merged = f"{label}: {text}"
                if len(merged) > text_len:
                    # 加昵称后再截一次 —— 同样算丢内容，不能因为"只丢几个字"就不报
                    state["text"] = True
                out.append(merged[:text_len])
            else:
                out.append(text)
        # 嵌套结构：继续往下摊（受 max_depth 与总访问预算双重约束）
        nested = item.get(collect_fields.MSG_ELEMENTS)
        if nested is not None:
            if depth + 1 > max_depth:
                # 到深度上限了，下面还有嵌套 —— 只有它**确实带内容**才算丢内容，
                # 全空节点树不值得披露（否则会平白吓唬模型）。
                if _subtree_has_text(
                    nested,
                    clip=clip,
                    parse_attachments=parse_attachments,
                    text_len=text_len,
                    depth=0,
                    budget=[_PROBE_BUDGET],
                ):
                    state["depth"] = True
            else:
                _walk_elements(
                    nested,
                    out,
                    depth=depth + 1,
                    max_depth=max_depth,
                    max_items=max_items,
                    text_len=text_len,
                    budget=budget,
                    state=state,
                    clip=clip,
                    parse_attachments=parse_attachments,
                )
        # 元素自带附件时，把文件名与语音转写也捞进来
        for attachment in parse_attachments(item.get("attachments"), max_items=2):
            if attachment.asr_text:
                out.append(attachment.asr_text[:text_len])
            elif attachment.filename:
                out.append(attachment.filename[:text_len])


def _subtree_has_text(
    raw: Any,
    *,
    clip: Any,
    parse_attachments: Any,
    text_len: int,
    depth: int,
    budget: list[int],
) -> bool:
    """判断一棵因深度上限而没读的子树里**是否确实存在可读文本**。

    用一个独立的小预算 + 小深度探测，只回答「有没有文字」这一个问题，
    既避免误报（空结构不披露），也不把递归上限自己拆掉。
    """
    if depth > _PROBE_MAX_DEPTH or budget[0] <= 0 or not isinstance(raw, (list, tuple)):
        return False
    for item in raw:
        if budget[0] <= 0:
            return False
        budget[0] -= 1
        if isinstance(item, str):
            # 与 _walk_elements 同口径：媒体直链剔掉后再判断"有没有内容"，
            # 免得"只有一串机器生成的图片直链"的空子树被误判成有内容。
            if strip_platform_media_urls(item).strip():
                return True
            continue
        if not isinstance(item, Mapping):
            continue
        if clip(strip_platform_media_urls(item.get("content")), text_len):
            return True
        nested = item.get(collect_fields.MSG_ELEMENTS)
        if nested is not None and _subtree_has_text(
            nested,
            clip=clip,
            parse_attachments=parse_attachments,
            text_len=text_len,
            depth=depth + 1,
            budget=budget,
        ):
            return True
        for attachment in parse_attachments(item.get("attachments"), max_items=2):
            if attachment.asr_text or attachment.filename:
                return True
    return False


__all__ = [
    "DEFAULT_MAX_NEST_DEPTH",
    "DEFAULT_MAX_QUOTED",
    "PLATFORM_MEDIA_HOSTS",
    "REASON_BUDGET",
    "REASON_COUNT",
    "REASON_DEPTH",
    "REASON_OVER_CAP",
    "REASON_TEXT",
    "parse_msg_elements",
    "parse_msg_elements_detailed",
    "parse_msg_elements_ex",
    "strip_platform_media_urls",
]
