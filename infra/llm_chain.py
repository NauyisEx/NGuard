"""模型调度链 —— 按配置顺序逐个降级。

判定先调用首选模型，只有超时、错误、空回复、限流、内容过滤或断网没有形成
可用结果时，才继续调用后续候选。候选处于熔断期时直接跳过。成功结果、实际
使用的模型、失败原因与降级次数都会交给上层记录，用于留痕、模型健康和告警。
"""

from __future__ import annotations

from typing import Any, Callable, Sequence

from core.log import get_logger
from infra.llm import (
    FAILURE_REASONS,
    REASON_NETWORK_DOWN,
    REASON_NOT_CONFIGURED,
    REASON_OK,
    TRIP_REASONS,
)
from infra import llm_outage
from infra.llm_notice import (
    NOTICE_ALL_FAILED, NOTICE_TRIP, NoticeDispatcher, compose_notice, fmt_attempts,
)
from infra.model_breaker import ModelBreaker

_log = get_logger()

#: 通知节流间隔（秒）。被压掉的次数**不丢**，累计到下一次一起报。
DEFAULT_NOTIFY_INTERVAL_SECONDS = 600


def _dedupe(ids: Sequence[Any]) -> tuple[str, ...]:
    """保序去重、丢掉空值。**顺序就是优先级**，所以不能排序。"""
    out: list[str] = []
    for item in ids or ():
        key = str(item or "").strip()
        if key and key not in out:
            out.append(key)
    return tuple(out)


