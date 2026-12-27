"""规则包。"""

from __future__ import annotations

from ..registry import RuleRegistry
from .llm import LlmRule

__all__ = ["LlmRule", "build_default_registry", "default_rules"]


def default_rules() -> tuple[object, ...]:
    # 自定义正则已迁入独立规则组，不再作为全局核心规则运行。
    return (LlmRule(),)


def build_default_registry() -> RuleRegistry:
    registry = RuleRegistry()
    for rule in default_rules():
        registry.register(rule)
    return registry
