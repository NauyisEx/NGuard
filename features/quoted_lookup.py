from __future__ import annotations

from typing import Any, Mapping, Sequence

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


def _query_parts(text: Any) -> tuple[str, set[str]] | None:
    """一个定位串拆成 ``(存储粗筛串, 精确匹配键集合)``。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    match_keys = set(own_text_match_keys(raw))
    if not match_keys:
        return None
    lines = [
        line.strip()
        for line in normalize_own_text_for_compare(raw).splitlines()
        if line.strip()
    ]
    coarse = max(lines, key=len) if lines else ""
    if not coarse:
        return None
    return coarse, match_keys


def _row_identity(row: Mapping[str, Any]) -> tuple[str, Any]:
    row_id = row.get("row_id")
    if isinstance(row_id, int) and not isinstance(row_id, bool) and row_id > 0:
        return "id", row_id
    return "obj", id(row)


async def lookup_candidates_by_content(
    ctx: Any,
    store: Any,
    group: str,
    text: str,
    *,
    extra_texts: Sequence[str] = (),
    include_recalled: bool = False,
    scope: str = "消息",
) -> tuple[list[Mapping[str, Any]], bool]:
    """按引用正文及直接附件文件名找精确候选。

    多个定位串都来自同一次引用元素（例如动画表情的表情码 + 图片文件名）。
    每个串都在同一时间/数量有界窗口内粗筛，最后统一按整条消息精确过滤并去重；
    返回 ``(候选列表, 是否达到扫描上限)``。
    """
    queries: list[str] = []
    all_keys: set[str] = set()
    for source in (text, *tuple(extra_texts or ())):
        parts = _query_parts(source)
        if parts is None:
            continue
        coarse, match_keys = parts
        all_keys.update(match_keys)
        if coarse not in queries:
            queries.append(coarse)
    if not queries or not all_keys:
        return [], False

    envelope = getattr(ctx, "envelope", None)
    until = float(
        getattr(envelope, "timestamp", 0.0) or 0.0
    ) or float(getattr(ctx, "now", 0.0) or 0.0)
    hours, max_messages = lookup_limits(ctx)
    since = max(0.0, until - hours * 3600.0)

    finder = getattr(store, "find_quoted_message_candidates", None)
    legacy_finder = getattr(store, "find_quoted_message_by_content", None)
    matched: list[Mapping[str, Any]] = []
    seen_rows: set[tuple[str, Any]] = set()
    truncated = False
    succeeded = 0

    for coarse in queries:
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
                _log.warning(
                    "[N-Guard] %s按正文反查失败（%s）", scope, type(exc).__name__
                )
                continue
            if not isinstance(result, Mapping):
                continue
            succeeded += 1
            rows = result.get("rows") if isinstance(result.get("rows"), list) else []
            truncated = truncated or bool(result.get("truncated"))
        elif callable(legacy_finder):
            try:
                try:
                    rows = await legacy_finder(
                        group_ref=group, text=coarse, not_after=until,
                        include_recalled=bool(include_recalled),
                    )
                except TypeError:
                    rows = await legacy_finder(
                        group_ref=group, text=coarse, not_after=until
                    )
            except Exception as exc:
                _log.warning(
                    "[N-Guard] %s按正文反查失败（%s）", scope, type(exc).__name__
                )
                continue
            succeeded += 1
            raw_rows = list(rows or ())
            legacy_limit = int(getattr(store, "CONTENT_LOOKUP_LIMIT", 0) or 0)
            truncated = truncated or len(raw_rows) >= max_messages or bool(
                legacy_limit and len(raw_rows) >= legacy_limit
            )
            rows = raw_rows[:max_messages]
        else:
            return [], False

        for row in rows or ():
            if not isinstance(row, Mapping):
                continue
            row_keys = set(own_text_match_keys(row.get("rendered")))
            if not (all_keys & row_keys):
                continue
            identity = _row_identity(row)
            if identity in seen_rows:
                continue
            seen_rows.add(identity)
            matched.append(row)

    if not succeeded:
        return [], False
    if truncated:
        _log.info(
            "[N-Guard] %s按正文/文件名反查达到配置上限（%d 条 / %d 小时），结果可能不完整",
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
