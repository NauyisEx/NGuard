"""群成员举报的强制语义判定与按群策略处置。"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping, Sequence

from core.context import ReviewContext
from core.decision import decide
from core.ducktype import is_rule_result
from core.models import MessageEnvelope, RuleContext, RuleResult, Verdict
from core.policy import EffectivePolicy
from core.log import get_logger
from core.rule_names import RULE_LLM
from core import stage_budgets
from core.stages import StagePipeline
from core.stages_builtin import decision_config_from_policy
from features.report_source import (
    ReportTarget,
    platform_for_report,
    report_policy,
    resolve_report_target,
)
from features.report_storage import record_report_violation, strike_count_for_report
from features.report_types import ReportOutcome, outcome

_log = get_logger()
REPORT_PREP_STAGES = ("collect", "image_hash", "vision_prepare")


class ReportReviewer:
    """执行一次举报的完整判定与处置。"""

    def __init__(
        self,
        *,
        services: Mapping[str, Any],
        stages: Sequence[Any],
        rules: Any,
    ) -> None:
        self._services = services
        self._stages = {
            str(getattr(stage, "name", "") or ""): stage
            for stage in stages
            if str(getattr(stage, "name", "") or "")
        }
        self._rules = rules

    async def run(self, ctx: Any) -> ReportOutcome:
        resolved, error = await resolve_report_target(ctx, self._services)
        if error is not None:
            return error
        assert resolved is not None
        target = resolved.envelope
        policy = report_policy(ctx.policy)
        platform = platform_for_report(ctx, target, self._services)
        notifier = getattr(ctx, "notifier", None) or self._services.get("notifier")
        review = self._review_context(
            ctx, target, policy, platform, notifier, resolved
        )
        prep = tuple(
            self._stages[name] for name in REPORT_PREP_STAGES if name in self._stages
        )
        if prep:
            review = await StagePipeline(prep, stage_timeout=10.0).run(review)

        judged, review = await self._judge(target, review, policy)
        review = await self._trace(review)
        result = judged
        verdict = getattr(result, "verdict", None)
        raw_severity = getattr(result, "severity", None)
        if (
            verdict not in (Verdict.PASS, Verdict.VIOLATION, Verdict.SUSPECT, Verdict.UNDECIDED)
            or isinstance(raw_severity, bool)
            or not isinstance(raw_severity, int)
            or not 0 <= raw_severity <= 10
        ):
            return outcome(
                "undecided", "failed", "report_judge_invalid",
                "举报审核失败，未处置。",
                target_message_id=target.message_id,
                verdict="undecided",
                note="invalid_rule_result",
            )
        label = {
            Verdict.PASS: "clean",
            Verdict.VIOLATION: "violation",
            Verdict.SUSPECT: "suspect",
            Verdict.UNDECIDED: "undecided",
        }[verdict]
        severity = raw_severity
        note = str(getattr(result, "reason", "") or "")[:160]

        if verdict is Verdict.UNDECIDED:
            return outcome(
                "undecided", "failed", "report_judge_undecided",
                "举报审核失败，未处置。",
                target_message_id=target.message_id,
                verdict=label,
                severity=severity if severity else None,
                note=note,
            )
        if verdict is Verdict.SUSPECT:
            return outcome(
                "suspect", "completed", "report_judge_suspect",
                "举报审核失败，未处置。",
                target_message_id=target.message_id,
                verdict=label,
                severity=severity if severity else None,
                note=note,
            )
        if verdict is not Verdict.VIOLATION:
            return outcome(
                "clean", "completed", "report_clean",
                "审核完成，未发现违规。",
                target_message_id=target.message_id,
                verdict="clean",
                severity=severity if severity else None,
            )

        record = await record_report_violation(
            self._services, target, result, policy, timestamp=review.now
        )
        stored = (
            bool(record.get("stored"))
            if isinstance(record, Mapping) and "stored" in record
            else None
        )
        duplicate = bool(record.get("duplicate")) if isinstance(record, Mapping) else False
        strike_count = await strike_count_for_report(
            self._services, target, policy, review.now
        )
        decision = decision_config_from_policy(review)
        decided = decide(
            (result,),
            config=decision,
            strike_count=strike_count,
            wordlist_hits=(),
        )
        review = review.evolve(
            strike_count=strike_count,
            rule_results=(result,),
            decision=decided,
        )
        if not decided.violated:
            return outcome(
                "below_threshold", "completed", "report_below_threshold",
                "审核完成，未达到处置条件。",
                target_message_id=target.message_id,
                verdict="violation",
                severity=severity,
                note="below_min_severity",
                violation_stored=stored,
                violation_duplicate=duplicate,
            )
        if not decided.actions:
            return outcome(
                "no_actions", "completed", "report_no_actions",
                "审核完成，本群未配置处置动作。",
                target_message_id=target.message_id,
                verdict="violation",
                severity=severity,
                note="no_configured_actions",
                violation_stored=stored,
                violation_duplicate=duplicate,
            )
        if policy.dry_run:
            planned = {kind.value: "skipped:dry_run" for kind in decided.actions}
            return outcome(
                "dry_run", "completed", "report_dry_run",
                "审核完成，演练模式未处置。",
                target_message_id=target.message_id,
                verdict="violation",
                severity=severity,
                actions=planned,
                note="dry_run",
                violation_stored=stored,
                violation_duplicate=duplicate,
            )

        actions = await self._act(review, decided)
        if any(value.startswith("failed:") for value in actions.values()):
            return outcome(
                "action_failed", "failed", "report_action_failed",
                "举报处理失败，处置未完成。",
                target_message_id=target.message_id,
                verdict="violation",
                severity=severity,
                actions=actions,
                violation_stored=stored,
                violation_duplicate=duplicate,
            )
        if not any(value.startswith("ok:") for value in actions.values()):
            return outcome(
                "actions_skipped", "completed", "report_actions_skipped",
                "审核完成，未执行处置。",
                target_message_id=target.message_id,
                verdict="violation",
                severity=severity,
                actions=actions,
                note="all_actions_skipped",
                violation_stored=stored,
                violation_duplicate=duplicate,
            )
        return outcome(
            "handled", "completed", "report_handled",
            "举报处理成功，已处置。",
            target_message_id=target.message_id,
            verdict="violation",
            severity=severity,
            actions=actions,
            violation_stored=stored,
            violation_duplicate=duplicate,
        )

    def _review_context(
        self,
        ctx: Any,
        target: MessageEnvelope,
        policy: EffectivePolicy,
        platform: Any,
        notifier: Any,
        resolved: ReportTarget,
    ) -> Any:
        return ReviewContext(
            envelope=target,
            policy=policy,
            settings=ctx.settings,
            now=float(ctx.now or 0.0),
            plan="report",
            materials={"text": target.text},
            extra=dict(self._services),
            raw_payload=resolved.payload if resolved.payload else None,
            platform=platform,
            notifier=notifier,
        )

    async def _judge(
        self,
        target: MessageEnvelope,
        review: Any,
        policy: EffectivePolicy,
    ) -> tuple[RuleResult, Any]:
        registry = self._rules
        getter = getattr(registry, "get", None)
        rule = getter("llm") if callable(getter) else None
        if rule is None:
            return (
                RuleResult.undecided(RULE_LLM, reason="未配置判定模型"),
                review.note("judge:llm_skipped:report_rule_missing"),
            )
        budget = stage_budgets.judge_rule_budget(
            review.settings,
            floor=8.0,
            candidates=stage_budgets.judge_candidates(policy),
        )
        extra = dict(self._services)
        extra["llm"] = self._services.get("llm")
        rule_ctx = RuleContext(
            settings=review.settings,
            policy=policy,
            now=review.now,
            group_strike_count=0,
            extra=extra,
            materials=dict(review.materials),
        )
        try:
            result = rule.evaluate(target, rule_ctx)
            if asyncio.iscoroutine(result) or isinstance(result, asyncio.Future):
                result = await asyncio.wait_for(result, timeout=budget)
        except asyncio.TimeoutError:
            result = RuleResult.undecided(RULE_LLM, reason="举报判定超时")
        except Exception as exc:
            _log.warning("[N-Guard] 举报判定异常（%s）", type(exc).__name__)
            result = RuleResult.undecided(
                RULE_LLM, reason="举报判定异常：" + type(exc).__name__
            )
        if not is_rule_result(result):
            result = RuleResult.undecided(RULE_LLM, reason="判定规则返回类型非法")
        materials = dict(review.materials)
        calls = rule_ctx.extra.get("llm_calls") if isinstance(rule_ctx.extra, Mapping) else None
        if isinstance(calls, (list, tuple)) and calls:
            materials["llm_calls"] = tuple(calls)
        updated = review.evolve(materials=materials, rule_results=(result,))
        if not materials.get("llm_calls"):
            reason = str(getattr(result, "reason", "") or result.verdict.value)
            reason = " ".join(reason.split())[:80] or "unknown"
            updated = updated.note("judge:llm_skipped:report_" + reason)
        return result, updated

    async def _trace(self, review: Any) -> Any:
        stage = self._stages.get("judge_trace")
        if stage is None:
            return review
        return await StagePipeline((stage,), stage_timeout=10.0).run(review)

    async def _act(self, review: Any, decision: Any) -> dict[str, str]:
        stage = self._stages.get("act")
        if stage is None:
            return {kind.value: "failed:not_run" for kind in decision.actions}
        acted = await StagePipeline((stage,), stage_timeout=10.0).run(review)
        actions = {
            str(getattr(item, "step", "") or ""):
                str(getattr(item, "status", "") or "failed") + ":"
                + str(getattr(item, "code", "") or "failed")
            for item in getattr(acted, "action_results", ())
            if str(getattr(item, "step", "") or "")
        }
        for kind in decision.actions:
            actions.setdefault(kind.value, "failed:not_run")
        return actions


__all__ = ["ReportReviewer"]
