from __future__ import annotations

import logging
import sys
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    astrbot = ModuleType("astrbot")
    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("test.member_report")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core import keys
from core.commands import CommandContext, CommandRegistry
from core.config import Settings
from core.mute_guard import MuteGuard
from core.pipeline import GuardPipeline
from core.policy import EffectivePolicy
from core.ports import CAP_MUTE, CAP_RECALL, CAP_SEND_GROUP
from core.actions import build_default_actions
from core.stages_builtin import ActStage, CollectStage
from features.image_feature import ImageHashStage, VisionPrepareStage
from core.registry import RuleRegistry
from core.rules.llm import LlmRule
from core.models import ActionResult, ActionKind, MessageEnvelope, RuleResult
from infra.groupfields import FIELD_KINDS, FIELD_SPECS, PRIMARY_FIELDS, parse_field
from infra.grouppolicy import GroupPolicyLayer
from infra.storage import SqliteStore
from features.judge_trace_feature import JudgeTraceStage
from features.report_feature import ReportCommand
from features.settings_schema import default_settings

QUOTE_REF = "REFIDX_report_target_0123456789"


class FakeRule:
    def __init__(self, result: RuleResult) -> None:
        self.result = result
        self.calls = 0
        self.last_policy = None
        self.last_envelope = None

    async def evaluate(self, envelope, ctx):
        self.calls += 1
        self.last_policy = ctx.policy
        self.last_envelope = envelope
        return self.result


class FakeRules:
    def __init__(self, rule: FakeRule) -> None:
        self.rule = rule

    def get(self, name: str):
        return self.rule if name == "llm" else None


class FakePlatform:
    name = "qq_official"
    platform_id = "bot-1"

    def __init__(self) -> None:
        self.recalled: list[tuple[str, str]] = []
        self.muted: list[tuple[str, str, int]] = []
        self.messages: list[tuple[str, str]] = []

    def supports(self, capability: str) -> bool:
        return capability in {CAP_RECALL, CAP_SEND_GROUP, CAP_MUTE}

    async def recall(self, group_ref: str, message_id: str, *, message_age_seconds: float = 0):
        self.recalled.append((group_ref, message_id))
        return ActionResult("recall", True)

    async def mute(self, group_ref: str, sender_ref: str, seconds: int):
        self.muted.append((group_ref, sender_ref, seconds))
        return ActionResult("mute", True)

    async def send_group(self, group_ref: str, text: str, *, quote_ref: str = ""):
        self.messages.append((group_ref, text))
        return ActionResult("warn", True)


class FakeNotifier:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send_mail(self, **kwargs):
        self.messages.append(dict(kwargs))
        return ActionResult("notify", True)


def reporter_envelope(*, quoted: str = QUOTE_REF) -> MessageEnvelope:
    return MessageEnvelope(
        platform="qq_official",
        platform_id="bot-1",
        group_ref="group-1",
        sender_ref="reporter-1",
        sender_name="举报人",
        message_id="report-command-1",
        text="群守卫举报",
        timestamp=time.time(),
        message_type=103 if quoted else 0,
        quoted_message_id=quoted,
        quoted_ref_kind="refidx" if quoted else "",
    )


def report_policy(**changes) -> EffectivePolicy:
    values = {
        "group_configured": True,
        "allow_member_report": True,
        "review_enabled": True,
        "llm_enabled": False,
        "rule_flags": {"llm": False},
        "min_severity": 5,
        "actions": (ActionKind.RECALL, ActionKind.WARN, ActionKind.MUTE, ActionKind.NOTIFY),
        "punish_enable": True,
        "punish_threshold": 1,
        "punish_durations": (60,),
        "notify_email_to": "admin@example.com",
    }
    values.update(changes)
    return EffectivePolicy(**values)


