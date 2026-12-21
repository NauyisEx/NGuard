"""送审文本的**合成** —— 把一条消息榨成"送给规则 / 模型的那段字"。

为什么单独一个文件
------------------
从 ``core/collect.py`` 拆出：那支已贴着 400 行预算，而"按优先级拼各段、并在放不下时
如实报告"是一块**边界清晰的独立职责**（只依赖 :class:`MessageEnvelope` 与递归摊平的
原因码），按项目纪律「逻辑膨胀要拆文件，不抬预算」搬到这里。
``core/collect.py`` 会**再导出**本模块的名字，既有调用方一行都不用改。

优先级合成（2026-10-07，用户要求）
---------------------------------
用户原话：「要审查的消息其实和引用没太大关系，不能一条消息因为引用一条超长消息
就不审了。如果超长，应该首先考虑就是去掉引用部分，单审一条。」
于是合成分两段：

1. **高优先级**（发送者自己的内容，必须保住）：正文 → 卡片摘要 → 卡片字段 → 附件标签；
2. **低优先级**（补充上下文，可丢）：``[引用内容]`` + 各引用段。

引用能**完整**放进剩余预算才拼上；放不下就**整体丢弃**（不截一半）并报
:data:`REASON_QUOTED_DROPPED`。这样正文**永不被引用挤掉**。

为什么原因码只作**内部信号**、不写进送审文本
-------------------------------------------
v0.9.0 曾在文本里对模型披露「内容不完整，别据此断定没有违规」。用户否定了这个做法 ——
「消息不完整，告诉模型有什么用？…告诉模型也没法审查。」模型看不到的那部分它本来就
没法判断，写进去既占字数、又没用；该知道的是**人**。于是检测保留（照常产出原因），
披露对象从模型改成管理员（见 ``features/truncation_feature.py``）。
"""

from __future__ import annotations

from . import review_defaults as defaults
from .collect_nested import (
    REASON_BUDGET,
    REASON_COUNT,
    REASON_DEPTH,
    REASON_OVER_CAP,
    REASON_TEXT,
)
from .models import AttachmentKind, MessageEnvelope

#: 送审文本**不完整**的原因码。产出方只此一处，消费方（未完整送审通知功能）
#: 引用这些常量，不各自写字符串 —— 否则"翻译成人话"时会对不上号。
REASON_QUOTED_LIMITS = "quoted_limits"
#: 引用内容**单段过长被截短** —— 与段数 / 嵌套层数超限分开（2026-10-07 误报的根因：
#: 邮件把"单段超长"说成"段数超限"，管理员看到「1（上限 20）」却收到告警）。
REASON_QUOTED_TEXT_LONG = "quoted_text_long"
#: **引用被整体放弃** —— 总长预算放不下引用，于是"去掉引用、单审一条"
#: （用户 2026-10-07 明确要求）。与 :data:`REASON_TOO_LONG` **不是一回事**：
#: 后者 = **发送者自己的内容**太长被截，前者 = 引用被主动放弃、正文不受影响。
REASON_QUOTED_DROPPED = "quoted_dropped"
#: **发送者正文被单段上限截短** —— 修复此前的静默截断（``sanitize_text`` 的
#: ``text[:max_len]`` 从不报警）。与引用无关：说的是"本条正文没审全"。
REASON_TEXT_CLIPPED = "text_clipped"
REASON_ATTACHMENTS_LIMIT = "attachments_limit"
REASON_TOO_LONG = "too_long"

#: "来源侧就丢了内容"的引用类原因（段数 / 层数 / 单段过长 / 引用被放弃）。
#: 供范围化开关 ``keys.NOTIFY_TRUNCATED_QUOTE`` 判定是否压得掉 ——
#: ⚠️ **不含** :data:`REASON_TEXT_CLIPPED` / :data:`REASON_TOO_LONG`：
#: 那两个说的是"**发送者自己的内容**没审全"，永远必须让人知道。
QUOTED_NOTICE_REASONS: tuple[str, ...] = (
    REASON_QUOTED_TEXT_LONG,
    REASON_QUOTED_LIMITS,
    REASON_QUOTED_DROPPED,
)

