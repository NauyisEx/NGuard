from __future__ import annotations

import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import patch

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

from core.commands import CommandContext, CommandRegistry, CommandResult
from core.dispatch import CommandGate, DispatchContext, DispatchPlan
from core.models import Role
from core.pipeline import GuardPipeline
from core.policy import EffectivePolicy
from features.group_feature import install as install_group_feature
from features.group_llm_commands import DisableGroupLlmCommand, EnableGroupLlmCommand
from features.webui_admin_audit import build_admin_audit
from features.webui_admin_audit_routes import build_admin_audit_handlers
from features.webui_purge_view import build_purge_page, run_purge
from features.webui_read_jobs import WebReadJobs
from features import webui_ops_view
from features.webui_route_methods import method_of
from infra.storage import SqliteStore


class _BoundStore:
    async def is_group_bound(self, group_ref: str) -> bool:
        return group_ref == "group-1"


class _GroupPolicies:
    def __init__(self) -> None:
        self.writes: list[tuple[str, str, str]] = []

    async def set(self, group_ref: str, field: str, value: str) -> bool:
        self.writes.append((group_ref, field, value))
        return True


class GroupLlmCommandTests(unittest.IsolatedAsyncioTestCase):
    def test_group_feature_registers_both_admin_commands_when_enabled(self) -> None:
        class Context:
            def __init__(self) -> None:
                self.commands = []
                self.services = {
                    "settings": SimpleNamespace(get_bool=lambda _key, default: default),
                    "group_policies": SimpleNamespace(layer=object()),
                }

            def declare_keys(self, *_keys) -> None:
                pass

            def service(self, name):
                return self.services.get(name)

            def add_policy_layer(self, _layer) -> None:
                pass

            def add_dispatcher(self, _dispatcher) -> None:
                pass

            def on_startup(self, *_args) -> None:
                pass

            def add_command(self, command) -> None:
                self.commands.append(command)

        context = Context()
        install_group_feature(context)
        self.assertEqual(
            [item.name for item in context.commands],
            ["群守卫停用大模型", "群守卫启用大模型"],
        )
        self.assertTrue(all(item.admin_only for item in context.commands))

    def test_command_registry_matches_only_the_exact_no_argument_command(self) -> None:
        command = EnableGroupLlmCommand()
        registry = CommandRegistry([command])
        self.assertIs(registry.match(command.name), command)
        self.assertIsNone(registry.match(command.name + " 123"))
        self.assertIsNone(registry.match(command.name + " @成员"))
        self.assertIsNone(registry.match(command.name + " 今天发生什么了"))

    def test_platform_group_admin_is_routed_to_the_command_handler(self) -> None:
        command = EnableGroupLlmCommand()
        decision = CommandGate().decide(
            SimpleNamespace(
                text=command.name, role=Role.ADMIN, sender_ref="admin-1", mentions=()
            ),
            DispatchContext(commands=CommandRegistry([command])),
        )
        self.assertEqual(decision.plan, DispatchPlan.COMMAND)
        self.assertEqual(decision.handler, command.name)

    def _context(self, *, llm_enabled: bool, global_enabled: bool = True):
        service = _GroupPolicies()
        context = CommandContext(
            envelope=SimpleNamespace(group_ref="group-1"),
            policy=EffectivePolicy(
                group_configured=True,
                llm_enabled=llm_enabled,
                rule_flags={"llm": global_enabled},
            ),
            settings=None,
            now=1,
            services={"store": _BoundStore(), "group_policies": service},
        )
        return context, service

    async def test_enable_persists_group_setting_and_reports_effective_state(self) -> None:
        ctx, service = self._context(llm_enabled=False)
        result = await EnableGroupLlmCommand().run(ctx)
        self.assertEqual(service.writes, [("group-1", "llm_enabled", "开启")])
        self.assertEqual(result.code, "enabled")
        self.assertTrue(result.details["effective_after"])

    async def test_enable_explains_when_global_master_switch_is_off(self) -> None:
        ctx, _service = self._context(llm_enabled=False, global_enabled=False)
        result = await EnableGroupLlmCommand().run(ctx)
        self.assertEqual(result.code, "enabled_global_off")
        self.assertFalse(result.details["effective_after"])

    async def test_disable_keeps_local_rules_and_writes_the_group_field(self) -> None:
        ctx, service = self._context(llm_enabled=True)
        result = await DisableGroupLlmCommand().run(ctx)
        self.assertEqual(service.writes, [("group-1", "llm_enabled", "关闭")])
        self.assertEqual(result.code, "disabled")
        self.assertIn("本地词表", result.text)

    async def test_unbound_group_is_rejected(self) -> None:
        ctx, service = self._context(llm_enabled=True)
        ctx.envelope.group_ref = "other-group"
        result = await DisableGroupLlmCommand().run(ctx)
        self.assertEqual(result.code, "group_unbound")
        self.assertEqual(service.writes, [])

    async def test_storage_exception_returns_a_structured_failure(self) -> None:
        class BrokenGroupPolicies:
            async def set(self, _group_ref, _field, _value):
                raise OSError("disk error")

        ctx, _service = self._context(llm_enabled=False)
        ctx.services["group_policies"] = BrokenGroupPolicies()
        result = await EnableGroupLlmCommand().run(ctx)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.code, "write_failed")
        self.assertEqual(result.details["exception"], "OSError")


class AdminAuditStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.temp_dir.name) / "audit.db")
        self.assertTrue(await self.store.initialize())

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.temp_dir.cleanup()

    async def test_result_reply_cursor_filters_summary_and_purge(self) -> None:
        first = await self.store.begin_admin_audit(
            source="console_operation", action_key="send_message",
            group_ref="group-1", now=100,
        )
        second = await self.store.begin_admin_audit(
            source="group_command", action_key="群守卫启用大模型",
            group_ref="group-1", actor_ref="member-1", actor_name="管理员",
            actor_role="admin", message_id="message-1", now=200,
        )
        third = await self.store.begin_admin_audit(
            source="console_operation", action_key="mute_member",
            group_ref="group-2", now=300,
        )
        self.assertTrue(await self.store.finish_admin_audit(
            first, status="completed", result_code="ok", finished_at=110,
        ))
        self.assertTrue(await self.store.finish_admin_audit(
            second, status="completed", result_code="enabled",
            details={"before": False, "after": True}, finished_at=210,
        ))
        self.assertTrue(await self.store.set_admin_audit_reply(second, "ok"))
        self.assertTrue(await self.store.finish_admin_audit(
            third, status="failed", result_code="platform_error", finished_at=310,
        ))

        page = await self.store.read_admin_audit(
            since=0, until=400, limit=2,
        )
        self.assertEqual([row["id"] for row in page["rows"]], [third, second])
        self.assertTrue(page["has_more"])
        self.assertEqual(page["summary"]["total"], 3)
        self.assertEqual(page["summary"]["completed"], 2)
        self.assertEqual(page["summary"]["failed"], 1)
        self.assertEqual(page["rows"][1]["reply_code"], "ok")
        self.assertEqual(page["rows"][1]["details"]["after"], True)

        older = await self.store.read_admin_audit(
            since=0, until=400, limit=2, snapshot_id=page["snapshot_id"],
            before_ts=page["rows"][-1]["ts"], before_id=page["rows"][-1]["id"],
            include_summary=False,
        )
        self.assertEqual([row["id"] for row in older["rows"]], [first])
        self.assertIsNone(older["summary"])

        command_page = await self.store.read_admin_audit(
            source="group_command", group_ref="group-1", since=0, until=400,
        )
        self.assertEqual([row["id"] for row in command_page["rows"]], [second])
        self.assertEqual(await self.store.purge_admin_audit(before=200), 1)
        remaining = await self.store.read_admin_audit(since=0, until=400)
        self.assertEqual(remaining["summary"]["total"], 2)

    async def test_keyset_ties_do_not_repeat_rows_or_include_new_insertions(self) -> None:
        rows = []
        for index in range(3):
            audit_id = await self.store.begin_admin_audit(
                source="group_command", action_key=f"same-{index}", now=100,
            )
            await self.store.finish_admin_audit(
                audit_id, status="completed", result_code="ok", finished_at=101,
            )
            rows.append(audit_id)
        first = await self.store.read_admin_audit(
            since=0, until=200, limit=1,
        )
        self.assertEqual(first["rows"][0]["id"], rows[-1])
        await self.store.begin_admin_audit(
            source="group_command", action_key="inserted-later", now=150,
        )
        second = await self.store.read_admin_audit(
            since=0, until=200, limit=1, snapshot_id=first["snapshot_id"],
            before_ts=first["rows"][0]["ts"], before_id=first["rows"][0]["id"],
            include_summary=False,
        )
        third = await self.store.read_admin_audit(
            since=0, until=200, limit=1, snapshot_id=first["snapshot_id"],
            before_ts=second["rows"][0]["ts"], before_id=second["rows"][0]["id"],
            include_summary=False,
        )
        self.assertEqual(second["rows"][0]["id"], rows[-2])
        self.assertEqual(third["rows"][0]["id"], rows[-3])
        self.assertFalse(third["has_more"])

    async def test_status_filter_is_reflected_in_summary(self) -> None:
        for index, status in enumerate(("completed", "failed", "completed")):
            audit_id = await self.store.begin_admin_audit(
                source="group_command", action_key="test", now=100 + index,
            )
            await self.store.finish_admin_audit(
                audit_id, status=status, result_code=status, finished_at=101 + index,
            )
        page = await self.store.read_admin_audit(
            status="failed", since=0, until=200,
        )
        self.assertEqual(page["summary"]["total"], 1)
        self.assertEqual(page["summary"]["completed"], 0)
        self.assertEqual(page["summary"]["failed"], 1)

    async def test_empty_snapshot_zero_is_a_valid_cursor_boundary(self) -> None:
        page = await self.store.read_admin_audit(
            snapshot_id=0, since=0, until=100,
        )
        self.assertEqual(page["snapshot_id"], 0)
        self.assertEqual(page["rows"], [])

    async def test_stale_in_progress_records_are_marked_interrupted(self) -> None:
        stale = await self.store.begin_admin_audit(
            source="group_command", action_key="old", now=100,
        )
        active = await self.store.begin_admin_audit(
            source="group_command", action_key="new", now=900,
        )
        self.assertEqual(
            await self.store.interrupt_stale_admin_audit(before=500, finished_at=1000),
            1,
        )
        page = await self.store.read_admin_audit(since=0, until=2000)
        by_id = {row["id"]: row for row in page["rows"]}
        self.assertEqual(by_id[stale]["status"], "interrupted")
        self.assertEqual(by_id[stale]["result_code"], "stale_operation")
        self.assertEqual(by_id[active]["status"], "started")

    async def test_invalid_optional_details_do_not_leave_a_started_row(self) -> None:
        audit_id = await self.store.begin_admin_audit(
            source="group_command", action_key="test", now=100,
        )
        self.assertTrue(await self.store.finish_admin_audit(
            audit_id, status="completed", result_code="ok",
            details={"not_json": object()}, finished_at=101,
        ))
        page = await self.store.read_admin_audit(since=0, until=200)
        self.assertEqual(page["rows"][0]["status"], "completed")
        self.assertEqual(page["rows"][0]["details"], {})

    async def test_admin_audit_page_uses_the_registered_get_route(self) -> None:
        self.assertEqual(method_of("admin-audit/page"), ["GET"])
        self.assertEqual(method_of("admin-audit/groups"), ["GET"])

    async def test_historical_group_options_include_unbound_groups(self) -> None:
        removed_group = "historical-removed-group-123"
        await self.store.begin_admin_audit(
            source="group_command", action_key="群守卫启用大模型",
            group_ref=removed_group, now=100,
        )
        options = await self.store.list_admin_audit_groups()
        self.assertEqual(options[0]["group_ref"], removed_group)
        matches = await self.store.list_admin_audit_groups(prefix="historical-removed")
        self.assertEqual([item["group_ref"] for item in matches], [removed_group])

    async def test_admin_audit_route_runs_with_bounded_read_manager(self) -> None:
        class Store:
            def __init__(self) -> None:
                self.kwargs = None

            async def read_admin_audit(self, **kwargs):
                self.kwargs = kwargs
                return {"rows": [], "snapshot_id": 0, "summary": {"total": 0}}

        store = Store()
        query = {"since": "2026-12-01", "until": "2026-12-02", "limit": "17"}
        handler = build_admin_audit_handlers(
            {"store": store, "webui_read_jobs": WebReadJobs(max_active=1)},
            param=lambda name, default: query.get(name, default),
        )["admin-audit/page"]
        response, status_code = await handler(request_id="audit-request-1")
        self.assertEqual(status_code, 200)
        self.assertEqual(response["snapshot_id"], 0)
        self.assertEqual(store.kwargs["limit"], 17)
        self.assertEqual(
            store.kwargs["until"] - store.kwargs["since"], 2 * 86400 - 1
        )

    async def test_historical_group_route_returns_bounded_choices(self) -> None:
        class Store:
            def __init__(self) -> None:
                self.kwargs = None

            async def list_admin_audit_groups(self, **kwargs):
                self.kwargs = kwargs
                return [{"group_ref": "removed-group-1", "last_seen": 123}]

        store = Store()
        query = {"prefix": "removed-", "limit": "12"}
        handler = build_admin_audit_handlers(
            {"store": store, "webui_read_jobs": WebReadJobs(max_active=1)},
            param=lambda name, default: query.get(name, default),
        )["admin-audit/groups"]
        response, status_code = await handler(request_id="audit-groups-1")
        self.assertEqual(status_code, 200)
        self.assertEqual(response["groups"][0]["group_ref"], "removed-group-1")
        self.assertEqual(store.kwargs["prefix"], "removed-")
        self.assertEqual(store.kwargs["limit"], "12")


