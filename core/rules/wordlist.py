"""词表规则 —— **一条通用规则**（新词表系统，v0.64.0）。

收敛说明（唯一依据：``deliverables/词表系统设计-v0.64.0-2026-10-13.md`` §13.2）
--------------------------------------------------------------------------
旧的 ``BlacklistWordRule`` / ``SensitiveWordRule`` / ``DangerWordRule`` 是
"三种固定 kind、三种处置"的写法。新模型里**每份词表是实体**：

* "是哪份表命中、它勾了什么后果（撤回/通知/禁言/告知大模型）、是否强制"
  —— 全部由 ``materials["wl_hits"]`` 携带（设计 §13.1）；
* "敏感词只出信号"不再是一条特殊规则，而是"**勾了告知大模型、没勾处置动作**"
  的那份表的自然表达。

于是这里只剩一条规则：命中任意一份词表 ⇒ 产出**普通违规**（严重度取命中表里的
最大值、如实不篡改）；"强制 / 不强制 / 动作并集 / 禁言取最大 / 短路"这些**决策**
由 WS-3b 在决策层做（设计 §13.3/§13.4）。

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
