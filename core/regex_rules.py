"""自定义正则的校验、编译与限时匹配。

生产环境使用 ``regex`` 库的单次匹配超时能力。缺少该依赖时保留标准库
``re`` 作为兼容回退，同时如实暴露 ``HAS_HARD_TIMEOUT``，避免把没有硬超时
的实现伪装成安全模式。
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any, Pattern, Sequence

try:  # pragma: no cover - 由部署环境决定
    import regex as _backend  # type: ignore[import-not-found]
    HAS_HARD_TIMEOUT = True
    ENGINE_NAME = "regex"
except ModuleNotFoundError:  # pragma: no cover - 回退路径按可用性测试
    import re as _backend  # type: ignore[no-redef]
    HAS_HARD_TIMEOUT = False
    ENGINE_NAME = "re"

MAX_PATTERN_LEN = 512
MAX_RULES_PER_LIST = 500
PATTERN_TIMEOUT_MS = 50
MESSAGE_BUDGET_MS = 200


class RegexPatternError(ValueError):
    """用户提供的正则表达式不可保存。"""


@dataclass
class RegexBudget:
    """一条消息内所有正则匹配共享的时间预算。"""

    limit_ms: int = MESSAGE_BUDGET_MS
    remaining_ms: float = float(MESSAGE_BUDGET_MS)

    def consume(self, elapsed_ms: float) -> None:
        self.remaining_ms = max(0.0, self.remaining_ms - max(0.0, float(elapsed_ms)))

    @property
    def exhausted(self) -> bool:
        return self.remaining_ms <= 0.0


@dataclass(frozen=True)
class RegexSearchResult:
    matched: bool
    timed_out: bool = False
    error: str = ""
    elapsed_ms: float = 0.0


def validate_pattern(pattern: Any) -> tuple[bool, str]:
    """校验一条待保存正则；返回 ``(是否有效, 错误说明)``。"""
    try:
        compile_pattern(pattern)
    except RegexPatternError as exc:
        return False, str(exc)
    return True, ""


def compile_pattern(pattern: Any) -> Pattern[str]:
    """按原样编译正则。首尾空格属于表达式的一部分，绝不 trim。"""
    if not isinstance(pattern, str):
        raise RegexPatternError("正则表达式必须是文本")
    if not pattern:
        raise RegexPatternError("正则表达式不能为空")
    if "\n" in pattern or "\r" in pattern:
        raise RegexPatternError("每条正则必须保持单行，请使用 \\n 表示换行")
    if not pattern.strip():
        raise RegexPatternError("正则表达式不能只包含空白")
    if len(pattern) > MAX_PATTERN_LEN:
        raise RegexPatternError(
            f"正则表达式过长，当前 {len(pattern)} 字符，上限 {MAX_PATTERN_LEN}"
        )
    try:
        return _backend.compile(pattern)
    except Exception as exc:  # re.error / regex.error
        message = str(exc) or type(exc).__name__
        raise RegexPatternError(f"正则编译失败：{message}") from exc


def search_pattern(
    compiled: Pattern[str],
    text: str,
    *,
    timeout_ms: float = PATTERN_TIMEOUT_MS,
) -> RegexSearchResult:
    """执行一次任意位置搜索，并捕获超时或运行异常。"""
    started = time.monotonic()
    try:
        if HAS_HARD_TIMEOUT:
            match = compiled.search(  # type: ignore[call-arg]
                text, timeout=max(0.001, float(timeout_ms) / 1000.0)
            )
        else:
            match = compiled.search(text)
        return RegexSearchResult(
            matched=match is not None,
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )
    except TimeoutError:
        return RegexSearchResult(
            matched=False,
            timed_out=True,
            error="正则匹配超时",
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )
    except Exception as exc:
        return RegexSearchResult(
            matched=False,
            error=f"{type(exc).__name__}: {exc}",
            elapsed_ms=(time.monotonic() - started) * 1000.0,
        )


def compile_many(patterns: Sequence[str]) -> tuple[list[tuple[str, Pattern[str]]], list[str]]:
    """编译一组规则，返回有效规则与逐条错误。保存入口仍会逐条拒绝非法规则。"""
    compiled: list[tuple[str, Pattern[str]]] = []
    errors: list[str] = []
    for index, pattern in enumerate(patterns, start=1):
        try:
            compiled.append((pattern, compile_pattern(pattern)))
        except RegexPatternError as exc:
            errors.append(f"第 {index} 条：{exc}")
    return compiled, errors


__all__ = [
    "ENGINE_NAME",
    "HAS_HARD_TIMEOUT",
    "MAX_PATTERN_LEN",
    "MAX_RULES_PER_LIST",
    "MESSAGE_BUDGET_MS",
    "PATTERN_TIMEOUT_MS",
    "RegexBudget",
    "RegexPatternError",
    "RegexSearchResult",
    "compile_many",
    "compile_pattern",
    "search_pattern",
    "validate_pattern",
]
