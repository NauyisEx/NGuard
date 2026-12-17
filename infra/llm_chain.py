"""模型调度链 —— **并发分担** + **失败兜底**，两层职责分明、可独立开关。

用户 2026-10-05 要求（降级）：

> 「允许我在审核模型里配多个审核模型，然后按自动降级策略选择…只有这个超时之后
>   才去调用下一个，以便我始终用最便宜的模型。但如果当某种模型连续超时次数超过
>   一定值时，就暂时弃用这个模型，并且邮件通知。」

用户 2026-10-06 追加要求（并发）：

> 「多加一个参数，模型允许的并发数量…方便我同时用多个API key。
>   **不是**像上次那样的降级使用，而是多模型并发使用」

### 两个功能怎么叠加（用户明确要求"两个都要"）

    ① 并发池（judge_parallel_enabled=true 时才启用）：按「额度组」在途数用
       least-in-flight 选一个有空槽的候选；全满 → 有界等待 → 仍拿不到 → busy
    ② 失败兜底（降级链，**始终保留**）：池内候选调用失败（超时/错误/空/限流/
       内容过滤）→ 按用户配的顺序继续试下一个；被熔断的候选移出、不预留槽位

三条钉死的语义（都有断言守着）：

* ``judge_parallel_enabled=false``（默认）⇒ 走 :meth:`ChainLlm._chat_sequential`，
  与改造前**逐字相同**（纯顺序降级、首个成功即返回）；
  **不许**把"便宜优先"静默改成"随机并行"（那是成本惊喜）；
* ``true`` ⇒ 并行分担是常态，降级**只在失败时**发生；两者**叠加**而非互斥；
* ``busy`` **不算失败 / 不计熔断 / 不进降级链的失败原因**。

### 为什么本类是个"装饰器"

它实现 :class:`core.ports.LlmPort`，包住真正的端口 —— 判定层仍调 ``llm.chat(...)``，
**完全不知道**自己背后有一条链（于是"降级 / 并发"不会渗进提示词构造与输出解析）。
邮件节流与非阻塞投递在 :mod:`infra.llm_notice`（"发不发信"与"用哪个模型"是两件事）。
"""

from __future__ import annotations

from typing import Any, Callable, Sequence

from core.log import get_logger
from infra.llm import (
    FAILURE_REASONS,
    REASON_BUSY,
    REASON_NETWORK_DOWN,
    REASON_NOT_CONFIGURED,
    REASON_OK,
    REASON_RATE_LIMITED,
    TRIP_REASONS,
)
from infra import llm_outage
from infra.llm_notice import (
    NOTICE_ALL_FAILED, NOTICE_TRIP, NoticeDispatcher, compose_notice, fmt_attempts,
)
from infra.model_breaker import ModelBreaker

_log = get_logger()

