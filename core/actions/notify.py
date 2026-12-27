"""邮件通知动作。

把违规事件推给管理员。设计上刻意与群内提醒分离，因为两者的受众、
失败后果与内容粒度完全不同：

* 群内提醒面向当事人，失败无所谓；
* 邮件面向管理员，是**唯一的离线追溯手段**，内容要能独立看懂。

**关键约束**：邮件发送失败绝不能影响审核主流程。SMTP 是最容易超时的一环，
把它做成阻断式会让整条流水线卡住。
"""

from __future__ import annotations

import time
from typing import Any, Mapping

from .. import keys
from ..ducktype import is_action_result
from ..models import (
    CODE_DISABLED,
    CODE_DRY_RUN,
    CODE_FAILED,
    CODE_SKIPPED,
    ActionKind,
    ActionResult,
)
from ..ports import MailAttachment
# 上下文材料的键名**只在上游定义一次**（core.stages_context）。这里刻意不另抄
# 一份字面量：抄了就会漂移，而漂移的后果是"邮件里永远没有上下文"且不报错。
from ..stages_context import CONTEXT_ENTRIES_KEY
# 「原始消息留痕」的键名同理，唯一定义在 core.context（产出方 raw_feature 也引用它）。
from ..context import (
    MATERIAL_RAW_ARCHIVE,
    MATERIAL_RAW_PAYLOAD,
    MATERIAL_RAW_RENDERED,
)
from ..wordlist_detectors import has_sensitive_wordlist_hit
from .base import ActionContext

DEFAULT_SUBJECT = "[N-Guard] 群聊违规告警"


class NotifyAction:
    """向管理员发送邮件通知。"""

    kind = ActionKind.NOTIFY
    name = "notify"

    async def execute(self, ctx: ActionContext) -> ActionResult:
        settings = ctx.settings
        if settings is not None and not settings.get_bool(keys.NOTIFY_EMAIL_ENABLE, False):
            return ActionResult.skip(self.name, CODE_DISABLED, "邮件通知未启用")

        # 演练模式默认不发通知；需要验证通知链路时可单独打开。
        if ctx.dry_run:
            allow = bool(
                settings is not None
                and settings.get_bool(keys.ADV_NOTIFY_DRY_RUN_NOTIFY, False)
            )
            if not allow:
                return ActionResult.skip(
                    self.name, CODE_DRY_RUN, "演练模式：未发送邮件通知"
                )

        notifier = ctx.notifier
        if notifier is None:
            return ActionResult.skip(self.name, CODE_SKIPPED, "邮件通知器未装配")

        # **收件人按群配置**（每个群一份列表）。群配置留空表示"这个群不发邮件"，
        # 此时明确报 skipped 而不是悄悄回落去发全局收件人 —— 那会把 A 群的
        # 违规发到 B 群的管理员手里。
        # 注意用 keys 常量而不是字面量：字段名与配置键同名，写死会让契约测试变红。
        to = str(getattr(ctx.policy, keys.NOTIFY_EMAIL_TO, "") or "").strip()
        if not to:
            return ActionResult.skip(
                self.name, CODE_SKIPPED, "本群未配置告警收件人"
            )

        subject, body = build_mail(ctx)
        attachments = (
            [] if has_sensitive_wordlist_hit(ctx.materials) else build_attachments(ctx)
        )
        try:
            result = await notifier.send_mail(
                subject=subject, body=body, to=to, attachments=attachments
            )
        except Exception as exc:
            return ActionResult.failure(self.name, CODE_FAILED, type(exc).__name__)

        if not is_action_result(result):
            return ActionResult.failure(self.name, CODE_FAILED, "通知器返回类型非法")
        return ActionResult(
            step=self.name, ok=result.ok, code=result.code, detail=result.detail
        )


#: 图片字节按魔数判类型 —— 只看 URL 后缀是不够的：
#: AstrBot 会把图片地址改写成本地临时路径（没有后缀），平台也可能给无后缀的 CDN 链接。
_MAGIC = (
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
    (b"GIF8", "image/gif", "gif"),
    (b"BM", "image/bmp", "bmp"),
)


def _sniff(data: bytes) -> tuple[str, str]:
    """返回 ``(mime, 扩展名)``。认不出来时给一个保守的默认值。"""
    for magic, mime, ext in _MAGIC:
        if data.startswith(magic):
            return mime, ext
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp", "webp"
    return "image/jpeg", "jpg"


