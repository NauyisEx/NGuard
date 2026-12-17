"""消息去向留痕 —— 「这条消息到底去哪了」的**唯一**答案来源。

为什么单独一个模块
------------------
用户连着问了三次「为什么我发的违规消息没有被处理」。前两次排查只能靠推理：
当时可观测性**只有计数**（``counters`` 里那一串原因），没有一条日志能指出
「是哪个群的哪条消息、被哪个环节、以什么原因放过的」。

于是每次排查都要先猜一遍 —— 而"靠猜"正是本项目明令禁止的（禁止静默失效）。
所以把留痕做成一个独立小模块，主干只留一行接线：**主干不长逻辑，逻辑长在
模块里**（项目纪律）。

本模块只管"**什么时候写、写成哪一级**"；把对象算成字符串的纯函数在
:mod:`core.trace_summary`（拆出去的理由见那个模块的说明）。

覆盖面
------
任何一条消息，最终必然落在下面两种之一：

* 没进入审核（被某个分发门拦下 / 入站校验失败）→ :func:`note_dispatch`
* 进入了审核 → :func:`note_review`（判定结果 + 处置动作与执行结果）

合起来就回答了「它到底去哪了」——不再有第三种情况。
"""

from __future__ import annotations

from typing import Any

from .log import get_logger
from .trace_summary import (
    action_summary,
    diagnostics_summary,
    image_summary,
    role_of,
    rule_summary,
    sender_of,
    short,
)
from .trace_text import review_text_of, text_suffix

_log = get_logger()


def note_dispatch(
    envelope: Any, plan: Any, reason: str, settings: Any = None
) -> None:
    """这条消息**没有进入审核**：写下群、发送者、角色、原因与正文。"""
    _log.info(
        "[N-Guard] 未进入审核：群 %s… 发送者 %s 角色=%s 通道=%s 原因=%s%s",
        short(getattr(envelope, "group_ref", "")),
        sender_of(envelope),
        role_of(envelope),
        str(getattr(plan, "value", plan) or "?"),
        str(reason or "?"),
        # 正文恒定写（上限 core.trace_text.TEXT_KEEP）—— 2026-10-18 起没有隐私开关
        text_suffix(getattr(envelope, "text", "")),
    )


def note_review(context: Any) -> None:
    """这条消息**进入了审核**：写下判定结果与处置动作。

    ``context`` 是 :class:`core.context.ReviewContext`（阶段之间传的那个）。
    在 ``act`` 之后调用，因而处置动作的结果也已经有了。
    """
    envelope = getattr(context, "envelope", None)
    decision = getattr(context, "decision", None)
    violated = bool(getattr(decision, "violated", False))
    summary = (
        f"判定={'违规' if violated else '不违规'}"
        f" 严重度={int(getattr(decision, 'severity', 0) or 0)}"
        # 每条规则的结论（含"未定"与原因）—— 见 core/trace_summary.rule_summary
        f" 规则={rule_summary(getattr(context, 'rule_results', ()))}"
        f" 动作={action_summary(getattr(context, 'action_results', ())) or '（无）'}"
        # 「送出几张图」——分清"模型判错了"与"图根本没送出去"的唯一依据
        f"{image_summary(context)}"
    )
    tail = f" 原因={str(getattr(decision, 'reason', '') or '—')}" if violated else ""
    # **正文也要写** —— 否则"为什么没被处理"只能答到"模型判了不违规"，
    # 而下一步必然是"那你到底判的是什么内容？"，又得回去问用户（真实卡过两次）。
    # 长度恒定（core.trace_text.TEXT_KEEP）；不再有"设 0 就不写"的开关。
    text_line = text_suffix(review_text_of(context))
    # **不违规也记** —— 用户问"为什么没处理"时，一半的答案是"审了，判的是不违规"。
    # 少了这一行，排查就只能靠猜（这正是本模块存在的理由）。
    # 诊断也要记：``recall_context=skipped`` 有至少三种成因，只有诊断能分清
    # （见 core.trace_summary.diagnostics_summary 的真机教训）。
    _log.info(
        "[N-Guard] 已审核（%s）：群 %s… 发送者 %s 角色=%s%s%s%s",
        summary,
        short(getattr(envelope, "group_ref", "")),
        sender_of(envelope),
        role_of(envelope),
        diagnostics_summary(context),
        text_line,
        tail,
    )


__all__ = ["note_dispatch", "note_review"]
