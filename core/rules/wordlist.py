"""文字和 OCR 命中共用同一条规则。

每次命中都产出本地违规，保留表名和严重度。决策阶段统一合并各表的动作。

★ 本规则**不读** ``enabled_path`` / ``rule_flags``：本项目已查明 ``enabled_path``
全仓无读取点（是个"看着有意义的死字段"）。闸门是**该群有没有生效词表** ——
由匹配阶段决定要不要写 ``wl_hits``；没有生效表时这里自然拿到空元组、返回 PASS。
"""

from __future__ import annotations

from typing import Any, Mapping

from ..models import MessageEnvelope, RuleContext, RuleResult
from ..rule_names import RULE_WORDLIST
from .base import BaseRule, empty_pass


def _wl_hits_of(ctx: RuleContext) -> tuple[Mapping[str, Any], ...]:
    """从采集材料里取"命中的词表"（设计 §13.1）。取不到/形状不对返回空元组。"""
    materials = getattr(ctx, "materials", None)
    if not isinstance(materials, Mapping):
        return ()
    raw = materials.get("wl_hits")
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(item for item in raw if isinstance(item, Mapping))


def _severity_of(item: Mapping[str, Any]) -> int:
    try:
        return int(item.get("severity") or 0)
    except (TypeError, ValueError):
        return 0


def _first_hit(item: Mapping[str, Any]) -> str:
    hits = item.get("hits")
    if isinstance(hits, (list, tuple)) and hits:
        return str(hits[0])
    return ""


class WordListRule(BaseRule):
    """命中任意一份词表 ⇒ **判违规**（严重度 = 命中表里的最大值）。

    "是哪份表"必须能从结论里看出来（``category`` 带表名）——否则事后只看到
    一条普通违规，查不出"因为哪份表"。
    """

    name = RULE_WORDLIST
    enabled_path = None
    default_enabled = True

    async def evaluate(self, envelope: MessageEnvelope, ctx: RuleContext) -> RuleResult:
        items = _wl_hits_of(ctx)
        if not items:
            return empty_pass(self.name)
        # 取**最严重**的那份表（并列时取 list_id 最小者，与 §13.1 的排序一致）；
        # 它决定 category / reason（"因为哪份表"），severity 仍是命中表里的最大值。
        top = max(
            items,
            key=lambda item: (_severity_of(item), -int(item.get("list_id") or 0)),
        )
        severity = max(_severity_of(item) for item in items)
        name = str(top.get("name") or "")
        word = _first_hit(top)
        return RuleResult.violation(
            self.name,
            severity=severity,
            category=f"命中词表「{name}」",
            reason=f"命中词表「{name}」：{word}",
        )


__all__ = ["WordListRule"]
