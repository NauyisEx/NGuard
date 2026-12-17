"""断网闸门（**纯状态机**）—— 进程级单例，可注入时钟。

用户的原话（2026-10-17）
-----------------------
> 「我部署的机器上就是可能偶尔有**几秒到数十秒网络断开**，然后再自动连接。」

所以判定层不能把"一次连不上"当成"这个模型坏了"（那是降级链的判断），
更不能每条消息都去重试一遍 —— 断网期间每条消息都等满一次 ``timeout``，
会把消息处理线整体拖住，而**等的那几十秒里网络本来就不通**，等也是白等。

三层由内到外：

1. **单候选重试**（在 :mod:`infra.llm`）：同一候选按退避阶梯等一等再试，
   直到用完 :func:`network_deadline_seconds` 的时间预算；
2. **断网闸门**（本模块）：连续 N 次**网络级**失败之后开门，开门期间
   :func:`is_open` 为真，调用方**直接返回**、不碰模型；冷却到点后
   :func:`allow_probe` 只放**一条**探针出去试，成功就整扇门复位；
3. **降级链**（:mod:`infra.llm_chain`）：闸门关着的时候每个候选都会瞬间返回
   ``network_down``，链自然走完 —— 不会因为"网络断了"去逐个等超时。

⚠️ 参数读取 / 退避阶梯解析 / "哪些异常算断网"的判据都搬到了
:mod:`infra.llm_retry_policy`（同样为了守住 400 行预算）。本模块只留**状态机**，
并把那几个名字**再导出**，既有引用点（``infra.llm`` / ``core.stage_budgets`` /
本文件的测试）一行都不用改。

为什么是"连续 N 次"而不是"最近一次"
------------------------------------
与 :mod:`infra.model_breaker` 同一条判据：偶发单次抖动（第三方中转站常态）
不该立刻关门；只有"一直连不上"才该把整条调用线停下来等网络回来。

为什么冷却要翻倍
----------------
断网几十秒时 5 秒醒来一次合理；但真断了 10 分钟，固定 5 秒会让探针每 5 秒打一次
（白占消息处理线的时隙）。所以每失败一个窗口就翻倍到上限（默认 30 秒）。
它**不影响模型健康记账**：断网不是模型的错（见 :data:`REASON_NETWORK_DOWN`）。

配置读不到时的方向
------------------
**一律用默认值并留痕**，不退回"永远开着"：闸门永远开着等于把审核静默停掉，
比多等几十秒危险得多。具体读取与留痕在 :mod:`infra.llm_retry_policy`。

消息（= 一次判定）级的两个快照
------------------------------
2026-10-17 独立验证抓到**阻断级**回归：首选端点自己连不上（DNS / 拒绝）时，
若闸门在每个候选上实时判定，首选会把闸门顶开，**同一条消息的备用候选**随后被
拦下 —— 备用一次都没被调用。而 `ConnectionRefused` 分不清"本机断网"与"这个端点挂了"。

所以 :class:`infra.llm_chain.ChainLlm` 在整次判定的首尾各调一次
:func:`begin_message` / :func:`finish_message`：**闸门结论一条消息只取一次**、
**网络失败一条消息只记一次**（整链都 network/timeout 才记，权重=失败候选数）：首选坏、备用好 ⇒ 备用必被调用；真断网 ⇒ 一条消息就把闸门顶开。

线程/协程安全
-------------
：data:`_STATE` 是模块级单例，所有对外函数**内部没有 await**（单事件循环下
等价于原子）。**不要**在这些函数里加 ``await`` —— 那会让"只放一条探针"
在并发下失效（两个协程同时看到"还没放过探针"）。
"""

from __future__ import annotations

import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Callable

from core.log import get_logger

# 参数与判据住在 :mod:`infra.llm_retry_policy`；这里**再导出**给既有引用点用。
from infra.llm_retry_policy import (  # noqa: F401  (再导出)
    BACKOFF_MAX_COUNT,
    BACKOFF_MAX_STEP,
    BACKOFF_MIN_COUNT,
    DEFAULT_BACKOFF_STEPS,
    DEFAULT_BACKOFF_TEXT,
    DEFAULT_GATE_COOLDOWN_SECONDS,
    DEFAULT_GATE_FAILURES,
    DEFAULT_GATE_MAX_COOLDOWN_SECONDS,
    DEFAULT_NETWORK_DEADLINE_SECONDS,
    backoff_ladder,
    gate_cooldown_seconds,
    gate_failures,
    gate_max_cooldown_seconds,
    is_network_exception,
    network_deadline_seconds,
    parse_backoff,
)