class ReportConfigAndCommandTests(unittest.TestCase):
    def test_group_switch_has_exact_label_default_and_policy_mapping(self) -> None:
        self.assertIn("allow_member_report", FIELD_SPECS)
        self.assertEqual(FIELD_SPECS["allow_member_report"][1], "允许群成员举报")
        self.assertEqual(FIELD_KINDS["allow_member_report"], ("bool", ()))
        self.assertIn("allow_member_report", PRIMARY_FIELDS)
        self.assertIs(parse_field("allow_member_report", "开启"), True)
        self.assertIs(EffectivePolicy().allow_member_report, False)
        layer = GroupPolicyLayer({"group-1": {"allow_member_report": "1"}})
        resolved = layer.apply(
            EffectivePolicy(), SimpleNamespace(group_ref="group-1"), None
        )
        self.assertTrue(resolved.allow_member_report)

    def test_command_is_available_to_members_and_rejects_arguments(self) -> None:
        command = ReportCommand()
        self.assertFalse(command.admin_only)
        registry = CommandRegistry([command])
        self.assertIs(registry.match("群守卫举报"), command)
        self.assertIs(registry.match("/群守卫举报"), command)
        self.assertIsNone(registry.match("群守卫举报 不是参数"))
        detail = registry.describe()[0]
        self.assertEqual(detail["who"], "群里任何人都可以")
        self.assertEqual(detail["group"], "举报处理")


class MemberReportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.temp_dir.name) / "report.db")
        self.assertTrue(await self.store.initialize())
        self.now = time.time()
        self.assertTrue(await self.store.create_binding(
            code_hash="report-binding", label="测试群", declared_no="1",
            expires_at=self.now + 600,
        ))
        self.assertTrue(await self.store.consume_binding(
            "report-binding", group_ref="group-1", sender_ref="owner-1",
            platform_id="bot-1",
        ))
        self.platform = FakePlatform()
        self.notifier = FakeNotifier()
        self.settings = Settings({
            **default_settings(),
            keys.NOTIFY_EMAIL_ENABLE: True,
        })
        self.services = {"store": self.store, "notifier": self.notifier}

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.temp_dir.cleanup()

    async def _add_target(
        self,
        *,
        message_id: str = "target-message-1",
        content: str = "被举报的原始正文",
        direction: str = "in",
        recalled: bool = False,
    ) -> None:
        result = await self.store.add_raw_message(
            group_ref="group-1",
            platform="qq_official",
            platform_id="bot-1",
            sender_ref="target-sender",
            sender_name="被举报人",
            message_id=message_id,
            quote_ref=QUOTE_REF,
            message_type=0,
            message_ts=self.now - 5,
            payload={"content": content, "message_type": 0},
            rendered=content,
            max_rows=None,
            now=self.now - 5,
            direction=direction,
        )
        self.assertTrue(result["stored"], result)
        if recalled:
            await self.store.mark_recalled(group_ref="group-1", message_id=message_id)

    def _context(self, *, quoted: str = QUOTE_REF, policy: EffectivePolicy | None = None):
        return CommandContext(
            envelope=reporter_envelope(quoted=quoted),
            policy=policy or report_policy(),
            settings=self.settings,
            now=self.now,
            services=self.services,
            platform=self.platform,
            notifier=self.notifier,
        )

    async def test_disabled_switch_rejects_without_touching_the_model(self) -> None:
        rule = FakeRule(RuleResult.passed("llm"))
        ctx = self._context(policy=report_policy(allow_member_report=False))
        result = await ReportCommand(rules=FakeRules(rule)).run(ctx)
        self.assertEqual((result.status, result.code), ("skipped", "report_disabled"))
        self.assertEqual(rule.calls, 0)

    async def test_master_review_switch_off_is_reported_before_model_or_actions(self) -> None:
        await self._add_target(content="正常内容")
        rule = FakeRule(RuleResult.violation("llm", severity=9, category="违规"))
        policy = report_policy(review_enabled=False, review_schedule_active=True)
        result = await ReportCommand(rules=FakeRules(rule)).run(self._context(policy=policy))
        self.assertEqual((result.status, result.code), ("skipped", "report_review_disabled"))
        self.assertEqual(result.text, "本群审核总开关未开启，无法举报。")
        self.assertEqual(rule.calls, 0)
        self.assertEqual(await self.store.recent(limit=10, group_ref="group-1"), [])

    async def test_scheduled_pause_still_allows_manual_report(self) -> None:
        await self._add_target(content="正常内容")
        rule = FakeRule(RuleResult.passed("llm"))
        policy = report_policy(
            review_enabled=False,
            review_schedule_enabled=True,
            review_schedule_active=False,
        )
        result = await ReportCommand(rules=FakeRules(rule)).run(self._context(policy=policy))
        self.assertEqual(result.code, "report_clean")
        self.assertEqual(rule.calls, 1)

    async def test_missing_quote_and_missing_target_are_distinct_skips(self) -> None:
        rule = FakeRule(RuleResult.passed("llm"))
        command = ReportCommand(rules=FakeRules(rule))
        no_quote = await command.run(self._context(quoted=""))
        self.assertEqual(no_quote.code, "report_no_quote")
        missing = await command.run(self._context())
        self.assertEqual(missing.code, "report_target_not_found")
        self.assertEqual(rule.calls, 0)

    async def test_outbound_target_is_rejected(self) -> None:
        rule = FakeRule(RuleResult.passed("llm"))
        await self._add_target(direction="out")
        result = await ReportCommand(rules=FakeRules(rule)).run(self._context())
        self.assertEqual(result.code, "report_target_outbound")
        self.assertEqual(rule.calls, 0)

    async def test_recalled_target_is_rejected_from_row_flag(self) -> None:
        rule = FakeRule(RuleResult.passed("llm"))
        await self._add_target(recalled=True)
        result = await ReportCommand(rules=FakeRules(rule)).run(self._context())
        self.assertEqual(result.code, "report_target_already_recalled")
        self.assertEqual(rule.calls, 0)

    async def test_report_forces_llm_even_when_group_and_global_llm_are_off(self) -> None:
        await self._add_target(content="正常内容")
        rule = FakeRule(RuleResult.passed("llm"))
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(policy=report_policy(
                llm_enabled=False, rule_flags={"llm": False}, review_enabled=True
            ))
        )
        self.assertEqual(result.code, "report_clean")
        self.assertEqual(result.text, "审核完成，未发现违规。")
        self.assertEqual(result.status, "completed")
        self.assertEqual(rule.calls, 1)
        self.assertTrue(rule.last_policy.llm_enabled)
        self.assertTrue(rule.last_policy.review_enabled)
        self.assertTrue(rule.last_policy.rule_enabled("llm"))
        self.assertEqual(rule.last_envelope.text, "正常内容")

    async def test_real_llm_rule_is_called_with_group_model_even_when_disabled(self) -> None:
        await self._add_target(content="真实规则测试文本")
        calls = []

        class FakeLlm:
            async def chat_ex(self, **kwargs):
                calls.append(kwargs)
                return (
                    '{"violation": false, "severity": 0, "category": "", '
                    '"reason": "内容正常"}',
                    "ok",
                    "group-model",
                )

        services = {**self.services, "llm": FakeLlm()}
        ctx = CommandContext(
            envelope=reporter_envelope(),
            policy=report_policy(
                llm_enabled=False,
                rule_flags={"llm": False},
                judge_provider_id="group-model",
            ),
            settings=self.settings,
            now=self.now,
            services=services,
            platform=self.platform,
            notifier=self.notifier,
        )
        command = ReportCommand(
            stages=(CollectStage(), JudgeTraceStage(self.store)),
            rules=RuleRegistry([LlmRule()]),
        )
        result = await command.run(ctx)
        self.assertEqual(result.code, "report_clean")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["provider_id"], "group-model")
        self.assertIn("真实规则测试文本", calls[0]["prompt"])
        judged_rows = await self.store.list_judge_calls(
            group_ref="group-1", message_id="target-message-1"
        )
        self.assertEqual(len(judged_rows), 1)
        self.assertTrue(judged_rows[0]["ok"])

    async def test_reported_image_is_restored_and_sent_to_vision_model(self) -> None:
        result_add = await self.store.add_raw_message(
            group_ref="group-1", platform="qq_official", platform_id="bot-1",
            sender_ref="target-sender", sender_name="被举报人",
            message_id="target-image", quote_ref=QUOTE_REF,
            message_ts=self.now - 5,
            payload={
                "content": "", "message_type": 0,
                "attachments": [{
                    "content_type": "image/png",
                    "url": "https://example.invalid/a.png",
                    "filename": "a.png",
                }],
            },
            rendered="[图片] a.png", max_rows=None, now=self.now - 5,
        )
        self.assertTrue(result_add["stored"])
        media = SimpleNamespace(fetch=AsyncMock(
            return_value=SimpleNamespace(ok=True, data=b"image-bytes")
        ))
        calls = []

        class FakeLlm:
            async def chat_ex(self, **kwargs):
                calls.append(kwargs)
                return ('{"violation": false, "severity": 0, "category": "", '
                        '"reason": "图片正常"}', "ok", "vision-model")

        services = {**self.services, "llm": FakeLlm()}
        ctx = CommandContext(
            envelope=reporter_envelope(),
            policy=report_policy(
                llm_enabled=False, rule_flags={"llm": False},
                vision_provider_id="vision-model",
                image_blacklist_enable=False,
                vision_normalize_enable=False,
            ),
            settings=self.settings, now=self.now, services=services,
            platform=self.platform, notifier=self.notifier,
        )
        command = ReportCommand(
            stages=(CollectStage(), ImageHashStage(media), VisionPrepareStage(media)),
            rules=RuleRegistry([LlmRule()]),
        )
        answer = await command.run(ctx)
        self.assertEqual(answer.code, "report_clean")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["provider_id"], "vision-model")
        self.assertEqual(len(calls[0]["image_urls"]), 1)
        self.assertTrue(calls[0]["image_urls"][0].startswith("data:image/"))

    async def test_violation_uses_configured_actions_and_writes_audit_details(self) -> None:
        await self._add_target(content="明确违规内容")
        rule = FakeRule(RuleResult.violation(
            "llm", severity=8, category="辱骂", reason="明确攻击"
        ))
        stage = ActStage(build_default_actions(), store=self.store, mute_guard=MuteGuard())
        command = ReportCommand(stages=(stage,), rules=FakeRules(rule))
        pipeline = GuardPipeline(
            settings=self.settings,
            commands=CommandRegistry([command]),
            services=self.services,
        )
        reply, audit_id = await pipeline._run_command(
            reporter_envelope(), report_policy(), self.now,
            platform=self.platform, notifier=self.notifier,
        )
        self.assertEqual(audit_id, 1)
        self.assertEqual(reply, "举报处理成功，已处置。")
        self.assertEqual(self.platform.recalled, [("group-1", "target-message-1")])
        self.assertEqual(self.platform.muted, [("group-1", "target-sender", 60)])
        self.assertTrue(self.platform.messages)
        self.assertEqual(len(self.notifier.messages), 1)
        rows = await self.store.recent(limit=10, group_ref="group-1")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["message_id"], "target-message-1")
        page = await self.store.read_admin_audit(
            action_key="群守卫举报", since=self.now - 60, until=self.now + 1, include_summary=False
        )
        self.assertEqual(len(page["rows"]), 1)
        details = page["rows"][0]["details"]
        self.assertEqual(details["report_state"], "handled")
        self.assertEqual(details["report_target_message_id"], "target-message-1")
        self.assertEqual(details["report_verdict"], "violation")
        self.assertEqual(details["report_actions"]["recall"], "ok:ok")
        self.assertEqual(details["report_actions"]["mute"], "ok:ok")
        self.assertTrue(details["report_violation_stored"])

    async def test_duplicate_violation_record_is_ignored_for_same_message(self) -> None:
        await self._add_target(content="违规内容")
        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        policy = report_policy(actions=())
        first = await ReportCommand(rules=FakeRules(rule)).run(self._context(policy=policy))
        second = await ReportCommand(rules=FakeRules(rule)).run(self._context(policy=policy))
        self.assertEqual(first.code, "report_no_actions")
        self.assertEqual(second.code, "report_no_actions")
        rows = await self.store.recent(limit=10, group_ref="group-1")
        self.assertEqual(len(rows), 1)

    async def test_action_failure_reply_is_short_and_audit_keeps_code(self) -> None:
        await self._add_target(content="违规内容")

        class FailingPlatform(FakePlatform):
            async def recall(self, group_ref: str, message_id: str, *, message_age_seconds: float = 0):
                return ActionResult("recall", False, "permission_denied")

        from core.actions.recall import RecallAction

        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        stage = ActStage((RecallAction(),), store=self.store, mute_guard=MuteGuard())
        command = ReportCommand(stages=(stage,), rules=FakeRules(rule))
        ctx = self._context(policy=report_policy(actions=(ActionKind.RECALL,)))
        ctx = replace(ctx, platform=FailingPlatform())
        result = await command.run(ctx)
        self.assertEqual(result.text, "举报处理失败，处置未完成。")
        self.assertEqual(result.details["report_actions"]["recall"], "failed:permission_denied")
        self.assertNotIn("permission_denied", result.text)
        self.assertNotIn("recall", result.text)

    async def test_duplicate_report_within_window_skips_model_and_actions(self) -> None:
        await self._add_target(content="违规内容")
        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        from core.actions.warn import WarnAction

        stage = ActStage((WarnAction(),), store=self.store, mute_guard=MuteGuard())
        command = ReportCommand(stages=(stage,), rules=FakeRules(rule))
        policy = report_policy(actions=(ActionKind.WARN,))
        first = await command.run(self._context(policy=policy))
        second = await command.run(self._context(policy=policy))
        self.assertEqual(first.code, "report_handled")
        self.assertEqual(second.code, "report_duplicate")
        self.assertEqual(rule.calls, 1)
        self.assertEqual(len(self.platform.messages), 1)

    async def test_undecided_judgment_runs_no_actions_and_exposes_failure(self) -> None:
        await self._add_target(content="不确定内容")
        rule = FakeRule(RuleResult.undecided("llm", reason="timeout"))
        act_called = False

        class FakeAct:
            name = "act"

            async def run(self, context):
                nonlocal act_called
                act_called = True
                return SimpleNamespace(context=context)

        result = await ReportCommand(
            stages=(FakeAct(),), rules=FakeRules(rule)
        ).run(self._context())
        self.assertEqual((result.status, result.code), ("failed", "report_judge_undecided"))
        self.assertFalse(act_called)
        rows = await self.store.recent(limit=10, group_ref="group-1")
        self.assertEqual(rows, [])

    async def test_opaque_quote_is_reported_without_querying_local_db(self) -> None:
        envelope = replace(
            reporter_envelope(quoted=""),
            message_type=103,
            quoted_ref_kind="opaque",
        )
        ctx = CommandContext(
            envelope=envelope,
            policy=report_policy(),
            settings=self.settings,
            now=self.now,
            services=self.services,
            platform=self.platform,
            notifier=self.notifier,
        )
        rule = FakeRule(RuleResult.passed("llm"))
        result = await ReportCommand(rules=FakeRules(rule)).run(ctx)
        self.assertEqual(result.code, "report_quote_unlocatable")
        self.assertEqual(rule.calls, 0)

    def test_report_command_budget_covers_llm_and_actions(self) -> None:
        command = ReportCommand()
        policy = report_policy()
        budget = command.timeout_budget(settings=self.settings, policy=policy)
        self.assertGreater(budget, 60.0)
        self.assertEqual(
            command.timeout_budget(
                settings=self.settings, policy=replace(policy, allow_member_report=False)
            ),
            0.0,
        )


if __name__ == "__main__":
    unittest.main()