def build_attachments(ctx: ActionContext) -> list[MailAttachment]:
    """把**本条违规消息的图片**做成邮件附件；末尾再跟上**平台原始结构**。

    图片字节来自采集阶段（``materials["image_bytes"]``，``(url, bytes)`` 元组）——
    **刻意不再下载一遍**：那会把流量翻倍，而且此刻图片可能已经过期 / 被撤回了。

    张数与开关都走配置（``advanced.notify_attach_image`` / ``notify_attach_max``）。
    任何一步出问题都**只跳过这一张**，绝不因此让通知整体失败 ——
    "邮件没发出去"比"邮件少一张图"严重得多。

    ⚠️ **顺序有讲究**：图片在前、原始 JSON 在后。
    ``infra/notifier._fit_attachments`` 是"先到先得、超总量就从后面丢"，
    所以原始结构（可能几百 KB）排在最后，超限时优先被丢的是**它**而不是图片 ——
    图片只在正文里没法还原（正文只说"有几张图"），而原始 JSON 在**正文里已经有一份**
    （受 ``raw_archive_mail_max_kb`` 限制，可能不完整，但总比没有强）。
    """
    if has_sensitive_wordlist_hit(getattr(ctx, "materials", None)):
        return []
    attachments = _image_attachments(ctx)
    raw = _raw_attachment(ctx)
    if raw is not None:
        attachments.append(raw)
    return attachments


def _raw_attachment(ctx: ActionContext) -> MailAttachment | None:
    """把平台原始结构做成一个 ``.json`` 附件（**完整**，不受正文上限影响）。

    为什么值得单独附一份：正文里的那份受 ``raw_archive_mail_max_kb`` 截断、
    且截断后**不是合法 JSON**（尾部被切）。附一个真正的文件，
    管理员才能拿去做程序化核对（例如与原平台记录逐字段比对）。

    ``mail_max_kb=0`` 表示"邮件不带原始内容"，此时不附 —— 与正文的行为保持一致，
    否则会出现"正文说没带、附件里却有"的自相矛盾。
    """
    settings = ctx.settings
    if settings is not None and not settings.get_bool(keys.ADV_RAW_MAIL_ENABLE, True):
        return None
    max_kb = 256
    if settings is not None:
        max_kb = settings.get_int(
            keys.ADV_RAW_MAIL_MAX_KB, 256, minimum=0)
    if max_kb <= 0:
        return None

    materials = getattr(ctx, "materials", None) or {}
    payload = str(materials.get(MATERIAL_RAW_PAYLOAD) or "")
    if not payload:
        return None
    # 正文里那一段可能被截断了；附件要**完整**的，所以从留痕元信息里取真实全量。
    meta = materials.get(MATERIAL_RAW_ARCHIVE)
    meta = meta if isinstance(meta, Mapping) else {}
    blob = payload.encode("utf-8", errors="replace")
    hard_cap = max_kb * 1024
    if len(blob) > hard_cap:
        # 超过邮件配置上限 → 仍是"不带"，并让调用方在正文里说明（见 _raw_lines）
        return None
    return MailAttachment(
        filename="raw-message.json",
        data=blob,
        mime="application/json",
    )


def _image_attachments(ctx: ActionContext) -> list[MailAttachment]:
    """只做图片附件（原 :func:`build_attachments` 的行为，逐字保留）。"""
    settings = ctx.settings
    if settings is not None and not settings.get_bool(
        keys.ADV_NOTIFY_ATTACH_IMAGE, True
    ):
        return []
    limit = 3
    if settings is not None:
        limit = settings.get_int(
            keys.ADV_NOTIFY_ATTACH_MAX, 3, minimum=0)
    if limit <= 0:
        return []

    materials = getattr(ctx, "materials", None) or {}
    raw = materials.get("image_bytes") or ()
    out: list[MailAttachment] = []
    for index, item in enumerate(raw[:limit], start=1):
        try:
            _url, data = item
            blob = bytes(data or b"")
        except Exception:
            continue
        if not blob:
            continue
        mime, ext = _sniff(blob)
        out.append(
            MailAttachment(filename=f"violation-{index}.{ext}", data=blob, mime=mime)
        )
    return out


def _image_lines(ctx: ActionContext) -> list[str]:
    """正文里如实说明**这条消息的图片情况**。

    为什么必须有：图片违规时 ``envelope.text`` 是空的，老正文只写 ``(空)`` ——
    管理员收到的是一封"什么都没说"的邮件，既没有图、也不知道有图。
    收件人需要知道图片是否完整，才能决定是否人工复核。

    所以：**图片位数量与读取结果一定要写出来**，即使附件因为开关或体积没带上。
    """
    materials = getattr(ctx, "materials", None) or {}
    slots = int(materials.get("image_slots") or 0)
    sent = len(materials.get("vision_images") or ())
    kept = len(materials.get("image_bytes") or ())
    if not slots and not sent and not kept:
        return []

    lines = [
        "",
        f"[图片] 本条消息有 {slots or kept} 个图片位；"
        f"已读取 {kept} 张、送审 {sent} 张。",
    ]
    disclosure = str(materials.get("image_disclosure") or "").strip()
    if disclosure:
        lines.append(disclosure)
    attached = len(build_attachments(ctx))
    if attached:
        lines.append(f"图片已作为附件附上（{attached} 张）。")
    else:
        # 关键的一句：不让管理员把"没附件"误读成"没图"
        lines.append("附件未附带（按配置关闭或超出附件上限）—— 图仍在群里，请到群里查看。")
    return lines


