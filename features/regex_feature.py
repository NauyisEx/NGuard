"""自定义正则规则服务。"""

from __future__ import annotations

from core.features import FeatureContext, FeatureSpec
from infra.regex_runtime import RegexRuleMatcher


def provide(ctx: FeatureContext) -> None:
    ctx.provide("regex_rules", lambda services: RegexRuleMatcher(services.get("store")))


def install(ctx: FeatureContext) -> None:
    # 配置与页面读写即时清缓存；匹配阶段由 wordlist feature 调用本服务。
    return None


REGEX_FEATURE = FeatureSpec(
    name="regex_rules",
    provide=provide,
    install=install,
    description="自定义正则：校验、编译缓存、限时匹配与规则组服务",
)

__all__ = ["REGEX_FEATURE", "install", "provide"]
