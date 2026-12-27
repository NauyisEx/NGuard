"""群内警告动作。

撤回之后在群里发一条提醒，让当事人和围观者都知道"为什么被处理"。
这是**威慑与教育**手段，不是处罚手段，因此它的失败绝不该阻断其它动作。

文案支持占位符，运营可以在面板上自由改写：

    {nick}    发送者昵称
    {qq}      发送者标识（QQ 开放平台下是 openid，**不是**真实 QQ 号）
    {reason}  ★ 判定原因（**群内脱敏版**：只给类目，不给具体词与原文）
    {category} 违规类别
    {severity} 严重度
    {group}   群标识

未知占位符原样保留 —— 手滑打错一个词不应该让整条提醒变成异常。

⛔ 群内文本的**安全底线**（用户 2026-10-04 立规）
------------------------------------------------
群内文本**只允许出现"类目级"信息**（例如"黑名单词命中"），
**不允许出现"实例级"信息**（具体命中词、被审原文片段）。两条理由都是硬的：

1. **回显违规内容 = 机器人自己在发违规内容。** 平台看到的是"这个账号在发它"，
   有封禁风险 —— 而且这条是插件**主动**发的消息，没有任何回旋余地；
2. **点名黑名单词 = 直接教人怎么绕过。** 知道哪个词被拦，换个写法就过去了。

落实方式：``{reason}`` 经 :func:`_public_reason` 类目化，
最终文本再经 :func:`_redact_leaks` 兜一道底。
实例级信息（``decision.reason`` 原文、命中词）只留给**内部通道** ——
日志留痕与管理员邮件；受众不同，粒度就该不同（同一分层见 ``notify.py``）。
"""

from __future__ import annotations

import re
from dataclasses import replace
from typing import Mapping

from .. import keys
from ..ducktype import is_action_result
from ..wordlist_detectors import public_wordlist_category
from ..models import (
    CODE_DRY_RUN,
    CODE_FAILED,
    CODE_NOT_SUPPORTED,
    CODE_SKIPPED,
    ActionKind,
    ActionResult,
    MessageEnvelope,
)
from ..ports import CAP_SEND_GROUP
from .base import ActionContext

#: 聚合群警告的安全长度上限。超过时只保留能放下的成员说明并注明剩余人数。
MAX_BATCH_WARNING_CHARS = 1800

DEFAULT_TEMPLATE = (
    "已处理 {nick} 的违规发言（{category}，严重度 {severity}）。"
    "本群禁止此类内容，请自觉遵守群规。"
)

_PLACEHOLDER_RE = re.compile(r"\{(\w+)\}")


class WarnAction:
    """在群内发送警告提醒。"""

    kind = ActionKind.WARN
    name = "warn"

    async def execute(self, ctx: ActionContext) -> ActionResult:
        if ctx.dry_run:
            return ActionResult.skip(
                self.name, CODE_DRY_RUN, "演练模式：未发送群内提醒"
            )

        template = _template(ctx)
        text = _render_warning(template, ctx)
        if not text:
            return ActionResult.skip(self.name, CODE_SKIPPED, "提醒文案为空")

        platform = ctx.platform
        if platform is None:
            return ActionResult.failure(self.name, CODE_NOT_SUPPORTED, "平台适配不可用")

        try:
            if not platform.supports(CAP_SEND_GROUP):
                return ActionResult.failure(
                    self.name, CODE_NOT_SUPPORTED, "当前平台不支持发送群消息"
                )
        except Exception:
            return ActionResult.failure(self.name, CODE_NOT_SUPPORTED, "平台能力探测失败")

        try:
            result = await platform.send_group(ctx.group_ref, text)
        except Exception as exc:
            return ActionResult.failure(self.name, CODE_FAILED, type(exc).__name__)

        if not is_action_result(result):
            return ActionResult.failure(self.name, CODE_FAILED, "平台返回类型非法")
        return ActionResult(
            step=self.name, ok=result.ok, code=result.code, detail=result.detail
        )


