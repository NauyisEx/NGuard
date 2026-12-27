from __future__ import annotations

import logging
import sys
import unittest
from pathlib import Path
from types import ModuleType

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError:
    astrbot = ModuleType("astrbot")
    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("test.command_stability")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core.commands import CommandRegistry
from core.dispatch import CommandGate, DispatchContext, DispatchPlan
from core.models import Attachment, AttachmentKind, MessageEnvelope, Role
from core.policy import EffectivePolicy
from features.command_catalog import CommandCatalog
from features.commands_feature import WhoAmICommand
from features.image_command_feature import ImageBlacklistCommand
from features.recall_commands import RecallQuotedCommand
from features.report_feature import ReportCommand


class ReverseLookupCommandWarningTests(unittest.TestCase):
    def test_lookup_dependent_commands_expose_warning_and_reason(self) -> None:
        catalog = CommandCatalog(CommandRegistry([
            ReportCommand(),
            RecallQuotedCommand(),
            ImageBlacklistCommand(),
        ]))
        rows = {row["name"]: row for row in catalog.view()["commands"]}
        for name in ("群守卫举报", "群守卫撤回", "群守卫拉黑图片"):
            row = rows[name]
            self.assertTrue(row["lookup_may_be_unstable"], name)
            self.assertTrue(row["lookup_warning"], name)
            self.assertIn("QQ", row["lookup_warning"])
            self.assertIn("反查", row["lookup_warning"])
        self.assertIn("本地原始留痕", rows["群守卫举报"]["lookup_warning"])
        self.assertIn("本地原始留痕", rows["群守卫撤回"]["lookup_warning"])
        self.assertIn("内存", rows["群守卫拉黑图片"]["lookup_warning"])
        self.assertIn("同一条消息", rows["群守卫拉黑图片"]["lookup_warning"])

    def test_console_renders_backend_warning_without_hardcoded_command_names(self) -> None:
        root = Path(__file__).resolve().parents[1]
        app = (root / "pages" / "console" / "app.js").read_text(encoding="utf-8")
        html = (root / "pages" / "console" / "index.html").read_text(encoding="utf-8")
        self.assertIn("row.lookup_may_be_unstable === true", app)
        self.assertIn("row.lookup_warning", app)
        self.assertIn("command-lookup-warning", app)
        self.assertIn("引用反查可能不稳定", app)
        self.assertIn("可能不稳定", app)
        self.assertIn(".command-lookup-warning", html)


class PublicCommandArgumentBoundaryTests(unittest.TestCase):
    def test_whoami_rejects_trailing_numeric_pii_and_mentions(self) -> None:
        command = WhoAmICommand()
        registry = CommandRegistry([command])
        self.assertIs(registry.match("群守卫我是谁"), command)
        self.assertIs(registry.match("/群守卫我是谁"), command)
        for text in (
            "群守卫我是谁 13800138000",
            "群守卫我是谁 110101 19900101 1234",
            "群守卫我是谁 @张三",
            "群守卫我是谁 违规内容",
        ):
            with self.subTest(text=text):
                self.assertIsNone(registry.match(text))

    def test_public_command_with_attachment_falls_back_to_review(self) -> None:
        command = WhoAmICommand()
        envelope = MessageEnvelope(
            platform="qq_official",
            platform_id="bot-1",
            group_ref="group-1",
            sender_ref="member-1",
            sender_name="成员",
            message_id="message-1",
            text="群守卫我是谁",
            timestamp=1.0,
            role=Role.MEMBER,
            attachments=(Attachment(kind=AttachmentKind.IMAGE),),
        )
        decision = CommandGate().decide(
            envelope,
            DispatchContext(commands=CommandRegistry([command]),
                            policy=EffectivePolicy()),
        )
        self.assertIsNone(decision)

    def test_admin_command_with_attachment_keeps_command_channel(self) -> None:
        command = WhoAmICommand()
        envelope = MessageEnvelope(
            platform="qq_official",
            platform_id="bot-1",
            group_ref="group-1",
            sender_ref="admin-1",
            sender_name="管理员",
            message_id="message-3",
            text="群守卫我是谁",
            timestamp=1.0,
            role=Role.ADMIN,
            attachments=(Attachment(kind=AttachmentKind.IMAGE),),
        )
        decision = CommandGate().decide(
            envelope,
            DispatchContext(commands=CommandRegistry([command]),
                            policy=EffectivePolicy()),
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.plan, DispatchPlan.COMMAND)

    def test_image_blacklist_is_allowed_to_carry_its_target_image(self) -> None:
        command = ImageBlacklistCommand()
        envelope = MessageEnvelope(
            platform="qq_official",
            platform_id="bot-1",
            group_ref="group-1",
            sender_ref="admin-1",
            sender_name="管理员",
            message_id="message-2",
            text="群守卫拉黑图片",
            timestamp=1.0,
            role=Role.ADMIN,
            attachments=(Attachment(kind=AttachmentKind.IMAGE),),
        )
        decision = CommandGate().decide(
            envelope,
            DispatchContext(commands=CommandRegistry([command]),
                            policy=EffectivePolicy()),
        )
        self.assertIsNotNone(decision)
        self.assertEqual(decision.plan, DispatchPlan.COMMAND)


if __name__ == "__main__":
    unittest.main()