class AdminAuditViewTests(unittest.IsolatedAsyncioTestCase):
    async def test_date_only_end_filter_includes_the_whole_local_day(self) -> None:
        class Store:
            def __init__(self) -> None:
                self.kwargs = {}

            async def read_admin_audit(self, **kwargs):
                self.kwargs = kwargs
                return {"rows": [], "summary": {"total": 0}}

        store = Store()
        await build_admin_audit(
            {"store": store}, since="2026-12-01", until="2026-12-02",
        )
        self.assertEqual(store.kwargs["until"] - store.kwargs["since"], 2 * 86400 - 1)


class AdminAuditPurgeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.temp_dir.name) / "purge.db")
        self.assertTrue(await self.store.initialize())

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.temp_dir.cleanup()

    def _services(self, retention_days: int = 180):
        settings = SimpleNamespace(
            get_int=lambda _key, _default, minimum=1: max(minimum, retention_days)
        )
        return {"store": self.store, "settings": settings}

    async def test_cleanup_page_shows_audit_counts_and_its_own_retention(self) -> None:
        now = time.time()
        await self.store.begin_admin_audit(
            source="console_operation", action_key="send_message", now=now - 20 * 86400
        )
        await self.store.begin_admin_audit(
            source="console_operation", action_key="send_message", now=now
        )
        page = await build_purge_page(self._services(retention_days=7), details=True)
        item = next(row for row in page["items"] if row["target"] == "admin_audit")
        self.assertEqual(item["total"], 2)
        self.assertEqual(item["older"], 1)
        self.assertEqual(item["retention_days"], 7)
        self.assertEqual(item["scopes"], ["older", "all"])

    async def test_clear_all_requires_confirmation_and_records_the_deletion(self) -> None:
        await self.store.begin_admin_audit(
            source="console_operation", action_key="send_message", now=100
        )
        services = self._services()
        denied = await run_purge(
            services, target="admin_audit", scope="all", confirm=""
        )
        self.assertFalse(denied["ok"])
        self.assertEqual(await self.store.count_admin_audit(), 1)

        result = await run_purge(
            services, target="admin_audit", scope="all", confirm="DELETE"
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["removed"], 1)
        self.assertEqual(await self.store.count_admin_audit(), 0)
        deletions, _total = await self.store.list_deletion_audit(limit=5, offset=0)
        self.assertEqual(deletions[0]["target"], "admin_audit")

    async def test_expired_cleanup_uses_the_audit_retention_setting(self) -> None:
        now = time.time()
        await self.store.begin_admin_audit(
            source="console_operation", action_key="old", now=now - 20 * 86400
        )
        await self.store.begin_admin_audit(
            source="console_operation", action_key="new", now=now
        )
        result = await run_purge(
            self._services(retention_days=7), target="admin_audit", scope="older"
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["removed"], 1)
        page = await self.store.read_admin_audit(
            since=now - 21 * 86400, until=now + 1, include_summary=False
        )
        self.assertEqual([row["action_key"] for row in page["rows"]], ["new"])


class PipelineAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_outcome_is_persisted_before_reply_delivery(self) -> None:
        class AuditStore:
            def __init__(self) -> None:
                self.row = None

            async def begin_admin_audit(self, **kwargs) -> int:
                self.row = {**kwargs, "status": "started"}
                return 42

            async def finish_admin_audit(self, audit_id, **kwargs) -> bool:
                self.assert_id = audit_id
                self.row.update(kwargs)
                return True

        class Command:
            name = "测试命令"
            aliases = ()
            admin_only = False
            super_admin_only = False
            arg_fields = ()
            arg_words = ()

            async def run(self, _ctx):
                return CommandResult(
                    "命令已完成", "completed", "test_success", {"changed": True}
                )

        store = AuditStore()
        pipeline = GuardPipeline(
            commands=CommandRegistry([Command()]),
            services={"store": store},
        )
        envelope = SimpleNamespace(
            text="测试命令", group_ref="group-1", sender_ref="member-1",
            sender_name="管理员", message_id="message-1", role="admin",
        )
        reply, audit_id = await pipeline._run_command(
            envelope, EffectivePolicy(), 100,
        )
        self.assertEqual(reply, "命令已完成")
        self.assertEqual(audit_id, 42)
        self.assertEqual(store.assert_id, 42)
        self.assertEqual(store.row["status"], "completed")
        self.assertEqual(store.row["result_code"], "test_success")
        self.assertEqual(store.row["details"], {"changed": True})
        self.assertEqual(store.row["source"], "group_command")


class ConsoleOperationAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_operation_result_is_persisted_without_message_text(self) -> None:
        class Store:
            def __init__(self) -> None:
                self.started = None
                self.finished = None

            async def begin_admin_audit(self, **kwargs):
                self.started = kwargs
                return 77

            async def finish_admin_audit(self, audit_id, **kwargs):
                self.finished = (audit_id, kwargs)
                return True

        async def fake_send(_services, _op_id, _group_ref, _params):
            return {
                "op_id": "send_message",
                "ok": True,
                "code": "ok",
                "detail": "已发送",
                webui_ops_view.AUDIT_TARGET_KEY: "message-id-that-stays-out-of-response",
            }

        store = Store()
        with patch.dict(webui_ops_view.DISPATCH, {"send_message": fake_send}):
            result = await webui_ops_view.run_op(
                {"store": store},
                op_id="send_message",
                group_ref="group-1",
                params={"text": "私密发送正文"},
                confirm="yes",
            )
        self.assertEqual(store.started["source"], "console_operation")
        self.assertEqual(store.started["action_key"], "send_message")
        self.assertEqual(store.finished[0], 77)
        self.assertEqual(store.finished[1]["status"], "completed")
        self.assertEqual(store.finished[1]["result_code"], "ok")
        self.assertEqual(store.finished[1]["details"], {
            "ok": True,
            "target_ref": "message-id-that-stays-out-of-response",
        })
        self.assertNotIn(webui_ops_view.AUDIT_TARGET_KEY, result)
        self.assertNotIn("私密发送正文", str(store.started))


if __name__ == "__main__":
    unittest.main()
