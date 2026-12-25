from __future__ import annotations

import asyncio
import http.server
import json
import logging
import sys
import threading
import uuid
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    astrbot_module = ModuleType("astrbot")
    astrbot_api = ModuleType("astrbot.api")
    astrbot_api.logger = logging.getLogger("test.n_guard.relay")
    astrbot_module.api = astrbot_api
    sys.modules["astrbot"] = astrbot_module
    sys.modules["astrbot.api"] = astrbot_api

from core.config import Settings
from core.llm_reasons import REASON_NOT_CONFIGURED, REASON_OK
from core.models import MessageEnvelope, RuleContext, Verdict
from core.policy import EffectivePolicy
from core.rules.llm import LlmRule
from features.settings_schema import default_settings
from infra.relay_client import (
    OUTCOME_CONFIG_ERROR,
    OUTCOME_OK,
    OUTCOME_RATE_LIMITED,
    RelayCallResult,
    RelayHttpClient,
    RelayModelsResult,
)
from infra.relay_config import DEFAULT_POLICY, RelayConfigError, address_is_blocked, validate_policy
from infra.relay_router import RelayRouter
from infra.relay_runtime import RelayRuntime
from infra.relay_store import RelayRevisionConflict, RelayStore
from features.webui_relay import build_relay_page
from features.webui_route_methods import method_of
from features.purge_targets import TARGETS
from features.webui_purge_view import run_purge


class FakeRelayClient:
    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    async def call(self, route, api_key, **kwargs):
        self.calls.append((route.id, api_key, kwargs))
        result = self.handler(route, kwargs)
        if asyncio.iscoroutine(result):
            return await result
        return result


def valid_result(text="VALID", elapsed_ms=20):
    return RelayCallResult(text, "ok", "ok", "", elapsed_ms)


class RelayStoreTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = RelayStore(Path(self.tmp.name) / "relay.db")
        self.assertTrue(await self.store.initialize())

    async def asyncTearDown(self):
        await self.store.close()
        self.tmp.cleanup()

    async def test_crud_revision_and_secret_separation(self):
        policy = validate_policy(DEFAULT_POLICY)
        rev = await self.store.save_policy(policy, expected_revision=0)
        self.assertEqual(rev, 1)
        payload = {
            "name": "低价 A", "base_url": "https://relay.example/v1",
            "model": "model-a", "protocol": "openai_chat",
            "text_enabled": True, "vision_enabled": False, "concurrency": 3,
            "timeout_seconds": 20.0, "allow_private": False, "enabled": True,
            "api_key": "secret-value",
        }
        saved = await self.store.save_route(payload, route_id="", expected_revision=1)
        self.assertEqual(saved["generation"], 1)
        revision, stored_policy, rows, secrets = await self.store.load_state()
        self.assertEqual(revision, 2)
        self.assertEqual(stored_policy["normal_concurrency"], 2)
        self.assertNotIn("secret-value", str(rows))
        self.assertEqual(secrets[saved["route_id"]], "secret-value")
        # 密钥留空编辑不会清掉原密钥，地址不变时统计代次也不变。
        same_identity = dict(payload, api_key="", name="低价 A（改名）")
        again = await self.store.save_route(
            same_identity, route_id=saved["route_id"], expected_revision=revision
        )
        self.assertEqual(again["generation"], 1)
        _rev, _policy, _rows, secrets = await self.store.load_state()
        self.assertEqual(secrets[saved["route_id"]], "secret-value")
        with self.assertRaises(RelayRevisionConflict):
            await self.store.set_route_enabled(
                saved["route_id"], False, expected_revision=1
            )

    async def test_metric_upsert_and_retention_counts(self):
        rows = [{
            "route_id": "r1", "generation": 1, "modality": "text", "size_band": "small",
            "bucket_ts": 600, "ok_count": 2, "timeout_count": 1,
            "latency_bins": [0] * 16, "latency_sum_ms": 900.0,
            "extra_count": 1, "fallback_count": 0,
        }]
        self.assertEqual(await self.store.upsert_metrics(rows), 1)
        self.assertEqual(await self.store.count_metrics(), 1)
        self.assertEqual(await self.store.count_metrics(before_ts=700), 1)
        series = await self.store.series_metrics(0, 1200, modality="text", bucket_seconds=60)
        self.assertEqual(series[0]["ok_count"], 2)
        await self.store.upsert_metrics([{
            **rows[0], "ok_count": 1, "timeout_count": 0, "extra_count": 0,
            "latency_bins": [0] * 15 + [1], "latency_sum_ms": 1000.0,
        }])
        loaded = await self.store.load_metrics(0)
        self.assertEqual(loaded[0]["ok_count"], 3)
        self.assertEqual(loaded[0]["latency_bins"][-1], 1)
        self.assertEqual(await self.store.purge_metrics(700), 1)
        self.assertEqual(await self.store.count_metrics(), 0)


class RelayRuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = RelayStore(Path(self.tmp.name) / "relay.db")
        self.settings = Settings({})
        self.client = FakeRelayClient(self._default_result)
        self.runtime = RelayRuntime(store=self.store, settings=self.settings, client=self.client)
        await self.runtime.ensure_initialized()

    async def asyncTearDown(self):
        await self.store.close()
        self.tmp.cleanup()

    @staticmethod
    def _default_result(route, kwargs):
        return valid_result()

    async def _add_route(self, name, model="m", **overrides):
        revision = self.runtime.snapshot.revision
        payload = {
            "name": name, "base_url": f"https://{model}.example/v1",
            "model": model, "protocol": "openai_chat",
            "text_enabled": True, "vision_enabled": False,
            "concurrency": 4, "timeout_seconds": 5.0,
            "allow_private": False, "enabled": True, "api_key": "k-" + name,
        }
        payload.update(overrides)
        result = await self.runtime.save_route(
            payload, route_id="", expected_revision=revision
        )
        return result["route_id"]

    async def _enable(self, **overrides):
        policy = dict(DEFAULT_POLICY)
        policy["mode_enabled"] = True
        policy.update(overrides)
        return await self.runtime.save_policy(
            policy, expected_revision=self.runtime.snapshot.revision
        )

    async def test_mode_requires_usable_route_and_keeps_last_route_when_enabled(self):
        with self.assertRaises(RelayConfigError):
            await self._enable()
        route_id = await self._add_route("A", "model-a")
        await self._enable()
        with self.assertRaises(RelayConfigError):
            await self.runtime.set_route_enabled(
                route_id, False, expected_revision=self.runtime.snapshot.revision
            )
        with self.assertRaises(RelayConfigError):
            await self.runtime.delete_route(
                route_id, delete_stats=False,
                expected_revision=self.runtime.snapshot.revision,
            )

    async def test_invalid_first_reply_routes_to_next_route(self):
        first = await self._add_route("第一", "first")
        second = await self._add_route("第二", "second")
        await self._enable(initial_wait_seconds=2.0)

        def handler(route, kwargs):
            if route.id == first:
                return valid_result("NOT-JSON", 15)
            return valid_result("VALID", 25)

        self.client.handler = handler
        router = RelayRouter(self.runtime)
        text, reason, used = await router.chat_ex_validated(
            system_prompt="sys", prompt="msg", timeout=1.0,
            validator=lambda value: value == "VALID",
        )
        self.assertEqual((text, reason), ("VALID", REASON_OK))
        self.assertEqual(used, "relay:" + second)
        self.assertEqual([call[0] for call in self.client.calls], [first, second])

    async def test_slow_primary_starts_backup_and_first_valid_wins(self):
        slow = await self._add_route("慢线", "slow-hedge")
        fast = await self._add_route("快线", "fast-hedge")
        await self._enable()
        self.runtime.snapshot.policy["initial_wait_seconds"] = 0.05
        self.runtime.snapshot.policy["min_wait_seconds"] = 0.02
        self.runtime.snapshot.policy["jitter_ratio"] = 0.0
        self.runtime.snapshot.policy["total_timeout_seconds"] = 0.5

        async def handler(route, kwargs):
            if route.id == slow:
                await asyncio.sleep(0.25)
                return valid_result("SLOW", 250)
            await asyncio.sleep(0.01)
            return valid_result("FAST", 10)

        self.client.handler = handler
        router = RelayRouter(self.runtime)
        text, reason, used = await router.chat_ex_validated(
            system_prompt="sys", prompt="msg", timeout=1.0,
            validator=lambda value: value in ("SLOW", "FAST"),
        )
        self.assertEqual((text, reason), ("FAST", REASON_OK))
        self.assertEqual(used, "relay:" + fast)
        self.assertEqual([call[0] for call in self.client.calls], [slow, fast])
        session_a = self.client.calls[0][2].get("session_id")
        session_b = self.client.calls[1][2].get("session_id")
        self.assertTrue(session_a)
        self.assertEqual(session_a, session_b)

    async def test_fallback_starts_after_threshold_and_first_valid_wins(self):
        slow = await self._add_route("慢线", "slow")
        await self._enable(fallback_enabled=True, fallback_kind="astrbot", fallback_target="safe", fallback_after_seconds=5.0)
        # 缩短测试时间，不改变生产校验下限。
        self.runtime.snapshot.policy["initial_wait_seconds"] = 2.0
        self.runtime.snapshot.policy["fallback_after_seconds"] = 0.08
        self.runtime.snapshot.policy["total_timeout_seconds"] = 0.5

        async def slow_call(route, kwargs):
            await asyncio.sleep(0.3)
            return valid_result("SLOW", 300)

        async def fallback(**kwargs):
            await asyncio.sleep(0.01)
            return "FALLBACK", "ok"

        self.client.handler = slow_call
        self.runtime.bind_fallback_caller(fallback)
        router = RelayRouter(self.runtime)
        text, reason, used = await router.chat_ex_validated(
            system_prompt="sys", prompt="msg", timeout=1.0,
            validator=lambda value: value in ("SLOW", "FALLBACK"),
        )
        self.assertEqual((text, reason), ("FALLBACK", REASON_OK))
        self.assertEqual(used, "relay-fallback-astrbot:safe")
        self.assertEqual(self.client.calls[0][0], slow)

    async def test_recent_latency_and_failures_drive_ranking(self):
        slow = await self._add_route("慢但成功", "slow-known")
        fast = await self._add_route("快且稳定", "fast-known")
        await self._enable()
        now = self.runtime._wall_now()
        for _ in range(25):
            self.runtime.metrics.record_attempt(
                route_id=slow, generation=1, modality="text", size_band="small",
                outcome="ok", latency_ms=10000,
            )
            self.runtime.metrics.record_attempt(
                route_id=fast, generation=1, modality="text", size_band="small",
                outcome="ok", latency_ms=1000,
            )
        ranked = self.runtime.ranked_candidates("text", size_band="small")
        self.assertEqual([route.id for route, _stats in ranked[:2]], [fast, slow])

    async def test_circuit_opens_and_success_restores_rolling_window(self):
        route_id = await self._add_route("熔断线", "circuit")
        await self._enable(circuit_failures=2, circuit_min_samples=100)
        route = self.runtime.route(route_id)
        for _ in range(2):
            reservation = self.runtime.try_reserve(route, "text")
            self.assertIsNotNone(reservation)
            self.runtime.finish_reservation(
                reservation, outcome="timeout", latency_ms=1000, size_band="small"
            )
        self.assertIsNone(self.runtime.try_reserve(route, "text"))
        self.assertEqual(self.runtime.circuit_status(route, "text")["state"], "cooldown")
        self.runtime.recover_route(route_id)
        reservation = self.runtime.try_reserve(route, "text")
        self.assertIsNotNone(reservation)
        self.runtime.finish_reservation(
            reservation, outcome="ok", latency_ms=500, size_band="small"
        )
        self.assertEqual(self.runtime.circuit_status(route, "text")["state"], "closed")

    async def test_all_routes_cooling_are_immediately_recovered_for_next_review(self):
        first = await self._add_route("冷却 A", "cool-a")
        second = await self._add_route("冷却 B", "cool-b")
        await self._enable(circuit_cooldown_seconds=300.0)
        for route_id in (first, second):
            route = self.runtime.route(route_id)
            reservation = self.runtime.try_reserve(route, "text")
            self.assertIsNotNone(reservation)
            self.runtime.finish_reservation(
                reservation,
                outcome=OUTCOME_RATE_LIMITED,
                latency_ms=100,
                size_band="small",
                retry_after=300.0,
            )
            self.assertEqual(
                self.runtime.circuit_status(route, "text")["state"], "cooldown"
            )

        self.client.handler = lambda route, kwargs: valid_result("VALID", 20)
        router = RelayRouter(self.runtime)
        text, reason, _used = await router.chat_ex_validated(
            system_prompt="sys", prompt="msg", timeout=1.0,
            validator=lambda value: value == "VALID",
        )
        self.assertEqual((text, reason), ("VALID", REASON_OK))
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(
            self.runtime.circuit_status(self.runtime.route(first), "text")["state"], "closed"
        )
        self.assertEqual(
            self.runtime.circuit_status(self.runtime.route(second), "text")["state"], "closed"
        )

    async def test_available_route_does_not_clear_other_route_cooldown(self):
        cooled = await self._add_route("冷却线", "cool-one")
        healthy = await self._add_route("健康线", "healthy-one")
        await self._enable(circuit_cooldown_seconds=300.0)
        route = self.runtime.route(cooled)
        reservation = self.runtime.try_reserve(route, "text")
        self.runtime.finish_reservation(
            reservation,
            outcome=OUTCOME_RATE_LIMITED,
            latency_ms=100,
            size_band="small",
            retry_after=300.0,
        )
        self.assertIsNotNone(self.runtime.route(healthy))
        self.assertEqual(self.runtime.recover_all_if_cooldown_exhausted("text"), 0)
        self.assertEqual(
            self.runtime.circuit_status(route, "text")["state"], "cooldown"
        )

    async def test_rate_limited_attempt_recovers_remaining_cooled_route_in_same_review(self):
        first = await self._add_route("先限流", "limit-first")
        second = await self._add_route("已冷却", "cool-second")
        await self._enable(circuit_cooldown_seconds=300.0, max_attempts=3)

        cooled_route = self.runtime.route(second)
        reservation = self.runtime.try_reserve(cooled_route, "text")
        self.runtime.finish_reservation(
            reservation,
            outcome=OUTCOME_RATE_LIMITED,
            latency_ms=100,
            size_band="small",
            retry_after=300.0,
        )

        def handler(route, kwargs):
            if route.id == first:
                return RelayCallResult(
                    "", OUTCOME_RATE_LIMITED, "rate_limited", "429", 40, retry_after=60.0
                )
            return valid_result("SECOND-OK", 30)

        self.client.handler = handler
        router = RelayRouter(self.runtime)
        text, reason, used = await router.chat_ex_validated(
            system_prompt="sys", prompt="msg", timeout=1.0,
            validator=lambda value: value == "SECOND-OK",
        )
        self.assertEqual((text, reason), ("SECOND-OK", REASON_OK))
        self.assertEqual(used, "relay:" + second)
        self.assertEqual([call[0] for call in self.client.calls], [first, second])

    async def test_last_route_rate_limit_clears_all_cooldowns_before_return(self):
        route_id = await self._add_route("唯一线路", "only-rate-limited")
        await self._enable(circuit_cooldown_seconds=300.0, normal_concurrency=1, max_attempts=1)
        self.client.handler = lambda route, kwargs: RelayCallResult(
            "", OUTCOME_RATE_LIMITED, "rate_limited", "429", 20, retry_after=300.0
        )
        router = RelayRouter(self.runtime)
        text, reason, _used = await router.chat_ex_validated(
            system_prompt="sys", prompt="msg", timeout=1.0,
            validator=lambda value: True,
        )
        self.assertEqual(text, "")
        self.assertEqual(reason, "rate_limited")
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(
            self.runtime.circuit_status(self.runtime.route(route_id), "text")["state"],
            "closed",
        )

    async def test_busy_route_waits_for_released_capacity(self):
        await self._add_route("单并发", "single", concurrency=1)
        await self._enable(normal_concurrency=1, max_attempts=1, capacity_wait_seconds=1.0)
        self.runtime.snapshot.policy["total_timeout_seconds"] = 1.0
        active = 0
        peak = 0

        async def handler(route, kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            try:
                await asyncio.sleep(0.08)
                return valid_result("VALID", 80)
            finally:
                active -= 1

        self.client.handler = handler
        router = RelayRouter(self.runtime)
        results = await asyncio.gather(*[
            router.chat_ex_validated(
                system_prompt="sys", prompt="msg", timeout=1.0,
                validator=lambda value: value == "VALID",
            )
            for _ in range(2)
        ])
        self.assertEqual([item[0] for item in results], ["VALID", "VALID"])
        self.assertEqual(peak, 1)

    async def test_mode_routes_and_aggregates_survive_restart(self):
        route_id = await self._add_route("持久线", "persist")
        await self._enable()
        route = self.runtime.route(route_id)
        reservation = self.runtime.try_reserve(route, "text")
        self.assertIsNotNone(reservation)
        self.runtime.finish_reservation(
            reservation, outcome="ok", latency_ms=800, size_band="small"
        )
        await self.runtime.flush_metrics()
        path = self.runtime.store._path
        await self.runtime.store.close()

        settings2 = Settings({})
        runtime2 = RelayRuntime(store=RelayStore(path), settings=settings2)
        try:
            await runtime2.ensure_initialized()
            self.assertTrue(runtime2.enabled())
            self.assertTrue(settings2.get_bool("llm_relay_enabled", False))
            self.assertIsNotNone(runtime2.route(route_id))
            stats = runtime2.metrics.snapshot(
                runtime2.route(route_id), modality="text", size_band="small",
                policy=runtime2.snapshot.policy,
            )
            self.assertEqual(stats["ok"], 1)
        finally:
            await runtime2.store.close()

    async def test_total_budget_timeout_is_reported_and_counted(self):
        route_id = await self._add_route("超时线", "expired")
        await self._enable()
        self.runtime.total_timeout_seconds = lambda: 0.6
        self.runtime.snapshot.policy["initial_wait_seconds"] = 1.0

        async def handler(route, kwargs):
            await asyncio.sleep(1.0)
            return valid_result("LATE", 300)

        self.client.handler = handler
        router = RelayRouter(self.runtime)
        text, reason, used = await router.chat_ex_validated(
            system_prompt="sys", prompt="msg", timeout=1.0,
            validator=lambda value: value == "LATE",
        )
        self.assertEqual(text, "")
        self.assertEqual(reason, "timeout")
        self.assertEqual(used, "")
        self.runtime.metrics.invalidate_cache()
        stats = self.runtime.metrics.snapshot(
            self.runtime.route(route_id), modality="text", size_band="small",
            policy=self.runtime.snapshot.policy,
        )
        self.assertEqual(stats["timeouts"], 1)

    async def test_fetch_models_reuses_saved_secret_without_changing_config(self):
        route_id = await self._add_route("获取模型", "catalog")
        seen = {}

        async def list_models(route, api_key, timeout=None):
            seen.update(route_id=route.id, api_key=api_key, timeout=timeout)
            return RelayModelsResult(True, ("model-z", "model-a"), elapsed_ms=12)

        self.client.list_models = list_models
        before = self.runtime.snapshot.revision
        result = await self.runtime.fetch_models(
            {
                "base_url": "https://catalog.example/v1", "api_key": "",
                "protocol": "openai_chat", "allow_private": False, "timeout_seconds": 5,
            },
            route_id=route_id,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["models"], ["model-z", "model-a"])
        self.assertEqual(seen["api_key"], "k-获取模型")
        self.assertEqual(seen["route_id"], route_id)
        self.assertEqual(self.runtime.snapshot.revision, before)

    async def test_no_vision_route_returns_undecided_without_call(self):
        await self._add_route("纯文本", "text-only", vision_enabled=False)
        await self._enable()
        router = RelayRouter(self.runtime)
        text, reason, used = await router.chat_ex_validated(
            system_prompt="sys", prompt="msg", timeout=1.0,
            image_urls=("data:image/png;base64,AA==",),
            validator=lambda value: True,
        )
        self.assertEqual(text, "")
        self.assertEqual(reason, REASON_NOT_CONFIGURED)
        self.assertEqual(used, "")
        self.assertEqual(self.client.calls, [])


class RelayHttpClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.requests = []
        self.get_requests = []
        owner = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                owner.requests.append((self.path, dict(self.headers), body))
                if self.path.startswith("/opencode/"):
                    header_map = {key.lower(): value for key, value in self.headers.items()}
                    if not header_map.get("x-opencode-session"):
                        payload = json.dumps({"error": {"message": "Request is missing x-opencode-session and cannot be routed efficiently"}}).encode("utf-8")
                        self.send_response(400)
                    else:
                        payload = json.dumps({"choices": [{"message": {"content": "VALID"}, "finish_reason": "stop"}]}).encode("utf-8")
                        self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                if self.path.startswith("/redirect/"):
                    self.send_response(302)
                    self.send_header("Location", "/ok/chat/completions")
                    self.end_headers()
                    return
                if self.path.startswith("/limited/"):
                    self.send_response(429)
                    self.send_header("Retry-After", "7")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                response = json.dumps({
                    "choices": [{"message": {"content": "VALID"}, "finish_reason": "stop"}]
                }).encode("utf-8")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def do_GET(self):
                owner.get_requests.append((self.path, dict(self.headers)))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                response = json.dumps({
                    "object": "list",
                    "data": [{"id": "model-b"}, {"id": "model-a"}, {"id": "model-b"}],
                }).encode("utf-8")
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *args):
                return

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.server.server_address[1]

    async def asyncTearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    async def test_pinned_http_call_redirect_and_private_gate(self):
        from infra.relay_config import RelayRoute

        async def route(path, allow_private):
            return RelayRoute.from_mapping({
                "id": "r", "name": "r", "base_url": f"http://127.0.0.1:{self.port}{path}",
                "model": "m", "protocol": "openai_chat", "text_enabled": True,
                "vision_enabled": False, "concurrency": 1, "timeout_seconds": 2,
                "allow_private": allow_private, "enabled": True, "generation": 1,
            })

        client = RelayHttpClient()
        blocked = await client.call(
            await route("/ok", False), "secret", system_prompt="sys", prompt="hello", timeout=2
        )
        self.assertEqual(blocked.outcome, OUTCOME_CONFIG_ERROR)
        self.assertEqual(self.requests, [])

        ok = await client.call(
            await route("/ok", True), "secret", system_prompt="sys", prompt="hello", timeout=2
        )
        self.assertEqual(ok.outcome, OUTCOME_OK)
        self.assertEqual(ok.text, "VALID")
        headers = {key.lower(): value for key, value in self.requests[0][1].items()}
        self.assertEqual(headers.get("authorization"), "Bearer secret")
        self.assertNotIn("x-opencode-session", headers)
        self.assertEqual(self.requests[0][0], "/ok/chat/completions")

        redirect = await client.call(
            await route("/redirect", True), "secret", system_prompt="sys", prompt="hello", timeout=2
        )
        self.assertEqual(redirect.outcome, OUTCOME_CONFIG_ERROR)
        self.assertEqual(len(self.requests), 2)  # 没有跟随重定向发送第二个请求

        limited = await client.call(
            await route("/limited", True), "secret", system_prompt="sys", prompt="hello", timeout=2
        )
        self.assertEqual(limited.outcome, OUTCOME_RATE_LIMITED)
        self.assertEqual(limited.retry_after, 7.0)

    async def test_list_models_uses_models_endpoint_and_deduplicates(self):
        from infra.relay_config import RelayRoute

        route = RelayRoute.from_mapping({
            "id": "r", "name": "r", "base_url": f"http://127.0.0.1:{self.port}/v1",
            "model": "unused", "protocol": "openai_chat", "text_enabled": True,
            "vision_enabled": False, "concurrency": 1, "timeout_seconds": 2,
            "allow_private": True, "enabled": True, "generation": 1,
        })
        result = await RelayHttpClient().list_models(route, "secret", timeout=2)
        self.assertTrue(result.ok)
        self.assertEqual(result.models, ("model-a", "model-b"))
        self.assertEqual(self.get_requests[0][0], "/v1/models")
        self.assertEqual(self.get_requests[0][1].get("Authorization"), "Bearer secret")


    async def test_opencode_session_header_is_negotiated_only_when_required(self):
        from infra.relay_config import RelayRoute

        async def route(path, *, generation=1, base_url=""):
            return RelayRoute.from_mapping({
                "id": "r", "name": "r",
                "base_url": base_url or f"http://127.0.0.1:{self.port}{path}",
                "model": "m", "protocol": "openai_chat", "text_enabled": True,
                "vision_enabled": False, "concurrency": 1, "timeout_seconds": 2,
                "allow_private": True, "enabled": True, "generation": generation,
            })

        known_go = await route("", base_url="https://opencode.ai/inference/go/v1")
        generic = await route("")
        self.assertTrue(RelayHttpClient._prefers_opencode_session(known_go))
        self.assertFalse(RelayHttpClient._prefers_opencode_session(generic))

        client = RelayHttpClient()
        wrapped = await route("/opencode")
        first = await client.call(
            wrapped, "secret", system_prompt="sys", prompt="hello", timeout=2
        )
        self.assertEqual(first.outcome, OUTCOME_OK)
        # 第一次不带供应商专用头，收到明确错误后自动补头重试。
        self.assertEqual(len(self.requests), 2)
        first_headers = {key.lower(): value for key, value in self.requests[0][1].items()}
        retry_headers = {key.lower(): value for key, value in self.requests[1][1].items()}
        self.assertNotIn("x-opencode-session", first_headers)
        uuid.UUID(retry_headers["x-opencode-session"])

        # 同一线路代次已记住要求，后续请求直接带头并复用当次会话标识。
        second = await client.call(
            wrapped, "secret", system_prompt="sys", prompt="hello", timeout=2,
            session_id="11111111-1111-4111-8111-111111111111",
        )
        self.assertEqual(second.outcome, OUTCOME_OK)
        self.assertEqual(len(self.requests), 3)
        cached_headers = {key.lower(): value for key, value in self.requests[2][1].items()}
        self.assertEqual(cached_headers["x-opencode-session"], "11111111-1111-4111-8111-111111111111")


class RelayPageAndCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = RelayStore(Path(self.tmp.name) / "relay.db")
        self.settings = Settings({})
        self.runtime = RelayRuntime(store=self.store, settings=self.settings)
        await self.runtime.ensure_initialized()

    async def asyncTearDown(self):
        await self.store.close()
        self.tmp.cleanup()

    async def test_page_never_exposes_secret_and_reports_route_state(self):
        from infra.relay_config import DEFAULT_POLICY

        await self.runtime.save_policy(dict(DEFAULT_POLICY), expected_revision=0)
        await self.runtime.save_route({
            "name": "低价线", "base_url": "https://relay.example/v1", "model": "m1",
            "protocol": "openai_chat", "text_enabled": True, "vision_enabled": False,
            "concurrency": 4, "timeout_seconds": 30, "allow_private": False,
            "enabled": True, "api_key": "super-secret-value",
        }, route_id="", expected_revision=self.runtime.snapshot.revision)
        page = await build_relay_page(
            {"relay": self.runtime, "clock": __import__("infra.clock", fromlist=["FrozenClock"]).FrozenClock(1000.0),
             "context": None, "settings": self.settings},
            modality="text", time_range="24h",
        )
        self.assertEqual(page["mode"], "astrbot")
        self.assertEqual(page["routes"][0]["name"], "低价线")
        self.assertTrue(page["routes"][0]["has_key"])
        self.assertNotIn("super-secret-value", str(page))

    async def test_relay_metrics_cleanup_requires_confirmation_for_all(self):
        await self.store.upsert_metrics([{
            "route_id": "old", "generation": 1, "modality": "text", "size_band": "small",
            "bucket_ts": int(time.time()) - 10 * 86400,
            "ok_count": 1, "latency_bins": [0] * 16, "latency_sum_ms": 100.0,
        }])
        services = {"relay": self.runtime}
        denied = await run_purge(services, target="relay_metrics", scope="all", confirm="")
        self.assertFalse(denied["ok"])
        older = await run_purge(services, target="relay_metrics", scope="older")
        self.assertTrue(older["ok"])
        self.assertEqual(older["removed"], 1)
        self.assertEqual(await self.store.count_metrics(), 0)

    async def test_routes_are_registered_and_cleanup_target_exists(self):
        for route in ("relay/page", "relay/policy_save", "relay/route_save",
                      "relay/route_enable", "relay/route_delete", "relay/models", "relay/test", "relay/recover"):
            self.assertIsNotNone(method_of(route), route)
        self.assertEqual(method_of("relay/page"), ["GET"])
        self.assertEqual(method_of("relay/policy_save"), ["POST"])
        self.assertIn("relay_metrics", TARGETS)
        self.assertIn("older", TARGETS["relay_metrics"]["scopes"])


class LlmRuleRelayIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_rule_hands_parser_to_validated_port_before_accepting_reply(self):
        good = '{"violation":false,"severity":0,"category":"","reason":"正常"}'

        class Port:
            def __init__(self):
                self.seen = None
                self.bad_ok = None

            async def chat_ex_validated(self, **kwargs):
                self.seen = kwargs
                validator = kwargs["validator"]
                self.bad_ok = validator("not json")
                self.good_ok = validator(good)
                return good, "ok", "relay:test"

        port = Port()
        settings = Settings(default_settings())
        ctx = RuleContext(
            settings=settings,
            policy=EffectivePolicy(),
            now=1.0,
            extra={"llm": port},
            materials={"audit_text": "测试消息"},
        )
        envelope = MessageEnvelope(
            platform="qq_official", platform_id="bot", group_ref="g",
            sender_ref="u", sender_name="user", message_id="m1",
            text="测试消息", timestamp=1.0,
        )
        result = await LlmRule().evaluate(envelope, ctx)
        self.assertTrue(port.good_ok)
        self.assertIs(result.verdict, Verdict.PASS)
        self.assertIsNotNone(port.seen)
        self.assertFalse(port.bad_ok)


class RelayValidationTests(unittest.TestCase):
    def test_relay_total_budget_replaces_chain_budget_only_in_relay_mode(self):
        from core.stage_budgets import judge_rule_budget

        normal = Settings({"llm_relay_enabled": False})
        relay = Settings({"llm_relay_enabled": True, "advanced.relay_total_timeout_seconds": 30})
        self.assertGreater(judge_rule_budget(normal, floor=8, candidates=6), 35)
        self.assertEqual(judge_rule_budget(relay, floor=8, candidates=6), 35.0)

    def test_fallback_requires_time_to_respond_inside_total_budget(self):
        base = {
            **DEFAULT_POLICY,
            "total_timeout_seconds": 10.0,
            "fallback_enabled": True,
            "fallback_kind": "astrbot",
            "fallback_target": "backup",
            "fallback_after_seconds": 9.0,
        }
        self.assertEqual(validate_policy(base)["fallback_after_seconds"], 9.0)
        with self.assertRaises(RelayConfigError):
            validate_policy({**base, "fallback_after_seconds": 9.5})

    def test_rejects_private_address_and_unsafe_url(self):
        self.assertTrue(address_is_blocked("127.0.0.1"))
        self.assertTrue(address_is_blocked("10.0.0.8"))
        with self.assertRaises(RelayConfigError):
            validate_policy({**DEFAULT_POLICY, "normal_concurrency": 2, "max_attempts": 1})


if __name__ == "__main__":
    unittest.main()
