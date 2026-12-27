"""系统内置规则服务。

检测实现由 core.builtin_rules 注册，本功能只装配存储适配层。
"""

from __future__ import annotations

from typing import Mapping

from core.features import FeatureContext, FeatureSpec
from infra.regex_runtime import BuiltinRuleService


def provide(ctx: FeatureContext) -> None:
    ctx.provide("builtin_rules", lambda services: BuiltinRuleService(services.get("store")))


async def _sync(services: Mapping[str, object]) -> None:
    store = services.get("store")
    ensure = getattr(store, "ensure_builtin_rule_configs", None)
    if callable(ensure):
        await ensure()


def install(ctx: FeatureContext) -> None:
    ctx.on_startup("builtin_rules_sync", _sync)


BUILTIN_RULES_FEATURE = FeatureSpec(
    name="builtin_rules",
    provide=provide,
    install=install,
    description="系统内置规则：代码注册表与用户配置服务",
)

__all__ = ["BUILTIN_RULES_FEATURE", "install", "provide"]
