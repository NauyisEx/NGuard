"""群成员举报的强制语义判定与按群策略处置。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any, Mapping, Sequence

from core.context import MATERIAL_REPORT_BATCH_ENVELOPES, ReviewContext
from core.decision import ACTION_ORDER, decide
from core.ducktype import is_rule_result
from core.models import (
    ActionKind, MessageEnvelope, RuleContext, RuleResult, Verdict,
)
from core.policy import EffectivePolicy
from core.log import get_logger
from core.rule_names import RULE_LLM
from core import stage_budgets
from core.stages import StagePipeline
from core.stages_builtin import decision_config_from_policy
from features.report_batch import ReportBatch, resolve_report_targets
from features.report_source import (
    ReportTarget,
    platform_for_report,
    report_policy,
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
        batch, error = await resolve_report_targets(ctx, self._services)
        if error is not None:
            return error
        assert batch is not None
        resolved = batch.primary
        target = resolved.envelope
        policy = report_policy(ctx.policy)
        platform = platform_for_report(ctx, target, self._services)
        notifier = getattr(ctx, "notifier", None) or self._services.get("notifier")
        review = self._review_context(
            ctx, target, policy, platform, notifier, resolved
        )

        def finish(item: ReportOutcome) -> ReportOutcome:
            if len(batch.targets) <= 1:
                return item
            return replace(
                item,
                target_count=len(batch.targets),
                sender_count=batch.sender_count,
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
            return finish(outcome(
                "undecided", "failed", "report_judge_invalid",
                "举报审核失败，未处置。",
                target_message_id=target.message_id,
                verdict="undecided",
                note="invalid_rule_result",
            ))
        label = {
            Verdict.PASS: "clean",
            Verdict.VIOLATION: "violation",
            Verdict.SUSPECT: "suspect",
            Verdict.UNDECIDED: "undecided",
        }[verdict]
        severity = raw_severity
        note = str(getattr(result, "reason", "") or "")[:160]

        if verdict is Verdict.UNDECIDED:
            return finish(outcome(
                "undecided", "failed", "report_judge_undecided",
                "举报审核失败，未处置。",
                target_message_id=target.message_id,
                verdict=label,
                severity=severity if severity else None,
                note=note,
            ))
        if verdict is Verdict.SUSPECT:
            return finish(outcome(
                "suspect", "completed", "report_judge_suspect",
                "举报审核失败，未处置。",
                target_message_id=target.message_id,
                verdict=label,
                severity=severity if severity else None,
                note=note,
            ))
        if verdict is not Verdict.VIOLATION:
            return finish(outcome(
                "clean", "completed", "report_clean",
                "审核完成，未发现违规。",
                target_message_id=target.message_id,
                verdict="clean",
                severity=severity if severity else None,
            ))

        sender_groups = self._group_by_sender(batch.targets)
        records: list[Mapping[str, Any] | None] = []
        sender_strikes: dict[str, int] = {}
        for sender_ref, targets in sender_groups:
            representative = targets[0].envelope
            try:
                record = await record_report_violation(
                    self._services, representative, result, policy,
                    timestamp=review.now,
                )
            except Exception as exc:  # record helper already isolates normally
                _log.warning("[N-Guard] 举报违规记录失败（%s）", type(exc).__name__)
                record = {"stored": False, "duplicate": False, "reason": "error"}
            records.append(record if isinstance(record, Mapping) else None)
            sender_strikes[sender_ref] = await strike_count_for_report(
                self._services, representative, policy, review.now
            )
        known = [item for item in records if isinstance(item, Mapping) and "stored" in item]
        stored = any(bool(item.get("stored")) for item in known) if known else None
        duplicate = bool(
            known and all(bool(item.get("duplicate")) for item in known)
        )
        primary_strike = sender_strikes.get(target.sender_ref, 1)
        decision = decision_config_from_policy(review)
        decided = decide(
            (result,),
            config=decision,
            strike_count=primary_strike,
            wordlist_hits=(),
        )
        review = review.evolve(
            strike_count=primary_strike,
            rule_results=(result,),
            decision=decided,
        )
        if not decided.violated:
            return finish(outcome(
                "below_threshold", "completed", "report_below_threshold",
                "审核完成，未达到处置条件。",
                target_message_id=target.message_id,
                verdict="violation",
                severity=severity,
                note="below_min_severity",
                violation_stored=stored,
                violation_duplicate=duplicate,
            ))
        if not decided.actions:
            return finish(outcome(
                "no_actions", "completed", "report_no_actions",
                "审核完成，本群未配置处置动作。",
                target_message_id=target.message_id,
                verdict="violation",
                severity=severity,
                note="no_configured_actions",
                violation_stored=stored,
                violation_duplicate=duplicate,
            ))
        if policy.dry_run:
            planned = {kind.value: "skipped:dry_run" for kind in decided.actions}
            return finish(outcome(
                "dry_run", "completed", "report_dry_run",
                "审核完成，演练模式未处置。",
                target_message_id=target.message_id,
                verdict="violation",
                severity=severity,
                actions=planned,
                note="dry_run",
                violation_stored=stored,
                violation_duplicate=duplicate,
            ))

        actions = await self._act_many(
            review, batch, result, decided, sender_groups, sender_strikes
        )
        if any(value.startswith("failed:") for value in actions.values()):
            return finish(outcome(
                "action_failed", "failed", "report_action_failed",
                "举报处理失败，处置未完成。",
                target_message_id=target.message_id,
                verdict="violation",
                severity=severity,
                actions=actions,
                violation_stored=stored,
                violation_duplicate=duplicate,
            ))
        if not any(value.startswith("ok:") for value in actions.values()):
            return finish(outcome(
                "actions_skipped", "completed", "report_actions_skipped",
                "审核完成，未执行处置。",
                target_message_id=target.message_id,
                verdict="violation",
                severity=severity,
                actions=actions,
                note="all_actions_skipped",
                violation_stored=stored,
                violation_duplicate=duplicate,
            ))
        return finish(outcome(
            "handled", "completed", "report_handled",
            "举报处理成功，已处置。",
            target_message_id=target.message_id,
            verdict="violation",
            severity=severity,
            actions=actions,
            violation_stored=stored,
            violation_duplicate=duplicate,
        ))

    @staticmethod
    def _group_by_sender(
        targets: Sequence[ReportTarget],
    ) -> list[tuple[str, list[ReportTarget]]]:
        """按发送者分组并保持首次出现顺序，组首为最新一条代表消息。"""
        order: list[str] = []
        groups: dict[str, list[ReportTarget]] = {}
        for target in targets:
            sender_ref = str(target.envelope.sender_ref or "")
            if sender_ref not in groups:
                groups[sender_ref] = []
                order.append(sender_ref)
            groups[sender_ref].append(target)
        return [(sender_ref, groups[sender_ref]) for sender_ref in order]

    @staticmethod
    def _merge_action_status(current: str, incoming: str) -> str:
        if current.startswith("failed:"):
            return current
        if incoming.startswith("failed:"):
            return incoming
        if current.startswith("ok:") or incoming.startswith("ok:"):
            return "ok:ok"
        return current or incoming

    async def _act_many(
        self,
        base_review: Any,
        batch: ReportBatch,
        result: RuleResult,
        decided: Any,
        sender_groups: Sequence[tuple[str, Sequence[ReportTarget]]],
        sender_strikes: Mapping[str, int],
    ) -> dict[str, str]:
        """按标准动作顺序执行：逐条撤回、合并警告、逐人禁言、合并通知。"""
        if "act" not in self._stages:
            return {kind.value: "failed:not_run" for kind in decided.actions}

        combined: dict[str, str] = {}
        executed_results: list[Any] = []
        batch_materials = dict(base_review.materials)
        batch_materials[MATERIAL_REPORT_BATCH_ENVELOPES] = tuple(
            target.envelope for target in batch.targets
        )

        def merge(found: Mapping[str, str]) -> None:
            for kind, status in found.items():
                if kind in combined:
                    combined[kind] = self._merge_action_status(combined[kind], status)
                else:
                    combined[kind] = status

        def context_for(target: ReportTarget, decision: Any) -> Any:
            strike = int(sender_strikes.get(target.envelope.sender_ref, 1) or 1)
            return base_review.evolve(
                envelope=target.envelope,
                raw_payload=target.payload,
                strike_count=strike,
                rule_results=(result,),
                decision=decision,
                action_results=tuple(executed_results),
                recall_targets=(),
                diagnostics=(),
                materials=batch_materials,
            )

        async def run_kind(target: ReportTarget, kind: ActionKind) -> None:
            part = replace(decided, actions=(kind,))
            found, new_results = await self._act(context_for(target, part), part)
            merge(found)
            executed_results.extend(new_results)

        wanted = set(decided.actions)
        for kind in ACTION_ORDER:
            if kind not in wanted:
                continue
            if kind is ActionKind.RECALL:
                for target in batch.targets:
                    await run_kind(target, kind)
            elif kind is ActionKind.MUTE:
                for _sender_ref, targets in sender_groups:
                    await run_kind(targets[0], kind)
            else:
                # WARN 与 NOTIFY 都读取完整 batch_envelopes，一次发送覆盖全部目标。
                await run_kind(batch.targets[0], kind)
        return combined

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

    async def _act(
        self, review: Any, decision: Any
    ) -> tuple[dict[str, str], tuple[Any, ...]]:
        stage = self._stages.get("act")
        if stage is None:
            return {kind.value: "failed:not_run" for kind in decision.actions}, ()
        previous = len(review.action_results)
        acted = await StagePipeline((stage,), stage_timeout=10.0).run(review)
        new_results = tuple(acted.action_results[previous:])
        actions = {
            str(getattr(item, "step", "") or ""):
                str(getattr(item, "status", "") or "failed") + ":"
                + str(getattr(item, "code", "") or "failed")
            for item in new_results
            if str(getattr(item, "step", "") or "")
        }
        for kind in decision.actions:
            actions.setdefault(kind.value, "failed:not_run")
        return actions, new_results



__all__ = ["ReportReviewer"]