#: 引用被截里属于"段数 / 层数 / 预算 / 产出超上限"这一类的细分原因（来自
#: ``core.collect_nested``）—— 用来把 :data:`REASON_QUOTED_LIMITS` 置位；
#: 单段过长走 :data:`REASON_QUOTED_TEXT_LONG`。
_QUOTED_LIMIT_REASONS: tuple[str, ...] = (
    REASON_DEPTH,
    REASON_COUNT,
    REASON_BUDGET,
    REASON_OVER_CAP,
)


def compose_audit_text_ex(
    envelope: MessageEnvelope,
    *,
    include_card: bool = True,
    include_quoted: bool = True,
    include_attachment_text: bool = True,
    max_len: int = defaults.AUDIT_CHARS,
) -> tuple[str, tuple[str, ...]]:
    """合成送审文本，并**如实报告它是否完整**。

    返回 ``(送审文本, 不完整原因)``；原因为空元组 = 内容完整。可能的原因：

    * :data:`REASON_TEXT_CLIPPED` —— **发送者正文**被单段上限截短（本条正文没审全）；
    * :data:`REASON_ATTACHMENTS_LIMIT` —— 超过附件采集上限。
    * :data:`REASON_TOO_LONG` —— 正文（+卡片+附件）超过总长上限，尾部被截断；
    * :data:`REASON_QUOTED_LIMITS` —— 引用段数 / 嵌套层数超读取上限（含访问预算耗尽、
      附件文本把产出顶出上限）；
    * :data:`REASON_QUOTED_TEXT_LONG` —— 引用的**单段文本过长**被截短；
    * :data:`REASON_QUOTED_DROPPED` —— 总长预算放不下引用，**整体放弃引用**。

    若高优先级部分本身 > 上限 ⇒ 截断它、报 :data:`REASON_TOO_LONG`（引用自然也无处可放）；
    否则引用能**完整**放进剩余预算才拼上，放不下就**整体丢弃**并报
    :data:`REASON_QUOTED_DROPPED`（**不**截一半）。合成顺序（无丢弃时）：
    正文 → 卡片 → 附件标签 → 引用内容。日志里顺序稳定，排查时不用重新理解结构。
    """
    # 高优先级（发送者自己的内容）与低优先级（引用）分开累积 —— 见模块优先级说明。
    primary: list[str] = []
    quoted_block: list[str] = []
    reasons: list[str] = []

    if envelope.text:
        primary.append(envelope.text)

    if include_card and envelope.card is not None:
        card = envelope.card
        header = card.ark_name or card.ark_type
        if header:
            primary.append(f"[卡片·{header}]")
        if card.prompt:
            primary.append(f"摘要：{card.prompt}")
        field_text = card.field_text
        if field_text:
            primary.append(field_text)

    if include_attachment_text:
        for attachment in envelope.attachments:
            if attachment.asr_text:
                primary.append(f"[语音转写] {attachment.asr_text}")
            elif attachment.filename:
                # ⚠️ 按 **kind** 区分标签，不要一律写 [文件]。
                # 图片附件通常**也带 filename**，一律写 [文件] 会让人以为
                # 「这是文件不是图片」，排查时直接把人带偏（2026-10-04 真机踩到）。
                _label = {
                    AttachmentKind.IMAGE: "[图片]",
                    AttachmentKind.VOICE: "[语音]",
                    AttachmentKind.VIDEO: "[视频]",
                    AttachmentKind.FILE: "[文件]",
                }.get(attachment.kind, "[附件]")
                primary.append(f"{_label} {attachment.filename}")

    if include_quoted and envelope.quoted:
        quoted_block = ["[引用内容]", *envelope.quoted]

    # 正文被单段上限截短（validator 判定的静默截断）—— 与引用无关，必须报。
    if getattr(envelope, "omitted_attachments", 0):
        reasons.append(REASON_ATTACHMENTS_LIMIT)
    if getattr(envelope, "text_truncated", False):
        reasons.append(REASON_TEXT_CLIPPED)

    # 引用 / 聊天记录**没读完**（哪怕一段都没提取出来也要报）。按**细分原因**分别置码：
    # 单段过长 → :data:`REASON_QUOTED_TEXT_LONG`；段数 / 层数 / 预算 / 产出超上限
    # → 照旧 :data:`REASON_QUOTED_LIMITS`。两者**可同时出现**（如实、不合并）。
    if include_quoted:
        nested = tuple(getattr(envelope, "quoted_truncated_reasons", ()) or ())
        if REASON_TEXT in nested:
            reasons.append(REASON_QUOTED_TEXT_LONG)
        if any(name in nested for name in _QUOTED_LIMIT_REASONS):
            reasons.append(REASON_QUOTED_LIMITS)
        if envelope.quoted_truncated and not nested:
            # 兼容只填了布尔、没有细分原因的旧调用方 —— 归到 LIMITS，
            # 与拆分前行为一致，绝不因缺细分原因而**漏报**。
            reasons.append(REASON_QUOTED_LIMITS)

    high = "\n".join(part for part in primary if part and part.strip()).strip()

    # ``max_len <= 0`` = 不限长（原始消息留痕用；见 features/raw_feature.py）。
    if max_len <= 0:
        all_parts = [part for part in (*primary, *quoted_block) if part and part.strip()]
        return "\n".join(all_parts).strip(), tuple(reasons)

    if not high:
        # 没有发送者正文可保 —— 引用是**唯一**可审内容，此时整体丢掉等于什么都审不到，
        # 比截断更糟。故退回"截断引用"并如实报 TOO_LONG（与拆分前行为一致）。
        block = "\n".join(part for part in quoted_block if part and part.strip()).strip()
        if len(block) > max_len:
            reasons.append(REASON_TOO_LONG)
            block = block[:max_len]
        return block, tuple(reasons)

    if len(high) > max_len:
        # 正文自己就超了 —— 截断正文、报 TOO_LONG；引用已无预算，一并记为放弃。
        reasons.append(REASON_TOO_LONG)
        if quoted_block:
            reasons.append(REASON_QUOTED_DROPPED)
        return high[:max_len], tuple(reasons)

    if not quoted_block:
        return high, tuple(reasons)

    quoted_text = "\n".join(part for part in quoted_block if part and part.strip()).strip()
    remaining = max_len - len(high) - 1  # 1 = 高/低优先级之间的换行
    if len(quoted_text) <= remaining:
        return f"{high}\n{quoted_text}", tuple(reasons)
    # 放不下 ⇒ **整体丢弃引用**（不截一半）—— "去掉引用部分，单审一条"。
    reasons.append(REASON_QUOTED_DROPPED)
    return high, tuple(reasons)


def compose_audit_text(
    envelope: MessageEnvelope,
    *,
    include_card: bool = True,
    include_quoted: bool = True,
    include_attachment_text: bool = True,
    max_len: int = defaults.AUDIT_CHARS,
) -> str:
    """把一条消息的各部分合成**送审文本** —— 送的就是那些内容，不夹带任何提示。

    「有没有读全」不再是文本的一部分，而是 :func:`compose_audit_text_ex`
    返回的结构化原因。本函数只是取它的第一项，两条路径**不会漂移**。
    """
    return compose_audit_text_ex(
        envelope,
        include_card=include_card,
        include_quoted=include_quoted,
        include_attachment_text=include_attachment_text,
        max_len=max_len,
    )[0]


__all__ = [
    "QUOTED_NOTICE_REASONS",
    "REASON_QUOTED_DROPPED",
    "REASON_QUOTED_LIMITS",
    "REASON_QUOTED_TEXT_LONG",
    "REASON_TEXT_CLIPPED",
    "REASON_TOO_LONG",
    "compose_audit_text",
    "compose_audit_text_ex",
]
