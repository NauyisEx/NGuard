"""中转站调度器与可手动切换的模型端口。"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

from core.llm_reasons import (
    REASON_BUSY,
    REASON_EMPTY,
    REASON_ERROR,
    REASON_INVALID_OUTPUT,
    REASON_NETWORK_DOWN,
    REASON_NOT_CONFIGURED,
    REASON_OK,
    REASON_RATE_LIMITED,
    REASON_TIMEOUT,
)
from core.log import get_logger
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
)
from infra.relay_config import RelaySnapshot
from infra.relay_runtime import RelayRuntime, Reservation

_log = get_logger()


@dataclass
class _Active:
    task: asyncio.Task[Any]
    reservation: Reservation | None
    kind: str
    label: str
    hedge_due: float
    hedge_triggered: bool = False
    started: float = 0.0


class RelayRouter:
    def __init__(self, runtime: RelayRuntime) -> None:
        self.runtime = runtime
        self.last_detail = ""

    async def chat_ex(
        self,
        *,
        system_prompt: str,
        prompt: str,
        timeout: float,
        provider_id: str = "",
        image_urls: Sequence[str] = (),
        fallbacks: Sequence[str] = (),
    ) -> tuple[str, str, str]:
        return await self.chat_ex_validated(
            system_prompt=system_prompt,
            prompt=prompt,
            timeout=timeout,
            provider_id=provider_id,
            image_urls=image_urls,
            fallbacks=fallbacks,
            validator=None,
        )

    async def chat_ex_validated(
        self,
        *,
        system_prompt: str,
        prompt: str,
        timeout: float,
        provider_id: str = "",
        image_urls: Sequence[str] = (),
        fallbacks: Sequence[str] = (),
        validator: Callable[[str], bool] | None = None,
    ) -> tuple[str, str, str]:
        """在总预算内有限并行地获取首个通过业务校验的回复。"""
        del timeout, provider_id, fallbacks  # 中转站模式由本调度器独占预算与路由
        await self.runtime.ensure_initialized()
        snapshot = self.runtime.snapshot
        policy = snapshot.policy
        images = tuple(str(x) for x in (image_urls or ()) if isinstance(x, str) and x)
        modality = "vision" if images else "text"
        if not str(system_prompt or "").strip() or not str(prompt or "").strip():
            self.last_detail = "送审提示词为空"
            return "", REASON_NOT_CONFIGURED, ""
        if len(images) > 32:
            self.last_detail = "送审图片数量超过 32"
            return "", REASON_ERROR, ""
        if not any(route.enabled and route.supports(modality) for route in snapshot.routes):
            self.last_detail = "没有支持当前内容类型的中转线路"
            return "", REASON_NOT_CONFIGURED, ""

        band = self.runtime.size_band(prompt, len(images))
        total_budget = self.runtime.total_timeout_seconds()
        start = time.monotonic()
        deadline = start + total_budget
        # 同一次逻辑审核的所有线路尝试共享该会话标识；下一次审核生成新的 ID。
        review_session_id = str(uuid.uuid4())
        capacity_deadline = min(
            deadline,
            start + max(0.0, float(policy.get("capacity_wait_seconds", 3.0))),
        )
        ranked = self.runtime.ranked_candidates(
            modality, size_band=band, snapshot=snapshot
        )
        active: dict[asyncio.Task[Any], _Active] = {}
        attempted_ids: set[str] = set()
        attempted_count = 0
        max_attempts = int(policy.get("max_attempts", 3))
        normal_concurrency = int(policy.get("normal_concurrency", 2))
        last_reason = REASON_NOT_CONFIGURED
        last_detail = ""

        def remaining() -> float:
            return max(0.0, deadline - time.monotonic())

        def launch_normal() -> bool:
            nonlocal attempted_count
            if attempted_count >= max_attempts or remaining() < 0.5:
                return False
            for route, stats in ranked:
                if route.id in attempted_ids or not route.supports(modality):
                    continue
                reservation = self.runtime.try_reserve(route, modality)
                if reservation is None:
                    continue
                attempted_ids.add(route.id)
                attempted_count += 1
                now = time.monotonic()
                wait = self.runtime.adaptive_wait_seconds(
                    route, stats=stats, policy=policy, remaining=remaining()
                )
                task = asyncio.create_task(
                    self._call_route(
                        route,
                        modality=modality,
                        system_prompt=system_prompt,
                        prompt=prompt,
                        images=images,
                        validator=validator,
                        deadline=deadline,
                        session_id=review_session_id,
                    )
                )
                active[task] = _Active(
                    task=task,
                    reservation=reservation,
                    kind="normal",
                    label="relay:" + route.id,
                    hedge_due=now + wait,
                    started=now,
                )
                if attempted_count > 1:
                    self.runtime.record_extra(reservation, band)
                return True
            return False

        def launch_or_recover() -> bool:
            if launch_normal():
                return True
            has_untried = any(route.id not in attempted_ids for route, _stats in ranked)
            if (
                not has_untried
                or attempted_count >= max_attempts
                or remaining() < 0.5
            ):
                return False
            recovered = self.runtime.recover_all_if_cooldown_exhausted(
                modality, snapshot=snapshot
            )
            if recovered <= 0:
                return False
            return launch_normal()

        def fallback_ready() -> tuple[str, Any] | None:
            if not bool(policy.get("fallback_enabled")):
                return None
            kind = str(policy.get("fallback_kind") or "")
            target = str(policy.get("fallback_target") or "")
            if not target:
                return None
            if kind == "relay":
                route = self.runtime.route(target)
                if (
                    route is None
                    or not route.enabled
                    or not route.supports(modality)
                    or not self.runtime.secret_for(route.id)
                ):
                    return None
                return kind, route
            if kind == "astrbot" and self.runtime.fallback_caller() is not None:
                return kind, target
            return None

        fallback = fallback_ready()
        fallback_after = float(policy.get("fallback_after_seconds", 12.0))
        fallback_due = start + fallback_after if fallback is not None else 0.0
        fallback_launched = False

        def launch_fallback() -> bool:
            nonlocal fallback_launched
            if fallback is None or fallback_launched or remaining() < 0.5:
                return False
            kind, target = fallback
            if kind == "relay":
                route = target
                reservation = self.runtime.try_reserve(route, modality, force=True)
                if reservation is None:
                    return False
                task = asyncio.create_task(
                    self._call_route(
                        route,
                        modality=modality,
                        system_prompt=system_prompt,
                        prompt=prompt,
                        images=images,
                        validator=validator,
                        deadline=deadline,
                        session_id=review_session_id,
                    )
                )
                active[task] = _Active(
                    task=task,
                    reservation=reservation,
                    kind="fallback",
                    label="relay-fallback:" + route.id,
                    hedge_due=deadline,
                    started=time.monotonic(),
                )
            else:
                task = asyncio.create_task(
                    self._call_astrbot(
                        str(target),
                        modality=modality,
                        system_prompt=system_prompt,
                        prompt=prompt,
                        images=images,
                        validator=validator,
                        deadline=deadline,
                    )
                )
                active[task] = _Active(
                    task=task,
                    reservation=None,
                    kind="fallback",
                    label="relay-fallback-astrbot:" + str(target),
                    hedge_due=deadline,
                    started=time.monotonic(),
                )
            fallback_launched = True
            self.runtime.record_fallback_trigger()
            return True

        def unable_reason() -> str:
            states = [
                self.runtime.circuit_status(route, modality).get("state")
                for route, _stats in ranked
                if route.enabled and route.supports(modality)
            ]
            if states and all(state == "config_error" for state in states):
                return REASON_ERROR
            if any(state == "cooldown" for state in states):
                return REASON_RATE_LIMITED
            return REASON_BUSY

        if not launch_or_recover():
            last_reason = unable_reason()
            last_detail = "当前没有空闲且可用的中转线路"
        while True:
            now = time.monotonic()
            if remaining() <= 0:
                break
            if fallback is not None and not fallback_launched and now >= fallback_due:
                if launch_fallback():
                    last_reason = REASON_ERROR
                    last_detail = "兜底模型未返回有效结果"

            normal_active = [item for item in active.values() if item.kind == "normal"]
            new_hedge_due = False
            for item in normal_active:
                if not item.hedge_triggered and now >= item.hedge_due:
                    item.hedge_triggered = True
                    new_hedge_due = True

            if new_hedge_due and not fallback_launched:
                if len(normal_active) < normal_concurrency and attempted_count < max_attempts:
                    if launch_or_recover():
                        continue

            if not active:
                if fallback is not None and not fallback_launched:
                    wait_s = max(0.05, min(remaining(), fallback_due - now))
                    await asyncio.sleep(wait_s)
                    continue
                if time.monotonic() < capacity_deadline and unable_reason() == REASON_BUSY:
                    wait_until = min(deadline, capacity_deadline)
                    if fallback is not None and not fallback_launched:
                        wait_until = min(wait_until, fallback_due)
                    await self.runtime.wait_for_slot(max(0.01, wait_until - time.monotonic()))
                    if launch_or_recover():
                        last_reason = REASON_BUSY
                        last_detail = ""
                        continue
                    last_reason = unable_reason()
                    if last_reason != REASON_BUSY:
                        continue
                break

            next_at = deadline
            for item in active.values():
                if item.kind == "normal" and not item.hedge_triggered:
                    next_at = min(next_at, item.hedge_due)
            if fallback is not None and not fallback_launched:
                next_at = min(next_at, fallback_due)
            timeout_wait = max(0.01, min(remaining(), next_at - time.monotonic()))
            done, _pending = await asyncio.wait(
                list(active.keys()),
                timeout=timeout_wait,
                return_when=asyncio.FIRST_COMPLETED,
            )

            completed_failure = False
            completed_items: list[tuple[float, _Active, Any]] = []
            for task in done:
                item = active.pop(task)
                try:
                    payload = task.result()
                except asyncio.CancelledError:
                    if item.reservation is not None:
                        self.runtime.cancel_reservation(item.reservation)
                    continue
                except Exception as exc:  # noqa: BLE001 - 单次线路故障不能击穿调度器
                    payload = {
                        "result": RelayCallResult(
                            "", OUTCOME_NETWORK, REASON_ERROR, type(exc).__name__, 0
                        ),
                        "valid": False,
                        "outcome": OUTCOME_NETWORK,
                        "reason": REASON_ERROR,
                        "finished": time.monotonic(),
                    }
                completed_items.append((float(payload.get("finished", time.monotonic())), item, payload))
            completed_items.sort(key=lambda row: row[0])
            winner: tuple[Any, str] | None = None
            for _finished, item, payload in completed_items:
                result: RelayCallResult = payload["result"]
                outcome = str(payload.get("outcome") or result.outcome)
                reason = str(payload.get("reason") or result.reason)
                valid = bool(payload.get("valid"))
                if item.reservation is not None:
                    self.runtime.finish_reservation(
                        item.reservation,
                        outcome=outcome,
                        latency_ms=result.elapsed_ms,
                        size_band=band,
                    )
                if valid and winner is None:
                    winner = (result.text, item.label)
                else:
                    completed_failure = True
                    last_reason, last_detail = reason, result.detail
            if winner is not None:
                for item in active.values():
                    item.task.cancel()
                    if item.reservation is not None:
                        self.runtime.cancel_reservation(item.reservation)
                for task in active:
                    task.add_done_callback(_consume_task_exception)
                self.last_detail = ""
                return winner[0], REASON_OK, winner[1]

            if completed_failure:
                now = time.monotonic()
                normal_active = [item for item in active.values() if item.kind == "normal"]
                if (
                    not fallback_launched
                    and len(normal_active) < normal_concurrency
                    and attempted_count < max_attempts
                ):
                    launch_or_recover()
                continue

            if new_hedge_due and not fallback_launched:
                normal_active = [item for item in active.values() if item.kind == "normal"]
                if len(normal_active) < normal_concurrency and attempted_count < max_attempts:
                    launch_or_recover()

        # 总预算耗尽：对仍在途的线路按本次超时记账，再取消本地任务。
        # 取消不代表上游一定停止计费，但调用方确实没有在预算内拿到结果。
        expired_at = time.monotonic()
        for item in active.values():
            item.task.cancel()
            if item.reservation is not None:
                self.runtime.finish_reservation(
                    item.reservation,
                    outcome=OUTCOME_TIMEOUT,
                    latency_ms=max(1, int((expired_at - item.started) * 1000)),
                    size_band=band,
                )
        for task in active:
            task.add_done_callback(_consume_task_exception)
        self.last_detail = last_detail or "本次模型判定预算已用完"
        if active or attempted_count > 0 and last_reason in (REASON_NOT_CONFIGURED, REASON_BUSY):
            last_reason = REASON_TIMEOUT
        # 哪怕本次审核已经用完尝试次数，只要池内所有可恢复线路都处于
        # 限流/冷却，也立刻清掉冷却，保证紧接着到达的消息可以再次尝试。
        self.runtime.recover_all_if_cooldown_exhausted(modality, snapshot=snapshot)
        return "", last_reason or REASON_TIMEOUT, ""

    async def _call_route(
        self,
        route: Any,
        *,
        modality: str,
        system_prompt: str,
        prompt: str,
        images: Sequence[str],
        validator: Callable[[str], bool] | None,
        deadline: float,
        session_id: str,
    ) -> dict[str, Any]:
        remaining = max(0.1, deadline - time.monotonic())
        timeout = max(0.05, min(route.timeout_seconds, max(0.05, remaining - 0.05)))
        try:
            result = await asyncio.wait_for(
                self.runtime.client.call(
                    route,
                    self.runtime.secret_for(route.id),
                    system_prompt=system_prompt,
                    prompt=prompt,
                    image_urls=images,
                    timeout=timeout,
                    session_id=session_id,
                ),
                timeout=timeout + 0.1,
            )
        except asyncio.TimeoutError:
            result = RelayCallResult(
                "", OUTCOME_TIMEOUT, REASON_TIMEOUT, "本次审核预算内未返回", int(timeout * 1000)
            )
        outcome = result.outcome
        reason = result.reason
        valid = outcome == OUTCOME_OK and bool(result.text.strip())
        if valid and validator is not None:
            try:
                valid = bool(validator(result.text))
            except Exception:
                valid = False
            if not valid:
                outcome = OUTCOME_INVALID
                reason = REASON_INVALID_OUTPUT
        if not valid and outcome == OUTCOME_OK:
            outcome = OUTCOME_INVALID
            reason = REASON_EMPTY
        return {
            "result": result,
            "valid": valid,
            "outcome": outcome,
            "reason": reason,
            "finished": time.monotonic(),
        }

    async def _call_astrbot(
        self,
        provider_id: str,
        *,
        modality: str,
        system_prompt: str,
        prompt: str,
        images: Sequence[str],
        validator: Callable[[str], bool] | None,
        deadline: float,
    ) -> dict[str, Any]:
        started = time.monotonic()
        timeout = max(0.1, deadline - started)
        caller = self.runtime.fallback_caller()
        if caller is None:
            result = RelayCallResult("", OUTCOME_CONFIG_ERROR, REASON_NOT_CONFIGURED, "未配置兜底调用", 0)
        else:
            try:
                text, reason = await caller(
                    provider_id=provider_id,
                    system_prompt=system_prompt,
                    prompt=prompt,
                    timeout=timeout,
                    image_urls=images,
                )
                elapsed = max(1, int((time.monotonic() - started) * 1000))
                outcome = OUTCOME_OK if reason == REASON_OK and text else _outcome_of_reason(reason)
                result = RelayCallResult(text or "", outcome, reason or REASON_ERROR, "", elapsed)
            except Exception as exc:  # noqa: BLE001
                elapsed = max(1, int((time.monotonic() - started) * 1000))
                result = RelayCallResult(
                    "", OUTCOME_NETWORK, REASON_ERROR, type(exc).__name__, elapsed
                )
        outcome = result.outcome
        reason = result.reason
        valid = outcome == OUTCOME_OK and bool(result.text.strip())
        if valid and validator is not None:
            try:
                valid = bool(validator(result.text))
            except Exception:
                valid = False
            if not valid:
                outcome = OUTCOME_INVALID
                reason = REASON_INVALID_OUTPUT
        return {
            "result": result,
            "valid": valid,
            "outcome": outcome,
            "reason": reason,
            "finished": time.monotonic(),
        }


def _consume_task_exception(task: asyncio.Task[Any]) -> None:
    try:
        if not task.cancelled():
            task.exception()
    except Exception:
        pass


def _outcome_of_reason(reason: str) -> str:
    mapping = {
        REASON_TIMEOUT: OUTCOME_TIMEOUT,
        REASON_RATE_LIMITED: OUTCOME_RATE_LIMITED,
        REASON_NETWORK_DOWN: OUTCOME_NETWORK,
        REASON_INVALID_OUTPUT: OUTCOME_INVALID,
        REASON_EMPTY: OUTCOME_INVALID,
        REASON_NOT_CONFIGURED: OUTCOME_CONFIG_ERROR,
    }
    return mapping.get(str(reason or ""), OUTCOME_HTTP_ERROR)


class SwitchableLlm:
    """按配置在现有 AstrBot 模型链和中转站调度器之间切换。"""

    def __init__(self, runtime: RelayRuntime, normal: Any) -> None:
        self.runtime = runtime
        self.normal = normal
        self.router = RelayRouter(runtime)
        self._last_detail = ""

    def __getattr__(self, name: str) -> Any:
        return getattr(self.normal, name)

    @property
    def last_detail(self) -> str:
        if self.runtime.enabled():
            return self.router.last_detail or self._last_detail
        return str(getattr(self.normal, "last_detail", "") or "")

    @property
    def last_used(self) -> str:
        if self.runtime.enabled():
            return str(getattr(self, "_relay_last_used", "") or "")
        return str(getattr(self.normal, "last_used", "") or "")

    async def chat(
        self,
        *,
        system_prompt: str,
        prompt: str,
        timeout: float,
        provider_id: str = "",
        image_urls: Sequence[str] = (),
        fallbacks: Sequence[str] = (),
    ) -> str | None:
        text, _reason, _used = await self.chat_ex(
            system_prompt=system_prompt,
            prompt=prompt,
            timeout=timeout,
            provider_id=provider_id,
            image_urls=image_urls,
            fallbacks=fallbacks,
        )
        return text or None

    async def chat_ex(
        self,
        *,
        system_prompt: str,
        prompt: str,
        timeout: float,
        provider_id: str = "",
        image_urls: Sequence[str] = (),
        fallbacks: Sequence[str] = (),
    ) -> tuple[str, str, str]:
        await self.runtime.ensure_initialized()
        if not self.runtime.enabled():
            return await self.normal.chat_ex(
                system_prompt=system_prompt,
                prompt=prompt,
                timeout=timeout,
                provider_id=provider_id,
                image_urls=image_urls,
                fallbacks=fallbacks,
            )
        text, reason, used = await self.router.chat_ex(
            system_prompt=system_prompt,
            prompt=prompt,
            timeout=timeout,
            provider_id=provider_id,
            image_urls=image_urls,
            fallbacks=fallbacks,
        )
        if reason == REASON_OK:
            self._relay_last_used = used
        return text, reason, used

    async def chat_ex_validated(
        self,
        *,
        system_prompt: str,
        prompt: str,
        timeout: float,
        provider_id: str = "",
        image_urls: Sequence[str] = (),
        fallbacks: Sequence[str] = (),
        validator: Callable[[str], bool] | None = None,
    ) -> tuple[str, str, str]:
        await self.runtime.ensure_initialized()
        if not self.runtime.enabled():
            return await self.normal.chat_ex(
                system_prompt=system_prompt,
                prompt=prompt,
                timeout=timeout,
                provider_id=provider_id,
                image_urls=image_urls,
                fallbacks=fallbacks,
            )
        text, reason, used = await self.router.chat_ex_validated(
            system_prompt=system_prompt,
            prompt=prompt,
            timeout=timeout,
            provider_id=provider_id,
            image_urls=image_urls,
            fallbacks=fallbacks,
            validator=validator,
        )
        if reason == REASON_OK:
            self._relay_last_used = used
        return text, reason, used


__all__ = ["RelayRouter", "SwitchableLlm"]


