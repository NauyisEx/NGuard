"""正则规则。

用于表达关键词表达不了的形态：手机号、银行卡号样式、重复刷屏模板、
特定编号格式等。

**安全注意**：Python 的 ``re`` 模块**没有匹配超时**，一条恶意构造的正则
可以造成灾难性回溯（ReDoS）把事件循环卡死。因此本规则做了三重防护：

1. 正则模式有长度上限；
2. 待匹配文本已在校验层被截断（``advanced.limits.max_text_chars``）；
3. 单条模式编译失败**只跳过该条并计数**，不影响其它模式与其它规则。

第 3 点尤其重要 —— 运营在面板上手写正则，打错一个括号是常态，
不能因此让整个插件失效。
"""

from __future__ import annotations

import re
from typing import Pattern

from .. import keys
from ..models import MessageEnvelope, RuleContext, RuleResult
from .base import BaseRule, audit_text_of, empty_pass

#: 单条正则的最大长度。过长的模式几乎一定是误粘贴。
MAX_PATTERN_LEN = 512

DEFAULT_SEVERITY = 6


class RegexRule(BaseRule):
    """按配置的正则模式列表匹配文本。"""

    name = "regex"
    enabled_path = keys.ADV_RULES_REGEX_ENABLED
    default_enabled = False
    default_severity = DEFAULT_SEVERITY

    async def evaluate(self, envelope: MessageEnvelope, ctx: RuleContext) -> RuleResult:
        subject = audit_text_of(envelope, ctx)
        if not subject:
            return empty_pass(self.name)

        patterns = self.list_config(ctx, keys.ADV_RULES_REGEX_PATTERNS, ())
        if not patterns:
            return empty_pass(self.name)

        severity = self.severity_of(ctx, keys.ADV_SEVERITY_REGEX, DEFAULT_SEVERITY)

        for raw in patterns:
            compiled = compile_pattern(raw)
            if compiled is None:
                # 编译失败：跳过该条。装配层会在启动时把非法模式汇总告警，
                # 这里不重复刷日志。
                continue
            try:
                match = compiled.search(subject)
            except Exception:
                continue
            if match:
                return RuleResult.violation(
                    self.name,
                    severity=severity,
                    category="正则命中",
                    reason=f"命中正则：{raw[:64]}",
                )
        return empty_pass(self.name)


def compile_pattern(raw: str) -> Pattern[str] | None:
    """编译一条正则；非法或过长时返回 ``None``（不抛异常）。"""
    if not isinstance(raw, str):
        return None
    pattern = raw.strip()
    if not pattern or len(pattern) > MAX_PATTERN_LEN:
        return None
    try:
        return re.compile(pattern)
    except re.error:
        return None


def invalid_patterns(patterns: object) -> list[str]:
    """筛出无法编译的模式（供启动自检告警使用）。"""
    if not isinstance(patterns, (list, tuple)):
        return []
    bad: list[str] = []
    for raw in patterns:
        if not isinstance(raw, str):
            bad.append(repr(raw))
            continue
        if compile_pattern(raw) is None:
            bad.append(raw)
    return bad