#: 通知节流间隔（秒）。被压掉的次数**不丢**，累计到下一次一起报（同 truncation_feature）。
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
    """按顺序尝试多个模型的 :class:`core.ports.LlmPort` 实现（可选并发池）。"""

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
        pool: Any = None,
    ) -> None:
        self._inner = inner
        self._breaker = breaker
        self._clock = clock
        self._refresh = refresh
        #: 并发池（见 :mod:`infra.model_pool`）。``None`` = 没有并发功能（行为同改造前）。
        self._pool = pool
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
    def pool(self) -> Any:
        """并发池（可能为 None）。面板据此显示每组的槽位 / 在途 / 因满跳过数。"""
        return self._pool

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
        """当前生效的通知合并间隔（秒）。面板要显示它 ——
        否则页面上写着"10 分钟"，实际对象里还是旧值，没人能发现。"""
        return self._notices.interval_seconds

    def bind_inner(self, inner: Any) -> None:
        self._inner = inner

    def bind_notifier(self, notifier: Any) -> None:
        self._notices.bind_notifier(notifier)

    def bind_pool(self, pool: Any) -> None:
        self._pool = pool

    def bind_refresh(self, refresh: Callable[[], None] | None) -> None:
        """装一个"每次调用前刷新配置"的回调。

        **为什么必须有这个口子**：阈值 / 弃用时长 / 并发额度都是可配项，而本对象
        在插件启动时**只构造一次**。构造时把配置读成常量，面板改了就要重启才生效
        —— 那正是本项目三令五申的"配置看着生效、实际没有"。
        做成回调（而不是让 ChainLlm 自己读 settings）是为了本模块**不认识配置系统**。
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
            _log.warning("[N-Guard] 刷新模型降级配置失败：%s", type(exc).__name__)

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
        """按 ``[provider_id] + fallbacks`` 尝试，返回第一个成功的。

        返回 ``(文本, 原因码, **实际调通**的模型标识)``：降级生效时第三个与首选不同，
        调用方据此如实记录"到底是谁判的"，**不能拿配置里的首选冒充**。
        **分派点**：并发池开着走并行路径，否则走顺序路径（与改造前逐字相同）。
        """
        # 先把"可配的阈值 / 弃用时长 / 通知间隔 / 并发额度"刷到最新（面板改了立刻生效）。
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
        pool = self._pool
        llm_outage.begin_message()
        if pool is not None and getattr(pool, "enabled", False):
            result = await self._chat_pooled(candidates, ctx)
        else:
            result = await self._chat_sequential(candidates, ctx)
        return result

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
        """**纯顺序降级**（默认路径）。与改造前逐字相同 —— 这是"默认关闭即不变"的落点。"""
        attempted: list[tuple[str, str]] = []
        last_reason = REASON_NOT_CONFIGURED
        for index, pid in enumerate(candidates):
            if not self._breaker.is_available(pid):
                # 熔断中：跳过且**不记账**（见模块文档）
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

    async def _chat_pooled(
        self, candidates: Sequence[str], ctx: dict[str, Any]
    ) -> tuple[str, str, str]:
        """**并发分担 + 失败兜底**。只在 ``judge_parallel_enabled=true`` 时走到。"""
        pool = self._pool
        attempted: list[tuple[str, str]] = []
        last_reason = REASON_NOT_CONFIGURED
        remaining: list[str] = []
        for pid in candidates:
            if self._breaker.is_available(pid):
                remaining.append(pid)
            else:
                attempted.append((pid, "disabled"))
        if not remaining:
            self._notify(NOTICE_ALL_FAILED, "", last_reason, attempted, candidates)
            return "", last_reason, ""

        while remaining:
            # 等待上限取「一次调用的超时」：等得比一次调用还久没有意义。
            pid = await pool.reserve(remaining, wait_ms=None, budget_s=ctx["timeout"])
            if not pid:
                return self._pool_busy(remaining, last_reason, attempted, candidates)
            try:
                text, reason = await self._call(pid, ctx)
            finally:
                # ⚠️ **必须在 finally**：漏调一次这个额度组就永久少一个槽（且不报错）。
                pool.release(pid)
            if reason == REASON_OK and text:
                self._breaker.note_success(pid)
                self._last_used = pid
                if pid != candidates[0]:
                    _log.info(
                        "[N-Guard] 并发分流/降级：首选 %s 本次由 %s 承担（本次尝试：%s）",
                        candidates[0], pid, fmt_attempts(attempted),
                    )
                return text, REASON_OK, pid
            last_reason = self._settle(pid, reason, attempted, candidates)
            remaining.remove(pid)
        last_reason = REASON_NETWORK_DOWN if llm_outage.finish_message() else last_reason
        self._notify(NOTICE_ALL_FAILED, "", last_reason, attempted, candidates)
        return "", last_reason, ""

    def _pool_busy(
        self,
        remaining: Sequence[str],
        last_reason: str,
        attempted: Sequence[tuple[str, str]],
        candidates: Sequence[str],
    ) -> tuple[str, str, str]:
        """池里一个空槽都等不到。**如实区分"忙"与"在冷却"**。

        全部在限流冷却中 → 报 ``rate_limited``；否则 → ``busy``：
        **不计失败 / 不计熔断 / 不进降级链的失败原因**，也**不发**全失败邮件。
        """
        pool = self._pool
        try:
            cooling = [p for p in remaining if pool.is_cooling(p)]
        except Exception:
            cooling = []
        if cooling and len(cooling) == len(remaining):
            _log.warning("[N-Guard] 全部候选都在限流冷却中，本条判定未完成（不计失败）：%s",
                         list(remaining))
            return "", REASON_RATE_LIMITED, ""
        _log.warning(
            "[N-Guard] 并发额度已满，本条判定返回 busy（**不计失败、不熔断**）："
            "候选=%s，池状态=%s，已尝试=%s",
            list(remaining), pool.snapshot(), fmt_attempts(attempted))
        return "", REASON_BUSY, ""

    def _settle(
        self,
        pid: str,
        reason: str,
        attempted: list[tuple[str, str]],
        candidates: Sequence[str],
    ) -> str:
        """一次失败后的记账（熔断 / 限流冷却 / 通知）。返回本次的原因码。"""
        if reason not in FAILURE_REASONS:
            # 理论上到不了这里（busy 已在上面短路）。真出现就**如实报**，不擅自熔断。
            _log.warning("[N-Guard] 模型返回了未知原因 %r，按未成功处理", reason)
        attempted.append((pid, reason))
        # ⚠️ **本机断网不算"降级"**（2026-10-17）：断网时整链 N 个候选会各"失败"一次，
        # 无条件 +1 会让面板上那句「配了 N 层保险到底有没有被用上」在每次断网时暴涨 N。
        # "降级"的含义是「换了个模型接着判」；断网时一个模型都没判成，那件事看断网
        # 闸门的失败计数（``infra.llm_outage.snapshot()``），不是这里。
        if reason != REASON_NETWORK_DOWN:
            self._downgrades += 1      # 一次失败 = 一次"要换下一个"
        detail = str(getattr(self._inner, "last_detail", "") or "")   # 平台原话
        if reason in FAILURE_REASONS and reason not in TRIP_REASONS:
            # 内容过滤 / 本机断网都不算模型不健康（见 TRIP_REASONS）：只记原因、不加失败计数。
            self._breaker.note_reason(pid, reason, detail)
        elif self._breaker.note_failure(pid, reason, detail):
            self._notify(NOTICE_TRIP, pid, reason, attempted, candidates)
        if reason == REASON_RATE_LIMITED:
            self._cooldown(pid)
        return reason

    def _cooldown(self, pid: str) -> None:
        """命中限流 → **对整个额度组**冷却退避（有 ``Retry-After`` 就尊重它）。"""
        pool = self._pool
        if pool is None:
            return
        try:
            secs = pool.note_rate_limited(pid, getattr(self._inner, "last_retry_after", None))
            if secs:
                _log.warning("[N-Guard] 额度组 %s 已冷却 %.0f 秒（命中限流，不重试）",
                             pool.group_of(pid), float(secs))
        except Exception as exc:
            _log.warning("[N-Guard] 限流冷却记账失败：%s", type(exc).__name__)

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
