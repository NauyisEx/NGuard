"""举报目标的引用标识与正文回查。

def 这里的查询属于处置前的目标确认：有界、可重试、歧义必须拒绝。
引用事件的平台令牌可能与原消息自己落盘的令牌不同，因此标识未命中时，
按被引用正文或图片文件名在用户配置的时间与消息数量范围内精确反查。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping, Sequence

from core import keys
from core.collect_quote import quote_ref_fingerprint
from core.log import get_logger
from features.quoted_lookup import lookup_candidates_by_content
from features.report_types import ReportOutcome, outcome

_log = get_logger()

REPORT_LOOKUP_RETRIES = 5
REPORT_LOOKUP_RETRY_DELAY = 0.15


def _dedupe_candidates(
    rows: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """同一消息因重投/补落有多行时按消息标识合并，优先保留未撤回行。"""
    ordered: list[Mapping[str, Any]] = []
    positions: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        message_id = str(row.get("message_id") or "").strip()
        key = ("m:" + message_id) if message_id else ("r:" + str(row.get("row_id") or ""))
        position = positions.get(key)
        if position is None:
            positions[key] = len(ordered)
            ordered.append(row)
            continue
        if float(ordered[position].get("recalled_at") or 0.0) > 0 and float(
            row.get("recalled_at") or 0.0
        ) <= 0:
            ordered[position] = row
    return ordered


def _classify_content_matches(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[Mapping[str, Any] | None, ReportOutcome | None]:
    """把正文精确匹配分成可举报、不可举报、已撤回或歧义。"""
    active = [
        row for row in rows
        if str(row.get("direction") or "in") == "in"
        and float(row.get("recalled_at") or 0.0) <= 0
    ]
    outbound = [
        row for row in rows
        if str(row.get("direction") or "in") != "in"
        and float(row.get("recalled_at") or 0.0) <= 0
    ]
    recalled = [
        row for row in rows
        if str(row.get("direction") or "in") == "in"
        and float(row.get("recalled_at") or 0.0) > 0
    ]
    if len(active) == 1 and not outbound and not recalled:
        return active[0], None
    if len(rows) > 1:
        return None, outcome(
            "target_ambiguous", "skipped", "report_target_ambiguous",
            "找到多条相同内容的消息，无法确认，本次未处理。",
        )
    if len(outbound) == 1:
        return None, outcome(
            "target_not_reportable", "skipped", "report_target_outbound",
            "不能举报机器人发送的消息。",
            target_message_id=str(outbound[0].get("message_id") or ""),
        )
    if len(recalled) == 1:
        return None, outcome(
            "already_recalled", "skipped", "report_target_already_recalled",
            "该消息已经撤回。",
            target_message_id=str(recalled[0].get("message_id") or ""),
        )
    return None, None


async def find_report_target(
    ctx: Any,
    store: Any,
    finder: Any,
    *,
    group: str,
    quote_ref: str,
    quoted_text: str,
) -> tuple[Mapping[str, Any] | None, ReportOutcome | None, str]:
    """先按平台标识查；查不到时在配置范围内按正文或文件名精确回查。

    QQ 对同一条消息给出的引用令牌可能不同于原消息落盘的令牌，因此标识未命中
    并不等于消息不存在。消息刚到达时还可能仍在异步落盘，所以无结果时做有限
    次数重查。扫描达到配置上限时无法确认是否还有同内容旧消息，一律拒绝猜测。
    """
    truncated_seen = False
    for attempt in range(REPORT_LOOKUP_RETRIES):
        if quote_ref and callable(finder):
            try:
                found = await finder(group_ref=group, quote_ref=quote_ref)
            except Exception as exc:
                _log.warning("[N-Guard] 查询举报目标失败（%s）", type(exc).__name__)
                return None, outcome(
                    "target_unavailable", "failed", "report_lookup_failed",
                    "查询被举报消息失败，本次未处理。",
                ), ""
            if isinstance(found, Mapping):
                return found, None, "quote_ref"

        if quoted_text:
            candidates, truncated = await lookup_candidates_by_content(
                ctx, store, group, quoted_text,
                include_recalled=True, scope="群成员举报",
            )
            truncated_seen = truncated_seen or truncated
            unique = _dedupe_candidates(candidates)
            if unique and truncated:
                return None, outcome(
                    "lookup_window_exhausted", "skipped",
                    "report_lookup_window_exhausted",
                    "反查范围达到上限，无法确认唯一消息，本次未处理。",
                ), ""
            if unique:
                selected, failure = _classify_content_matches(unique)
                if selected is not None:
                    _log.info(
                        "[N-Guard] 举报引用标识未直接命中（指纹=%s），已按正文唯一匹配",
                        quote_ref_fingerprint(quote_ref),
                    )
                    return selected, None, "content"
                if failure is not None:
                    return None, failure, ""

        if attempt + 1 < REPORT_LOOKUP_RETRIES:
            await asyncio.sleep(REPORT_LOOKUP_RETRY_DELAY)

    if truncated_seen:
        return None, outcome(
            "lookup_window_exhausted", "skipped", "report_lookup_window_exhausted",
            "在配置的反查范围内未找到被举报消息。",
        ), ""

    settings = getattr(ctx, "settings", None)
    archive_enabled = True
    if settings is not None:
        try:
            archive_enabled = bool(settings.get_bool(keys.RAW_ARCHIVE_ENABLE, True))
        except Exception:
            archive_enabled = True
    if not archive_enabled:
        return None, outcome(
            "archive_disabled", "skipped", "report_archive_disabled",
            "未开启「原始消息留痕」，无法查找被举报消息。",
        ), ""
    return None, outcome(
        "target_not_found", "skipped", "report_target_not_found",
        "未找到被举报消息的记录，本次未处理。",
    ), ""


__all__ = [
    "REPORT_LOOKUP_RETRIES",
    "REPORT_LOOKUP_RETRY_DELAY",
    "find_report_target",
]
