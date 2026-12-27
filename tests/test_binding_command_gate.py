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
    api.logger = logging.getLogger("test.binding_command_gate")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core.commands import CommandRegistry
from core.dispatch import CommandGate, DispatchContext, DispatchPlan
from core.models import MessageEnvelope, Role
from core.policy import EffectivePolicy
from features.pairing_feature import BindByCodeCommand
from infra.pairing import GroupBindings, code_hash
from infra.storage import SqliteStore


class BindingCommandGateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.temp_dir.name) / "binding-gate.db")
        self.assertTrue(await self.store.initialize())
        self.bindings = GroupBindings(self.store)
        self.command = BindByCodeCommand()
        self.registry = CommandRegistry([self.command])

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.temp_dir.cleanup()

    def _envelope(self, text: str) -> MessageEnvelope:
        return MessageEnvelope(
            platform="qq_official",
            platform_id="bot-1",
            group_ref="group-1",
            sender_ref="member-1",
            sender_name="成员",
            message_id="message-1",
            text=text,
            timestamp=time.time(),
            role=Role.MEMBER,
        )

    def _decide(self, text: str):
        return CommandGate().decide(
            self._envelope(text),
            DispatchContext(
                commands=self.registry,
                policy=EffectivePolicy(),
                extra={"bindings": self.bindings},
            ),
        )

    async def test_unissued_code_is_not_treated_as_command(self) -> None:
        self.assertFalse(self.bindings.accepts_code("NG-2ABC-3DEF-4GHJ"))
        self.assertIsNone(self._decide("NG-2ABC-3DEF-4GHJ"))

    async def test_only_created_code_enters_command_channel_until_consumed(self) -> None:
        code = await self.bindings.create(label="测试群")
        self.assertIsNotNone(code)
        assert code is not None
        self.assertTrue(self.bindings.accepts_code(code))
        decision = self._decide(code)
        self.assertIsNotNone(decision)
        self.assertEqual(decision.plan, DispatchPlan.COMMAND)

        result, _record = await self.bindings.consume(
            code,
            group_ref="group-1",
            sender_ref="member-1",
            platform_id="bot-1",
        )
        self.assertEqual(result, "ok")
        self.assertFalse(self.bindings.accepts_code(code))
        self.assertIsNone(self._decide(code))

    async def test_revoked_code_is_not_treated_as_command(self) -> None:
        code = await self.bindings.create(label="测试群")
        assert code is not None
        removed = await self.bindings.revoke_record(code_hash=code_hash(code))
        self.assertEqual(removed, 1)
        self.assertFalse(self.bindings.accepts_code(code))
        self.assertIsNone(self._decide(code))

    async def test_restart_reload_restores_pending_code_allowlist(self) -> None:
        code = await self.bindings.create(label="测试群")
        assert code is not None
        reloaded = GroupBindings(self.store)
        self.assertFalse(reloaded.accepts_code(code))
        await reloaded.reload_labels()
        self.assertTrue(reloaded.accepts_code(code))


if __name__ == "__main__":
    unittest.main()
