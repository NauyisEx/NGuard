"""中转站运行态：配置快照、熔断、并发位置与历史排序。"""

from __future__ import annotations

import asyncio
import random
import time
from collections import deque
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from core.log import get_logger
from core.llm_reasons import REASON_INVALID_OUTPUT, REASON_OK
from infra.relay_client import (
    OUTCOME_CONFIG_ERROR,
    OUTCOME_CONTENT_FILTER,
    OUTCOME_HTTP_ERROR,
    OUTCOME_INVALID,
    OUTCOME_NETWORK,
    OUTCOME_OK,
    OUTCOME_RATE_LIMITED,
    OUTCOME_TIMEOUT,
    RelayCallResult,
    RelayHttpClient,
    TEST_IMAGE_DATA_URI,
    test_prompt,
)
from infra.relay_config import (
    DEFAULT_POLICY,
    RelayConfigError,
    RelayRoute,
    RelaySnapshot,
    default_snapshot,
    normalize_base_url,
    validate_policy,
    validate_route_payload,
    validate_secret,
)
from infra.relay_metrics import RelayMetrics
from infra.relay_store import RelayRevisionConflict, RelayStore

_log = get_logger()

MODE_SETTING = "llm_relay_enabled"
TOTAL_TIMEOUT_SETTING = "advanced.relay_total_timeout_seconds"
MODALITIES = ("text", "vision")
SIZE_BANDS = ("small", "medium", "large")


@dataclass
class _Circuit:
    state: str = "closed"
    consecutive_failures: int = 0
    recent: deque[bool] = None  # type: ignore[assignment]
    open_until: float = 0.0
    cooldown: float = 30.0
    probe_inflight: bool = False

    def __post_init__(self) -> None:
        if self.recent is None:
            self.recent = deque(maxlen=50)


@dataclass(frozen=True)
class Reservation:
    route: RelayRoute
    modality: str
    force: bool
    half_open_probe: bool
    started_mono: float