_log = get_logger()


# ---------------------------------------------------------------------------
# 时钟（可注入，便于测试"冷却到点"而不用真等）
# ---------------------------------------------------------------------------

_clock: Callable[[], float] = time.monotonic


def set_clock(clock: Callable[[], float] | None) -> None:
    """替换时钟。``None`` = 恢复 :func:`time.monotonic`（测试收尾要调）。"""
    global _clock
    _clock = clock if callable(clock) else time.monotonic


def now() -> float:
    """当前时刻（秒）。**只走注入的时钟**，测试里可控。"""
    try:
        return float(_clock())
    except Exception:
        # 时钟坏掉不该让审核停摆：退回真实单调时钟。
        return time.monotonic()


# ---------------------------------------------------------------------------
# 闸门状态（进程级单例）
# ---------------------------------------------------------------------------


@dataclass
class OutageState:
    """闸门的全部状态。**没有 IO**；``as_dict`` 仅供日志 / 面板读取。"""

    #: 连续**网络级**失败次数（``note_success`` 清零）。
    failures: int = 0
    #: 门是否开着（含"半开"：冷却到点、探针还没成功）。
    opened: bool = False
    #: 当前窗口的冷却秒数（翻倍到上限）。
    cooldown_seconds: float = 0.0
    #: 当前窗口的冷却截止时刻（单调时钟，秒）。
    cooldown_until: float = 0.0
    #: 本窗口的探针是否已经放过（同一窗口只放一条）。
    probe_used: bool = False
    #: 最近一次网络级失败的时刻。
    last_failure_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        remaining = max(0.0, self.cooldown_until - now())
        return {
            "failures": self.failures,
            "opened": self.opened,
            "cooldown_seconds": round(self.cooldown_seconds, 3),
            "cooldown_remaining": round(remaining, 3),
            "cooldown_until": round(self.cooldown_until, 3),
            "probe_used": self.probe_used,
            "last_failure_at": round(self.last_failure_at, 3),
        }


_STATE = OutageState()


def reset() -> None:
    """清空闸门与消息级状态（测试 / 手动恢复用；**不碰**注入的时钟与 settings 绑定）。"""
    global _STATE
    _STATE = OutageState()
    #: ⚠️ 必须是 ``None``（"没有消息在跑"），**不能**写 ``0.0``：``0.0`` 在
    #: :func:`message_elapsed` 的语义里是"本条消息起算于 0 秒"，一旦注入的时钟
    #: 起点不为 0（测试里是 1000），elapsed 立刻变成 1000 ⇒ 共享预算当场判超
    #: ⇒ 首次超时就 break（2026-10-17 全量复跑 4 条红，根因在此）。
    _MESSAGE_STARTED_AT.set(None)
    _MESSAGE_BLOCKED.set(False)
    _MESSAGE_IS_PROBE.set(False)
    _MESSAGE_ACTIVE.set(False)
    _MESSAGE_ATTEMPTS.set(())
    _MESSAGE_NET_FED.set(0)


def note_network_failure(
    settings: Any, *, at: float | None = None, weight: int = 1
) -> dict[str, Any]:
    """记**网络级**失败，返回最新快照（``dict``，可直接打进日志）。

    * ``weight``：这一次记几次。整链确认（都 network/timeout）时传"失败候选数" ——
      N 个独立端点同时连不上比"同一条消息重试 10 次"更有说服力（见 :func:`finish_message`）。
    * 没开门：累加到阈值就开门，冷却 = ``judge_outage_gate_cooldown_seconds``；
    * 已开门：只在"探针刚失败"或"冷却已到点又失败"时**翻倍**（到上限）。同一窗口内
      多次失败不重复翻倍，否则一次调用内的重试就能把 5 秒直接顶到 30 秒。
    """
    state = _STATE
    moment = now() if at is None else float(at)
    state.failures += max(1, int(weight or 1))
    state.last_failure_at = moment
    threshold = gate_failures(settings)
    if not state.opened:
        if state.failures >= threshold:
            state.opened = True
            state.cooldown_seconds = gate_cooldown_seconds(settings)
            state.cooldown_until = moment + state.cooldown_seconds
            state.probe_used = False
            _log.warning(
                "[N-Guard] 判定模型连续 %d 次网络级失败 —— 打开**断网闸门**："
                "暂停调用 %.1f 秒（期间消息照常入库，恢复后自动继续）。",
                state.failures, state.cooldown_seconds,
            )
    elif state.probe_used or moment >= state.cooldown_until:
        base = max(state.cooldown_seconds, gate_cooldown_seconds(settings))
        cap = gate_max_cooldown_seconds(settings)
        state.cooldown_seconds = min(cap, base * 2.0)
        state.cooldown_until = moment + state.cooldown_seconds
        state.probe_used = False
        _log.warning(
            "[N-Guard] 断网闸门的探针也失败了 —— 冷却翻倍到 %.1f 秒（上限 %.1f）。",
            state.cooldown_seconds, cap,
        )
    return state.as_dict()


