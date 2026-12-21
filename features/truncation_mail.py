"""「未完整送审」通知邮件的**正文构造**。

从 ``features/truncation_feature.py`` 拆出：那支撞上了 ``features/`` 的 400 行预算，
而"构造一封给人看的邮件"与"计数 + 节流 + 发信"本就是两件事 ——
按项目纪律「逻辑膨胀要拆文件，不抬预算」。

正文要能**独立看懂**（管理员不需要翻日志）：群、时间、发送者、message_id、
为什么没读全、实际读了什么、以及一句明确的话 —— 这条消息没有被完整审核。
**不粘全文**，只给摘要（长度与日志正文口径一致：``core.trace_text.TEXT_KEEP``）。
"""

from __future__ import annotations

from typing import Any

from core import review_defaults as defaults
from core.collect import (
    QUOTED_NOTICE_REASONS,
    REASON_ATTACHMENTS_LIMIT,
    REASON_QUOTED_DROPPED,
    REASON_QUOTED_LIMITS,
    REASON_QUOTED_TEXT_LONG,
    REASON_TEXT_CLIPPED,
    REASON_TOO_LONG,
)
from core.trace_text import TEXT_KEEP
from core.validator import Limits

#: 未完整送审通知的邮件主题。与违规告警（``ADV_NOTIFY_MAIL_SUBJECT``）分开 ——
#: 两者的含义完全不同：一封是"有人违规"，一封是"这条**没被完整审核**"。
TRUNCATION_SUBJECT = "[N-Guard] 有一条消息没能完整送审（本群）"

#: 范围化开关在**面板上的标题**（与 ``features/settings_titles.py`` 的同名项一致）。
#: 邮件里要告诉管理员"想少收这类信去哪儿关" —— 所以这里必须写**真实的入口位置**，
#: 不能留一句"请在设置里关掉"让人自己找（找不到 = 以为关不掉）。
QUOTE_SWITCH_TITLE = "引用被截也通知"


def _body_incomplete(reasons: tuple[str, ...]) -> bool:
    """原因里是否含"**发送者自己的正文**没审全"那一类。

    判据：只要有一个原因**不属于**引用类（``QUOTED_NOTICE_REASONS``），
    就说明正文侧也丢了内容 —— 那才是真正要紧、必须让人知道的。
    口径直接取常量，不在本文件另抄名单（两份必然漂移）。
    """
    return any(reason not in QUOTED_NOTICE_REASONS for reason in reasons)


def build_truncation_mail(
    context: Any,
    reasons: tuple[str, ...],
    *,
    settings: Any = None,
    merged_count: int = 0,
    group_label: str = "",
) -> tuple[str, str]:
    """构造"没完整送审"的通知邮件 ``(主题, 正文)``。"""
    env = context.envelope
    policy = context.policy
    limits = Limits.from_settings(settings) if settings is not None else Limits()
    audit_limit = int(getattr(policy, "collect_max_audit_chars", defaults.AUDIT_CHARS) or defaults.AUDIT_CHARS)
    audit_text = str((context.materials or {}).get("audit_text") or "")
    summary_len = _summary_len(settings)
    summary = _summarise(env, audit_text, summary_len, reasons)

    why = _explain_reasons(reasons, limits=limits, audit_limit=audit_limit)
    # 开头必须**一眼说清"审没审"**：用户把"没有被完整审核"读成了"没审"。
    # 正文侧没丢内容 ⇒ 明说"正文已完整审核，只是引用没一并送审"；
    # 正文侧丢了内容 ⇒ 明说"正文本身没读全"（这才是要紧的）。
    if REASON_ATTACHMENTS_LIMIT in reasons:
        headline = f"N-Guard 提醒，有 {env.omitted_attachments} 个附件超过采集上限，请人工复核。"
    elif _body_incomplete(reasons):
        headline = (
            "N-Guard 提醒：本条消息的**正文没能完整送审** "
            "—— 发送者自己的内容有一部分**没有被审核**，请人工看一眼。"
        )
    else:
        headline = (
            "N-Guard 提醒：本条消息的**正文已完整审核**；"
            "只是「引用部分」没有一并送审（不影响本条正文的判定）。"
        )
    lines = [
        headline,
        "",
        f"群：{group_label or '(无备注)'}（{env.group_ref or '(无群标识)'}）",
        f"平台：{env.platform or '(未知)'}",
        f"时间：{_fmt_time(getattr(context, 'now', 0.0))}",
        f"发送者：{env.sender_name or '(无昵称)'} [{env.sender_ref}]",
        f"消息 ID：{env.message_id or '(无)'}",
        "",
        "— 为什么没读全 —",
        *[f"  · {item}" for item in why],
        "",
        "— 实际读了什么 —",
        *_quoted_summary(env, reasons, limits),
        f"  · 送审文本：{len(audit_text)} 字（上限 {audit_limit}）",
        "",
        "⚠️ 「没判违规」不等于没问题：没被送审的那部分没有被审到，请人工看一眼。",
        f"如只想关闭引用提醒，可在「邮件通知」中关闭「{QUOTE_SWITCH_TITLE}」。正文和附件超限仍会通知。",
    ]
    if merged_count > 0:
        lines += ["", f"本群另有 {merged_count} 条同类情况已合并进这封通知。"]
    lines += [
        "",
        f"— 内容摘要（前 {summary_len} 字，不贴全文）—",
        summary or "(空)",
        "",
        "— 补偿边界（如实说明）—",
        "本插件已不再把「内容不完整」写进送审文本（对模型没有意义，用户点名去掉）。",
        "补偿控制就是这封通知 + 面板「总览」里的「未完整送审」计数；",
        "若本群未配置收件人、管理员也不看面板，则这条消息没有补偿。",
    ]
    return TRUNCATION_SUBJECT, "\n".join(lines)