def _stamp(timestamp: Any) -> str:
    """时间戳 → ``HH:MM:SS``（给管理员看的时间轴，用本地时间）。"""
    try:
        return time.strftime("%H:%M:%S", time.localtime(float(timestamp)))
    except Exception:
        return "--:--:--"


def _context_lines(ctx: ActionContext) -> list[str]:
    """把**模型当时看到的上下文**原样附给管理员。

    用户 2026-10-04 明确要求：

    > 「直接把不管违不违规的上下文都送给管理员，上下文关联审核阈值是多少就送多少条，
    >   毕竟管理员是人嘛，会自己看的」

    为什么这是对的：连带撤回依赖**模型指认**哪几条历史参与了违规
    （``context_violations``）。模型不指认时插件一条都不撤 —— 但**拆条违规的
    事实仍然存在**：「习」「近」「平」分开看都不违规，连起来才是。
    把上下文原样交给管理员，人一眼看得出来；插件不该假装没这回事。

    条数**不另设上限**：采集阶段已经按 ``context_message_count`` 取过了，
    这里再截一次只会让管理员看到的信息**比模型还少** —— 那是反的。
    """
    settings = ctx.settings
    if settings is not None and not settings.get_bool(
        keys.ADV_NOTIFY_INCLUDE_CONTEXT, True
    ):
        return []
    materials = getattr(ctx, "materials", None) or {}
    entries = materials.get(CONTEXT_ENTRIES_KEY)
    if not isinstance(entries, (list, tuple)) or not entries:
        return []

    lines = ["", "— 上下文（同一发送者的近期发言，模型当时也一并看到了）—"]
    for index, entry in enumerate(entries, start=1):
        text = str(getattr(entry, "text", "") or "").strip()
        if not text:
            continue
        lines.append(f"  #{index} {_stamp(getattr(entry, 'timestamp', 0.0))} {text}")
    if len(lines) == 2:  # 只有标题、没有正文
        return []
    lines.append("  （这是本次判定时一并送给模型的历史，供人工复核。）")
    return lines


def _body_text(ctx: ActionContext) -> str:
    """邮件正文里的「原消息内容」。

    三级回退，**每一级都说明它是什么**（不让管理员猜自己看到的是哪一份）：

    1. ``raw_rendered_text`` —— 采集阶段**未截断**合成的送审全文（2026-10-05 新增）。
       这是用户点名要的那一份：日志里被 ``trace_text.TEXT_KEEP`` 截、模型那里被
       ``collect_max_audit_chars`` 截，而**只有这一份是完整的**。
    2. ``audit_text`` —— 判定时实际送给模型的文本（可能被截断）。
    3. ``envelope.text`` —— 最后兜底（老行为）。

    ⚠️ 为什么不做成"永远用第一份"：raw 留痕是**可关**的功能。
    关掉时材料里就没有它，此时**必须**回退，而不是让邮件正文变成空的 ——
    那会把"关了个存档功能"变成"告警邮件看不懂"。
    """
    materials = getattr(ctx, "materials", None) or {}
    full = str(materials.get(MATERIAL_RAW_RENDERED) or "").strip()
    if full:
        return f"{full}\n（以上为采集阶段合成的**完整**送审文本，未截断。）"
    audit = str(materials.get("audit_text") or "").strip()
    if audit:
        return (
            f"{audit}\n（以上为判定时送给模型的文本；"
            "本轮未开启原始消息留痕，超长部分可能已被截断。）"
        )
    return ctx.envelope.text or "(本条消息没有文字)"