def note_success() -> None:
    """拿到文本 = 网络是通的：清零、开着的门复位。"""
    state = _STATE
    if state.opened:
        _log.info(
            "[N-Guard] 判定模型恢复（连续失败 %d 次后成功）—— 关闭断网闸门。",
            state.failures,
        )
    state.failures = 0
    state.opened = False
    state.cooldown_seconds = 0.0
    state.cooldown_until = 0.0
    state.probe_used = False


def is_open(settings: Any = None) -> bool:
    """现在是否处于"网络不可用"窗口（含冷却到点但还没探成功的**半开**态）。

    ``settings`` 只为签名一致（阈值在 :func:`note_network_failure` 里读）——
    这里**不读配置**：查状态是热路径上最频繁的调用。
    """
    return bool(_STATE.opened)


def allow_probe(settings: Any = None) -> bool:
    """现在能不能放一条探针出去试。

    * 门没开 ⇒ True；门开着但没到冷却点 ⇒ False（网络还没回来）；
    * 冷却到点后 ⇒ **只放一条**：同一窗口内第二次返回 False，直到
      :func:`note_success` 复位或 :func:`note_network_failure` 开新窗口。
    """
    state = _STATE
    if not state.opened:
        return True
    if now() < state.cooldown_until:
        return False
    if state.probe_used:
        return False
    state.probe_used = True
    return True


def snapshot() -> dict[str, Any]:
    """只读快照（日志 / 面板 / 告警用）。"""
    return _STATE.as_dict()


# ---------------------------------------------------------------------------
# 消息（= 一次判定）级状态 —— 闸门"只拦新消息"，网络失败"一条消息只记一次"
# ---------------------------------------------------------------------------

#: 算"网络类"的失败类别（见 ``infra.llm.AstrBotLlm._last_failure_class``）。
_NETWORK_LIKE = ("network", "timeout")

# ⚠️ **消息级状态必须 per-task，不能用模块全局**（2026-10-17 独立验证抓到的阻断项）：
# 一个进程里同时可能有多条消息在判定，模块全局会让它们**互相覆盖** ——
# 实测后果：① 新消息把 `_message_started_at` 重置 ⇒ 在途消息的预算永远到不了上限
# （单条消息 11 次调用 / 197.5s，`elapsed` 最大只有 44s）＝**重试无上限**；
# ② 新消息清空 attempts ⇒ 在途那条的网络失败**一次都不喂闸门**（failures=0）；
# ③ 同一次断网的三条并发消息返回三种不同原因码；
# ④ 同一批消息里闸门冷却被重复翻倍。
# ⇒ 改用 ``ContextVar``：每个 asyncio 任务各拿到自己的一份（不用 await 也不会串）。
# ⚠️ 闸门本身的 ``_STATE`` 仍是进程级单例（那是"全局网络状态"，本就应该全局）。
#: 本条消息的开始时刻（跨候选共享的"等网络回来"预算从它算）。
#: ⚠️ 哨兵必须是 ``None``，**不能**用 ``0.0``：注入时钟的起点常常就是 0，
#: 拿 ``<= 0`` 判"未起算"会把它当成没起算 ⇒ 每次重新锚定 ⇒ **共享预算静默失效**
#:（2026-10-17 我自己的探针在这个边界上抓到的）。
_MESSAGE_STARTED_AT: ContextVar[float | None] = ContextVar(
    "nguard_msg_started_at", default=None
)
#: 本条消息开始时闸门的结论（``True`` = 这条消息整条跳过）。
_MESSAGE_BLOCKED: ContextVar[bool] = ContextVar("nguard_msg_blocked", default=False)
#: 本条消息是不是"半开态放出去的那条探针"（决定失败后闸门怎么收尾）。
_MESSAGE_IS_PROBE: ContextVar[bool] = ContextVar("nguard_msg_is_probe", default=False)
#: 现在是否有"消息"在进行中（由 chain 的 begin/finish 维护）。
_MESSAGE_ACTIVE: ContextVar[bool] = ContextVar("nguard_msg_active", default=False)
#: 本条消息里每个候选的结局类别（成功记空串）。用 tuple：不可变，并发下不会串。
_MESSAGE_ATTEMPTS: ContextVar[tuple[str, ...]] = ContextVar(
    "nguard_msg_attempts", default=()
)
#: 本条消息**已经喂给闸门**的权重（= 已结算的网络类失败候选数）。
#: 有它才能"中途开闸"与"末尾兜底"两不相欠：每次只补差额，同一次失败永不记两遍。
_MESSAGE_NET_FED: ContextVar[int] = ContextVar("nguard_msg_net_fed", default=0)

