"""模型并发池 —— 按「额度组」限制**同时在途**的判定调用数。

用户 2026-10-06 的要求：

> 「多加一个参数，模型允许的并发数量…允许我多添加几个模型同时使用，
>   方便我同时用多个API key。**不是**像上次那样的降级使用，而是多模型并发使用」

为什么额度维度是「凭证（key / 账号）」而不是「模型」
------------------------------------------------------
智谱官方对限流的定义是「**同一时刻正在处理中的请求数量**」，且不同模型
**独立计数**（见用户取证 §1.3）。所以"同一个 key 上的两个模型"各自放行一份额度
= **相加超账号上限** ⇒ 1302（HTTP 429）照旧复发。

这类 bug 有个恶劣性质：**单模型并发时全绿，只有多模型同时跑才会炸** ——
单测最容易漏、生产最容易中的那种。因此本模块默认按 ``provider_id`` 记
（一个 provider 通常就是一个 key），并允许用 ``provider=槽位@组名``
把同一 key 上的多个模型**显式**并到一组。

设计约束（每条都对应上面那条教训）
----------------------------------
1. 满时**不阻塞热路径**：优先选"有空槽"的候选 → 全满则**有界短等待** →
   仍拿不到 ⇒ 返回空串（调用方据此返回 ``busy``，**不计失败**）；**绝不无限等**
   （上限 = ``min(wait_ms, 剩余判定预算)``）；
2. 选择策略 = **least-in-flight**，同分按用户**配置的顺序** tie-break ——
   与降级链共用同一套"顺序即优先级"语义，避免出现两套相反的优先级；
3. **限流按组冷却**：命中 429/1302 时对整个额度组退避（有 ``Retry-After`` 就尊重它），
   **不重试**同一个模型；
4. **全部方法不抛异常**：异常只记日志并降级为"不限流" ——
   宁可少限一次，也不能让审核因为调度器坏了而停摆；
5. 可注入 clock（与 :mod:`infra.model_breaker` 同款）；但**有界等待按真实时间推进**，
   不用注入的 clock 推算（见 :meth:`_wait_steps`）。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Sequence

from core.log import get_logger
from infra.model_pool_config import (
    MAX_SLOTS,
    ConcurrencyAnalysis,
    GroupState,
    analyze_concurrency,
)

_log = get_logger()

#: 并发额度的默认等待上限（毫秒）。用户可在面板改（``advanced.judge_concurrency_wait_ms``）。
#: 1500ms 的依据：它要明显短于一次模型超时（默认 12s），否则"等空槽"比"直接判定"还贵；
#: 又要足够覆盖"上一个请求刚跑完、还没释放"的常见抖动窗口。
DEFAULT_WAIT_MS = 1500

#: 轮询粒度（毫秒）。等待不是靠注入的 clock 推算 —— 假时钟不会自己走，
#: 用它会得到"要么不睡、要么死循环"两个坏结果。等待天然是真实时间的事。
POLL_MS = 50

#: 命中限流后的默认组冷却（秒）。有 ``Retry-After`` 就用它。
DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS = 60

#: ⚠️ ``MAX_SLOTS`` **只从 :mod:`infra.model_pool_config` import**，
#: 本文件**不要**再赋值一份。
#:
#: 2026-10-13 实测：这里原先又写了一份 ``MAX_SLOTS = 1024``，**后定义者赢** ⇒
#: 从本模块 import 到的是那份复制品；两份取值一旦分叉，"调用方拿到哪个"
#: 就取决于**从哪儿 import**。取值依据留在原定义处（单一来源）；
#: 本项由静态检查 A2 守着。

#: 冷却时长上限（秒）。防上游给一个荒谬的 ``Retry-After``（例如 10 年）把模型永久锁死。
MAX_COOLDOWN_SECONDS = 3600


#: 额度组的状态（数据形状住在 :mod:`infra.model_pool_config`，与配置归一化同处一地）。
_GroupState = GroupState


class ModelPool:
    """按额度组限制在途数的并发池。**无 IO、不抛异常**，纯状态 + 有界等待。

    刻意与 :class:`infra.model_breaker.ModelBreaker` 分开：熔断回答"这个模型是不是
    坏了"，池回答"这个额度还有没有空位"。合成一个类会让"忙"与"坏"的记账纠缠在一起，
    而用户明确要求 ``busy`` **不算失败**（否则"忙"会把健康的免费模型熔断掉）。
    """

    def __init__(
        self,
        *,
        enabled: bool = False,
        concurrency: Any = None,
        wait_ms: int = DEFAULT_WAIT_MS,
        clock: Any = None,
        poll_interval_s: float | None = None,
        known_providers: Any = None,
    ) -> None:
        self._clock = clock
        #: 轮询间隔（秒）。测试传 0 即可"跑完但不真的睡"。
        self._poll = POLL_MS / 1000.0 if poll_interval_s is None else max(0.0, float(poll_interval_s))
        self._enabled = bool(enabled)
        self._wait_ms = max(0, int(wait_ms))
        self._groups: dict[str, _GroupState] = {}
        self._group_of: dict[str, str] = {}
        self._rate_limit_cooldown = DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS
        #: 最近一次配置归一化的**完整结果**（含"哪些声明没生效"）。
        #: 必须在 `configure` 之前给默认值 —— 否则"没配并发额度"这条最普通的路径
        #: 会让 `snapshot()` 直接 AttributeError（那是把一个展示问题变成故障）。
        self._diag = ConcurrencyAnalysis()
        #: 默认关闭 ⇒ 未配置时行为与现在**逐字相同**（纯顺序降级、首个成功即返回）。
        self.configure(enabled=enabled, concurrency=concurrency, wait_ms=wait_ms,
                       known_providers=known_providers)

    # -- 配置（热更新）------------------------------------------------------

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def wait_ms(self) -> int:
        return self._wait_ms

    def configure(
        self,
        *,
        enabled: bool | None = None,
        concurrency: Any = None,
        wait_ms: int | None = None,
        known_providers: Any = None,
    ) -> None:
        """改配置（面板改完立刻生效）。

        **不重置在途计数** —— 与熔断器 ``configure`` 同一条理由：
        改配置不该把"正在跑的那些请求"的记账抹掉（那会放出超额的槽位）。
        非法的额度项**逐项跳过并记日志**，不让一处笔误把整池关掉。

        ``known_providers``：AstrBot 当前**已配置的模型 id 集合**（可选）。
        给了就能算出"声明了却没匹配到任何模型"的项（大小写不一致是最常见的成因），
        结果会进 :meth:`snapshot` 的 ``unmatched``；**不给 = 这次不做匹配检查**
        （``providers_known=False``），而不是假装"全都匹配"。
        """
        try:
            if enabled is not None:
                self._enabled = bool(enabled)
            if wait_ms is not None:
                self._wait_ms = max(0, int(wait_ms))
            if concurrency is not None:
                self._load(concurrency, known_providers)
        except Exception as exc:                     # noqa: BLE001 见模块第 5 条
            _log.warning("[N-Guard] 并发池配置失败，已按「不限流」继续：%s", type(exc).__name__)

    def _load(self, concurrency: Any, known_providers: Any = None) -> None:
        """把配置装载进来。解析与容错都在 :mod:`infra.model_pool_config`。"""
        analysis = analyze_concurrency(concurrency, known_providers=known_providers)
        group_of: dict[str, str] = {}
        slots_of: dict[str, int] = {}
        for pid, (slots, group) in analysis.table.items():
            key = str(pid or "").strip()
            if not key:
                continue
            group_of[key] = str(group or key)
            # 同组冲突时**后声明的覆盖先声明的** —— 这一点已由
            # `analyze_concurrency` 记进 `conflicts`，不是无声的（见那里的注释）。
            slots_of[group_of[key]] = slots

        # 保留已有组的 in_flight（热更新不该把在途清零）；被删掉的组留着状态，
        # 让正在跑的那次 `release` 仍能正确落账（见 release 的注释）。
        for group, slots in slots_of.items():
            state = self._groups.setdefault(group, _GroupState())
            state.slots = slots
        self._group_of = group_of
        self._diag = analysis

    def diagnostics(self) -> dict[str, Any]:
        """"哪些并发额度**没生效、为什么**"—— 给面板与启动期告警用。**永不抛异常**。"""
        diag = self._diag
        try:
            return {
                #: 声明了但没匹配到任何已知模型（provider id **区分大小写**）。
                "unmatched": list(diag.unmatched),
                #: 解析失败被跳过的项。
                "dropped": [dict(item) for item in diag.dropped],
                #: 用户**显式**写 ``=0``（不限）—— 是意图，不是问题。
                "unlimited": list(diag.unlimited),
                #: 同组不同槽位（运行期取最后一条生效）。
                "conflicts": list(diag.conflicts),
                #: **是否真的做过匹配检查**。False ⇒ 上面 unmatched 必为空，
                #: 面板必须说"这次没检查"，不许当成"全都匹配上了"。
                "providers_known": bool(diag.checked),
            }
        except Exception as exc:                     # noqa: BLE001 只读展示，绝不因它中断
            _log.warning("[N-Guard] 并发池诊断信息读取失败：%s", type(exc).__name__)
            return {"unmatched": [], "dropped": [], "unlimited": [],
                    "conflicts": [], "providers_known": False}

    # -- 时间 ---------------------------------------------------------------

    def now(self) -> float:
        """当前时刻。测试可注入 clock；异常一律回落到真实时间。"""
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

    def group_of(self, provider_id: str) -> str:
        key = str(provider_id or "").strip()
        return self._group_of.get(key, key)

    def state_of(self, provider_id: str) -> _GroupState:
        return self._groups.setdefault(self.group_of(provider_id), _GroupState())

    def slots_of(self, provider_id: str) -> int:
        return int(self.state_of(provider_id).slots)

    def in_flight_of(self, provider_id: str) -> int:
        return int(self.state_of(provider_id).in_flight)

    def is_cooling(self, provider_id: str) -> bool:
        state = self.state_of(provider_id)
        return state.cooldown_until > 0 and self.now() < state.cooldown_until

    def is_full(self, provider_id: str) -> bool:
        """该 provider 的额度组现在**没有空槽**（不含"冷却中"）。"""
        state = self.state_of(provider_id)
        if state.slots <= 0:
            return False
        return state.in_flight >= state.slots

    def blocked(self, provider_id: str) -> bool:
        """既满又或在冷却 —— 即"现在别选它"。"""
        return self.is_cooling(provider_id) or self.is_full(provider_id)

    def pick(self, candidates: Sequence[str]) -> str:
        """从候选里选一个**有空槽且不在冷却**的：least-in-flight，同分按配置顺序。

        **顺序即优先级**：所有候选都空着（in_flight 全 0）时，选中的必然是
        配置里的**第一个** —— 这正是"平时一直用最便宜的那个"那条诉求。
        只有当前面几个正忙时，才会分流到后面的模型（这就是"并行分担"）。
        """
        best = ""
        best_key: tuple[int, int] | None = None
        for index, raw in enumerate(candidates or ()):
            pid = str(raw or "").strip()
            if not pid or self.blocked(pid):
                continue
            key = (self.in_flight_of(pid), index)
            if best_key is None or key < best_key:
                best, best_key = pid, key
        return best

    # -- 占用 / 释放 --------------------------------------------------------

    def try_acquire(self, provider_id: str) -> bool:
        """**立即**占一个槽（不等）。成功返回 True。

        ``enabled=False`` 或该组"不限"（槽位 0）时**恒返回 True 且不记账** ——
        这是"降级为不限流"的落点，保证关闭时行为与改造前逐字相同。
        """
        if not self._enabled:
            return True
        try:
            key = str(provider_id or "").strip()
            if self.is_cooling(key):
                return False
            state = self.state_of(key)
            if state.slots <= 0:
                return True
            if state.in_flight >= state.slots:
                state.skipped_full += 1
                return False
            state.in_flight += 1
            # 记下"是谁占的" —— release 要靠它把减记落回**正确的组**（见 release）。
            state.holders[key] = state.holders.get(key, 0) + 1
            return True
        except Exception as exc:                     # noqa: BLE001
            _log.warning("[N-Guard] 并发池占位失败（按不限流放行）：%s", type(exc).__name__)
            return True

    def release(self, provider_id: str) -> None:
        """释放一个槽。**幂等**，绝不会把在途数减到负数。

        ⚠️ 调用方必须在 ``finally`` 里调它 —— 异常路径漏调一次，这个额度组
        就永久少一个槽（"越跑越窄"，且没有任何报错）。e2e 专门钉住这一条。

        ⚠️ 两条**必须**遵守的记账纪律（2026-10-06 对抗性验证抓出来的静默漏槽）：
        1. **不按"当前是不是开着"短路**。acquire 与 release 之间开关可能被
           ``_refresh`` 翻掉（面板改动 / 另一条判定触发刷新）；若这里因为
           ``enabled`` 已是 False 就直接 return，那次释放就丢了 ——
           再把开关打开时槽位已永久少一个。
        2. **按 acquire 时记录的持有者找组，不按"当前映射"**。配置热更新会把
           一个 provider 换到别的额度组，而它的槽还留在旧组上；用当前映射去减，
           减记会落到新组（那里没人占）、**旧组的在途永久残留**。
        两者都**不报错**，表现是"跑一阵就永远 busy、免费模型再也用不了"。
        """
        try:
            key = str(provider_id or "").strip()
            state = self._group_holding(key)
            if state is None:
                return
            held = state.holders.get(key, 0)
            if held <= 0:
                return
            state.holders[key] = held - 1
            state.in_flight = max(0, state.in_flight - 1)
        except Exception as exc:                     # noqa: BLE001
            _log.warning("[N-Guard] 并发池释放失败：%s", type(exc).__name__)

    def _group_holding(self, key: str) -> _GroupState | None:
        """找到**当前持有着 ``key`` 的槽**的那个额度组；没人持有返回 ``None``。

        ``in_flight`` 只有在"受限且真的占到了槽"时才会自增，所以
        ``holders`` 里没有这个 key ⇒ 它没占槽 ⇒ 释放应为空操作（**幂等**的落点）。
        """
        for state in self._groups.values():
            if state.holders.get(key, 0) > 0:
                return state
        return None

    # -- 有界等待 -----------------------------------------------------------

    def _wait_steps(self, wait_ms: int | None, budget_s: float | None) -> int:
        """算出最多轮询几步。

        等待上限取 ``min(wait_ms, 剩余判定预算)``：
        * 超过判定预算的等待没有意义 —— 外层会在那之前把整条判定掐断；
        * 用**步数**而不是"用 clock 比 deadline"：注入的假时钟不会自己走，
          按它算 deadline 只会得到"要么一步不等、要么死循环"。等待本就是真实时间的
          事情，所以这里按真实的轮询粒度折算步数，测试传 ``poll_interval_s=0``
          就能跑完而几乎不耗时间。
        """
        limit = self._wait_ms if wait_ms is None else max(0, int(wait_ms))
        if budget_s is not None:
            limit = min(limit, max(0, int(float(budget_s) * 1000)))
        if limit <= 0:
            return 0
        return max(1, int(limit / POLL_MS))

    async def acquire(
        self, provider_id: str, wait_ms: int | None = None, budget_s: float | None = None
    ) -> bool:
        """占一个槽：先立即试，不成就**有界等待**。**绝不无限等。**

        这条路径用不到"选谁"（调用方已选定），所以它只对着**这一个** provider 等。
        """
        if not self._enabled:
            return True
        try:
            if self.try_acquire(provider_id):
                return True
            for _ in range(self._wait_steps(wait_ms, budget_s)):
                await asyncio.sleep(self._poll)
                if self.try_acquire(provider_id):
                    return True
            return False
        except Exception as exc:                     # noqa: BLE001
            _log.warning("[N-Guard] 并发池等待失败（按不限流放行）：%s", type(exc).__name__)
            return True

    async def reserve(
        self, candidates: Sequence[str], wait_ms: int | None = None, budget_s: float | None = None
    ) -> str:
        """**选一个有空槽的候选并占住它**；全满则有界等待。拿不到返回空串。

        这是降级链用的主入口：返回空串 ⇒ 调用方返回 ``busy``
        （**不计失败、不计熔断、不进降级链的失败原因**）。
        ``enabled=False`` 时恒返回空串 —— 调用方据此走**纯顺序降级**那条老路径。
        """
        if not self._enabled:
            return ""
        try:
            pid = self.pick(candidates)
            if pid and self.try_acquire(pid):
                return pid
            for _ in range(self._wait_steps(wait_ms, budget_s)):
                await asyncio.sleep(self._poll)
                pid = self.pick(candidates)
                if pid and self.try_acquire(pid):
                    return pid
            self._note_skipped(candidates)
            return ""
        except Exception as exc:                     # noqa: BLE001
            _log.warning("[N-Guard] 并发池选路失败（按不限流放行）：%s", type(exc).__name__)
            return ""

    def _note_skipped(self, candidates: Sequence[str]) -> None:
        """记一次「因满而放弃」。**只在放弃时记一次**，不按轮询次数记。

        面板上的「因满跳过」是"并发额度配小了"的唯一信号。
        只对**已登记且真的满**的组记账 —— 不存在的 provider 不制造空壳行。
        """
        try:
            for raw in candidates or ():
                pid = str(raw or "").strip()
                if not pid:
                    continue
                state = self._groups.get(self.group_of(pid))
                if state is not None and 0 < state.slots <= state.in_flight:
                    state.skipped_full += 1
        except Exception as exc:                     # noqa: BLE001
            _log.warning("[N-Guard] 并发池跳过计数失败：%s", type(exc).__name__)

    # -- 限流冷却 -----------------------------------------------------------

    def note_rate_limited(self, provider_id: str, retry_after: float | None = None) -> float:
        """对**整个额度组**做冷却退避。返回冷却秒数。

        「不重试」是在调用层做的（:mod:`infra.llm` 收到 429/1302 直接换下一个候选）；
        这里负责把"这组现在别打"这件事记下来，让后续请求直接跳过它。
        有平台给的 ``Retry-After`` 就尊重它，否则用默认值；
        两者都被 :data:`MAX_COOLDOWN_SECONDS` 钳制（防上游给个荒谬值把模型永久锁死）。
        """
        try:
            # ⚠️ ``retry_after`` 的**类型是外部给的**（内层端口 / 未来替身可能塞进
            # 非数字）。要把"解析失败"与"上游给了个坏值"都**回落到默认冷却**：
            # 若直接 float() 抛出去，就变成"冷却=0 ⇒ 完全不退避"（fail-open），
            # 限流会立刻复发。宁可退避一次，也不能因为解析不了就不退避。
            secs = 0.0
            if retry_after is not None:
                try:
                    secs = float(retry_after)
                except (TypeError, ValueError):
                    secs = 0.0
            if not (secs > 0):
                secs = float(self._rate_limit_cooldown)
            secs = max(1.0, min(MAX_COOLDOWN_SECONDS, secs))
            state = self.state_of(provider_id)
            state.cooldown_until = self.now() + secs
            return secs
        except Exception as exc:                     # noqa: BLE001
            _log.warning("[N-Guard] 并发池冷却记账失败：%s", type(exc).__name__)
            return 0.0

    # -- 呈现 ---------------------------------------------------------------

    def snapshot(self) -> dict[str, Any]:
        """给面板看的全量状态（**永不抛异常**）。"""
        now = self.now()
        rows: list[dict[str, Any]] = []
        try:
            for group, state in sorted(self._groups.items()):
                row = {"group": group}
                row.update(state.as_dict(now))
                rows.append(row)
        except Exception as exc:                     # noqa: BLE001
            return {"enabled": self._enabled, "wait_ms": self._wait_ms,
                    "groups": [], "error": type(exc).__name__, **self.diagnostics()}
        return {
            "enabled": self._enabled,
            "wait_ms": self._wait_ms,
            # provider → 额度组 的映射：让用户一眼看出"哪些模型在共用一份额度"。
            "providers": dict(self._group_of),
            "groups": rows,
            # "声明了却没生效"的各类项 —— 面板「模型健康」据此给出可操作的提示。
            # 少了它们，"我填了、但它没生效"就只剩一个看不出异常的正常界面。
            **self.diagnostics(),
        }

    def stats(self) -> dict[str, int]:
        return {
            "groups": len(self._groups),
            "in_flight": sum(s.in_flight for s in self._groups.values()),
            "skipped_full": sum(s.skipped_full for s in self._groups.values()),
        }


__all__ = [
    "DEFAULT_RATE_LIMIT_COOLDOWN_SECONDS",
    "DEFAULT_WAIT_MS",
    "MAX_COOLDOWN_SECONDS",
    "MAX_SLOTS",
    "POLL_MS",
    "ModelPool",
]
