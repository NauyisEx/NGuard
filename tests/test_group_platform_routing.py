from __future__ import annotations

import logging
import sys
import unittest
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    astrbot = ModuleType("astrbot")
    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("test.n_guard")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from adapters.platform_ids import QQ_OFFICIAL_WEBHOOK, QQ_OFFICIAL_WEBSOCKET
from adapters.qq_official import PlatformCache
from core.models import CODE_OK, GroupProfile
from features.backfill_feature import _platform_port
from features.groupmeta_feature import GroupMetaService
from features.webui_ops_view import run_op


def _event(platform: str, instance_id: str) -> SimpleNamespace:
    send = AsyncMock(return_value={"id": "sent-test-message"})
    return SimpleNamespace(
        bot=SimpleNamespace(api=SimpleNamespace(post_group_message=send)),
        get_platform_name=lambda: platform,
        get_platform_id=lambda: instance_id,
    )


def _services(cache: PlatformCache, *events: SimpleNamespace, bound_id: str = "") -> dict:
    instances = [
        SimpleNamespace(meta=SimpleNamespace(
            id=event.get_platform_id(), name=event.get_platform_name(),
        ))
        for event in events
    ]
    return {
        "platforms": cache,
        "store": SimpleNamespace(find_bound_for_group=AsyncMock(
            return_value={"platform_id": bound_id} if bound_id else None,
        )),
        "context": SimpleNamespace(platform_manager=SimpleNamespace(
            platform_insts=instances,
        )),
    }


async def _send(services: dict) -> dict:
    return await run_op(
        services, op_id="send_message", group_ref="test-group",
        params={"text": "test content"}, confirm="yes",
    )


class GroupPlatformRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.webhook = _event(QQ_OFFICIAL_WEBHOOK, "hook-1")
        self.websocket = _event(QQ_OFFICIAL_WEBSOCKET, "ws-1")
        self.cache = PlatformCache()

    async def test_bound_group_uses_its_webhook_when_websocket_is_latest(self) -> None:
        self.cache.for_event(self.webhook)
        self.cache.for_event(self.websocket)
        services = _services(self.cache, self.webhook, self.websocket, bound_id="hook-1")

        result = await _send(services)

        self.assertTrue(result["ok"], result)
        self.webhook.bot.api.post_group_message.assert_awaited_once()
        self.websocket.bot.api.post_group_message.assert_not_awaited()

    async def test_missing_bound_client_does_not_use_another_robot(self) -> None:
        self.cache.for_event(self.websocket)
        services = _services(self.cache, self.webhook, self.websocket, bound_id="hook-1")

        result = await _send(services)

        self.assertFalse(result["ok"], result)
        self.assertIn("目标机器人", result["detail"])
        self.websocket.bot.api.post_group_message.assert_not_awaited()

    async def test_unbound_group_with_two_instances_requires_binding(self) -> None:
        self.cache.for_event(self.websocket)
        services = _services(self.cache, self.webhook, self.websocket)

        result = await _send(services)

        self.assertFalse(result["ok"], result)
        self.assertIn("完成绑定", result["detail"])
        self.websocket.bot.api.post_group_message.assert_not_awaited()

    async def test_unbound_group_with_only_websocket_keeps_working(self) -> None:
        self.cache.for_event(self.websocket)
        services = _services(self.cache, self.websocket)

        result = await _send(services)

        self.assertTrue(result["ok"], result)
        self.websocket.bot.api.post_group_message.assert_awaited_once()

    async def test_group_metadata_refresh_uses_bound_robot(self) -> None:
        webhook_port = self.cache.for_event(self.webhook)
        websocket_port = self.cache.for_event(self.websocket)
        webhook_port.group_profile = AsyncMock(return_value=GroupProfile(
            group_ref="test-group", ok=True, code=CODE_OK, name="Test group",
        ))
        websocket_port.group_profile = AsyncMock()
        services = _services(self.cache, self.webhook, self.websocket, bound_id="hook-1")
        services["store"].save_group_meta = AsyncMock(return_value=1)
        group_meta = GroupMetaService(**services)

        record = await group_meta.refresh("test-group")

        self.assertEqual(record["name"], "Test group", record)
        webhook_port.group_profile.assert_awaited_once_with("test-group")
        websocket_port.group_profile.assert_not_awaited()

    def test_backfill_uses_the_recorded_adapter_and_instance(self) -> None:
        webhook_port = self.cache.for_event(self.webhook)
        self.cache.for_event(self.websocket)
        row = {"platform": QQ_OFFICIAL_WEBHOOK, "platform_id": "hook-1"}

        port, reason = _platform_port({"platforms": self.cache}, row)

        self.assertIs(port, webhook_port)
        self.assertEqual(reason, "")
