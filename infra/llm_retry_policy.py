"""**兼容层** —— 实现已搬进 :mod:`core.llm_retry_policy`（core 不许 import infra）。

为什么保留：:mod:`infra.llm_outage` 与既有测试按旧路径导入；这里只做显式再导出。"""

from __future__ import annotations

from core.llm_retry_policy import (  # noqa: F401  (再导出：实现已搬进 core/)
    BACKOFF_MAX_COUNT,
    BACKOFF_MAX_STEP,
    BACKOFF_MIN_COUNT,
    DEFAULT_BACKOFF_STEPS,
    DEFAULT_BACKOFF_TEXT,
    DEFAULT_GATE_COOLDOWN_SECONDS,
    DEFAULT_GATE_FAILURES,
    DEFAULT_GATE_MAX_COOLDOWN_SECONDS,
    DEFAULT_NETWORK_DEADLINE_SECONDS,
    backoff_ladder,
    gate_cooldown_seconds,
    gate_failures,
    gate_max_cooldown_seconds,
    is_network_exception,
    network_deadline_seconds,
    parse_backoff,
)

__all__ = [
    "BACKOFF_MAX_COUNT",
    "BACKOFF_MAX_STEP",
    "BACKOFF_MIN_COUNT",
    "DEFAULT_BACKOFF_STEPS",
    "DEFAULT_BACKOFF_TEXT",
    "DEFAULT_GATE_COOLDOWN_SECONDS",
    "DEFAULT_GATE_FAILURES",
    "DEFAULT_GATE_MAX_COOLDOWN_SECONDS",
    "DEFAULT_NETWORK_DEADLINE_SECONDS",
    "backoff_ladder",
    "gate_cooldown_seconds",
    "gate_failures",
    "gate_max_cooldown_seconds",
    "is_network_exception",
    "network_deadline_seconds",
    "parse_backoff",
]
