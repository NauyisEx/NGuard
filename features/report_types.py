"""举报处理的结构化结果与用户可读文案。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping


@dataclass(frozen=True)
class ReportOutcome:
    """一次举报处理的用户回执与可审计事实。"""

    state: str
    status: str
    code: str
    text: str
    verdict: str = ""
    severity: int | None = None
    actions: Mapping[str, str] = field(default_factory=dict)
    target_message_id: str = ""
    note: str = ""
    violation_stored: bool | None = None
    violation_duplicate: bool | None = None
    target_count: int = 0
    sender_count: int = 0

    def audit_details(self) -> dict[str, Any]:
        details: dict[str, Any] = {"report_state": self.state[:64]}
        if self.target_message_id:
            details["report_target_message_id"] = self.target_message_id[:512]
        if self.verdict:
            details["report_verdict"] = self.verdict[:32]
        if self.severity is not None:
            details["report_severity"] = max(0, min(10, int(self.severity)))
        if self.actions:
            details["report_actions"] = {
                str(key)[:32]: str(value)[:80]
                for key, value in tuple(self.actions.items())[:8]
            }
        if self.note:
            details["report_note"] = str(self.note)[:160]
        if self.violation_stored is not None:
            details["report_violation_stored"] = bool(self.violation_stored)
        if self.violation_duplicate is not None:
            details["report_violation_duplicate"] = bool(self.violation_duplicate)
        if self.target_count > 1:
            details["report_target_count"] = int(self.target_count)
            details["report_sender_count"] = max(1, int(self.sender_count or 1))
        return details


def outcome(
    state: str,
    status: str,
    code: str,
    text: str,
    *,
    target_message_id: str = "",
    verdict: str = "",
    severity: int | None = None,
    actions: Mapping[str, str] | None = None,
    note: str = "",
    violation_stored: bool | None = None,
    violation_duplicate: bool | None = None,
    target_count: int = 0,
    sender_count: int = 0,
) -> ReportOutcome:
    return ReportOutcome(
        state=state,
        status=status,
        code=code,
        text=text,
        target_message_id=target_message_id,
        verdict=verdict,
        severity=severity,
        actions=dict(actions or {}),
        note=note,
        violation_stored=violation_stored,
        violation_duplicate=violation_duplicate,
        target_count=int(target_count),
        sender_count=int(sender_count),
    )


__all__ = ["ReportOutcome", "outcome"]

