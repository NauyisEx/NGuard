"""模型熔断器 —— 连续失败就**暂时弃用**，到期自动恢复。

用户 2026-10-05 的要求：

> 「由于第三方的中转站经常不稳定，所以你应该允许我在审核模型里配多个审核模型，
>   然后按自动降级策略选择…但如果当某种模型连续超时次数超过一定值时，
>   就暂时弃用这个模型，并且邮件通知。」

### 为什么单独一个模块

它只有**状态**，不负责调用、也不负责发通知 ——
调度的在 :mod:`infra.llm_chain`，通知由那边按事件触发。
分开的理由：熔断规则是"纯记账"，可以脱离网络与网络依赖单测；
而一旦把发邮件、日志、调用都塞进来，任何一处改动都要跑一遍全链路。

### 三条判据（都刻意选过）

1. **"连续"失败**：成功一次就**清零**。因为偶发抖动（第三方中转站常态）
   不该累积成大数；只有"一直连不上"才该熔断。
2. **暂时弃用，不是永久拉黑**：到 ``cooldown_seconds`` 自动恢复。
   ⚠️ 恢复后计数**归零重来** —— 若一恢复就沿用旧计数，一次抖动又会立刻熔断，
   等于"永久拉黑"，那就不是"暂时"了。
3. **时间从注入的 clock 取**，不直接 ``time.time()``。
   直接用真实时间会让"到期恢复"这类断言必须睡等，测试要么慢要么脆。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

#: 默认阈值：连续失败几次就熔断。
#: 取 3 的理由：第三方中转站常见的是**单次抖动**（一次超时、下一次就好），
#: 阈值取 1 会把抖动当成故障、频繁切到更贵的模型，反而违背"用最便宜的"这个初衷。
DEFAULT_FAILURE_THRESHOLD = 3
#: 默认弃用时长（秒）。5 分钟：足够让上游恢复，又不至于让运维以为"它就是坏了"。
DEFAULT_COOLDOWN_SECONDS = 300


@dataclass
class BreakerState:
    """单个模型的健康状态。"""

    #: 当前**连续**失败次数（成功即清零）。
    failures: int = 0
    #: 累计熔断次数（**不清零**，只在手动恢复时归零）—— 运维要看"它一共坏过几次"。
    trips: int = 0
    #: 弃用截止时刻（epoch 秒）。0 表示当前可用。
    disabled_until: float = 0.0
    #: 最近一次失败原因（timeout / error / empty / not_configured / rate_limited /
    #: content_filter）。
    last_reason: str = ""
    #: 最近一次失败的**平台原话**（已截断）。2026-10-06 新增：
    #: 旧版只留一个原因码，于是"提示词被平台内容过滤拒绝（code 1301）"
    #: 在邮件/面板里与"网络断了"长得一模一样 —— 那正是排查绕远路的根源。
    last_detail: str = ""
    last_failure_at: float = 0.0
    #: 最近一次成功时刻。
    last_success_at: float = 0.0
    #: 累计尝试次数（含成功与失败）—— 面板判断"这个模型有没有在被用"。
    attempts: int = 0

    def as_dict(self, now: float) -> dict[str, Any]:
        remain = max(0.0, self.disabled_until - now)
        return {
            "failures": self.failures,
            "trips": self.trips,
            "attempts": self.attempts,
            "disabled": remain > 0,
            "disabled_remaining": int(remain),
            "last_reason": self.last_reason,
            "last_detail": self.last_detail,
            "last_failure_at": self.last_failure_at,
            "last_success_at": self.last_success_at,
        }


class ModelBreaker:
    """按模型 id 记账的熔断器。**无 IO、无日志**，纯状态。"""

    def __init__(
        self,
        *,
        threshold: int = DEFAULT_FAILURE_THRESHOLD,
        cooldown_seconds: int = DEFAULT_COOLDOWN_SECONDS,
        clock: Any = None,
    ) -> None:
        self._threshold = max(1, int(threshold))
        self._cooldown = max(1, int(cooldown_seconds))
        self._clock = clock
        self._states: dict[str, BreakerState] = {}

    # -- 配置 ---------------------------------------------------------------

    @property
    def threshold(self) -> int:
        return self._threshold

    @property
    def cooldown_seconds(self) -> int:
        return self._cooldown

    def configure(self, *, threshold: int | None = None,
                  cooldown_seconds: int | None = None) -> None:
        """运行期改阈值 / 弃用时长（面板改配置后立即生效）。

        **不重置已有状态** —— 改配置不该把"已经熔断的模型"悄悄放出来。
        """
        if threshold is not None:
            self._threshold = max(1, int(threshold))
        if cooldown_seconds is not None:
            self._cooldown = max(1, int(cooldown_seconds))

    # -- 时间 ---------------------------------------------------------------

    def now(self) -> float:
        clock = self._clock
        if clock is not None:
            getter = getattr(clock, "now", None)
            if callable(getter):
                try:
                    return float(getter())
                except Exception:
                    pass
        return time.time()

    # -- 查询 ---------------------------------------------------------------

    def state_of(self, provider_id: str) -> BreakerState:
        key = str(provider_id or "").strip()
        return self._states.setdefault(key, BreakerState())

    def is_available(self, provider_id: str) -> bool:
        """现在能不能用这个模型。**空 id 一律视为不可用**（没配就没得调）。"""
        key = str(provider_id or "").strip()
        if not key:
            return False
        state = self._states.get(key)
        if state is None or state.disabled_until <= 0:
            return True
        if self.now() >= state.disabled_until:
            # 到期：自动恢复，且**计数归零**（见模块文档第 2 条）。
            state.disabled_until = 0.0
            state.failures = 0
            state.last_reason = ""
            state.last_detail = ""
            return True
        return False

    # -- 记账 ---------------------------------------------------------------

    def note_success(self, provider_id: str) -> None:
        """一次成功：**清零**连续失败计数。"""
        state = self.state_of(provider_id)
        state.attempts += 1
        state.failures = 0
        state.disabled_until = 0.0
        state.last_reason = ""
        state.last_detail = ""
        state.last_success_at = self.now()

    def note_failure(self, provider_id: str, reason: str = "", detail: str = "") -> bool:
        """一次失败。返回 ``True`` 表示**这一次刚好触发熔断**（调用方据此发通知）。

        只有"刚好触发"才返回真 —— 否则一个持续失败的模型会每条消息都发一封邮件。

        ``detail`` 是**平台原话**（调用方已截断）。带上它，邮件与面板才说得清
        "到底报了什么错"，而不只是一个原因码（见 :class:`BreakerState.last_detail`）。
        """
        state = self.state_of(provider_id)
        state.attempts += 1
        state.failures += 1
        state.last_reason = str(reason or "")
        state.last_detail = str(detail or "")
        state.last_failure_at = self.now()
        if state.failures >= self._threshold and state.disabled_until <= 0:
            state.trips += 1
            state.disabled_until = self.now() + self._cooldown
            return True
        return False

    def note_reason(self, provider_id: str, reason: str = "", detail: str = "") -> None:
        """记一次**不计入熔断**的调用结果（模型本身没坏，是别的原因）。

        为什么需要它（2026-10-06）：**判定提示词被平台内容过滤拒绝**时，
        模型是好的 —— 把它计进熔断会让一个完全正常的模型被"暂停使用"，
        而运维收到的邮件还会说"模型已暂停使用"，那是**错误归因**。
        但这件事仍然必须**可见**（面板与邮件要说清"提示词被拒"），
        所以这里照常记 ``last_reason`` / ``last_detail`` / ``attempts``，
        唯独**不增加** ``failures``（于是永远不会触发熔断）。
        """
        state = self.state_of(provider_id)
        state.attempts += 1
        state.last_reason = str(reason or "")
        state.last_detail = str(detail or "")
        state.last_failure_at = self.now()

    def recover(self, provider_id: str = "") -> int:
        """手动恢复。空 id = **全部恢复**。返回恢复的个数。

        为什么要有它：自动恢复要等满 cooldown，而"上游其实已经好了"
        这件事运维往往比计时器先知道。
        """
        key = str(provider_id or "").strip()
        targets = [key] if key else list(self._states)
        changed = 0
        for item in targets:
            state = self._states.get(item)
            if state is None:
                continue
            if state.disabled_until > 0 or state.failures:
                state.disabled_until = 0.0
                state.failures = 0
                state.last_reason = ""
                state.last_detail = ""
                changed += 1
        return changed

    # -- 呈现 ---------------------------------------------------------------

    def snapshot(self) -> list[dict[str, Any]]:
        """给面板看的全量状态（**含当前可用的** —— 只看坏的会让人以为"只有这一个模型"）。"""
        now = self.now()
        rows: list[dict[str, Any]] = []
        for pid, state in self._states.items():
            row = {"provider_id": pid}
            row.update(state.as_dict(now))
            rows.append(row)
        # 熔断中的排前面（运维最先要看的就是它们）
        rows.sort(key=lambda r: (not r["disabled"], r["provider_id"]))
        return rows

    def stats(self) -> dict[str, int]:
        now = self.now()
        return {
            "models": len(self._states),
            "disabled": sum(
                1 for s in self._states.values() if s.disabled_until > now
            ),
            "threshold": self._threshold,
            "cooldown_seconds": self._cooldown,
        }


__all__ = [
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_FAILURE_THRESHOLD",
    "BreakerState",
    "ModelBreaker",
]