#: 一条消息里网络类失败累计到**几个候选**就当场开闸（不等整链走完）。
#: 为什么必须中途开：整链走完要 68–128 秒（阶梯在首选上就花掉大半预算），
#: 这段时间里**新到**的消息各自再花一份完整预算 —— 就是并发踩踏。
#: 两个**不同端点**都连不上 / 都超时，已经足以说明"问题在本机这一侧"。
#: 取 ``min(本值, judge_outage_gate_failures)``：用户把阈值调到 1 时不该还需要等 2 个。
EARLY_TRIP_CANDIDATES = 2

#: 配置门面的取值回调（由 :class:`infra.llm.AstrBotLlm` 构造时绑定）。
#: 为什么要绑：chain 负责消息边界，但它不认识配置系统；而阈值/预算是配置项。
_settings_getter: Callable[[], Any] | None = None


def bind_settings(getter: Callable[[], Any] | None) -> None:
    """绑定"去哪里取 settings"。换端口 / 换插件实例时重新绑定即可。"""
    global _settings_getter
    _settings_getter = getter if callable(getter) else None


def _settings() -> Any:
    getter = _settings_getter
    if not callable(getter):
        return None
    try:
        return getter()
    except Exception:                          # noqa: BLE001 取配置失败按默认值走
        return None


def begin_message(settings: Any = None) -> None:
    """一条消息开始时调一次：快照闸门结论、重置共享预算与候选记录。

    结论在这里定死：首选自己连不上，不许把同一条消息的备用候选拦在门外。
    """
    _MESSAGE_STARTED_AT.set(now())
    _MESSAGE_ATTEMPTS.set(())
    _MESSAGE_NET_FED.set(0)
    _MESSAGE_ACTIVE.set(True)
    opened = is_open(settings)
    allowed = (not opened) or allow_probe(settings)
    _MESSAGE_BLOCKED.set(opened and not allowed)
    _MESSAGE_IS_PROBE.set(opened and allowed)


def message_blocked(settings: Any = None) -> bool:
    """本条消息是否整条跳过（门开着且本条不放探针）。

    没有 chain（直接调端口 / 单测）就退回"现场判断"。
    """
    if _MESSAGE_ACTIVE.get():
        return _MESSAGE_BLOCKED.get()
    return is_open(settings) and not allow_probe(settings)


def message_elapsed() -> float:
    """本条消息已花的秒数（跨候选共享的预算靠它）。

    没有 ``begin_message`` 时**惰性起算**（否则直接调端口时预算恒 0 = 无限重试）。
    """
    started = _MESSAGE_STARTED_AT.get()
    if started is None:
        started = now()
        _MESSAGE_STARTED_AT.set(started)
    return max(0.0, now() - started)


def _feed_gate_early(settings: Any, attempts: tuple[str, ...]) -> None:
    """消息进行中就喂闸门：**不同候选**累计到 ``EARLY_TRIP_CANDIDATES`` 个网络类失败。

    只补喂"还没喂过的那部分"（``_MESSAGE_NET_FED`` 记着已喂权重），
    所以 :func:`finish_message` 收尾时也只用补差额 —— 同一次失败永不记两遍。

    为什么可以安全地"提前记账"：任一条消息后面**真拿到文本**就会走
    ``note_success()``，那里把失败计数清零并关门；也就是说"先记 2 次、后来又通了"
    会自己愈合，不会留下冤枉账。
    """
    effective = settings if settings is not None else _settings()
    net_like = sum(1 for item in attempts if item in _NETWORK_LIKE)
    threshold = min(EARLY_TRIP_CANDIDATES, max(1, gate_failures(effective)))
    if net_like < threshold:
        return
    fed = _MESSAGE_NET_FED.get()
    if net_like <= fed:
        return
    _MESSAGE_NET_FED.set(net_like)
    note_network_failure(effective, weight=net_like - fed)