class RelayRuntime:
    def __init__(
        self,
        *,
        store: RelayStore,
        settings: Any,
        client: RelayHttpClient | None = None,
        wall_now: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        rng: random.Random | None = None,
    ) -> None:
        self.store = store
        self.settings = settings
        self.client = client or RelayHttpClient()
        self._wall_now = wall_now
        self._monotonic = monotonic
        self._rng = rng or random.Random()
        self.metrics = RelayMetrics(store, wall_now=wall_now)
        self._snapshot = default_snapshot()
        self._secrets: dict[str, str] = {}
        self._init_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._metrics_io_lock = asyncio.Lock()
        self._initialized = False
        self._config_errors: set[tuple[str, int]] = set()
        self._circuits: dict[tuple[str, int, str], _Circuit] = {}
        self._last_cooldown_recovery_notice: dict[str, float] = {}
        self._in_flight: dict[tuple[str, int, str], int] = {}
        self._slot_waiters: set[asyncio.Event] = set()
        self._sequence = 0
        self._fallback_caller: Callable[..., Any] | None = None

    def bind_fallback_caller(self, caller: Callable[..., Any] | None) -> None:
        self._fallback_caller = caller

    @property
    def snapshot(self) -> RelaySnapshot:
        return self._snapshot

    def enabled(self) -> bool:
        # 配置快照是唯一来源；Settings 只是给同步预算推导看的镜像。
        return bool(self._snapshot.policy.get("mode_enabled", False))

    def total_timeout_seconds(self) -> float:
        try:
            value = float(self._snapshot.policy.get("total_timeout_seconds", 30.0))
        except Exception:
            value = 30.0
        return max(5.0, min(120.0, value))

    def _sync_settings_mirror(self) -> None:
        """把模式与总预算写入共享 Settings，供同步阶段预算推导读取。"""
        try:
            values = dict(self.settings.as_dict())
        except Exception:
            values = {}
        values[MODE_SETTING] = bool(self.enabled())
        values[TOTAL_TIMEOUT_SETTING] = float(self.total_timeout_seconds())
        try:
            self.settings.replace_values(values)
        except Exception:
            _log.warning("[N-Guard] 同步中转站模式镜像到共享设置失败")

    async def ensure_initialized(self) -> None:
        if self._initialized:
            return
        async with self._init_lock:
            if self._initialized:
                return
            ok = await self.store.initialize()
            if not ok:
                return
            state = await self.store.load_state()
            self._apply_loaded_state(state)
            await self.metrics.initialize(float(self._snapshot.policy.get("stats_lookback_hours", 24)))
            self._initialized = True

    def _apply_loaded_state(
        self,
        state: tuple[int, dict[str, Any], list[dict[str, Any]], dict[str, str]],
    ) -> None:
        revision, raw_policy, raw_routes, secrets = state
        try:
            policy = validate_policy(
                raw_policy or DEFAULT_POLICY,
                total_timeout_seconds=self.total_timeout_seconds(),
            )
        except RelayConfigError as exc:
            _log.warning("[N-Guard] 中转站策略无效，已使用安全默认值：%s", exc)
            policy = validate_policy(DEFAULT_POLICY)
        routes: list[RelayRoute] = []
        for row in raw_routes:
            try:
                normalized = validate_route_payload(
                    {
                        **row,
                        "text_enabled": bool(row.get("text_enabled", True)),
                        "vision_enabled": bool(row.get("vision_enabled", False)),
                        "allow_private": bool(row.get("allow_private", False)),
                        "enabled": bool(row.get("enabled", True)),
                        "api_key": "",
                    },
                    creating=False,
                )
                merged = {**row, **normalized}
                route = RelayRoute.from_mapping(merged)
                if route.id:
                    routes.append(route)
            except Exception as exc:  # noqa: BLE001 - 单条坏配置隔离
                _log.warning(
                    "[N-Guard] 忽略一条无效的中转站线路 %s：%s",
                    str(row.get("id") or "?"),
                    type(exc).__name__,
                )
        self._snapshot = RelaySnapshot(
            revision=max(0, int(revision)), policy=policy, routes=tuple(routes)
        )
        self._secrets = {str(k): str(v or "") for k, v in secrets.items()}
        self._sync_settings_mirror()

    async def _reload_locked(self) -> None:
        state = await self.store.load_state()
        self._apply_loaded_state(state)

    async def reload(self) -> None:
        await self.ensure_initialized()
        async with self._write_lock:
            await self._reload_locked()

    def route(self, route_id: str) -> RelayRoute | None:
        target = str(route_id or "")
        for route in self._snapshot.routes:
            if route.id == target:
                return route
        return None

    def secret_for(self, route_id: str) -> str:
        return self._secrets.get(str(route_id), "")

    def _has_usable_route(self, routes: Sequence[RelayRoute], secrets: Mapping[str, str]) -> bool:
        return any(
            route.enabled
            and bool(secrets.get(route.id))
            and (route.text_enabled or route.vision_enabled)
            for route in routes
        )

    async def save_policy(
        self, raw: Mapping[str, Any], *, expected_revision: int
    ) -> int:
        await self.ensure_initialized()
        if not self._initialized:
            raise RuntimeError("中转站存储未就绪")
        policy = validate_policy(raw)
        if policy.get("mode_enabled") and not self._has_usable_route(
            self._snapshot.routes, self._secrets
        ):
            raise RelayConfigError("启用中转站模式前至少需要一条启用且已保存密钥的线路")
        if policy.get("fallback_enabled") and policy.get("fallback_kind") == "relay":
            route = self.route(str(policy.get("fallback_target") or ""))
            if route is None:
                raise RelayConfigError("所选中转兜底线路不存在")
            if not route.enabled or not (route.text_enabled or route.vision_enabled):
                raise RelayConfigError("中转兜底线路必须处于启用状态并支持至少一种内容")
            if not self.secret_for(route.id):
                raise RelayConfigError("中转兜底线路尚未保存 API 密钥")
        async with self._write_lock:
            revision = await self.store.save_policy(
                policy, expected_revision=int(expected_revision), now=self._wall_now()
            )
            await self._reload_locked()
            await self.metrics.ensure_lookback(
                float(self.snapshot.policy.get("stats_lookback_hours", 24.0))
            )
            return revision

    async def save_route(
        self,
        raw: Mapping[str, Any],
        *,
        route_id: str = "",
        expected_revision: int,
    ) -> dict[str, Any]:
        await self.ensure_initialized()
        if not self._initialized:
            raise RuntimeError("中转站存储未就绪")
        creating = not bool(str(route_id or "").strip())
        existing = self.route(route_id) if not creating else None
        if not creating and existing is None:
            raise KeyError("线路不存在")
        payload = validate_route_payload(raw, creating=creating)
        if self.enabled():
            prospective = [route for route in self._snapshot.routes if route.id != (existing.id if existing else "")]
            prospective.append(
                RelayRoute.from_mapping(
                    {
                        **payload,
                        "id": existing.id if existing else "__new__",
                        "generation": existing.generation if existing else 1,
                        "position": existing.position if existing else 0,
                    }
                )
            )
            secrets = dict(self._secrets)
            if existing is not None:
                secrets.pop(existing.id, None)
            key_for_check = str(payload.get("api_key") or (self.secret_for(existing.id) if existing else ""))
            secrets["__new__" if existing is None else existing.id] = key_for_check
            if not self._has_usable_route(prospective, secrets):
                raise RelayConfigError("中转站模式正在启用，至少需要保留一条启用线路；请先切回 AstrBot 模型")
        async with self._write_lock:
            result = await self.store.save_route(
                payload,
                route_id=str(route_id or ""),
                expected_revision=int(expected_revision),
                now=self._wall_now(),
            )
            new_id = str(result["route_id"])
            self._config_errors = {
                key for key in self._config_errors if key[0] != new_id
            }
            for key in list(self._circuits):
                if key[0] == new_id:
                    self._circuits.pop(key, None)
            await self._reload_locked()
            return result

    async def set_route_enabled(
        self, route_id: str, enabled: bool, *, expected_revision: int
    ) -> int:
        await self.ensure_initialized()
        if not self._initialized:
            raise RuntimeError("中转站存储未就绪")
        if self.enabled() and not enabled:
            route = self.route(route_id)
            if route is not None:
                remaining = [r for r in self._snapshot.routes if r.id != route.id]
                if not self._has_usable_route(remaining, self._secrets):
                    raise RelayConfigError("中转站模式正在启用，不能停用最后一条可用线路；请先切回 AstrBot 模型")
        async with self._write_lock:
            revision = await self.store.set_route_enabled(
                route_id,
                enabled,
                expected_revision=int(expected_revision),
                now=self._wall_now(),
            )
            await self._reload_locked()
            return revision

    async def delete_route(
        self,
        route_id: str,
        *,
        delete_stats: bool,
        expected_revision: int,
    ) -> int:
        await self.ensure_initialized()
        if not self._initialized:
            raise RuntimeError("中转站存储未就绪")
        if self.enabled():
            route = self.route(route_id)
            if route is not None and route.enabled:
                remaining = [r for r in self._snapshot.routes if r.id != route.id]
                if not self._has_usable_route(remaining, self._secrets):
                    raise RelayConfigError("中转站模式正在启用，不能删除最后一条可用线路；请先切回 AstrBot 模型")
        async with self._write_lock:
            revision = await self.store.delete_route(
                route_id,
                delete_stats=delete_stats,
                expected_revision=int(expected_revision),
                now=self._wall_now(),
            )
            self._config_errors = {key for key in self._config_errors if key[0] != route_id}
            for key in list(self._circuits):
                if key[0] == route_id:
                    self._circuits.pop(key, None)
            await self._reload_locked()
            return revision

    async def fetch_models(
        self,
        raw: Mapping[str, Any],
        *,
        route_id: str = "",
    ) -> dict[str, Any]:
        """按页面当前地址、密钥与安全选项向上游查询模型列表，不保存配置。"""
        await self.ensure_initialized()
        existing = self.route(route_id) if route_id else None
        if route_id and existing is None:
            raise KeyError("线路不存在")
        base_raw = raw.get("base_url") if raw.get("base_url") else (
            existing.base_url if existing is not None else ""
        )
        base_url = normalize_base_url(base_raw)
        protocol = str(raw.get("protocol") or (existing.protocol if existing else "openai_chat"))
        if protocol != "openai_chat":
            raise RelayConfigError("不支持的接口类型")
        allow_private = raw.get("allow_private", existing.allow_private if existing else False)
        if not isinstance(allow_private, bool):
            raise RelayConfigError("允许本机或内网地址必须是布尔值")
        if base_url.startswith("http://") and not allow_private:
            raise RelayConfigError("公网中转站必须使用 HTTPS；HTTP 仅用于已显式允许的本机或内网地址")
        candidate_secret = validate_secret(raw.get("api_key"), required=False)
        api_key = candidate_secret or (self.secret_for(existing.id) if existing else "")
        if not api_key:
            raise RelayConfigError("获取模型列表前需要填写或保存 API 密钥")
        timeout_raw = raw.get("timeout_seconds", existing.timeout_seconds if existing else 20.0)
        try:
            timeout = max(1.0, min(20.0, float(timeout_raw)))
        except (TypeError, ValueError):
            timeout = 20.0
        temp = RelayRoute.from_mapping(
            {
                "id": existing.id if existing else "__model_catalog__",
                "name": existing.name if existing else "模型列表",
                "base_url": base_url,
                "model": "__catalog__",
                "protocol": protocol,
                "text_enabled": True,
                "vision_enabled": False,
                "concurrency": 1,
                "timeout_seconds": timeout,
                "allow_private": allow_private,
                "enabled": True,
                "generation": existing.generation if existing else 1,
            }
        )
        result = await self.client.list_models(temp, api_key, timeout=timeout)
        return {
            "ok": bool(result.ok),
            "models": list(result.models),
            "code": result.code,
            "detail": result.detail,
            "latency_ms": result.elapsed_ms,
            "truncated": bool(result.truncated),
        }

    async def test_route(
        self,
        raw: Mapping[str, Any],
        *,
        route_id: str,
        validator: Callable[[str], bool],
    ) -> dict[str, Any]:
        await self.ensure_initialized()
        creating = not bool(str(route_id or "").strip())
        existing = self.route(route_id) if route_id else None
        data = dict(raw)
        if not data.get("api_key") and existing is not None:
            data["api_key"] = self.secret_for(existing.id)
        payload = validate_route_payload(data, creating=creating)
        temp = RelayRoute.from_mapping(
            {
                **payload,
                "id": existing.id if existing else "test",
                "generation": existing.generation if existing else 1,
                "position": 0,
            }
        )
        system_prompt, prompt = test_prompt()
        result = await self.client.call(
            temp,
            str(payload.get("api_key") or ""),
            system_prompt=system_prompt,
            prompt=prompt,
            image_urls=(TEST_IMAGE_DATA_URI,) if temp.vision_enabled else (),
            timeout=min(temp.timeout_seconds, 20.0),
        )
        ok = result.outcome == OUTCOME_OK
        code = result.reason if ok else result.outcome
        detail = result.detail
        if ok:
            try:
                valid = bool(validator(result.text))
            except Exception:
                valid = False
            if not valid:
                ok = False
                code = REASON_INVALID_OUTPUT
                detail = "请求成功，但回复没有通过审核结果格式校验"
        if existing is not None:
            try:
                await self.store.record_test(
                    existing.id,
                    ok=ok,
                    code=code,
                    latency_ms=result.elapsed_ms,
                    now=self._wall_now(),
                )
            except Exception:
                pass
            if ok:
                self._config_errors = {
                    key for key in self._config_errors if key[0] != existing.id
                }
            await self.reload()
        return {
            "ok": ok,
            "code": code,
            "detail": detail,
            "latency_ms": result.elapsed_ms,
        }

    async def flush_metrics(self) -> int:
        await self.ensure_initialized()
        async with self._metrics_io_lock:
            return await self.metrics.flush()

    async def clear_metrics(self, *, before_ts: float | None = None) -> int:
        await self.ensure_initialized()
        async with self._metrics_io_lock:
            removed = await self.store.purge_metrics(
                float(self._wall_now() + 1) if before_ts is None else float(before_ts)
            )
            self.metrics.clear_memory(before_ts=before_ts)
            return int(removed)

    async def purge_metrics(self, before_ts: float, *, route_id: str = "") -> int:
        await self.ensure_initialized()
        async with self._metrics_io_lock:
            return await self.store.purge_metrics(before_ts, route_id=route_id)

    def size_band(self, prompt: str, image_count: int = 0) -> str:
        size = len(prompt or "") + max(0, int(image_count)) * 1400
        if size > 16000:
            return "large"
        if size > 4000:
            return "medium"
        return "small"

    def _circuit(self, route: RelayRoute, modality: str) -> _Circuit:
        key = (route.id, route.generation, modality)
        circuit = self._circuits.get(key)
        if circuit is None:
            base = float(self._snapshot.policy.get("circuit_cooldown_seconds", 30))
            circuit = _Circuit(cooldown=base)
            self._circuits[key] = circuit
        return circuit

    def circuit_status(
        self,
        route: RelayRoute,
        modality: str,
        *,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        now = self._monotonic() if now_mono is None else float(now_mono)
        circuit = self._circuit(route, modality)
        if (route.id, route.generation) in self._config_errors:
            return {"state": "config_error", "remaining": 0.0}
        if circuit.state == "open" and now < circuit.open_until:
            return {"state": "cooldown", "remaining": max(0.0, circuit.open_until - now)}
        if circuit.state == "half_open":
            return {"state": "probing", "remaining": 0.0}
        if circuit.state == "open":
            return {"state": "probing", "remaining": 0.0}
        return {"state": "closed", "remaining": 0.0}

    def _circuit_allows(self, route: RelayRoute, modality: str, *, force: bool = False) -> tuple[bool, bool]:
        if force:
            return True, False
        if (route.id, route.generation) in self._config_errors:
            return False, False
        now = self._monotonic()
        circuit = self._circuit(route, modality)
        if circuit.state == "closed":
            return True, False
        if circuit.state == "open":
            if now < circuit.open_until:
                return False, False
            circuit.state = "half_open"
            circuit.probe_inflight = True
            return True, True
        if circuit.state == "half_open":
            if circuit.probe_inflight:
                return False, False
            circuit.probe_inflight = True
            return True, True
        return False, False

    def try_reserve(
        self,
        route: RelayRoute,
        modality: str,
        *,
        force: bool = False,
    ) -> Reservation | None:
        if not force:
            if not route.enabled or not route.supports(modality):
                return None
        key = (route.id, route.generation, modality)
        in_flight = self._in_flight.get(key, 0)
        if not force and in_flight >= route.concurrency:
            return None
        allowed, probe = self._circuit_allows(route, modality, force=force)
        if not allowed:
            return None
        self._in_flight[key] = in_flight + 1
        return Reservation(
            route=route,
            modality=modality,
            force=bool(force),
            half_open_probe=bool(probe),
            started_mono=self._monotonic(),
        )

    def cancel_reservation(self, reservation: Reservation) -> None:
        key = (reservation.route.id, reservation.route.generation, reservation.modality)
        self._in_flight[key] = max(0, self._in_flight.get(key, 0) - 1)
        if self._slot_waiters:
            waiter = self._slot_waiters.pop()
            waiter.set()
        if reservation.half_open_probe:
            circuit = self._circuit(reservation.route, reservation.modality)
            if circuit.state == "half_open":
                circuit.probe_inflight = False

    async def wait_for_slot(self, timeout: float) -> bool:
        """等待任一线路释放并发位置。通知是点对点的，只唤醒一个等待者。"""
        budget = max(0.0, float(timeout))
        if budget <= 0:
            return False
        event = asyncio.Event()
        self._slot_waiters.add(event)
        try:
            await asyncio.wait_for(event.wait(), timeout=budget)
            return True
        except asyncio.TimeoutError:
            return False
        finally:
            self._slot_waiters.discard(event)

    def finish_reservation(
        self,
        reservation: Reservation,
        *,
        outcome: str,
        latency_ms: int,
        size_band: str,
        extra: bool = False,
        retry_after: float | None = None,
    ) -> None:
        route = reservation.route
        self.metrics.record_attempt(
            route_id=route.id,
            generation=route.generation,
            modality=reservation.modality,
            size_band=size_band,
            outcome=outcome,
            latency_ms=int(latency_ms),
            extra=extra,
        )
        self._note_circuit(route, reservation.modality, outcome, retry_after)
        self.cancel_reservation(reservation)

    def _note_circuit(
        self,
        route: RelayRoute,
        modality: str,
        outcome: str,
        retry_after: float | None = None,
    ) -> None:
        policy = self._snapshot.policy
        circuit = self._circuit(route, modality)
        now = self._monotonic()
        if outcome == OUTCOME_OK:
            circuit.state = "closed"
            circuit.consecutive_failures = 0
            circuit.recent.append(True)
            circuit.open_until = 0.0
            circuit.probe_inflight = False
            circuit.cooldown = float(policy.get("circuit_cooldown_seconds", 30))
            return
        if outcome == OUTCOME_CONFIG_ERROR:
            self._config_errors.add((route.id, route.generation))
            circuit.state = "open"
            circuit.open_until = float("inf")
            circuit.probe_inflight = False
            return
        circuit.consecutive_failures += 1
        circuit.recent.append(False)
        circuit.probe_inflight = False
        base = float(policy.get("circuit_cooldown_seconds", 30))
        max_cooldown = float(policy.get("circuit_max_cooldown_seconds", 300))
        was_open_or_probe = circuit.state in ("open", "half_open")
        if outcome == OUTCOME_RATE_LIMITED:
            cooldown = max(1.0, min(3600.0, float(retry_after or base)))
            circuit.cooldown = cooldown
            circuit.state = "open"
            circuit.open_until = now + cooldown
            return
        threshold = int(policy.get("circuit_failures", 5))
        min_samples = int(policy.get("circuit_min_samples", 10))
        ratio = float(policy.get("circuit_failure_ratio", 0.6))
        hit_ratio = len(circuit.recent) >= min_samples and (
            circuit.recent.count(False) / max(1, len(circuit.recent)) >= ratio
        )
        if circuit.consecutive_failures >= threshold or hit_ratio:
            if was_open_or_probe:
                circuit.cooldown = min(max_cooldown, max(base, circuit.cooldown * 2.0))
            else:
                circuit.cooldown = base
            circuit.state = "open"
            circuit.open_until = now + circuit.cooldown

    def clear_config_error(self, route_id: str) -> None:
        self._config_errors = {key for key in self._config_errors if key[0] != route_id}

    def recover_route(self, route_id: str, modality: str = "") -> int:
        cleared = 0
        for key in list(self._circuits):
            if key[0] == route_id and (not modality or key[2] == modality):
                self._circuits.pop(key, None)
                cleared += 1
        self.clear_config_error(route_id)
        return cleared

    def recover_all_if_cooldown_exhausted(
        self,
        modality: str,
        *,
        snapshot: RelaySnapshot | None = None,
    ) -> int:
        """当所有非配置错误的可选线路都在冷却时，立即全部恢复一次。

        只要还有一条正常线路、半开探针或可等待并发的线路，就不会触发。
        配置错误线路不参与该兜底，也不清除其配置错误标记。
        """
        snap = snapshot or self._snapshot
        candidates = [
            route for route in snap.routes
            if route.enabled and route.supports(modality)
        ]
        recoverable = [
            route for route in candidates
            if (route.id, route.generation) not in self._config_errors
        ]
        if not recoverable:
            return 0
        now = self._monotonic()
        states = [
            self.circuit_status(route, modality, now_mono=now).get("state")
            for route in recoverable
        ]
        if not all(state == "cooldown" for state in states):
            return 0
        for route in recoverable:
            self._circuits.pop((route.id, route.generation, modality), None)
        last_notice = self._last_cooldown_recovery_notice.get(modality, 0.0)
        if now - last_notice >= 30.0:
            self._last_cooldown_recovery_notice[modality] = now
            _log.warning(
                "[N-Guard] 可选中转线路全部处于限流/冷却，已立即恢复 %d 条线路并重新尝试（%s）",
                len(recoverable),
                modality,
            )
        return len(recoverable)

    def in_flight(self, route: RelayRoute, modality: str) -> int:
        return int(self._in_flight.get((route.id, route.generation, modality), 0))

    def ranked_candidates(
        self,
        modality: str,
        *,
        size_band: str,
        snapshot: RelaySnapshot | None = None,
    ) -> list[tuple[RelayRoute, dict[str, Any]]]:
        snap = snapshot or self._snapshot
        policy = snap.policy
        known: list[tuple[RelayRoute, dict[str, Any]]] = []
        cold: list[tuple[RelayRoute, dict[str, Any]]] = []
        for route in snap.routes:
            if not route.enabled or not route.supports(modality):
                continue
            stats = self.metrics.snapshot(
                route,
                modality=modality,
                size_band=size_band,
                policy=policy,
            )
            (known if stats.get("known") else cold).append((route, stats))
        known.sort(
            key=lambda item: (
                -float(item[1].get("score", 0.0)),
                float(item[1].get("p90_ms", 0.0)),
                item[0].position,
            )
        )
        cold.sort(key=lambda item: item[0].position)
        self._sequence += 1
        explore = float(policy.get("explore_ratio", 0.05))
        if cold and explore > 0 and self._rng.random() < explore:
            chosen = cold[0]
            rest = cold[1:] + known
            return [chosen] + rest
        return known + cold

    def adaptive_wait_seconds(
        self,
        route: RelayRoute,
        *,
        stats: Mapping[str, Any],
        policy: Mapping[str, Any],
        remaining: float,
    ) -> float:
        if stats.get("known") and float(stats.get("p90_ms", 0)) > 0:
            value = (float(stats["p90_ms"]) / 1000.0) * float(
                policy.get("wait_multiplier", 1.15)
            )
        else:
            value = float(policy.get("initial_wait_seconds", 8.0))
        lower = float(policy.get("min_wait_seconds", 2.0))
        jitter = max(0.0, min(0.5, float(policy.get("jitter_ratio", 0.1))))
        if jitter:
            value *= 1.0 + self._rng.uniform(-jitter, jitter)
        value = max(lower, min(route.timeout_seconds, value))
        return max(0.1, min(float(remaining), value))

    def status_snapshot(self, route: RelayRoute, modality: str) -> dict[str, Any]:
        circuit = self.circuit_status(route, modality)
        return {
            **circuit,
            "in_flight": self.in_flight(route, modality),
        }

    def fallback_caller(self) -> Callable[..., Any] | None:
        return self._fallback_caller

    def record_fallback_trigger(self) -> None:
        self.metrics.record_fallback_trigger()

    def record_extra(self, reservation: Reservation, size_band: str) -> None:
        route = reservation.route
        self.metrics.record_extra(
            route_id=route.id,
            generation=route.generation,
            modality=reservation.modality,
            size_band=size_band,
        )


__all__ = [
    "MODE_SETTING",
    "MODALITIES",
    "RelayRuntime",
    "Reservation",
    "SIZE_BANDS",
    "TOTAL_TIMEOUT_SETTING",
]
