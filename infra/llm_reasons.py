"""**兼容层** —— 实现已搬进 :mod:`core.llm_reasons`（core 不许 import infra）。

为什么保留：既有的 infra / features / tests 仍按旧路径导入；这里只做显式再导出，
不复制逻辑（同一份实现只有一个出处）。"""

from __future__ import annotations

from core.llm_reasons import (  # noqa: F401  (再导出：实现已搬进 core/)
    DETAIL_LOG_LIMIT,
    FAILURE_REASONS,
    REASON_BUSY,
    REASON_CONTENT_FILTER,
    REASON_EMPTY,
    REASON_ERROR,
    REASON_LABELS,
    REASON_NEXT_STEPS,
    REASON_NETWORK_DOWN,
    REASON_NOT_CONFIGURED,
    REASON_OK,
    REASON_RATE_LIMITED,
    REASON_TIMEOUT,
    TRIP_REASONS,
    clip_detail,
    describe_reason,
    is_content_filter,
    is_rate_limited,
    retry_after_of,
)

__all__ = [
    "DETAIL_LOG_LIMIT",
    "FAILURE_REASONS",
    "REASON_BUSY",
    "REASON_CONTENT_FILTER",
    "REASON_EMPTY",
    "REASON_ERROR",
    "REASON_LABELS",
    "REASON_NEXT_STEPS",
    "REASON_NETWORK_DOWN",
    "REASON_NOT_CONFIGURED",
    "REASON_OK",
    "REASON_RATE_LIMITED",
    "REASON_TIMEOUT",
    "TRIP_REASONS",
    "clip_detail",
    "describe_reason",
    "is_content_filter",
    "is_rate_limited",
    "retry_after_of",
]
