"""规则的基类与公共工具。

规则是**无状态**的：不在实例上保存任何与某条消息相关的数据。
配置通过 :class:`core.models.RuleContext` 传入，因此同一个规则实例可以被
任意多条消息并发复用，也让单元测试可以脱离插件生命周期直接构造。
"""

from __future__ import annotations

import time
from dataclasses import replace
from typing import Any, Mapping, Sequence

from ..models import MessageEnvelope, RuleContext, RuleResult, Verdict


class BaseRule:
    """规则基类。子类只需覆写 :meth:`evaluate`。

    子类可以（也应该）声明：

    * ``name``：规则唯一名
    * ``enabled_path``：启用开关的配置路径（``None`` = 常开）
    * ``default_enabled``：配置缺失时的默认状态
    """

    name: str = ""
    enabled_path: str | None = None
    default_enabled: bool = True

    #: 命中时的默认严重度（0–10）。子类可覆写，也可由配置覆盖。
    default_severity: int = 5

    async def evaluate(self, envelope: MessageEnvelope, ctx: RuleContext) -> RuleResult:
        raise NotImplementedError

    # -- 供子类使用的工具 ---------------------------------------------------

    @staticmethod
    def severity_of(ctx: RuleContext, path: str, fallback: int) -> int:
        """读取「本通道命中时的严重度」配置，带钳制。"""
        settings = getattr(ctx, "settings", None)
        if settings is None:
            return int(fallback)
        return settings.get_int(path, fallback, minimum=0, maximum=10)

    @staticmethod
    def list_config(ctx: RuleContext, path: str, default: Sequence[str] = ()) -> list[str]:
        """读取词表类配置。"""
        settings = getattr(ctx, "settings", None)
        if settings is None:
            return [str(x) for x in default]
        return settings.get_lines(path, default)

    @staticmethod
    def timed(result: RuleResult, started: float) -> RuleResult:
        """把耗时补进结果里（用于诊断"为什么这条消息审了 3 秒"）。

        ``RuleResult`` 是 frozen dataclass，因此用 ``replace`` 派生新对象，
        而不是就地改写 —— 就地改写会让结果在并发协程之间被悄悄串改。
        """
        elapsed = int(max(0.0, (time.monotonic() - started) * 1000))
        return replace(result, elapsed_ms=elapsed)


def empty_pass(rule: str) -> RuleResult:
    """规则未命中时的标准返回。"""
    return RuleResult(rule=rule, verdict=Verdict.PASS)


def undecided(rule: str, reason: str) -> RuleResult:
    """规则无法给出结论时的标准返回（未配置 / 超时 / 输出非法）。"""
    return RuleResult(rule=rule, verdict=Verdict.UNDECIDED, reason=reason[:256])


def audit_text_of(envelope: MessageEnvelope, ctx: RuleContext) -> str:
    """取**送审文本**。

    优先使用采集阶段合成的版本（正文 + 卡片摘要 + 卡片字段 + 引用内容 +
    附件文本），取不到时回退到消息正文。

    规则一律通过这个函数取文本，而不是直接读 ``envelope.text`` ——
    否则"卡片 / 引用 / 语音转写"这些内容会永远进不了判定，
    表现为「配了卡片审查但没用」。
    """
    materials = getattr(ctx, "materials", None)
    if isinstance(materials, Mapping):
        value = materials.get("audit_text")
        if isinstance(value, str) and value.strip():
            return value
    return envelope.text


def coerce_any(value: Any) -> Any:  # pragma: no cover - 预留扩展点
    return value
