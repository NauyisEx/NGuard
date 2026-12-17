"""模型健康告警邮件的**正文构造** —— 从 :mod:`infra.llm_chain` 拆出。

为什么单独成模块
----------------
``infra/llm_chain.py`` 本轮要接入并发池（多出一条并行路径），而它已贴着
400 行预算。邮件正文是**纯排版** —— 与调度、网络、事件循环都无关，
拆出来之后可以脱离它们单测，改文案也不会碰到热路径。

一条硬要求（本次事故的教训）
----------------------------
**正文必须写清"为什么"和"下一步"**，而不只是"出事了"：
限流要说"本次不重试、已对额度组冷却"；内容过滤要说"重试无用、请改提示词或换模型，
注意这是提示词被拒而不是模型不健康"。原因码 → 人话的映射**只在**
:mod:`infra.llm_reasons` 定义一处，这里只负责把它排进邮件。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Sequence

from core.log import get_logger
from infra.llm_reasons import (
    REASON_CONTENT_FILTER,
    REASON_NETWORK_DOWN,
    REASON_OK,
    REASON_RATE_LIMITED,
    describe_reason,
)

_log = get_logger()

#: 通知类型。
NOTICE_TRIP = "trip"                #: 某模型刚被熔断
NOTICE_ALL_FAILED = "all_failed"    #: 本轮所有候选都没成功

#: 防止 fire-and-forget 任务被 GC 掉（否则任务会静默消失）。
_pending_tasks: set[Any] = set()


def fmt_attempts(attempted: Sequence[tuple[str, str]]) -> str:
    """把「本次尝试过哪些模型、各自什么结局」拼成一行文案。

    从 :mod:`infra.llm_chain` 挪过来（那里贴着 400 行预算）—— 它和
    :func:`_label_of` 是同一件事：把尝试结局写成人话。没有任何逻辑改动。
    """
    return "、".join(f"{pid}({why})" for pid, why in attempted) or "无"


def _label_of(why: str) -> str:
    """一次尝试的结局 → 人话（含"成功"与"跳过"两个非失败分支）。

    末尾**带上原因码原文**（``（timeout）``）：人话方便读，原码方便 grep
    —— 运维在日志里搜 ``timeout`` 应该能搜到这封信的内容。
    """
    if why == "disabled":
        return "已停用（跳过）"
    if why == REASON_OK:
        return "成功"
    return f"失败：{describe_reason(why)}（{why}）"


def _subject_of(kind: str, provider_id: str, reason: str) -> str:
    """主题必须**与原因口径一致** —— 见模块文档。

    ⚠️ 内容过滤的邮件主题绝不能写成"模型已暂停使用 / 不可用"：
    那会让运维去检查模型服务，而真正要改的是**提示词**。
    """
    if kind == NOTICE_TRIP:
        return f"[N-Guard] 模型已暂停使用：{provider_id}"
    if reason == REASON_CONTENT_FILTER:
        return "[N-Guard] 判定提示词被平台内容过滤拒绝（全部候选）"
    if reason == REASON_RATE_LIMITED:
        return "[N-Guard] 判定模型全部被限流（并发/频率超限）"
    if reason == REASON_NETWORK_DOWN:
        # ⚠️ 不能说"所有候选模型都不可用"：那封邮件里"各模型当前状态"全是"可用"，
        # 自相矛盾且把排查方向指向模型（2026-10-17 独立验证指出）。
        return "[N-Guard] 本机网络不可用（模型本身没问题，已暂停调用）"
    return "[N-Guard] 所有候选模型都不可用"


def build_mail(
    *,
    kind: str,
    provider_id: str,
    reason: str,
    attempted: Sequence[tuple[str, str]],
    candidates: Sequence[str],
    merged: int,
    threshold: int,
    cooldown: int,
    models: Sequence[dict[str, Any]] = (),
    details: dict[str, str] | None = None,
) -> tuple[str, str]:
    """返回 ``(主题, 正文)``。

    Args:
        merged: 被节流合并掉的同类通知条数（**不丢**，如实写进正文）。
        models: 熔断器快照（``breaker.snapshot()``）。
        details: ``{provider_id: 平台原话}`` —— 有就写进正文，让"到底报了什么错"
            不用再去翻日志（这正是本次修复要留下的东西）。
    """
    lines: list[str] = []
    lines.append(_header(kind, provider_id, reason, threshold, cooldown))
    lines.append("")
    lines.append(f"**为什么会这样**：{describe_reason(reason)}")

    if merged:
        lines.append("")
        lines.append(f"（同类通知另有 {merged} 条被合并，未重复发送。）")

    lines.append("")
    lines.append("本次尝试顺序：")
    for pid, why in attempted:
        lines.append(f"  · {pid} —— {_label_of(why)}")
    if not attempted:
        lines.append("  （没有可尝试的模型 —— 检查是否配置了判定模型）")

    notes = details or {}
    if notes:
        lines.append("")
        lines.append("平台原话（最近一次）：")
        for pid, text in notes.items():
            lines.append(f"  · {pid}：{text}")

    lines.append("")
    lines.append("各模型当前状态：")
    for row in models:
        remain = int(row.get("disabled_remaining", 0) or 0)
        state = f"已停用（剩余 {remain}s）" if row.get("disabled") else "可用"
        lines.append(
            f"  · {row.get('provider_id')}：{state}，"
            f"连续失败 {row.get('failures', 0)} 次，累计熔断 {row.get('trips', 0)} 次"
        )

    lines.append("")
    lines.append(f"判定模型：{'、'.join(candidates) if candidates else '（未配置）'}")
    lines.append(
        f"阈值：连续失败 {threshold} 次停用；停用时长 {cooldown} 秒后自动恢复。"
    )
    lines.append("停用可到期自动恢复，也可在控制台「操作台 → 模型健康」里手动恢复。")
    return _subject_of(kind, provider_id, reason), "\n".join(lines)


def _header(kind: str, provider_id: str, reason: str, threshold: int, cooldown: int) -> str:
    """第一段：**发生了什么 + 后果**（只写事实，措辞随原因分叉）。"""
    if kind == NOTICE_TRIP:
        return (
            f"模型 {provider_id} 连续失败 {threshold} 次（最近一次："
            f"{describe_reason(reason)}），已**暂时停用 {cooldown} 秒**。\n"
            "影响：这段时间内语义判定会**自动改用后面的候选模型**；"
            "若没有可用的候选模型，语义判定不会发生。"
        )
    if reason == REASON_CONTENT_FILTER:
        return (
            "本轮语义判定**没有成功** —— 所有候选模型都拒绝了同一段判定提示词"
            "（平台在输入端做内容过滤）。\n"
            "⚠️ **这不是模型坏了**：模型是好的，被拒的是**提示词**。"
            "改提示词或换模型都行，但**重试同一段提示词没有用**。"
        )
    if reason == REASON_RATE_LIMITED:
        return (
            "本轮语义判定**没有成功** —— 所有候选模型都被限流（并发/频率超限）。\n"
            "⚠️ 按设计**不做重试**（重试只会加重超限），并已对各额度组冷却退避。"
        )
    if reason == REASON_NETWORK_DOWN:
        return (
            "本轮语义判定**没有成功** —— **本机网络不可用**（连不上 / DNS 失败 / 连接被重置）。\n"
            "⚠️ **模型本身没问题**：已暂停调用、不再逐个等超时，网络恢复后自动继续"
            "（消息不会丢，会补判）。要查的是本机网络 / 代理 / DNS。"
        )
    return (
        "本轮语义判定**没有成功** —— 所有候选模型都失败了。\n"
        "⚠️ **这封邮件是在「已经重试过」之后才发的**：超时会在同一个模型上按退避阶梯"
        "先等一等再试（预算见「断网重试预算」），不是一次丢包就告警。\n"
        "⚠️ **后果**：这条消息没有被语义判定。"
        "关键词 / 正则 / 词表 / 图片黑名单仍然照常生效，"
        "但「像不像违规」这一层是靠模型判断的。"
        "若持续如此，请检查模型服务与网络。"
    )


def compose_notice(
    *,
    kind: str,
    provider_id: str,
    reason: str,
    attempted: Sequence[tuple[str, str]],
    candidates: Sequence[str],
    merged: int,
    breaker: Any,
    inner: Any = None,
) -> tuple[str, str]:
    """从熔断器 / 内层端口上把邮件要用的东西取齐，再交给 :func:`build_mail`。

    **只读**，取不到就用空值降级 —— 通知永远不该因为读状态失败而炸掉审核热路径。
    """
    notes: dict[str, str] = {}
    detail = str(getattr(inner, "last_detail", "") or "")
    if provider_id and detail:
        notes[provider_id] = detail
    try:
        models = list(breaker.snapshot())
        threshold = int(breaker.threshold)
        cooldown = int(breaker.cooldown_seconds)
    except Exception as exc:                     # noqa: BLE001
        _log.warning("[N-Guard] 组装模型健康通知时读熔断器失败：%s", type(exc).__name__)
        models, threshold, cooldown = [], 0, 0
    return build_mail(
        kind=kind,
        provider_id=provider_id,
        reason=reason,
        attempted=attempted,
        candidates=candidates,
        merged=merged,
        threshold=threshold,
        cooldown=cooldown,
        models=models,
        details=notes,
    )


class NoticeDispatcher:
    """**节流 + 非阻塞投递** —— 从 :class:`infra.llm_chain.ChainLlm` 拆出。

    为什么不直接在热路径上 ``await`` 发信：一封 SMTP 要几百毫秒到数秒，
    ``await`` 它等于给每条消息加一次网络往返。这里把协程丢进 ``create_task``
    立刻返回，并在模块级保留强引用（否则可能被 GC 掉、任务静默消失）。

    节流语义（与 ``truncation_feature`` 同一套）：窗口内被压掉的次数**不丢**，
    累计到下一次一起报（正文里写"另有 N 条已合并"）。
    """

    def __init__(
        self,
        *,
        notifier: Any = None,
        recipients_getter: Callable[[], str] | None = None,
        interval_seconds: int = 600,
        clock: Any = None,
    ) -> None:
        self._notifier = notifier
        self._recipients_getter = recipients_getter
        self._interval = max(0, int(interval_seconds))
        self._clock = clock
        self._last: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}

    @property
    def notifier(self) -> Any:
        return self._notifier

    @property
    def interval_seconds(self) -> int:
        """当前生效的合并间隔（秒）。面板要显示它 ——
        否则页面上写着"10 分钟"、对象里还是旧值，没人能发现。"""
        return self._interval

    def configure(self, *, interval_seconds: int | None = None) -> None:
        if interval_seconds is not None:
            self._interval = max(0, int(interval_seconds))

    def bind_notifier(self, notifier: Any) -> None:
        self._notifier = notifier

    def now(self) -> float:
        getter = getattr(self._clock, "now", None) if self._clock is not None else None
        if callable(getter):
            try:
                return float(getter())
            except Exception:
                pass
        return time.time()

    def notify(self, kind: str, compose: Callable[[int], tuple[str, str]]) -> None:
        """按 ``kind`` 节流后投递。``compose(merged)`` 在被**允许发送**时才调用。

        先推进窗口再投递：投递失败也不该让下一次重复轰炸（失败会记日志）。
        """
        now = self.now()
        last = self._last.get(kind)
        if self._interval > 0 and last is not None and (now - last) < self._interval:
            self._suppressed[kind] = self._suppressed.get(kind, 0) + 1
            return
        merged = self._suppressed.pop(kind, 0)
        try:
            subject, body = compose(merged)
        except Exception as exc:                     # noqa: BLE001
            _log.warning("[N-Guard] 组装模型健康通知失败：%s", type(exc).__name__)
            return
        self._last[kind] = now
        self._dispatch(subject, body)

    def _dispatch(self, subject: str, body: str) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            _log.warning("[N-Guard] 模型健康通知未发送（无事件循环）：%s", subject)
            return
        task = loop.create_task(self.send(subject=subject, body=body))
        _pending_tasks.add(task)
        task.add_done_callback(_pending_tasks.discard)

    async def send(self, *, subject: str, body: str) -> None:
        """真正发信。**任何失败只记日志**（通知失败不该影响审核）。"""
        notifier = self._notifier
        if notifier is None:
            _log.warning("[N-Guard] 模型健康通知未发送（通知器未装配）：%s", subject)
            return
        to = ""
        getter = self._recipients_getter
        if callable(getter):
            try:
                to = str(getter() or "").strip()
            except Exception:
                to = ""
        if not to:
            # 收件人缺失**先于**别的判断说清楚 —— 否则会表现成"通知功能坏了"，
            # 而其实只是没配收件人。具体是哪一层挡住的，由收件人解析链自己记日志。
            _log.warning("[N-Guard] 模型健康通知未发送：收件人解析结果为空（%s）", subject)
            return
        result = await _send(notifier, subject, body, to)
        if result is None:
            return
        if not bool(getattr(result, "ok", False)):
            _log.warning(
                "[N-Guard] 模型健康通知发送未成功：%s（%s）",
                getattr(result, "code", "invalid_result"),
                getattr(result, "detail", ""),
            )
            return
        _log.info("[N-Guard] 已发送模型健康通知：%s", subject)


async def _send(notifier: Any, subject: str, body: str, to: str) -> Any:
    """调用通知器。优先带 ``force=True``（见下），老实现则退回旧签名。

    ``force=True`` 的理由：模型健康告警是**运维告警**，它有自己的开关
    ``advanced.judge_alert_enable``，**不该**被"违规邮件"的总开关
    ``notify_email_enable`` 连带关闭（用户明确要求："我可能想关违规邮件但保留运维告警"）。
    """
    try:
        return await notifier.send_mail(subject=subject, body=body, to=to, force=True)
    except TypeError:
        # 通知器没实现 force（老替身 / 第三方实现）→ 退回旧签名，行为不变。
        try:
            return await notifier.send_mail(subject=subject, body=body, to=to)
        except Exception as exc:                 # noqa: BLE001
            _log.warning("[N-Guard] 模型健康通知发送失败：%s", type(exc).__name__)
            return None
    except Exception as exc:                     # noqa: BLE001
        _log.warning("[N-Guard] 模型健康通知发送失败：%s", type(exc).__name__)
        return None


__all__ = [
    "NOTICE_ALL_FAILED",
    "NOTICE_TRIP",
    "NoticeDispatcher",
    "build_mail",
    "compose_notice",
    "fmt_attempts",
]