def _distinct_batch_senders(ctx: ActionContext) -> tuple[MessageEnvelope, ...]:
    """按发送者去重并保持目标顺序，供聚合群警告逐人渲染。"""
    batch = tuple(getattr(ctx, "batch_envelopes", ()) or ())
    if len(batch) <= 1:
        return ()
    seen: set[tuple[str, str, str]] = set()
    out: list[MessageEnvelope] = []
    for envelope in batch:
        key = (
            str(getattr(envelope, "platform_id", "") or ""),
            str(getattr(envelope, "group_ref", "") or ""),
            str(getattr(envelope, "sender_ref", "") or ""),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(envelope)
    return tuple(out)


def _render_warning(template: object, ctx: ActionContext) -> str:
    """单个目标沿用原文案。多人重复举报合并为一条群消息。"""
    senders = _distinct_batch_senders(ctx)
    if len(senders) <= 1:
        return render_template(template, ctx)
    parts: list[str] = []
    for envelope in senders:
        per_sender = replace(ctx, envelope=envelope, batch_envelopes=())
        rendered = render_template(template, per_sender)
        if rendered and rendered not in parts:
            parts.append(rendered)
    if not parts:
        return ""
    full = "\n".join(parts)
    if len(full) <= MAX_BATCH_WARNING_CHARS:
        return full
    reserve = 48
    kept: list[str] = []
    used = 0
    omitted = 0
    for index, part in enumerate(parts):
        if used + len(part) + 1 > MAX_BATCH_WARNING_CHARS - reserve:
            omitted = len(parts) - index
            break
        kept.append(part)
        used += len(part) + 1
    if omitted:
        kept.append(f"…另有 {omitted} 位成员存在同类违规，完整清单见使用审计。")
    return "\n".join(kept)


def render_template(template: object, ctx: ActionContext) -> str:
    """渲染占位符。**永不抛异常**。"""
    if not isinstance(template, str) or not template.strip():
        return ""

    values = {
        "nick": ctx.envelope.sender_name or ctx.envelope.sender_ref,
        "qq": ctx.envelope.sender_ref,
        # ★ 群内只给**类目**：原文 / 命中词一律不进群（见模块 docstring 的安全底线）。
        "reason": _public_reason(ctx),
        "category": _public_category(ctx) or "违规内容",
        "severity": str(ctx.decision.severity),
        "group": ctx.envelope.group_ref,
    }

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        return str(values.get(key, match.group(0)))

    text = _PLACEHOLDER_RE.sub(_replace, template).strip()
    return _redact_leaks(text, ctx)


#: 群内文本里若出现这么长的**被审原文**，就认定是泄漏并隐去。
#: 取 8 字是为了不误伤 —— "哈哈哈""好的"这类日常短语本来就可能撞上。
_MIN_LEAK_LEN = 8

#: 隐去后的占位文案。
_REDACTED = "〔内容已隐去〕"


def _public_category(ctx: ActionContext) -> str:
    """内置敏感检测器命中时，群内只显示模糊的「个人信息防护」。"""
    special = public_wordlist_category(getattr(ctx, "materials", None))
    if special:
        return special
    return str(getattr(ctx.decision, "category", "") or "").strip()


def _public_reason(ctx: ActionContext) -> str:
    """群内可见的"原因" —— **只给类目，不给实例**。

    用户 2026-10-04 立的规矩（原话）：

    > 「命中黑名单词或者是给出原因的时候，不应该带上违规内容的，不然我自己
    >   发的违规内容还会导致我自己的号被封禁。再就是明确给出黑名单词，
    >   反倒容易会导致这个词被绕过。」

    所以这里**刻意**不返回 ``decision.reason``（黑名单的实例形态是
    "命中黑名单词：xxx"，模型给的形态还可能引用原文）。
    两条理由见模块 docstring —— 回显即自己发违规内容 / 点名即教人绕过。

    群内退化为**类目级**描述；具体细节留给日志与管理员邮件。
    """
    return _public_category(ctx) or "违反群规"


def _leak_sources(ctx: ActionContext) -> tuple[str, ...]:
    """可能泄漏进群内文本的"被审内容"（长串排前面，先替换长的）。"""
    out: list[str] = []
    materials = getattr(ctx, "materials", None)
    if isinstance(materials, Mapping):
        audit = materials.get("audit_text")
        if isinstance(audit, str) and audit.strip():
            out.append(audit.strip())
    raw = str(getattr(ctx.envelope, "text", "") or "").strip()
    if raw and raw not in out:
        out.append(raw)
    out.sort(key=len, reverse=True)
    return tuple(out)


def _redact_leaks(text: str, ctx: ActionContext) -> str:
    """兜底防线：群内文本里若**出现被审原文**，就地隐去。

    为什么上游已经不给实例级原因了，这里还要再拦一道：
    ``{category}`` 是**模型给的**。提示词要求它是"类别名"，但
    **不能把"模型一定守规矩"当成安全依据** —— 万一它把原文当类别名回给我们，
    那就会以插件名义发进群里，正是本条要防的事。
    所以判据落在**事实**上（原文有没有出现），而不是"相信上游"。
    """
    for source in _leak_sources(ctx):
        if len(source) >= _MIN_LEAK_LEN and source in text:
            text = text.replace(source, _REDACTED)
    return text


def _template(ctx: ActionContext) -> str:
    settings = ctx.settings
    if settings is None:
        return DEFAULT_TEMPLATE
    return settings.get_str(keys.REMINDER_TEXT, DEFAULT_TEMPLATE)
