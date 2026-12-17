"""判定模型**重试策略的参数与判据** —— 从 :mod:`infra.llm_outage` 拆出。

为什么拆（2026-10-17）
----------------------
``infra/llm_outage.py`` 最初把"**参数与判据**"（读配置、解析退避阶梯、
"哪些异常算断网"）和"**闸门状态机**"（连续失败计数 / 冷却 / 探针）写在一起，
一次就顶到 500 多行 —— 越过本项目的 400 行预算（"膨胀就拆，不抬预算"）。
两者边界很清楚，拆开之后各自都能单测：

* **本模块无状态**：给一份 settings，回答"预算多少 / 阶梯几档 / 这个异常算不算断网"；
* :mod:`infra.llm_outage` **只有状态**：什么时候开门、什么时候放探针、什么时候复位。

配置读不到时的方向
------------------
**一律用默认值并留痕**（:func:`_trace_once`），不退回"永远开着"：
闸门永远开着等于把审核静默停掉，比多等几十秒危险得多。

退避阶梯为什么必须只有一处解析
------------------------------
``core.stage_budgets`` 的预算推导要从这里取阶梯（经 :mod:`infra.llm` 再导出）。
另写一份必然漂移 —— 表现是"重试按 A 跑、预算按 B 算"，外层照样会掐断降级链。
"""

from __future__ import annotations

import math
import socket
from typing import Any

from core import keys
from core.log import get_logger

_log = get_logger()

# -- 默认值与范围（与内部 ``features/settings_schema.json`` 一一对应）---------
#
#: 一次判定"等网络回来"的总预算（秒）。60 秒：用户实测断网是"几秒到数十秒"，
#: 留一倍余量；再长就会让消息处理线等太久（而那时网络多半还没回来）。
DEFAULT_NETWORK_DEADLINE_SECONDS = 60.0
#: 退避阶梯（秒，逗号分隔）。末档会重复使用，直到时间预算用完。
DEFAULT_BACKOFF_TEXT = "0.5,1,2,4,8,10"
DEFAULT_BACKOFF_STEPS: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 8.0, 10.0)
#: 连续几次网络级失败就开门。
DEFAULT_GATE_FAILURES = 3
#: 开门后的初始冷却（秒）。
DEFAULT_GATE_COOLDOWN_SECONDS = 5.0
#: 冷却翻倍的上限（秒）。
DEFAULT_GATE_MAX_COOLDOWN_SECONDS = 30.0
#: 同类告警节流（分钟）。**本轮只加键**，读取在第 3 波（告警）用。

#: 退避阶梯的条数与单档上限 —— 与面板的校验口径一致。
BACKOFF_MIN_COUNT = 1
BACKOFF_MAX_COUNT = 8
BACKOFF_MAX_STEP = 60.0

# ---------------------------------------------------------------------------
# 配置读取（读不到 ⇒ 默认值 + 留痕；**不退回"永远开着"**）
# ---------------------------------------------------------------------------

#: 已经警告过的配置问题（同一个键只留一条 —— 这段代码在热路径上，不能刷屏）。
_warned: set[str] = set()


def _trace_once(message: str) -> None:
    if message in _warned:
        return
    _warned.add(message)
    _log.warning("[N-Guard] %s", message)


def _number(
    settings: Any,
    key: str,
    default: float,
    *,
    minimum: float,
    maximum: float | None = None,
    integer: bool = False,
) -> float:
    """读一个数值配置。**任何异常 / 越界都退回 default** 并留一条痕。

    ``maximum`` 为 ``None`` 时表示**不设上限**（v0.67.3）：这些数（超时、重试次数、
    预算）的正确值取决于使用者的模型和机器，插件不替他拍 —— 原先这里必填一个硬顶，
    结果"面板放行、运行期按更小的值干活"。下限仍然保留（0 / 负数没有意义）。
    """
    if settings is None:
        _trace_once(
            f"读不到配置 {key}（settings 缺失），按默认 {default} 处理"
        )
        return float(default)
    try:
        if integer:
            value = float(
                settings.get_int(
                    key, int(default), minimum=int(minimum),
                    maximum=None if maximum is None else int(maximum),
                )
            )
        else:
            value = float(
                settings.get_float(
                    key, float(default), minimum=float(minimum),
                    maximum=None if maximum is None else float(maximum),
                )
            )
    except Exception as exc:                       # noqa: BLE001 配置读炸不许影响审核
        _trace_once(
            f"读取配置 {key} 失败（{type(exc).__name__}），按默认 {default} 处理"
        )
        return float(default)
    if not math.isfinite(value) or value < minimum:
        _trace_once(
            f"配置 {key}={value!r} 低于 {minimum}，按默认 {default} 处理"
        )
        return float(default)
    if maximum is not None and value > maximum:
        _trace_once(
            f"配置 {key}={value!r} 超出 {minimum}~{maximum}，按默认 {default} 处理"
        )
        return float(default)
    return value


