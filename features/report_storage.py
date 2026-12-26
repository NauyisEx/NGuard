"""举报判定的违规落库与累计次数读取。"""

from __future__ import annotations

from typing import Any, Mapping

from core.models import MessageEnvelope, RuleResult
from core.policy import EffectivePolicy
from core.log import get_logger

_log = get_logger()


async def record_report_violation(
    services: Mapping[str, Any],
    target: MessageEnvelope,
    result: RuleResult,
    policy: EffectivePolicy,
    *,
    timestamp: float,
) -> Mapping[str, Any]:
    store = services.get("store")
    if store is None:
        return {"stored": False, "duplicate": False, "reason": "no_store"}
    kwargs = {
        "envelope": target,
        "severity": int(getattr(result, "severity", 0) or 0),
        "category": str(getattr(result, "category", "") or "语义判定"),
        "reason": str(getattr(result, "reason", "") or "群成员举报"),
        "rule_names": (str(getattr(result, "rule", "") or "llm"),),
        "dry_run": bool(getattr(policy, "dry_run", False)),
        "timestamp": float(timestamp or 0.0),
    }
    method = getattr(store, "add_violation_once", None)
    if callable(method):
        try:
            answer = await method(**kwargs)
        except Exception:
            return {"stored": False, "duplicate": False, "reason": "error"}
        if isinstance(answer, Mapping):
            return dict(answer)
        return {"stored": bool(answer), "duplicate": False, "reason": ""}
    legacy = getattr(store, "add_violation", None)
    if not callable(legacy):
        return {"stored": False, "duplicate": False, "reason": "unsupported"}
    try:
        stored = bool(await legacy(**kwargs))
    except Exception:
        stored = False
    return {"stored": stored, "duplicate": False, "reason": "" if stored else "error"}


async def strike_count_for_report(
    services: Mapping[str, Any],
    target: MessageEnvelope,
    policy: EffectivePolicy,
    now: float,
) -> int:
    store = services.get("store")
    counter = getattr(store, "count_violations", None) if store is not None else None
    if not callable(counter):
        return 1
    window = max(1, int(getattr(policy, "punish_window_hours", 24))) * 3600.0
    try:
        prior = int(await counter(
            group_ref=target.group_ref,
            sender_ref=target.sender_ref,
            since=float(now or 0.0) - window,
        ))
    except Exception as exc:
        _log.warning("[N-Guard] 举报违规次数读取失败（%s）", type(exc).__name__)
        return 1
    return max(1, prior)


__all__ = ["record_report_violation", "strike_count_for_report"]
