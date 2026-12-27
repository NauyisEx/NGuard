from __future__ import annotations

import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError:
    astrbot = ModuleType("astrbot")
    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("test.report_aggregation")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core.actions import build_default_actions
from core.commands import CommandContext
from core.config import Settings
from core.mute_guard import MuteGuard
from core.models import ActionResult, ActionKind, MessageEnvelope, RuleResult
from core.policy import EffectivePolicy
from core.ports import CAP_MUTE, CAP_RECALL, CAP_SEND_GROUP
from core.stages_builtin import ActStage
from features.report_feature import ReportCommand
from features.settings_schema import default_settings
from infra.groupfields import FIELD_KINDS, FIELD_SPECS, describe_for_panel, parse_field
from infra.grouppolicy import GroupPolicyLayer
from infra.storage import SqliteStore

REPORT_QUOTE = "REFIDX_report_aggregation_0001"


class FakeRule:
    def __init__(self, result: RuleResult) -> None:
        self.result = result
        self.calls = 0

    async def evaluate(self, envelope, ctx):
        self.calls += 1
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


def policy(**changes) -> EffectivePolicy:
    values = {
        "group_configured": True,
        "allow_member_report": True,
        "review_enabled": True,
        "llm_enabled": False,
        "rule_flags": {"llm": False},
        "actions": (ActionKind.RECALL, ActionKind.WARN, ActionKind.MUTE, ActionKind.NOTIFY),
        "min_severity": 5,
        "punish_enable": True,
        "punish_threshold": 3,
        "punish_durations": (60, 300, 1800, 7200),
        "mute_default_seconds": 60,
        "notify_email_enable": True,
        "notify_email_to": "admin@example.com",
        "report_same_sender_limit": 20,
        "report_multi_sender_limit": 5,
    }
    values.update(changes)
    return EffectivePolicy(**values)


class ReportAggregationConfigTests(unittest.TestCase):
    def test_thresholds_are_group_scoped_policy_fields(self) -> None:
        defaults = EffectivePolicy()
        self.assertEqual(defaults.report_same_sender_limit, 100)
        self.assertEqual(defaults.report_multi_sender_limit, 30)
        self.assertIn("report_same_sender_limit", FIELD_SPECS)
        self.assertIn("report_multi_sender_limit", FIELD_SPECS)
        self.assertEqual(FIELD_KINDS["report_same_sender_limit"], ("int", ()))
        self.assertEqual(FIELD_KINDS["report_multi_sender_limit"], ("int", ()))
        panel = {row["name"]: row for row in describe_for_panel()}
        same_panel = panel["report_same_sender_limit"]
        multi_panel = panel["report_multi_sender_limit"]
        self.assertEqual(same_panel["label"], "举报场景：同一发送者重复消息阈值")
        self.assertEqual(multi_panel["label"], "举报场景：多人重复消息阈值")
        for row in (same_panel, multi_panel):
            self.assertIn("群守卫举报", row["description"])
            self.assertIn("严格小于", row["description"])
            self.assertIn("免审成员", row["description"])
        self.assertIn("同一发送者", same_panel["description"])
        self.assertIn("两个及以上发送者", multi_panel["description"])
        self.assertEqual(parse_field("report_same_sender_limit", "150"), 150)
        self.assertEqual(parse_field("report_multi_sender_limit", "60"), 60)
        layer = GroupPolicyLayer({"group-1": {
            "report_same_sender_limit": 140,
            "report_multi_sender_limit": 60,
        }})
        resolved = layer.apply(EffectivePolicy(), SimpleNamespace(group_ref="group-1"), None)
        self.assertEqual(resolved.report_same_sender_limit, 140)
        self.assertEqual(resolved.report_multi_sender_limit, 60)

    def test_threshold_ranges_require_at_least_two(self) -> None:
        with self.assertRaises(ValueError):
            parse_field("report_same_sender_limit", "1")
        with self.assertRaises(ValueError):
            parse_field("report_multi_sender_limit", "1")


class ReportAggregationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.temp_dir.name) / "aggregate.db")
        self.assertTrue(await self.store.initialize())
        self.now = time.time()
        self.assertTrue(await self.store.create_binding(
            code_hash="aggregate-binding", label="测试群", declared_no="1",
            expires_at=self.now + 600,
        ))
        self.assertTrue(await self.store.consume_binding(
            "aggregate-binding", group_ref="group-1", sender_ref="owner-1",
            platform_id="bot-1",
        ))
        self.settings = Settings({
            **default_settings(),
            "raw_archive_enable": True,
            "notify_email_enable": True,
        })
        self.platform = FakePlatform()
        self.notifier = FakeNotifier()
        self.services = {"store": self.store, "notifier": self.notifier}

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.temp_dir.cleanup()

    async def _add_target(
        self,
        message_id: str,
        sender_ref: str,
        content: str,
        *,
        offset: float,
    ) -> None:
        result = await self.store.add_raw_message(
            group_ref="group-1", platform="qq_official", platform_id="bot-1",
            sender_ref=sender_ref, sender_name=f"成员-{sender_ref}",
            message_id=message_id, quote_ref=f"REFIDX_{message_id}",
            message_type=0, message_ts=self.now - offset,
            payload={"content": content, "message_type": 0,
                     "author": {"id": sender_ref, "member_role": "member"}},
            rendered=content, max_rows=None, now=self.now - offset,
        )
        self.assertTrue(result["stored"], result)

    def _context(self, effective: EffectivePolicy, quoted_text: str) -> CommandContext:
        envelope = MessageEnvelope(
            platform="qq_official", platform_id="bot-1", group_ref="group-1",
            sender_ref="reporter-1", sender_name="举报人",
            message_id="report-command-1", text="群守卫举报",
            timestamp=self.now, message_type=103,
            quoted_message_id=REPORT_QUOTE, quoted_ref_kind="refidx",
            quoted_target_text=quoted_text,
        )
        return CommandContext(
            envelope=envelope, policy=effective, settings=self.settings,
            now=self.now, services=self.services,
            platform=self.platform, notifier=self.notifier,
        )

    def _command(self, rule: FakeRule) -> ReportCommand:
        stage = ActStage(build_default_actions(), store=self.store, mute_guard=MuteGuard())
        return ReportCommand(stages=(stage,), rules=FakeRules(rule))

    async def test_same_sender_repeats_use_relaxed_limit_and_act_on_sender_once(self) -> None:
        content = "同一个人重复发送的违规内容"
        for index in range(3):
            await self._add_target(
                f"same-{index}", "sender-a", content, offset=10 + index
            )
        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        effective = policy(report_same_sender_limit=5, report_multi_sender_limit=2)
        result = await self._command(rule).run(self._context(effective, content))
        self.assertEqual(result.code, "report_handled")
        self.assertEqual(result.text, "举报处理成功，已处置。")
        self.assertEqual(rule.calls, 1)
        self.assertEqual(
            {message_id for _group, message_id in self.platform.recalled},
            {"same-0", "same-1", "same-2"},
        )
        self.assertEqual(len(self.platform.muted), 1)
        self.assertEqual(self.platform.muted[0][1], "sender-a")
        self.assertEqual(len(self.platform.messages), 1)
        self.assertEqual(len(self.notifier.messages), 1)
        self.assertEqual(result.details["report_target_count"], 3)
        self.assertEqual(result.details["report_sender_count"], 1)
        rows = await self.store.recent(limit=20, group_ref="group-1")
        self.assertEqual(len(rows), 1)

    async def test_same_sender_count_equal_to_limit_is_rejected_without_disclosure(self) -> None:
        content = "触达同发送者阈值的重复内容"
        for index in range(3):
            await self._add_target(
                f"same-limit-{index}", "sender-a", content, offset=20 + index
            )
        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        effective = policy(report_same_sender_limit=3, report_multi_sender_limit=2)
        result = await self._command(rule).run(self._context(effective, content))
        self.assertEqual(result.code, "report_target_ambiguous")
        self.assertEqual(result.text, "找到多条相同内容的消息，无法确认，本次未处理。")
        self.assertNotIn("3", result.text)
        self.assertNotIn("阈值", result.text)
        self.assertNotIn("上限", result.text)
        self.assertEqual(rule.calls, 0)
        self.assertEqual(self.platform.recalled, [])
        self.assertEqual(self.platform.muted, [])

    async def test_different_senders_use_stricter_limit_and_each_sender_acted_once(self) -> None:
        content = "三个账号分别发送的相同内容"
        for index, sender in enumerate(("alt-1", "alt-2", "main-1")):
            await self._add_target(
                f"multi-{index}", sender, content, offset=30 + index
            )
        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        effective = policy(report_same_sender_limit=20, report_multi_sender_limit=4)
        result = await self._command(rule).run(self._context(effective, content))
        self.assertEqual(result.code, "report_handled")
        self.assertEqual(rule.calls, 1)
        self.assertEqual(len(self.platform.recalled), 3)
        self.assertEqual(
            {sender for _g, sender, _s in self.platform.muted},
            {"alt-1", "alt-2", "main-1"},
        )
        self.assertEqual(len(self.platform.messages), 1)
        self.assertEqual(len(self.notifier.messages), 1)
        warning = self.platform.messages[0][1]
        for sender in ("alt-1", "alt-2", "main-1"):
            self.assertIn(f"成员-{sender}", warning)
        body = self.notifier.messages[0]["body"]
        for sender in ("alt-1", "alt-2", "main-1"):
            self.assertIn(sender, body)
        for index in range(3):
            self.assertIn(f"multi-{index}", body)
        self.assertIn("涉及发送者：3 位", body)
        self.assertIn("涉及消息：3 条", body)
        self.assertEqual(result.details["report_target_count"], 3)
        self.assertEqual(result.details["report_sender_count"], 3)
        self.assertEqual(len(await self.store.recent(limit=20, group_ref="group-1")), 3)

    async def test_different_sender_count_equal_to_limit_is_rejected(self) -> None:
        content = "触达多人阈值的重复内容"
        for index, sender in enumerate(("u1", "u2", "u3")):
            await self._add_target(
                f"multi-limit-{index}", sender, content, offset=40 + index
            )
        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        effective = policy(report_same_sender_limit=20, report_multi_sender_limit=3)
        result = await self._command(rule).run(self._context(effective, content))
        self.assertEqual(result.code, "report_target_ambiguous")
        self.assertEqual(rule.calls, 0)
        self.assertEqual(self.platform.recalled, [])

    async def test_exempt_senders_filtered_before_count_and_actions(self) -> None:
        content = "免审和不免审都发送过的内容"
        await self._add_target("exempt-1", "exempt-a", content, offset=50)
        await self._add_target("exempt-2", "exempt-b", content, offset=51)
        await self._add_target("admin-1", "admin-a", content, offset=52)
        await self._add_target("normal-1", "member-a", content, offset=53)
        await self._add_target("normal-2", "member-b", content, offset=54)
        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        effective = policy(
            report_same_sender_limit=10,
            report_multi_sender_limit=3,
            exempt_users=("exempt-a", "exempt-b"),
            admin_refs=("admin-a",),
        )
        result = await self._command(rule).run(self._context(effective, content))
        self.assertEqual(result.code, "report_handled")
        self.assertEqual(rule.calls, 1)
        self.assertEqual(
            {message_id for _g, message_id in self.platform.recalled},
            {"normal-1", "normal-2"},
        )
        self.assertEqual(
            {sender for _g, sender, _s in self.platform.muted},
            {"member-a", "member-b"},
        )
        self.assertEqual(len(self.platform.messages), 1)
        self.assertEqual(len(self.notifier.messages), 1)
        warning = self.platform.messages[0][1]
        body = self.notifier.messages[0]["body"]
        for sender in ("member-a", "member-b"):
            self.assertIn(f"成员-{sender}", warning)
            self.assertIn(sender, body)
        for protected in ("exempt-a", "exempt-b", "admin-a"):
            self.assertNotIn(f"成员-{protected}", warning)
            self.assertNotIn(protected, body)

    async def test_ten_senders_one_warning_and_one_digest_but_each_muted(self) -> None:
        content = "十位成员分别发送的相同违规内容"
        for index in range(10):
            await self._add_target(
                f"ten-{index}", f"ten-sender-{index}", content, offset=80 + index
            )
        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        effective = policy(report_same_sender_limit=50, report_multi_sender_limit=20)
        result = await self._command(rule).run(self._context(effective, content))
        self.assertEqual(result.code, "report_handled")
        self.assertEqual(len(self.platform.recalled), 10)
        self.assertEqual(len(self.platform.muted), 10)
        self.assertEqual(len(self.platform.messages), 1)
        self.assertEqual(len(self.notifier.messages), 1)
        warning = self.platform.messages[0][1]
        body = self.notifier.messages[0]["body"]
        for index in range(10):
            self.assertIn(f"成员-ten-sender-{index}", warning)
            self.assertIn(f"ten-sender-{index}", body)
            self.assertIn(f"ten-{index}", body)
        self.assertIn("涉及发送者：10 位", body)
        self.assertIn("涉及消息：10 条", body)
        self.assertEqual(len(await self.store.recent(limit=20, group_ref="group-1")), 10)

    async def test_all_exempt_or_admin_candidates_keep_explicit_rejection(self) -> None:
        await self._add_target("protected-exempt", "exempt-a", "仅受保护成员发送", offset=60)
        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        exempt = policy(exempt_users=("exempt-a",))
        first = await self._command(rule).run(
            self._context(exempt, "仅受保护成员发送")
        )
        self.assertEqual(first.code, "report_target_exempt_user")
        self.assertEqual(first.text, "被举报消息的发送者在免审名单中，不能举报。")

        await self._add_target("protected-admin", "admin-a", "仅管理员发送", offset=61)
        admin = policy(admin_refs=("admin-a",))
        second = await self._command(rule).run(
            self._context(admin, "仅管理员发送")
        )
        self.assertEqual(second.code, "report_target_admin")
        self.assertEqual(second.text, "被举报消息的发送者是管理员，不能举报。")
        self.assertEqual(rule.calls, 0)

    async def test_mixed_protected_only_candidates_return_clear_combined_notice(self) -> None:
        content = "仅管理员和免审成员发送"
        await self._add_target("only-admin", "admin-a", content, offset=70)
        await self._add_target("only-exempt", "exempt-a", content, offset=71)
        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        effective = policy(
            admin_refs=("admin-a",), exempt_users=("exempt-a",)
        )
        result = await self._command(rule).run(self._context(effective, content))
        self.assertEqual(result.code, "report_target_protected")
        self.assertEqual(result.text, "被举报消息的发送者均为管理员或免审成员，不能举报。")
        self.assertEqual(rule.calls, 0)
        self.assertEqual(self.platform.recalled, [])

    def test_group_config_renders_field_description_through_help_tip(self) -> None:
        root = Path(__file__).resolve().parents[1]
        app = (root / "pages" / "console" / "app.js").read_text(encoding="utf-8")
        html = (root / "pages" / "console" / "index.html").read_text(encoding="utf-8")
        self.assertIn("if (f.description && f.description !== f.label) fieldHelp.push(String(f.description));", app)
        self.assertIn("if (help) heading.appendChild(helpTip(help", app)
        self.assertNotIn("inlineDescription", app)
        self.assertNotIn("ui-field-description", app)
        self.assertNotIn(".ui-field-description", html)


if __name__ == "__main__":
    unittest.main()