def _quoted_summary(env: Any, reasons: tuple[str, ...], limits: Limits) -> list[str]:
    """「实际读了什么」里**关于引用**的那几行 —— 按**真实原因**说，不写死段数。

    为什么不能一律写"引用段数：N（上限 {max_quoted}）"：单段超长时 N 往往是 1，
    而 1 并没有超段数上限 —— 管理员看到"没超上限"却收到告警，会判定成**误报**。
    这正是 2026-10-07 用户报的那个真实缺陷（邮件把"单段超长"说成"段数超限"）。
    """
    quoted = tuple(getattr(env, "quoted", ()) or ())
    if REASON_QUOTED_DROPPED in reasons:
        return [
            "  · **引用内容已整体放弃**（总长预算不够，未送审）",
            "  · 本条**发送者正文**不受影响、已完整送审",
        ]
    if REASON_QUOTED_TEXT_LONG in reasons:
        longest = max(quoted, key=len) if quoted else ""
        # 该段已被单段上限截短，原文更长 —— 只能如实说"读了前 M 字"，
        # **不编造**原文总长（envelope 里并没有那个数）。
        return [
            f"  · 被引用的长内容：单段超过 {limits.max_text_chars} 字，"
            f"只读了前 {len(longest)} 字（超出部分未送审）",
        ]
    if REASON_QUOTED_LIMITS in reasons:
        return [
            f"  · 引用 / 聊天记录段数：{len(quoted)}（上限 {limits.max_quoted}）",
            f"  · 嵌套深度上限：{limits.max_nest_depth} 层",
        ]
    if not any(r in QUOTED_NOTICE_REASONS for r in reasons):
        # 原因与引用无关（如正文被截）—— 不显示"引用段数：0"这种无关噪声。
        return []
    return [f"  · 引用段数：{len(quoted)}（上限 {limits.max_quoted}）"]


def _explain_reasons(
    reasons: tuple[str, ...], *, limits: Limits, audit_limit: int
) -> list[str]:
    """把原因码翻译成人话，并带上**当前**上限值（从配置读出来再拼，不写死）。

    各类原因**分开说**，绝不合并成一句 —— 单段超长 / 段数层数超限 / 引用被放弃是
    三回事，混着说就会让管理员对不上号（2026-10-07 的误报根因）。
    """
    out: list[str] = []
    if REASON_ATTACHMENTS_LIMIT in reasons:
        out.append(f"单条消息最多采集 {limits.max_attachments} 个附件，超过的部分未审核。")
    if REASON_TEXT_CLIPPED in reasons:
        out.append(
            "**本条正文过长**：超过了单段上限"
            f"（{limits.max_text_chars} 字），只读了前 {limits.max_text_chars} 字，"
            "**正文后半段没有送审**"
        )
    if REASON_TOO_LONG in reasons:
        out.append(
            f"**送审文本超过了总长上限**（当前上限：{audit_limit} 字），尾部被截断"
        )
    if REASON_QUOTED_DROPPED in reasons:
        out.append(
            "**引用被整体放弃**：总长预算不够，已把「引用部分」整体去掉、只审本条正文"
            "（本条正文不受影响）"
        )
    if REASON_QUOTED_TEXT_LONG in reasons:
        out.append(
            "引用的内容**过长**：被引用的一段超过了单段上限"
            f"（{limits.max_text_chars} 字），只读了前 {limits.max_text_chars} 字，"
            "超出的部分没有送审"
        )
    if REASON_QUOTED_LIMITS in reasons:
        out.append(
            "引用 / 聊天记录超过了读取上限"
            f"（当前上限：{limits.max_quoted} 段、嵌套 {limits.max_nest_depth} 层）"
        )
    if not out:
        out.append(f"（未知原因：{', '.join(reasons) or '无'}）")
    return out


def _summary_len(settings: Any) -> int:
    """摘要长度。**固定值** —— 日志正文开关已于 2026-10-18 移除。"""
    return TEXT_KEEP


def _summarise(
    env: Any, audit_text: str, summary_len: int, reasons: tuple[str, ...]
) -> str:
    if summary_len <= 0:
        return "(按配置不记录正文)"
    raw = str(getattr(env, "text", "") or "") or audit_text
    body = raw[:summary_len]
    if REASON_QUOTED_TEXT_LONG not in reasons:
        return body
    # 触发这次告警的是**被引用的那条长内容**，而发送者正文往往很短（实测 38 字）。
    # 只截正文会让管理员看不到"到底是哪条内容超长了" —— 把被截引用的开头一并给出，
    # 他才能一眼确认"哦，是引用了一条 4 千字的长帖"，而不是以为系统误报。
    quoted = tuple(getattr(env, "quoted", ()) or ())
    if not quoted:
        return body
    longest = max(quoted, key=len)
    head = longest[:summary_len]
    return (
        f"{body}\n\n"
        f"[被引用的长内容：此处显示前 {len(head)} 字；该段已被单段上限截短、原文更长]\n"
        f"{head}"
    )


def _fmt_time(now: Any) -> str:
    import time as _time

    try:
        value = float(now)
    except (TypeError, ValueError):
        value = 0.0
    if value <= 0:
        return "(未知)"
    return _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(value))


__all__ = ["TRUNCATION_SUBJECT", "build_truncation_mail"]