def network_deadline_seconds(settings: Any) -> float:
    """一次判定"等网络回来"的总预算（``advanced.judge_network_deadline_seconds``）。"""
    return _number(
        settings,
        keys.ADV_JUDGE_NETWORK_DEADLINE_SECONDS,
        DEFAULT_NETWORK_DEADLINE_SECONDS,
        minimum=5.0,
    )


def gate_failures(settings: Any) -> int:
    """连续几次网络级失败就开门（``advanced.judge_outage_gate_failures``）。"""
    return int(
        _number(
            settings,
            keys.ADV_JUDGE_OUTAGE_GATE_FAILURES,
            float(DEFAULT_GATE_FAILURES),
            minimum=1.0,
            integer=True,
        )
    )


def gate_cooldown_seconds(settings: Any) -> float:
    """闸门初始冷却（``advanced.judge_outage_gate_cooldown_seconds``）。"""
    return _number(
        settings,
        keys.ADV_JUDGE_OUTAGE_GATE_COOLDOWN_SECONDS,
        DEFAULT_GATE_COOLDOWN_SECONDS,
        minimum=1.0,
    )


def gate_max_cooldown_seconds(settings: Any) -> float:
    """冷却翻倍上限（``advanced.judge_outage_gate_max_cooldown_seconds``）。"""
    return _number(
        settings,
        keys.ADV_JUDGE_OUTAGE_GATE_MAX_COOLDOWN_SECONDS,
        DEFAULT_GATE_MAX_COOLDOWN_SECONDS,
        minimum=1.0,
    )


def parse_backoff(text: Any) -> tuple[float, ...] | None:
    """把 ``"0.5,1,2,4,8,10"`` 解析成元组。**不合法返回 None**（调用方退回默认）。

    判据（与面板 ``hint`` 一致）：1–8 个正数、每个 ≤60 秒、**单调不减**。
    为什么要求单调不减：阶梯是要"越等越久"。写成 ``8,1,0.5`` 说明填错了
    （多半是把顺序写反），静默接受只会让重试节奏变得莫名其妙。
    """
    raw = str(text or "").strip()
    if not raw:
        return None
    parts = [part.strip() for part in raw.replace("，", ",").split(",")]
    parts = [part for part in parts if part]
    if not parts or len(parts) < BACKOFF_MIN_COUNT or len(parts) > BACKOFF_MAX_COUNT:
        return None
    steps: list[float] = []
    for part in parts:
        try:
            value = float(part)
        except ValueError:
            return None
        if not math.isfinite(value) or value <= 0 or value > BACKOFF_MAX_STEP:
            return None
        steps.append(value)
    for previous, current in zip(steps, steps[1:]):
        if current < previous:
            return None
    return tuple(steps)


def backoff_ladder(settings: Any) -> tuple[float, ...]:
    """退避阶梯（``advanced.judge_retry_backoff_seconds``）。

    **全项目唯一的解析入口**：``core.stage_budgets`` 的预算推导也从这里取
    （通过 :func:`infra.llm.backoff_ladder` 再导出），避免"预算按 A 算、重试按 B 跑"。
    """
    if settings is None:
        _trace_once(
            f"读不到配置 {keys.ADV_JUDGE_RETRY_BACKOFF_SECONDS}（settings 缺失），"
            f"按默认 {DEFAULT_BACKOFF_TEXT} 处理"
        )
        return DEFAULT_BACKOFF_STEPS
    try:
        text = settings.get_str(
            keys.ADV_JUDGE_RETRY_BACKOFF_SECONDS, DEFAULT_BACKOFF_TEXT
        )
    except Exception as exc:                       # noqa: BLE001
        _trace_once(
            f"读取配置 {keys.ADV_JUDGE_RETRY_BACKOFF_SECONDS} 失败"
            f"（{type(exc).__name__}），按默认 {DEFAULT_BACKOFF_TEXT} 处理"
        )
        return DEFAULT_BACKOFF_STEPS
    ladder = parse_backoff(text)
    if ladder is None:
        _trace_once(
            f"配置 {keys.ADV_JUDGE_RETRY_BACKOFF_SECONDS}={text!r} 不合法"
            f"（需 1–8 个正数、每个 ≤{BACKOFF_MAX_STEP:g}、单调不减），"
            f"按默认 {DEFAULT_BACKOFF_TEXT} 处理"
        )
        return DEFAULT_BACKOFF_STEPS
    return ladder


