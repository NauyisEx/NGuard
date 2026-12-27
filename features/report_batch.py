from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from features.report_lookup import find_report_candidates
from features.report_source import (
    ReportTarget,
    prepare_report_lookup,
    restore_report_target,
)
from features.report_types import ReportOutcome, outcome

DEFAULT_REPORT_SAME_SENDER_LIMIT = 100
DEFAULT_REPORT_MULTI_SENDER_LIMIT = 30


@dataclass(frozen=True)
class ReportBatch:
    """一次举报最终允许处置的有效目标集合。"""

    targets: tuple[ReportTarget, ...]
    truncated_lookup: bool = False
    filtered_admin: int = 0
    filtered_exempt: int = 0
    filtered_inactive: int = 0

    @property
    def primary(self) -> ReportTarget:
        return self.targets[0]

    @property
    def sender_count(self) -> int:
        return len({target.envelope.sender_ref for target in self.targets})


def _limit(policy: Any, attr: str, default: int) -> int:
    try:
        value = int(getattr(policy, attr, default))
    except (TypeError, ValueError):
        value = default
    return max(2, value)


def report_batch_limits(policy: Any) -> tuple[int, int]:
    """返回 ``(同一发送者阈值, 多人阈值)``；两者都是严格小于才处理。"""
    return (
        _limit(policy, "report_same_sender_limit", DEFAULT_REPORT_SAME_SENDER_LIMIT),
        _limit(policy, "report_multi_sender_limit", DEFAULT_REPORT_MULTI_SENDER_LIMIT),
    )


def _ambiguous_outcome(note: str) -> ReportOutcome:
    # 群内文案故意不披露阈值或“重复消息上限机制”；细节只进审计 note。
    return outcome(
        "target_ambiguous", "skipped", "report_target_ambiguous",
        "找到多条相同内容的消息，无法确认，本次未处理。",
        note=note,
    )


def _inactive_failure(found: Mapping[str, Any]) -> ReportOutcome | None:
    message_id = str(found.get("message_id") or "")
    if str(found.get("direction") or "in") != "in":
        return outcome(
            "target_not_reportable", "skipped", "report_target_outbound",
            "不能举报机器人发送的消息。", target_message_id=message_id,
        )
    if float(found.get("recalled_at") or 0.0) > 0:
        return outcome(
            "already_recalled", "skipped", "report_target_already_recalled",
            "该消息已经撤回。", target_message_id=message_id,
        )
    return None


def _no_eligible_outcome(
    candidates: list[Mapping[str, Any]],
    failures: list[ReportOutcome],
    *,
    admin_count: int,
    exempt_count: int,
) -> ReportOutcome:
    if len(candidates) == 1 and failures:
        return failures[0]
    protected = admin_count + exempt_count
    if protected > 0:
        if admin_count and not exempt_count:
            return next(
                (item for item in failures if item.code == "report_target_admin"),
                outcome(
                    "target_admin", "skipped", "report_target_admin",
                    "被举报消息的发送者是管理员，不能举报。",
                ),
            )
        if exempt_count and not admin_count:
            return next(
                (item for item in failures if item.code == "report_target_exempt_user"),
                outcome(
                    "target_exempt_user", "skipped", "report_target_exempt_user",
                    "被举报消息的发送者在免审名单中，不能举报。",
                ),
            )
        return outcome(
            "target_protected", "skipped", "report_target_protected",
            "被举报消息的发送者均为管理员或免审成员，不能举报。",
        )
    if failures:
        codes = {item.code for item in failures}
        if len(codes) == 1:
            return failures[0]
    return _ambiguous_outcome("all_candidates_ineligible")


async def resolve_report_targets(
    ctx: Any, services: Mapping[str, Any]
) -> tuple[ReportBatch | None, ReportOutcome | None]:
    """反查全部精确候选，过滤受保护成员后按分群阈值决定能否聚合处置。"""
    plan, failure = await prepare_report_lookup(ctx, services)
    if failure is not None:
        return None, failure
    assert plan is not None
    lookup = await find_report_candidates(
        ctx,
        plan.store,
        plan.finder,
        group=str(ctx.envelope.group_ref or ""),
        quote_ref=plan.quote_ref,
        quoted_text=plan.quoted_text,
        extra_texts=plan.extra_texts,
    )
    if lookup.failure is not None:
        return None, lookup.failure
    candidates = list(lookup.rows)
    if not candidates:
        return None, outcome(
            "target_not_found", "skipped", "report_target_not_found",
            "未找到被举报消息的记录，本次未处理。",
        )

    same_limit, multi_limit = report_batch_limits(ctx.policy)
    hard_cap = max(same_limit, multi_limit)
    targets: list[ReportTarget] = []
    failures: list[ReportOutcome] = []
    admin_count = 0
    exempt_count = 0
    inactive_count = 0
    # 同一发送者的保护身份已判定后，后续重复消息无需重复做角色/名单查询。
    sender_protection: dict[str, ReportOutcome | None] = {}

    for found in candidates:
        sender_ref = str(found.get("sender_ref") or "").strip()
        cached = sender_protection.get(sender_ref, "__missing__")
        if cached != "__missing__":
            if cached is not None:
                failures.append(cached)
                if cached.code == "report_target_admin":
                    admin_count += 1
                elif cached.code == "report_target_exempt_user":
                    exempt_count += 1
                continue
        cheap_failure = _inactive_failure(found)
        if cheap_failure is not None:
            failures.append(cheap_failure)
            inactive_count += 1
            continue
        restored, deny = await restore_report_target(ctx, plan.store, found)
        if deny is not None:
            failures.append(deny)
            if deny.code == "report_target_admin":
                admin_count += 1
                if sender_ref:
                    sender_protection[sender_ref] = deny
            elif deny.code == "report_target_exempt_user":
                exempt_count += 1
                if sender_ref:
                    sender_protection[sender_ref] = deny
            else:
                inactive_count += 1
            continue
        if restored is not None:
            targets.append(restored)
            if sender_ref:
                sender_protection.setdefault(sender_ref, None)
            # 超过最宽松阈值后已必然拒绝；提前停止可避免大候选集继续读库/解码。
            if len(targets) >= hard_cap:
                break

    if not targets:
        return None, _no_eligible_outcome(
            candidates, failures,
            admin_count=admin_count, exempt_count=exempt_count,
        )

    senders = {target.envelope.sender_ref for target in targets}
    if len(targets) > 1:
        same_sender = len(senders) == 1
        limit = same_limit if same_sender else multi_limit
        if len(targets) >= limit:
            kind = "same_sender" if same_sender else "multi_sender"
            return None, _ambiguous_outcome(f"repeat_threshold_exceeded:{kind}")

    return ReportBatch(
        targets=tuple(targets),
        truncated_lookup=bool(lookup.truncated),
        filtered_admin=admin_count,
        filtered_exempt=exempt_count,
        filtered_inactive=inactive_count,
    ), None


__all__ = [
    "DEFAULT_REPORT_MULTI_SENDER_LIMIT",
    "DEFAULT_REPORT_SAME_SENDER_LIMIT",
    "ReportBatch",
    "report_batch_limits",
    "resolve_report_targets",
]