class ChainLlm:
    """按顺序尝试多个模型的 :class:`core.ports.LlmPort` 实现。"""

    def __init__(
        self,
        inner: Any,
        *,
        breaker: ModelBreaker,
        notifier: Any = None,
        recipients_getter: Callable[[], str] | None = None,
        notify_interval_seconds: int = DEFAULT_NOTIFY_INTERVAL_SECONDS,
        clock: Any = None,
        refresh: Callable[[], None] | None = None,
    ) -> None:
        self._inner = inner
        self._breaker = breaker
        self._refresh = refresh
        self._last_used = ""
        #: 实际**降级次数**（一次候选失败 → 换下一个，就记一次）：面板要显示它。
        self._downgrades = 0
        #: 节流 + 非阻塞投递搬到了 :mod:`infra.llm_notice`（本文件贴着 400 行预算）。
        self._notices = NoticeDispatcher(
            notifier=notifier,
            recipients_getter=recipients_getter,
            interval_seconds=notify_interval_seconds,
            clock=clock,
        )

    # -- 对外 ---------------------------------------------------------------

    @property
    def breaker(self) -> ModelBreaker:
        return self._breaker

    @property
    def inner(self) -> Any:
        return self._inner

    @property
    def last_used(self) -> str:
        """最近一次**真正成功**的模型（面板"现在实际在用哪个"）。"""
        return self._last_used

    @property
    def downgrades(self) -> int:
        """累计**降级次数**（本进程内，重启归零）。"""
        return self._downgrades

    @property
    def notifier(self) -> Any:
        """当前装配的通知器（面板/测试可能要看）。"""
        return self._notices.notifier

    @property
    def notify_interval_seconds(self) -> int:
        """当前生效的通知合并间隔（秒）。"""
        return self._notices.interval_seconds

    def bind_inner(self, inner: Any) -> None:
        self._inner = inner

    def bind_notifier(self, notifier: Any) -> None:
        self._notices.bind_notifier(notifier)

    def bind_refresh(self, refresh: Callable[[], None] | None) -> None:
        """装一个"每次调用前刷新配置"的回调。

        阈值、弃用时长和通知间隔都在调用前刷新，面板修改后无需重启。
        回调让本模块无需认识配置系统。
        """
        self._refresh = refresh

    def configure(self, *, notify_interval_seconds: int | None = None) -> None:
        self._notices.configure(interval_seconds=notify_interval_seconds)

    def _refresh_now(self) -> None:
        """跑一次刷新回调。**回调抛异常只记日志**，绝不影响审核。"""
        fn = self._refresh
        if not callable(fn):
            return
        try:
            fn()
        except Exception as exc:
            _log.warning("[N-Guard] 刷新模型调度配置失败：%s", type(exc).__name__)

    # -- 端口实现 -----------------------------------------------------------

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
        """按 ``[provider_id] + fallbacks`` 顺序尝试，返回第一个成功结果。

        返回 ``(文本, 原因码, 实际调通的模型标识)``。降级生效时第三个值与首选
        不同，调用方据此记录到底由哪个模型完成判定。
        """
        self._refresh_now()
        candidates = _dedupe([provider_id, *(fallbacks or ())])
        if not candidates:
            return "", REASON_NOT_CONFIGURED, ""
        ctx = {
            "system_prompt": system_prompt,
            "prompt": prompt,
            "timeout": timeout,
            "image_urls": tuple(image_urls or ()),
        }
        llm_outage.begin_message()
        return await self._chat_sequential(candidates, ctx)

    async def _call(self, pid: str, ctx: dict[str, Any]) -> tuple[str, str]:
        """调一个候选。端口契约要求不抛异常，这里再兜一层。"""
        try:
            return await self._inner.chat_ex(
                system_prompt=ctx["system_prompt"],
                prompt=ctx["prompt"],
                timeout=ctx["timeout"],
                provider_id=pid,
                image_urls=ctx["image_urls"],
            )
        except Exception as exc:
            _log.warning("[N-Guard] 判定端口抛出异常（违反契约，已兜底）：%s", type(exc).__name__)
            return "", "error"

    async def _chat_sequential(
        self, candidates: Sequence[str], ctx: dict[str, Any]
    ) -> tuple[str, str, str]:
        """按候选顺序调用，首个成功即返回，失败时继续下一个。"""
        attempted: list[tuple[str, str]] = []
        last_reason = REASON_NOT_CONFIGURED
        for index, pid in enumerate(candidates):
            if not self._breaker.is_available(pid):
                # 熔断中：跳过且**不记账**。
                attempted.append((pid, "disabled"))
                continue
            text, reason = await self._call(pid, ctx)
            if reason == REASON_OK and text:
                self._breaker.note_success(pid)
                self._last_used = pid
                if index:
                    _log.info(
                        "[N-Guard] 模型降级生效：首选 %s 不可用，改用 %s（本次尝试：%s）",
                        candidates[0], pid, fmt_attempts(attempted),
                    )
                return text, REASON_OK, pid
            last_reason = self._settle(pid, reason, attempted, candidates)
        last_reason = REASON_NETWORK_DOWN if llm_outage.finish_message() else last_reason
        self._notify(NOTICE_ALL_FAILED, "", last_reason, attempted, candidates)
        return "", last_reason, ""

    def _settle(
        self,
        pid: str,
        reason: str,
        attempted: list[tuple[str, str]],
        candidates: Sequence[str],
    ) -> str:
        """一次失败后的熔断与通知记账，并返回本次原因码。"""
        if reason not in FAILURE_REASONS:
            _log.warning("[N-Guard] 模型返回了未知原因 %r，按未成功处理", reason)
        attempted.append((pid, reason))
        # 本机断网不算"降级"：断网时整链候选都会失败，不能把断网放大成多次模型降级。
        if reason != REASON_NETWORK_DOWN:
            self._downgrades += 1
        detail = str(getattr(self._inner, "last_detail", "") or "")
        if reason in FAILURE_REASONS and reason not in TRIP_REASONS:
            # 内容过滤和本机断网不表示模型不健康，只记原因、不计熔断。
            self._breaker.note_reason(pid, reason, detail)
        elif self._breaker.note_failure(pid, reason, detail):
            self._notify(NOTICE_TRIP, pid, reason, attempted, candidates)
        return reason

    # -- 通知 ---------------------------------------------------------------

    def _notify(self, kind: str, provider_id: str, reason: str,
                attempted: Sequence[tuple[str, str]],
                candidates: Sequence[str]) -> None:
        """节流后把通知丢进后台。**不阻塞调用方**（实现见 :mod:`infra.llm_notice`）。"""
        self._notices.notify(
            kind,
            lambda merged: compose_notice(
                kind=kind,
                provider_id=provider_id,
                reason=reason,
                attempted=attempted,
                candidates=candidates,
                merged=merged,
                breaker=self._breaker,
                inner=self._inner,
            ),
        )


__all__ = [
    "DEFAULT_NOTIFY_INTERVAL_SECONDS",
    "NOTICE_ALL_FAILED",
    "NOTICE_TRIP",
    "ChainLlm",
]