def _raw_lines(ctx: ActionContext) -> list[str]:
    """把**平台原始结构**附进邮件正文。

    用户 2026-10-05 要求「转发给管理员的邮件也要附上原始内容」。
    这里给的是 ``message_obj.raw_message.raw_data`` 的原样 JSON ——
    即「**平台到底发了什么**」，与 :func:`_body_text` 给的
    "我们合成/看见的是什么"互为对照。两者不一致时，恰恰是最需要查的。
    """
    materials = getattr(ctx, "materials", None) or {}
    payload = str(materials.get(MATERIAL_RAW_PAYLOAD) or "").strip()
    meta = materials.get(MATERIAL_RAW_ARCHIVE)
    meta = meta if isinstance(meta, Mapping) else {}

    if not payload:
        # 没取到原始结构时**必须写一句**，否则管理员会以为"平台没发东西"
        return ["", "— 平台原始消息结构 —", "(原始结构不可用：本条未取到平台原始 payload)"]

    lines = ["", "— 平台原始消息结构（平台发来的原始 JSON，未经清洗）—"]
    total = int(meta.get("payload_chars") or 0) or len(payload)
    if len(payload) < total:
        lines.append(f"（下方为前 {len(payload)} 字，完整结构见附件 raw-message.json）")
    lines.append(payload)
    return lines


def _batch_groups(ctx: ActionContext) -> list[tuple[str, list[Any]]]:
    """按发送者汇总本次聚合举报的全部目标，保持首次出现顺序。"""
    batch = tuple(getattr(ctx, "batch_envelopes", ()) or ())
    if len(batch) <= 1:
        return []
    order: list[str] = []
    groups: dict[str, list[Any]] = {}
    seen_message: set[tuple[str, str]] = set()
    for envelope in batch:
        sender_key = str(getattr(envelope, "sender_ref", "") or "")
        message_key = (
            str(getattr(envelope, "platform_id", "") or ""),
            str(getattr(envelope, "message_id", "") or ""),
        )
        if message_key in seen_message:
            continue
        seen_message.add(message_key)
        if sender_key not in groups:
            groups[sender_key] = []
            order.append(sender_key)
        groups[sender_key].append(envelope)
    return [(key, groups[key]) for key in order]


def build_mail(ctx: ActionContext) -> tuple[str, str]:
    """构造告警邮件。

    单目标保持原有格式。聚合举报只发送一封邮件，列出全部发送者与消息 ID，
    正文、原始结构、图片和上下文仅附代表消息一份，避免重复附件和通知轰炸。
    """
    settings = ctx.settings
    subject = DEFAULT_SUBJECT
    if settings is not None:
        subject = settings.get_str(keys.ADV_NOTIFY_MAIL_SUBJECT, DEFAULT_SUBJECT) or DEFAULT_SUBJECT

    env = ctx.envelope
    grouped = _batch_groups(ctx)
    if grouped:
        message_count = sum(len(items) for _sender, items in grouped)
        header = [
            f"N-Guard 检测到 {len(grouped)} 位发送者的 {message_count} 条重复违规消息。",
            "",
            f"平台：{env.platform}",
            f"群标识：{env.group_ref}",
            f"涉及发送者：{len(grouped)} 位",
            f"涉及消息：{message_count} 条",
            "",
            "— 涉及发送者与消息 ID —",
        ]
        for sender_ref, envelopes in grouped:
            first = envelopes[0]
            name = str(getattr(first, "sender_name", "") or "(无昵称)")
            header.append(f"  {name} [{sender_ref}]（{len(envelopes)} 条）")
            for item in envelopes:
                header.append(f"    消息 ID：{item.message_id}")
        header.append("")
    else:
        header = [
            "N-Guard 检测到一条违规消息。",
            "",
            f"平台：{env.platform}",
            f"群标识：{env.group_ref}",
            f"发送者：{env.sender_name or '(无昵称)'} [{env.sender_ref}]",
        ]

    sensitive = has_sensitive_wordlist_hit(getattr(ctx, "materials", None))
    lines = [
        *header,
        f"违规类别：{ctx.decision.category or '(未分类)'}",
        f"严重度：{ctx.decision.severity}",
        f"命中规则：{', '.join(ctx.decision.rule_names) or '(无)'}",
        f"判定理由：{ctx.decision.reason or '(无)'}",
        "",
        "— 原消息内容 —",
    ]
    if sensitive:
        lines.append("（命中「个人信息防护」规则，原始内容仅保存在原始记录中。）")
    else:
        lines.append(_body_text(ctx))
        if grouped:
            lines.append("（以上为代表消息正文，全部目标消息 ID 已在上方列出。）")
        lines.extend([
            *_raw_lines(ctx),
            *_image_lines(ctx),
            *_context_lines(ctx),
        ])
    lines.extend(["", "— 处置结果 —"])

    if ctx.action_results:
        for result in ctx.action_results:
            status = "成功" if result.ok else f"未成功({result.code})"
            detail = f" · {result.detail}" if result.detail else ""
            lines.append(f"  {result.step}：{status}{detail}")
    else:
        lines.append("  (无处置动作)")

    if ctx.dry_run:
        lines.append("")
        lines.append("注意：当前处于演练模式，上述处置均未实际执行。")

    return subject, "\n".join(lines)
