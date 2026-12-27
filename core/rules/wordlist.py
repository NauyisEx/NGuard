"""本地文字命中共用一条规则。

关键词、自定义正则和系统内置规则都在匹配阶段产出统一命中项，本规则只负责
把命中转换成违规结论。最终动作仍由决策阶段统一合并。
"""

from __future__ import annotations

from typing import Any, Mapping

from ..models import MessageEnvelope, RuleContext, RuleResult
from ..rule_names import RULE_WORDLIST
from ..wordlist_detectors import DETECTOR_KEYWORD, detector_type_of
from .base import BaseRule, empty_pass


def _wl_hits_of(ctx: RuleContext) -> tuple[Mapping[str, Any], ...]:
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


def _category_prefix(item: Mapping[str, Any]) -> str:
    hit_type = str(item.get("hit_type") or "").strip()
    if hit_type == "regex":
        return "命中自定义正则"
    if hit_type == "builtin":
        return "命中系统内置规则"
    return "命中词表"


class WordListRule(BaseRule):
    """任意本地文字规则命中即违规，严重度取所有命中项的最大值。"""

    name = RULE_WORDLIST
    enabled_path = None
    default_enabled = True

    async def evaluate(self, envelope: MessageEnvelope, ctx: RuleContext) -> RuleResult:
        items = _wl_hits_of(ctx)
        if not items:
            return empty_pass(self.name)
        top = max(
            items,
            key=lambda item: (_severity_of(item), -int(item.get("list_id") or 0)),
        )
        severity = max(_severity_of(item) for item in items)
        name = str(top.get("name") or "")
        detector = detector_type_of(top)
        word = "" if detector != DETECTOR_KEYWORD else _first_hit(top)
        suffix = f"：{word}" if word else ""
        prefix = _category_prefix(top)
        return RuleResult.violation(
            self.name,
            severity=severity,
            category=f"{prefix}「{name}」",
            reason=f"{prefix}「{name}」{suffix}",
        )


__all__ = ["WordListRule"]
