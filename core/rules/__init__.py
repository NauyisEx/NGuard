"""规则包。

新增一种审核规则只需三步：

1. 在本目录下新建 ``xxx.py``，实现 :class:`core.rules.base.BaseRule` 的子类；
2. 在下面的 :func:`build_default_registry` 里加一行注册；
3. 在 ``features/settings_schema.json`` 里补上它的开关与参数。

**核心代码一行都不用改** —— 这是本项目的扩展性契约。

注册顺序即评估顺序。刻意把廉价规则（正则）排在前面，
把唯一需要网络的 LLM 规则排在最后。
"""

from __future__ import annotations

from ..registry import RuleRegistry
from .llm import LlmRule
from .regex import RegexRule

__all__ = [
    "LlmRule",
    "RegexRule",
    "build_default_registry",
    "default_rules",
]


def default_rules() -> tuple[object, ...]:
    """返回内置规则实例（顺序即评估顺序）。

    刻意把廉价规则（正则）排在前面，把唯一需要网络的
    LLM 规则排在最后。
    """
    return (
        RegexRule(),     # 零成本
        LlmRule(),       # 唯一需要网络，放最后
    )


def build_default_registry() -> RuleRegistry:
    """构造内置规则注册表。

    Raises:
        ValueError: 规则名重复（装配阶段立刻暴露，避免出现"幽灵规则"）。
    """
    registry = RuleRegistry()
    for rule in default_rules():
        registry.register(rule)
    return registry
