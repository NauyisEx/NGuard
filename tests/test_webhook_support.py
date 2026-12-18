from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace

# The plugin receives AstrBot's logger from the host. Provide that one host
# dependency when the tests run from a standalone checkout.
try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    astrbot_module = ModuleType("astrbot")
    astrbot_api = ModuleType("astrbot.api")
    astrbot_api.logger = logging.getLogger("test.n_guard")
    astrbot_module.api = astrbot_api
    sys.modules["astrbot"] = astrbot_module
    sys.modules["astrbot.api"] = astrbot_api

from adapters.platform_ids import (
    QQ_OFFICIAL_WEBHOOK,
    QQ_OFFICIAL_WEBSOCKET,
)
from adapters.qq_official import PlatformCache
from core import keys
from core.config import Settings
from core.dispatch import DispatchContext, EventDedupGate, PlatformGate, PlatformScopeGate
from core.dispatch_types import DispatchPlan
from core.models import (
    PROFILE_SOURCE_QQ_GROUP_MESSAGE,
    ROLE_SOURCE_QQ_GROUP_MESSAGE,
    Role,
)
from features.platform_feature import _build_platforms, _migrate_platform_scope
from features.platform_instances import list_platform_instances
from infra.event_dedup import EventDedup
from infra.member_registry import MemberRegistry
from infra.storage import SqliteStore


class _Event:
    def __init__(self, platform: str, platform_id: str, bot: object) -> None:
        self._platform = platform
        self._platform_id = platform_id
        self.bot = bot

    def get_platform_name(self) -> str:
        return self._platform

    def get_platform_id(self) -> str:
        return self._platform_id


def _platform_instance(name: str, instance_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        config={"appid": "public-app-id", "secret": "must-not-leak"},
        meta=lambda: SimpleNamespace(name=name, id=instance_id, description=f"{name} instance"),
    )