def note_attempt(outcome: str, settings: Any = None) -> None:
    """记一个候选的结局（``network`` / ``timeout`` / ``provider`` / 空串=成功）。

    消息进行中：记录 + **网络类失败到量就中途喂闸门**（见 :func:`_feed_gate_early`）；
    没有消息（直接调端口）就当场记一次网络级失败。
    """
    value = str(outcome or "")
    if _MESSAGE_ACTIVE.get():
        attempts = _MESSAGE_ATTEMPTS.get() + (value,)
        _MESSAGE_ATTEMPTS.set(attempts)
        if value in _NETWORK_LIKE:
            _feed_gate_early(settings, attempts)
        return
    if value in _NETWORK_LIKE:
        note_network_failure(settings if settings is not None else _settings())
    elif _STATE.opened:
        # 没有 chain 的路径也要收尾探针：门开着还走到这里 ⇒ 这条是探针且非网络结局。
        note_success()


def release_probe() -> None:
    """把"探针已被认领"还回去 —— 用于**一次 attempt 都没发出去**的那种消息。

    为什么必须有（2026-10-17 独立验证抓到的**闸门永久锁死**）：
    若所有候选都在熔断里，``begin_message`` 会认领探针，但链把它们全部跳过 ⇒
    一次端口调用都没有 ⇒ ``finish_message`` 在"没有 attempts"处提前返回，
    **探针永远不归还** ⇒ 闸门永久停在"开着 + 探针已用"，之后每条消息都报
    "网络不可用"且零调用，**只能重启插件**才恢复。
    """
    _STATE.probe_used = False


def finish_message(settings: Any = None) -> bool:
    """一条消息结束时调一次。返回**是否判定为"整次断网"**（整链都 network/timeout）。

    任一候选成功、或有候选是 ``provider`` 类失败（500 / 429 / 内容过滤 / 空回复）⇒
    那是"网络通、服务商的事"，**永不**喂闸门（探针消息还要复位闸门），返回 False。

    注意这是**兜底**：真正的开闸往往在中途就发生了（:func:`_feed_gate_early`）——
    整链走完要 68–128 秒，等它结束再开闸等于让这段时间里新到的消息各烧一份预算。
    """
    attempts = list(_MESSAGE_ATTEMPTS.get())
    fed = _MESSAGE_NET_FED.get()
    was_probe = _MESSAGE_IS_PROBE.get()
    _MESSAGE_ATTEMPTS.set(())
    _MESSAGE_NET_FED.set(0)
    _MESSAGE_IS_PROBE.set(False)
    _MESSAGE_ACTIVE.set(False)
    if not attempts:
        # 一次 attempt 都没发出（典型：候选全在熔断里被跳过）⇒ 探针必须还回去，
        # 否则就是上面 :func:`release_probe` 说的那个永久锁死。
        if was_probe:
            release_probe()
        return False
    if any(item not in _NETWORK_LIKE for item in attempts):
        # 有候选不是网络类失败（成功 / 429 / 500 / 空回复）⇒ 网络这一层已经通了。
        # 探针消息必须在这里复位：否则闸门会停在"探针已用、不再放行"，
        # 之后每条消息都报"网络不可用"（2026-10-17 自查抓到的死角）。
        if was_probe:
            note_success()
        return False
    # 中途已经喂过 ``fed`` 次（见 :func:`_feed_gate_early`），这里只补差额：
    # 权重口径始终是"失败候选数"，不会因为分两次喂就翻倍。
    remaining = len(attempts) - fed
    if remaining > 0:
        note_network_failure(
            settings if settings is not None else _settings(), weight=remaining
        )
    return True


__all__ = [
    "BACKOFF_MAX_COUNT",
    "BACKOFF_MAX_STEP",
    "BACKOFF_MIN_COUNT",
    "DEFAULT_BACKOFF_STEPS",
    "DEFAULT_BACKOFF_TEXT",
    "DEFAULT_GATE_COOLDOWN_SECONDS",
    "DEFAULT_GATE_FAILURES",
    "DEFAULT_GATE_MAX_COOLDOWN_SECONDS",
    "DEFAULT_NETWORK_DEADLINE_SECONDS",
    "EARLY_TRIP_CANDIDATES",
    "OutageState",
    "allow_probe",
    "backoff_ladder",
    "begin_message",
    "bind_settings",
    "finish_message",
    "gate_cooldown_seconds",
    "gate_failures",
    "gate_max_cooldown_seconds",
    "is_network_exception",
    "is_open",
    "message_blocked",
    "message_elapsed",
    "network_deadline_seconds",
    "note_attempt",
    "note_network_failure",
    "note_success",
    "now",
    "parse_backoff",
    "release_probe",
    "reset",
    "set_clock",
    "snapshot",
]
