"""举报目标恢复：只信本地行，并把恢复出的字段重新送过零信任校验。"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, replace
from typing import Any, Mapping, Sequence

from core import keys
from core.collect_quote import QK_OPAQUE, QK_REFIDX, own_text_of
from core.errors import ValidationFailed
from core.log import get_logger
from core.models import MessageEnvelope, RawInbound
from core.policy import EffectivePolicy
from core.validator import Limits, validate_inbound
from infra.groupref import binding_state
from features.report_lookup import find_report_target
from features.report_types import ReportOutcome, outcome

_log = get_logger()

_ATTACHMENT_LINE_RE = re.compile(
    r"^\[(?:图片|视频|语音|文件|附件|语音转写)\](?:\s+.*)?$"
)
_KIND_MIME = {
    "image": "image/jpeg",
    "voice": "voice",
    "video": "video/mp4",
    "file": "file",
}


@dataclass(frozen=True)
class ReportTarget:
    """从本地原始记录恢复并通过校验的被举报消息。"""

    envelope: MessageEnvelope
    payload: Mapping[str, Any]


def decode_stored(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _attachments_from_extra(extra: Mapping[str, Any]) -> list[dict[str, Any]]:
    items = extra.get("attachments")
    if not isinstance(items, (list, tuple)):
        return []
    out: list[dict[str, Any]] = []
    for item in items[:64]:
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("kind") or "").strip().lower()
        out.append({
            "content_type": _KIND_MIME.get(kind, kind),
            "url": item.get("url"),
            "filename": item.get("filename"),
            "size": item.get("size"),
            "width": item.get("width"),
            "height": item.get("height"),
        })
    return out


def _fallback_text(text: str, attachments: Sequence[Any]) -> str:
    if not attachments or not text.strip():
        return text
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if lines and all(_ATTACHMENT_LINE_RE.match(line) for line in lines):
        return ""
    return text


def _base_raw(
    row: Mapping[str, Any],
    payload: Mapping[str, Any],
    extra: Mapping[str, Any],
) -> RawInbound:
    content = payload.get("content")
    attachments = payload.get("attachments")
    has_payload_url = isinstance(attachments, (list, tuple)) and any(
        isinstance(item, Mapping) and str(item.get("url") or "").strip()
        for item in attachments
    )
    if not has_payload_url:
        fallback_attachments = _attachments_from_extra(extra)
        if fallback_attachments:
            attachments = fallback_attachments
    text = content if isinstance(content, str) else ""
    if not text.strip():
        rendered = str(row.get("rendered") or "")
        # payload 可用时，msg_elements 里的引用正文会由 validator 再解析一次；
        # 这里只取本条消息自己的正文，避免把同一段引用内容拼两遍。
        fallback = own_text_of(rendered) if payload else rendered
        text = _fallback_text(fallback, attachments)
    return RawInbound(
        platform=row.get("platform"),
        platform_id=row.get("platform_id"),
        group_ref=row.get("group_ref"),
        sender_ref=row.get("sender_ref"),
        sender_name=row.get("sender_name"),
        message_id=row.get("message_id"),
        text=text,
        timestamp=row.get("message_ts") or row.get("ts"),
        message_type=payload.get("message_type", row.get("message_type")),
        attachments=attachments,
        ark_data=payload.get("ark_data"),
        msg_elements=payload.get("msg_elements"),
        mentions=payload.get("mentions"),
        quote_ref=payload.get("quote_ref") or row.get("quote_ref"),
        raw_data=payload if payload else None,
    )


def report_policy(policy: EffectivePolicy) -> EffectivePolicy:
    flags = dict(getattr(policy, "rule_flags", {}) or {})
    flags["llm"] = True
    return replace(
        policy,
        review_enabled=True,
        review_schedule_active=True,
        llm_enabled=True,
        rule_flags=flags,
    )


def platform_for_report(
    ctx: Any, target: MessageEnvelope, services: Mapping[str, Any]
) -> Any:
    cache = services.get("platforms")
    selector = getattr(cache, "select", None)
    if callable(selector):
        try:
            selected = selector(platform_id=target.platform_id, platform_name=target.platform)
        except Exception:
            selected = None
        if selected is not None:
            return selected
    current = getattr(ctx, "platform", None)
    if (
        current is not None
        and str(getattr(current, "platform_id", "")) == target.platform_id
        and str(getattr(current, "name", "")) == target.platform
    ):
        return current
    return None


async def resolve_report_target(
    ctx: Any, services: Mapping[str, Any]
) -> tuple[ReportTarget | None, ReportOutcome | None]:
    envelope = ctx.envelope
    if not getattr(ctx.policy, "allow_member_report", False):
        return None, outcome(
            "disabled", "skipped", "report_disabled",
            "本群未开启群成员举报。",
        )
    # review_enabled=False 有两种来源：本群审核总开关关闭，或定时审核当前暂停。
    # 后者仍允许成员人工举报；只有总开关关闭时必须明确拒绝，不能进入动作链后
    # 再退回一条含糊的“处置未完成”。
    if (
        not bool(getattr(ctx.policy, "review_enabled", True))
        and bool(getattr(ctx.policy, "review_schedule_active", True))
    ):
        return None, outcome(
            "review_disabled", "skipped", "report_review_disabled",
            "本群审核总开关未开启，无法举报。",
        )
    store = services.get("store")
    if await binding_state(store, str(envelope.group_ref or "")) is False:
        return None, outcome(
            "group_unbound", "skipped", "report_group_unbound",
            "本群尚未完成绑定，无法举报。",
        )

    quote_ref = str(getattr(envelope, "quoted_message_id", "") or "").strip()
    quote_kind = str(getattr(envelope, "quoted_ref_kind", "") or "")
    quoted_text = str(getattr(envelope, "quoted_target_text", "") or "").strip()
    has_quote = bool(
        quote_ref
        or quoted_text
        or quote_kind in (QK_REFIDX, QK_OPAQUE)
        or getattr(envelope, "quoted", ())
    )
    if not quote_ref and not quoted_text:
        if has_quote:
            return None, outcome(
                "unlocatable_quote", "skipped", "report_quote_unlocatable",
                "无法确认被引用的消息，本次未处理。",
            )
        return None, outcome(
            "no_quote", "skipped", "report_no_quote",
            "请引用要举报的消息，再发送「群守卫举报」。",
        )

    if store is None or getattr(store, "ready", True) is False:
        return None, outcome(
            "target_unavailable", "failed", "report_store_unavailable",
            "存储暂时不可用，本次未处理。",
        )
    finder = getattr(store, "find_quoted_message", None)
    content_lookup = (
        callable(getattr(store, "find_quoted_message_candidates", None))
        or callable(getattr(store, "find_quoted_message_by_content", None))
    )
    if not (quote_ref and callable(finder)) and not (quoted_text and content_lookup):
        return None, outcome(
            "target_unavailable", "failed", "report_store_unsupported",
            "存储不支持核对引用消息，本次未处理。",
        )
    found, failure, _match_method = await find_report_target(
        ctx,
        store,
        finder,
        group=str(envelope.group_ref or ""),
        quote_ref=quote_ref,
        quoted_text=quoted_text,
    )
    if failure is not None:
        return None, failure
    if not isinstance(found, Mapping):
        return None, outcome(
            "target_not_found", "skipped", "report_target_not_found",
            "未找到被举报消息的记录，本次未处理。",
        )
    target_id = str(found.get("message_id") or "")
    if str(found.get("direction") or "in") != "in":
        return None, outcome(
            "target_not_reportable", "skipped", "report_target_outbound",
            "不能举报机器人发送的消息。",
            target_message_id=target_id,
        )
    try:
        row_id = int(found.get("row_id") or 0)
    except (TypeError, ValueError):
        row_id = 0
    reader = getattr(store, "get_raw_message", None)
    if row_id <= 0 or not callable(reader):
        return None, outcome(
            "target_unavailable", "failed", "report_target_unreadable",
            "无法读取被举报消息，本次未处理。",
        )
    try:
        row = await reader(row_id)
    except Exception as exc:
        _log.warning("[N-Guard] 读取被举报消息失败（%s）", type(exc).__name__)
        row = None
    if not isinstance(row, Mapping):
        return None, outcome(
            "target_unavailable", "failed", "report_target_unreadable",
            "无法读取被举报消息，本次未处理。",
        )
    if (
        str(row.get("group_ref") or "") != str(envelope.group_ref or "")
        or str(row.get("direction") or "in") != "in"
    ):
        return None, outcome(
            "target_not_reportable", "skipped", "report_target_invalid",
            "该消息无法举报，本次未处理。",
            target_message_id=str(row.get("message_id") or ""),
        )
    if float(row.get("recalled_at") or 0.0) > 0:
        return None, outcome(
            "already_recalled", "skipped", "report_target_already_recalled",
            "该消息已经撤回。",
            target_message_id=str(row.get("message_id") or ""),
        )

    payload = await asyncio.to_thread(decode_stored, row.get("payload"))
    extra = await asyncio.to_thread(decode_stored, row.get("extra"))
    try:
        target = validate_inbound(
            _base_raw(row, payload, extra),
            limits=Limits.from_settings(ctx.settings),
            now=float(ctx.now or 0.0),
        )
    except ValidationFailed as exc:
        return None, outcome(
            "target_unavailable", "failed", "report_target_invalid",
            "被举报消息格式无效，无法处理。",
            target_message_id=str(row.get("message_id") or ""),
            note=str(getattr(exc, "field", "validation_error"))[:120],
        )
    except Exception as exc:
        return None, outcome(
            "target_unavailable", "failed", "report_target_invalid",
            "被举报消息格式无效，无法处理。",
            target_message_id=str(row.get("message_id") or ""),
            note=type(exc).__name__[:120],
        )
    if not target.sender_ref or not target.group_ref:
        return None, outcome(
            "target_not_reportable", "skipped", "report_target_incomplete",
            "被举报消息信息不完整，无法处理。",
            target_message_id=target.message_id,
        )
    return ReportTarget(envelope=target, payload=payload), None


__all__ = [
    "ReportTarget",
    "decode_stored",
    "platform_for_report",
    "report_policy",
    "resolve_report_target",
]