# ---------------------------------------------------------------------------
# 网络级失败的判据（异常类型 + 文本特征）
# ---------------------------------------------------------------------------
#
# ⚠️ 判据必须**写在代码里并写明来源**，不能写成"含 error 就算网络问题"：
# 那会把"提示词被内容过滤（400/1301）"也算成断网，于是断网闸门被提示词错误打开，
# 而真正该改的提示词永远没人改（2026-10-06 那次排查就是被"长得一样"坑的）。
#
# 只认两类证据：
#   1. **异常类型**：标准库的连接类异常 + aiohttp 的连接类异常 + DNS 异常；
#   2. **异常文本**：底层 socket / 系统解析器给出的固定措辞（大小写不敏感）。
# **不认** HTTP 状态码本身（429/400/5xx 各有专门的归因）。
_NETWORK_EXC_NAMES = frozenset(
    {
        # 标准库 / asyncio
        "ConnectionError",
        "ConnectionResetError",
        "ConnectionRefusedError",
        "ConnectionAbortedError",
        "BrokenPipeError",
        "gaierror",
        "herror",
        # aiohttp（AstrBot 的 provider 多半走它）
        "ClientConnectorError",
        "ClientConnectorDNSError",
        "ClientOSError",
        "ClientConnectionError",
        "ServerDisconnectedError",
        # httpx / requests 的"连不上"（注意：**不含**各种 Timeout 类 ——
        # 那属于"上游慢"，由 ``asyncio.TimeoutError`` 那条判据负责）
        "ConnectError",
    }
)

#: 底层原话（Linux / Windows / musl 各一套措辞，都是真实报错里出现过的）。
_NETWORK_TEXT_MARKERS = (
    "network is unreachable",
    "network is down",
    "connection reset",
    "connection refused",
    "connection aborted",
    "connection closed",
    "server disconnected",
    "cannot connect to host",
    "connect call failed",
    "temporary failure in name resolution",
    "name or service not known",
    "nodename nor servname",
    "getaddrinfo failed",
    "econnreset",
    "econnrefused",
    "ehostunreach",
    "enetunreach",
    "no route to host",
)

#: 追溯 cause / context 的最大层数（防止异常链自环或过深）。
_CAUSE_DEPTH = 5


def _exc_evidence(exc: BaseException) -> list[tuple[str, str]]:
    """把异常链上每一层的 ``(类型名, 文本)`` 摊平，最多 :data:`_CAUSE_DEPTH` 层。"""
    out: list[tuple[str, str]] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and len(out) < _CAUSE_DEPTH:
        if id(current) in seen:
            break
        seen.add(id(current))
        out.append((type(current).__name__, f"{current}"))
        current = current.__cause__ or current.__context__
    return out


def is_network_exception(exc: BaseException) -> bool:
    """这个异常是不是**连接阶段**就失败了（断网 / DNS / 连不上）。

    只看类型名与底层原话，不看 HTTP 状态码 —— 见上面的判据说明。
    """
    if isinstance(exc, (ConnectionError, socket.gaierror)):
        return True
    for name, text in _exc_evidence(exc):
        if name in _NETWORK_EXC_NAMES:
            return True
        low = text.lower()
        if any(marker in low for marker in _NETWORK_TEXT_MARKERS):
            return True
    return False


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
    "backoff_ladder",
    "gate_cooldown_seconds",
    "gate_failures",
    "gate_max_cooldown_seconds",
    "is_network_exception",
    "network_deadline_seconds",
    "parse_backoff",
]
