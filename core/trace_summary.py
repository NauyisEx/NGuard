"""把一条消息渲染成**一行可读的摘要** —— 供 :mod:`core.trace` 写日志用。

为什么单独一个模块
------------------
``core/trace.py`` 涨到 150 行，超出它登记的 140 行预算。
按项目纪律：**逻辑膨胀要拆分，不抬预算**。

拆分边界按"**会不会算**"划：这里只做"把对象算成字符串"（纯函数，无副作用、
不碰日志），:mod:`core.trace` 只管"什么时候写、写成什么级别"。
两块职责不同，合在一起会让"摘要规则"和"落点规则"互相绊住。

这里的每个摘要都对应一次真实的排查失败（用户问了三轮"为什么没被处理"）：

* :func:`rule_summary` —— 只列"报违规的规则"是不够的：用户问的恰恰是
  **为什么没有报违规**，那时列表是空的。必须把每条规则的结论（含"未定"及原因）
  都写出来，才能看出断在模型调用还是模型判断。
* :func:`image_summary` —— "送出几张 / 一共几个图片位"是分清
  「模型判错了」与「图根本没送出去」的唯一依据。
* :func:`role_of` —— 豁免与否只看角色，而角色是**平台下发的**，
  最容易和人的直觉不一致（"我用他的账号发的"到底算不算群管）。
"""

from __future__ import annotations

from typing import Any

#: 日志里标识的截断长度。完整标识没必要进日志（而且日志会被贴出来）。
REF_KEEP = 12
SENDER_KEEP = 8


def short(value: Any, keep: int = REF_KEEP) -> str:
    text = str(value or "").strip()
    return text[:keep] if text else "—"


def role_of(envelope: Any) -> str:
    role = getattr(envelope, "role", None)
    return str(getattr(role, "value", role) or "—")


def sender_of(envelope: Any) -> str:
    """发送者：**昵称 + 标识前缀**。

    两者都要：昵称让人一眼认出是谁（用户排查时说的就是"我用他的账号发的"），
    标识才是可信身份。只有昵称对不上号，只有标识认不出人。
    """
    name = str(getattr(envelope, "sender_name", "") or "").strip()
    ref = short(getattr(envelope, "sender_ref", ""), SENDER_KEEP)
    return f"{name}({ref}…)" if name else f"({ref}…)"


def rule_summary(results: Any) -> str:
    """每条规则各自的结论：``llm=未定(判定调用失败或超时) keyword=violation``。"""
    items: list[str] = []
    for result in results or ():
        name = str(getattr(result, "rule", "") or "?")
        verdict = getattr(result, "verdict", None)
        label = str(getattr(verdict, "value", verdict) or "?")
        if label == "undecided":
            why = str(getattr(result, "reason", "") or "").strip()[:40]
            label = f"未定({why})" if why else "未定"
        items.append(f"{name}={label}")
    return " ".join(items) or "—"


def image_summary(context: Any) -> str:
    """图片情况：`` 图=送出2张/共3个图片位``；没有图则返回空串。"""
    materials = getattr(context, "materials", None) or {}
    if not isinstance(materials, dict):
        return ""
    slots = int(materials.get("image_slots") or 0)
    sent = len(materials.get("vision_images") or ())
    if not slots and not sent:
        return ""
    return f" 图=送出{sent}张/共{slots}个图片位"


def action_summary(results: Any) -> str:
    """处置动作与执行结果：``recall=ok notify=ok``（没有动作时返回空串）。"""
    return " ".join(
        f"{getattr(r, 'step', '?')}="
        f"{'ok' if getattr(r, 'ok', False) else getattr(r, 'code', 'fail')}"
        for r in (results or ())
    )


#: 诊断里**每次都会出现、与「为什么没处理」无关**的前缀 —— 打印时略过。
_DIAG_NOISE = ("dedup:", "record:")

def diagnostics_summary(context: Any, limit: int = 8) -> str:
    """阶段留下的诊断：`` 诊断=[context:collected:2 recall_context:no_violating_history]``。

    真机教训（2026-10-04）：用户问「分开发的违规，为什么只撤了一条」，而日志只能到
    ``recall_context=skipped`` —— 它**至少三种成因**（历史没采到 / 模型没指认 /
    目标生成了却没撤成），三者指向完全不同的方向，却全在诊断里、一个都没进留痕。
    """
    items = [
        str(item)
        for item in (getattr(context, "diagnostics", ()) or ())
        if item and not str(item).startswith(_DIAG_NOISE)
    ]
    if not items:
        return ""
    shown = items[:limit]
    more = f"…+{len(items) - limit}" if len(items) > limit else ""
    return f" 诊断=[{' '.join(shown)}{more}]"


__all__ = [
    "REF_KEEP",
    "SENDER_KEEP",
    "action_summary",
    "diagnostics_summary",
    "image_summary",
    "role_of",
    "rule_summary",
    "sender_of",
    "short",
]
