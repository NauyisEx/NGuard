from __future__ import annotations

import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError:
    astrbot = ModuleType("astrbot")
    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("test.report_identity")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core import keys
from core.commands import CommandContext
from core.config import Settings
from core.models import (
    ActionResult, ActionKind, MessageEnvelope, ROLE_SOURCE_QQ_GROUP_MESSAGE,
    RuleResult,
)
from core.policy import EffectivePolicy
from features.report_feature import ReportCommand
from features.settings_schema import default_settings
from infra.storage import SqliteStore

QUOTE_REF = "REFIDX_report_identity_target_012345"


class FakeRule:
    def __init__(self) -> None:
        self.calls = 0

    async def evaluate(self, envelope, ctx):
        self.calls += 1
        return RuleResult.passed("llm")


class FakeRules:
    def __init__(self, rule: FakeRule) -> None:
        self.rule = rule

    def get(self, name: str):
        return self.rule if name == "llm" else None


class FakePlatform:
    name = "qq_official"
    platform_id = "bot-1"


class FakeNotifier:
    async def send_mail(self, **kwargs):
        return ActionResult("notify", True)


def policy(**changes) -> EffectivePolicy:
    values = {
        "group_configured": True,
        "allow_member_report": True,
        "review_enabled": True,
        "llm_enabled": False,
        "rule_flags": {"llm": False},
        "actions": (ActionKind.RECALL, ActionKind.WARN, ActionKind.MUTE, ActionKind.NOTIFY),
    }
    values.update(changes)
    return EffectivePolicy(**values)


class ReportTargetIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.temp_dir.name) / "identity.db")
        self.assertTrue(await self.store.initialize())
        self.now = time.time()
        self.assertTrue(await self.store.create_binding(
            code_hash="identity-binding", label="测试群", declared_no="1",
            expires_at=self.now + 600,
        ))
        self.assertTrue(await self.store.consume_binding(
            "identity-binding", group_ref="group-1", sender_ref="owner-1",
            platform_id="bot-1",
        ))
        self.settings = Settings({**default_settings(), keys.RAW_ARCHIVE_ENABLE: True})
        self.services = {"store": self.store, "notifier": FakeNotifier()}
        self.platform = FakePlatform()

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.temp_dir.cleanup()

    async def _add_target(
        self,
        *,
        message_id: str = "target-1",
        sender_ref: str = "target-sender",
        content: str = "被举报正文",
        role: str | None = None,
        extra: dict | None = None,
    ) -> None:
        payload = {"content": content, "message_type": 0}
        if role is not None:
            payload["author"] = {"id": sender_ref, "member_role": role}
        result = await self.store.add_raw_message(
            group_ref="group-1", platform="qq_official", platform_id="bot-1",
            sender_ref=sender_ref, sender_name="被举报人", message_id=message_id,
            quote_ref="REFIDX_original_target_0001", message_ts=self.now - 5,
            payload=payload, rendered=content, extra=extra,
            max_rows=None, now=self.now - 5,
        )
        self.assertTrue(result["stored"], result)

    def _context(
        self,
        *,
        quoted_text: str,
        quoted_message_id: str = QUOTE_REF,
        quoted_ref_kind: str = "refidx",
        effective: EffectivePolicy | None = None,
        settings: Settings | None = None,
    ) -> CommandContext:
        envelope = MessageEnvelope(
            platform="qq_official", platform_id="bot-1", group_ref="group-1",
            sender_ref="reporter-1", sender_name="举报人",
            message_id="report-command-1", text="群守卫举报",
            timestamp=self.now, message_type=103,
            quoted_message_id=quoted_message_id,
            quoted_ref_kind=quoted_ref_kind,
            quoted_target_text=quoted_text,
        )
        return CommandContext(
            envelope=envelope, policy=effective or policy(),
            settings=settings or self.settings, now=self.now,
            services=self.services, platform=self.platform,
            notifier=FakeNotifier(),
        )

    async def test_platform_admin_and_owner_roles_are_rejected(self) -> None:
        for role in ("admin", "owner"):
            with self.subTest(role=role):
                content = f"角色 {role} 的正文"
                await self._add_target(
                    message_id=f"target-{role}", content=content, role=role
                )
                rule = FakeRule()
                result = await ReportCommand(rules=FakeRules(rule)).run(
                    self._context(quoted_text=content)
                )
                self.assertEqual(result.status, "skipped")
                self.assertEqual(result.code, "report_target_admin")
                self.assertEqual(result.text, "被举报消息的发送者是管理员，不能举报。")
                self.assertEqual(result.details["report_state"], "target_admin")
                self.assertEqual(rule.calls, 0)

    async def test_archived_extra_role_is_rejected_when_payload_has_no_author(self) -> None:
        await self._add_target(
            content="仅元数据记录管理员",
            extra={
                "role": "admin",
                "role_source": ROLE_SOURCE_QQ_GROUP_MESSAGE,
            },
        )
        rule = FakeRule()
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(quoted_text="仅元数据记录管理员")
        )
        self.assertEqual(result.code, "report_target_admin")
        self.assertEqual(rule.calls, 0)

    async def test_member_registry_current_admin_role_is_rejected(self) -> None:
        await self._add_target(content="成员名录中的管理员", role="member")
        inserted = await self.store.upsert_group_members([{
            "platform_id": "bot-1",
            "group_ref": "group-1",
            "sender_ref": "target-sender",
            "sender_name": "被举报人",
            "last_role": "admin",
            "first_seen": self.now - 10,
            "last_seen": self.now,
            "messages": 1,
            "role_observed_at": self.now,
            "role_source": ROLE_SOURCE_QQ_GROUP_MESSAGE,
            "role_message_at": self.now,
        }])
        self.assertEqual(inserted, 1)
        rule = FakeRule()
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(quoted_text="成员名录中的管理员")
        )
        self.assertEqual(result.code, "report_target_admin")
        self.assertEqual(rule.calls, 0)

    async def test_configured_group_admin_is_rejected(self) -> None:
        await self._add_target(content="本群管理员消息")
        rule = FakeRule()
        effective = policy(admin_refs=("target-sender",))
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(quoted_text="本群管理员消息", effective=effective)
        )
        self.assertEqual(result.code, "report_target_admin")
        self.assertEqual(rule.calls, 0)

    async def test_global_and_super_admin_are_rejected(self) -> None:
        for setting_key in (keys.ADMIN_IDS, keys.SUPER_ADMIN_IDS):
            with self.subTest(setting_key=setting_key):
                content = f"全局身份 {setting_key}"
                await self._add_target(
                    message_id=f"target-{setting_key}", content=content
                )
                settings = Settings({
                    **default_settings(), keys.RAW_ARCHIVE_ENABLE: True,
                    setting_key: ["target-sender"],
                })
                rule = FakeRule()
                result = await ReportCommand(rules=FakeRules(rule)).run(
                    self._context(quoted_text=content, settings=settings)
                )
                self.assertEqual(result.code, "report_target_admin")
                self.assertEqual(rule.calls, 0)

    async def test_opaque_quote_command_duplicates_still_reject_admin_target(self) -> None:
        content = "群守卫举报"
        await self._add_target(
            message_id="admin-command",
            sender_ref="admin-1",
            content=content,
            extra={"skip_reason": "command"},
        )
        await self._add_target(
            message_id="member-command",
            sender_ref="member-2",
            content=content,
            extra={"skip_reason": "command"},
        )
        await self._add_target(
            message_id="report-command-1",
            sender_ref="reporter-1",
            content=content,
            extra={"skip_reason": "command"},
        )
        rule = FakeRule()
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(
                quoted_text=content,
                quoted_message_id="TMP_opaque_reference",
                quoted_ref_kind="opaque",
                effective=policy(admin_refs=("admin-1",)),
            )
        )
        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.code, "report_target_admin")
        self.assertEqual(result.text, "被举报消息的发送者是管理员，不能举报。")
        self.assertEqual(rule.calls, 0)

    async def test_command_messages_are_not_reportable_targets(self) -> None:
        content = "群守卫举报"
        await self._add_target(
            message_id="member-command",
            sender_ref="member-2",
            content=content,
            extra={"skip_reason": "command"},
        )
        await self._add_target(
            message_id="report-command-1",
            sender_ref="reporter-1",
            content=content,
            extra={"skip_reason": "command"},
        )
        rule = FakeRule()
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(
                quoted_text=content,
                quoted_message_id="TMP_opaque_reference",
                quoted_ref_kind="opaque",
            )
        )
        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.code, "report_target_command")
        self.assertEqual(result.text, "群内命令消息不能举报，本次未处理。")
        self.assertEqual(rule.calls, 0)

    async def test_exempt_user_is_rejected_with_explicit_message(self) -> None:
        await self._add_target(content="免审成员消息", role="member")
        effective = policy(exempt_users=("target-sender",))
        rule = FakeRule()
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(quoted_text="免审成员消息", effective=effective)
        )
        self.assertEqual(result.status, "skipped")
        self.assertEqual(result.code, "report_target_exempt_user")
        self.assertEqual(result.text, "被举报消息的发送者在免审名单中，不能举报。")
        self.assertEqual(result.details["report_state"], "target_exempt_user")
        self.assertEqual(result.details["report_target_message_id"], "target-1")
        self.assertEqual(rule.calls, 0)


if __name__ == "__main__":
    unittest.main()
