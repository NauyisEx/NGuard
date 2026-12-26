"""按被引用正文/图片文件名回查本地消息的共享实现。"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from core.collect_quote import normalize_own_text_for_compare, own_text_match_keys
from core.log import get_logger

_log = get_logger()

DEFAULT_LOOKUP_WINDOW_HOURS = 72
DEFAULT_LOOKUP_MAX_MESSAGES = 1000

LOOKUP_STABILITY_REASON = (
    "QQ 开放平台不提供按消息 ID 拉取原消息的接口，引用事件里的引用令牌也不保证"
    "与原消息落盘标识相同。N-Guard 只能查本地原始留痕，未命中时再按被引用正文"
    "或图片文件名在配置的时间与消息数量范围内精确回查。机器人当时未收到、留痕"
    "关闭或记录被清理、超出反查范围、相同内容存在多条、图片引用没有文件名时，"
    "都可能找不到或无法确认目标，因此不能保证每次成功。无法确认时命令不会猜测"
    "目标，可能跳过或要求进一步确认。"
)


def lookup_limits(ctx: Any) -> tuple[int, int]:
    """读取用户配置的反查时间窗口与最多检查消息数，带安全下限。"""
    settings = getattr(ctx, "settings", None)
    if settings is None:
        return DEFAULT_LOOKUP_WINDOW_HOURS, DEFAULT_LOOKUP_MAX_MESSAGES
    try:
        hours = int(settings.get_int(
            keys.ADV_QUOTE_LOOKUP_WINDOW_HOURS,
            DEFAULT_LOOKUP_WINDOW_HOURS,
            minimum=1,
        ))
    except Exception:
        hours = DEFAULT_LOOKUP_WINDOW_HOURS
    try:
        messages = int(settings.get_int(
            keys.ADV_QUOTE_LOOKUP_MAX_MESSAGES,
            DEFAULT_LOOKUP_MAX_MESSAGES,
            minimum=50,
        ))
    except Exception:
        messages = DEFAULT_LOOKUP_MAX_MESSAGES
    return max(1, hours), max(50, messages)


async def lookup_candidates_by_content(
    ctx: Any,
    store: Any,
    group: str,
    text: str,
    *,
    include_recalled: bool = False,
    scope: str = "消息",
) -> tuple[list[Mapping[str, Any]], bool]:
    """按引用正文/图片文件名找候选，返回 ``(精确匹配列表, 是否达到扫描上限)``。"""
    keys_of_text = set(own_text_match_keys(text))
    if not keys_of_text:
        return [], False
    lines = [
        line.strip()
        for line in normalize_own_text_for_compare(text).splitlines()
        if line.strip()
    ]
    coarse = max(lines, key=len) if lines else ""
    if not coarse:
        return [], False
    envelope = getattr(ctx, "envelope", None)
    until = float(
        getattr(envelope, "timestamp", 0.0) or 0.0
    ) or float(getattr(ctx, "now", 0.0) or 0.0)
    hours, max_messages = lookup_limits(ctx)
    since = max(0.0, until - hours * 3600.0)

    finder = getattr(store, "find_quoted_message_candidates", None)
    if callable(finder):
        try:
            result = await finder(
                group_ref=group,
                text=coarse,
                since=since,
                until=until,
                limit=max_messages,
                include_recalled=bool(include_recalled),
            )
        except Exception as exc:
            _log.warning("[N-Guard] %s按正文反查失败（%s）", scope, type(exc).__name__)
            return [], False
        if not isinstance(result, Mapping):
            return [], False
        rows = result.get("rows") if isinstance(result.get("rows"), list) else []
        truncated = bool(result.get("truncated"))
    else:
        # 兼容旧存储替身：沿用旧的内容反查接口，仍受配置数量上限约束。
        old_finder = getattr(store, "find_quoted_message_by_content", None)
        if not callable(old_finder):
            return [], False
        try:
            try:
                rows = await old_finder(
                    group_ref=group, text=coarse, not_after=until,
                    include_recalled=bool(include_recalled),
                )
            except TypeError:
                rows = await old_finder(group_ref=group, text=coarse, not_after=until)
        except Exception as exc:
            _log.warning("[N-Guard] %s按正文反查失败（%s）", scope, type(exc).__name__)
            return [], False
        raw_rows = list(rows or ())
        legacy_limit = int(getattr(store, "CONTENT_LOOKUP_LIMIT", 0) or 0)
        truncated = len(raw_rows) >= max_messages or bool(
            legacy_limit and len(raw_rows) >= legacy_limit
        )
        rows = raw_rows[:max_messages]

    matched: list[Mapping[str, Any]] = []
    for row in rows or ():
        if not isinstance(row, Mapping):
            continue
        row_keys = set(own_text_match_keys(row.get("rendered")))
        if keys_of_text & row_keys:
            matched.append(row)
    if truncated:
        _log.info(
            "[N-Guard] %s按正文反查达到配置上限（%d 条 / %d 小时），结果可能不完整",
            scope, max_messages, hours,
        )
    return matched, truncated


__all__ = [
    "DEFAULT_LOOKUP_MAX_MESSAGES",
    "DEFAULT_LOOKUP_WINDOW_HOURS",
    "LOOKUP_STABILITY_REASON",
    "lookup_candidates_by_content",
    "lookup_limits",
]