class WebhookSupportTests(unittest.TestCase):
    def test_platform_cache_accepts_both_qq_adapters_and_keeps_them_separate(self) -> None:
        cache = PlatformCache()
        bot = object()

        websocket = cache.for_event(_Event(QQ_OFFICIAL_WEBSOCKET, "ws-1", bot))
        webhook = cache.for_event(_Event(QQ_OFFICIAL_WEBHOOK, "hook-1", bot))

        self.assertIsNotNone(websocket)
        self.assertIsNotNone(webhook)
        self.assertEqual(websocket.name, QQ_OFFICIAL_WEBSOCKET)
        self.assertEqual(webhook.name, QQ_OFFICIAL_WEBHOOK)
        self.assertIs(
            webhook,
            cache.for_event(_Event(QQ_OFFICIAL_WEBHOOK, "hook-1", bot)),
        )
        self.assertIsNot(websocket, webhook)
        self.assertIsNone(cache.for_event(_Event("other_platform", "x", bot)))

    def test_platform_gate_accepts_webhook_and_rejects_unknown_platform(self) -> None:
        gate = PlatformGate()
        context = DispatchContext()

        self.assertIsNone(gate.decide(SimpleNamespace(platform=QQ_OFFICIAL_WEBHOOK), context))
        decision = gate.decide(SimpleNamespace(platform="unknown_platform"), context)
        self.assertIsNotNone(decision)
        self.assertEqual(decision.plan, DispatchPlan.IGNORE)
        self.assertEqual(decision.reason, "platform_unsupported:unknown_platform")

    def test_platform_instance_listing_includes_websocket_and_webhook(self) -> None:
        context = SimpleNamespace(
            platform_manager=SimpleNamespace(
                platform_insts=[
                    _platform_instance(QQ_OFFICIAL_WEBSOCKET, "ws-1"),
                    _platform_instance(QQ_OFFICIAL_WEBHOOK, "hook-1"),
                    _platform_instance("other_platform", "other-1"),
                ]
            )
        )

        instances = list_platform_instances(context)

        self.assertEqual(
            [(item["type"], item["id"]) for item in instances],
            [(QQ_OFFICIAL_WEBSOCKET, "ws-1"), (QQ_OFFICIAL_WEBHOOK, "hook-1")],
        )
        self.assertNotIn("secret", repr(instances))
        self.assertNotIn("must-not-leak", repr(instances))

    def test_migration_counts_both_types_and_backfills_the_only_instance(self) -> None:
        async def run(db_path: Path) -> None:
            store = SqliteStore(db_path)
            self.assertTrue(await store.initialize())
            try:
                self.assertTrue(await store.create_binding(
                    code_hash="test-legacy-binding", label="legacy", declared_no="",
                    expires_at=time.time() + 3600,
                ))
                self.assertTrue(await store.consume_binding(
                    "test-legacy-binding", group_ref="group-legacy", sender_ref="member-test",
                ))
                manager = SimpleNamespace(platform_insts=[
                    _platform_instance(QQ_OFFICIAL_WEBSOCKET, "ws-1"),
                    _platform_instance(QQ_OFFICIAL_WEBHOOK, "hook-1"),
                ])
                settings = Settings()
                services = {"store": store, "settings": settings,
                            "context": SimpleNamespace(platform_manager=manager)}
                await _migrate_platform_scope(services)
                self.assertEqual(await store.count_bindings_without_platform(), 1)
                self.assertEqual(await store.load_settings(), {})
                manager.platform_insts.pop(0)
                await _migrate_platform_scope(services)
                binding = await store.find_bound_for_group("group-legacy")
                self.assertEqual(binding["platform_id"], "hook-1")
                self.assertEqual((await store.load_settings())[keys.ENABLED_PLATFORM_IDS], ["hook-1"])
            finally:
                await store.close()

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(run(Path(directory) / "bindings.db"))

    def test_scope_and_duplicate_events_are_keyed_by_instance(self) -> None:
        scope, dedup = PlatformScopeGate(), EventDedupGate()
        context = DispatchContext(
            enabled_platform_ids=("hook-1",),
            extra={"event_dedup": EventDedup()},
        )
        webhook = SimpleNamespace(platform_id="hook-1", message_id="same-message")
        websocket = SimpleNamespace(platform_id="ws-1", message_id="same-message")
        self.assertIsNone(scope.decide(webhook, context))
        self.assertEqual(scope.decide(websocket, context).reason, "platform_not_enabled:ws-1")
        self.assertIsNone(dedup.decide(webhook, context))
        self.assertIsNone(dedup.decide(websocket, context))
        self.assertEqual(dedup.decide(webhook, context).reason, "duplicate_event")

    def test_webhook_member_observations_keep_qq_profile_and_role_provenance(self) -> None:
        registry = MemberRegistry(enabled=True)
        event = SimpleNamespace(
            platform=QQ_OFFICIAL_WEBHOOK,
            platform_id="hook-1",
            group_ref="group-1",
            sender_ref="member-1",
            sender_name="sender name",
            member_nickname="group nickname",
            sender_avatar="",
            timestamp=time.time(),
            role=Role.ADMIN,
            role_source=ROLE_SOURCE_QQ_GROUP_MESSAGE,
        )

        self.assertTrue(registry.note(event))
        record = registry._pending[("hook-1", "group-1", "member-1")]
        self.assertEqual(record["profile_source"], PROFILE_SOURCE_QQ_GROUP_MESSAGE)
        self.assertEqual(record["role_source"], ROLE_SOURCE_QQ_GROUP_MESSAGE)
        self.assertEqual(record["last_role"], Role.ADMIN.value)

    def test_outbound_archive_stores_the_sending_adapter(self) -> None:
        async def run(db_path: Path) -> None:
            class RecordingStore(SqliteStore):
                async def add_outbound_message(self, **kwargs):
                    result = await super().add_outbound_message(**kwargs)
                    completed.put_nowait(result)
                    return result

            completed: asyncio.Queue = asyncio.Queue()
            store = RecordingStore(db_path)
            self.assertTrue(await store.initialize())
            try:
                cache = _build_platforms({"store": store})
                for platform, instance_id in (
                    (QQ_OFFICIAL_WEBSOCKET, "ws-1"),
                    (QQ_OFFICIAL_WEBHOOK, "hook-1"),
                ):
                    group_ref = f"group-{instance_id}"
                    requests = []

                    async def post_group_message(**kwargs):
                        requests.append(kwargs)
                        message_id = f"{instance_id}-{len(requests)}"
                        return {"id": message_id, "ext_info": {"ref_idx": f"ref-{message_id}"}}

                    bot = SimpleNamespace(api=SimpleNamespace(post_group_message=post_group_message))
                    port = cache.for_event(_Event(platform, instance_id, bot))
                    self.assertIsNotNone(port)
                    self.assertTrue((await port.send_group(group_ref, "plain text")).ok)
                    self.assertTrue((await port.send_group_passive(group_ref, "reply", "incoming")).ok)
                    self.assertTrue((await port.send_group_markdown(group_ref, "**markdown**")).ok)
                    self.assertEqual([call["msg_type"] for call in requests], [0, 0, 2])
                    self.assertEqual(requests[1]["msg_id"], "incoming")
                    for _ in requests:
                        result = await asyncio.wait_for(completed.get(), timeout=3)
                        self.assertTrue(result["stored"], result)
                    rows = await store.list_raw_messages(group_ref=group_ref, strict=True)
                    self.assertCountEqual(
                        [(row["platform"], row["platform_id"], row["message_id"],
                          row["quote_ref"], row["direction"]) for row in rows],
                        [(platform, instance_id, f"{instance_id}-{n}",
                          f"ref-{instance_id}-{n}", "out") for n in range(1, 4)],
                    )
            finally:
                await store.close()

        with tempfile.TemporaryDirectory() as directory:
            asyncio.run(run(Path(directory) / "messages.db"))


if __name__ == "__main__":
    unittest.main()
