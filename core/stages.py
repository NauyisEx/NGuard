"""处理层**框架** —— 阶段协议、结果类型与流水线执行器。

本文件只放框架，**不放任何具体阶段实现**。具体阶段在
:mod:`core.stages_builtin`。

拆分触发点：主干行数预算。``core/stages.py`` 一度涨到 586 行、超出 540 的预算，
按项目规矩**逻辑膨胀要拆分而不是抬预算**（抬预算只留给纯数据结构模块，
且必须在 ``BUDGET_RAISES`` 里记账）。拆分边界按"框架 vs 实现"划，
而不是把六个阶段拆成六个文件 —— 它们共用同一套工具，拆散了更难读。

阶段契约
--------
* 每个阶段接收一个不可变的 :class:`~core.context.ReviewContext`，
  返回一个 ``StageResult``（含派生后的新上下文）；
* 阶段**不得抛异常**（流水线会兜底，但阶段自己知道原因）；
* 阶段**不得**直接读 ``Settings``，只能读 ``ctx.policy``；
* 阶段之间**不得互相调用**，只通过上下文传递数据。

失败隔离
--------
任一阶段超时或异常，都只影响它自己：流水线记录诊断信息并继续往下走。
"一条消息的判定阶段炸了"不应该变成"机器人从此不理人"。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Protocol, Sequence, runtime_checkable

from .context import ReviewContext
from .ducktype import is_stage_result
from .trace_text import TEXT_KEEP


#: 诊断串里**异常原文**的截断上限（字符）。
#:
#: ★ 为什么必须有它（2026-10-13 真机事故）：阶段异常原先只记**类型名**
#: （``stage:judge:error:TypeError``）—— 用户在群里收不到通知，日志只给一个类型名，
#: **只能靠离线复现才能定位**。那违背本项目"跳过/降级必须可见"的纪律：
#: 可见性只到类型名，等于把排障推回给"猜"。
#:
#: ⚠️ 已知代价（有意接受，用户 2026-10-13 明确选择"记并截断"）：异常原文**可能
#: 夹带被审文本片段**（``int('用户文本')`` / ``mapping['用户文本']`` 这类异常会把
#: 入参写进消息 —— 2026-10-13 独立复核实测过这些类型确实如此）。
#: ⇒ 长度受 :data:`core.trace_text.TEXT_KEEP` 约束（2026-10-18 起**没有**隐私开关，
#:   见 :func:`exc_note`）。
EXC_TEXT_MAX = 120


def exc_note(exc: BaseException, *, settings: Any = None) -> str:
    """异常在诊断串里的可读形态：``TypeError: undecided() takes 2 positional…``。

    四条口径：

    1. 折行/连续空白 ⇒ 压成**单空格**（诊断串是空格分隔的，带换行会把一条诊断
       劈成两条，事后切片统计就错位）；
    2. 超过 :data:`EXC_TEXT_MAX` ⇒ 截断并以 ``…`` 结尾（**截断必须有信号**）；
    3. 没有原文（例如裸 ``KeyError()``）⇒ 只给类型名，不补无意义的空串；
    4. 异常原文那一段的上限取 ``min(EXC_TEXT_MAX, TEXT_KEEP)``。
       （**类型名不计入这个上限** —— 它是元信息、不是正文；上限只管原文那一段。）

    ★ 2026-10-18：那个开关（``advanced.log_text_len``）已按用户要求**删除**，
    所以这里没有"跟随配置"这回事了 —— 上限恒为 ``min(EXC_TEXT_MAX, TEXT_KEEP)``。
    历史上它曾经写成"只在 0 时闸住"的版本，被独立复核抓到"配了 0 仍把异常原文
    写进日志"（新功能静默击穿用户的隐私开关）—— 删掉开关以后，这一类缺口从根上没了。

    ⚠️ 刻意**不记堆栈**：诊断串会写进 INFO 日志与面板自检台（2026-10-13 复核逐表
    确认：**不落库、不进邮件**），堆栈会把它的体积与噪声放大一个量级；
    定位这一类问题（"哪个 DTO 的构造点参数错了"）靠"类型 + 原文"已经够。
    """
    name = type(exc).__name__
    text = " ".join(str(exc).split())
    if not text:
        return name
    cap = min(EXC_TEXT_MAX, TEXT_KEEP)
    if len(text) > cap:
        text = text[: max(0, cap - 1)] + "…"
    return f"{name}: {text}"


class StageOutcome(str, Enum):
    CONTINUE = "continue"
    SHORT_CIRCUIT = "short_circuit"


@dataclass(frozen=True)
class StageResult:
    """阶段产出。"""

    outcome: StageOutcome
    context: ReviewContext

    @classmethod
    def cont(cls, context: ReviewContext) -> "StageResult":
        return cls(StageOutcome.CONTINUE, context)

    @classmethod
    def stop(cls, context: ReviewContext) -> "StageResult":
        return cls(StageOutcome.SHORT_CIRCUIT, context)


@runtime_checkable
class Stage(Protocol):
    """阶段协议。

    ``enabled_path`` 保留给"整条阶段可被配置关闭"的场景；
    当前内置阶段都常开（是否判定由各自的规则开关控制）。
    """

    name: str
    enabled_path: str | None

    async def run(self, context: ReviewContext) -> StageResult:
        ...


class StagePipeline:
    """顺序执行阶段，带超时与异常隔离。"""

    __slots__ = ("_stages", "_timeout", "_on_skip", "_skip_failures")

    def __init__(
        self,
        stages: Sequence[Stage] = (),
        *,
        stage_timeout: float = 10.0,
        on_skip: Callable[[str], None] | None = None,
    ) -> None:
        self._stages: tuple[Stage, ...] = tuple(stages)
        self._timeout = max(0.1, float(stage_timeout))
        self._on_skip = on_skip
        self._skip_failures = 0

    def names(self) -> tuple[str, ...]:
        return tuple(str(getattr(s, "name", "?")) for s in self._stages)

    def _budget_for(self, stage: Any, context: ReviewContext) -> float:
        """单个阶段的兜底超时。**允许阶段申报更大的预算**。

        ⚠️ 真机事故（2026-10-03，与"外层 8 秒压死内层 12 秒"同一类）：
        这里默认 10 秒，而 ``judge`` 阶段内部的规则预算会**随配置放大**
        （默认 12 秒/次 × 重试 1 次 + 余量 = 29 秒）。兜底比被兜底的对象更紧，
        后果更狠：**整段判定结果被丢弃**（不是记"未判定"，是连阶段产出都没有），
        表现为「模型明明判了违规，群里却什么都没发生」。

        约定：阶段可选地暴露 ``timeout_budget(context) -> float`` 申报上限；
        没有该钩子的阶段继续用 ``stage_timeout``（**默认收紧，不放松**）。
        """
        hook = getattr(stage, "timeout_budget", None)
        if not callable(hook):
            return self._timeout
        try:
            return max(self._timeout, float(hook(context)))
        except Exception:
            # 申报失败就退回默认值 —— 但**不许因此崩**（判定期崩 = 全群免审）
            return self._timeout

    async def run(self, context: ReviewContext) -> ReviewContext:
        """执行全部阶段。**永不抛异常。**"""
        current = context
        for stage in self._stages:
            name = str(getattr(stage, "name", "?"))
            started = time.monotonic()
            try:
                outcome = stage.run(current)
                if asyncio.iscoroutine(outcome) or isinstance(outcome, asyncio.Future):
                    outcome = await asyncio.wait_for(
                        outcome, timeout=self._budget_for(stage, current)
                    )
            except asyncio.TimeoutError:
                current = current.note(f"stage:{name}:timeout")
                self._note_skip(f"stage_timeout:{name}")
                continue
            except Exception as exc:
                #: ⚠️ 记**类型 + 原文（截断）**，不是只记类型名（见 :func:`exc_note`
                #: 的真机事故说明）。`_note_skip` 的键**一字不动** —— 它是计数契约。
                current = current.note(
                    f"stage:{name}:error:"
                    f"{exc_note(exc, settings=getattr(current, 'settings', None))}"
                )
                self._note_skip(f"stage_error:{name}")
                continue

            if not is_stage_result(outcome):
                current = current.note(f"stage:{name}:bad_result")
                self._note_skip(f"stage_bad_result:{name}")
                continue

            current = outcome.context
            if outcome.outcome is StageOutcome.SHORT_CIRCUIT:
                # 记两处：诊断串给人看，short_circuit 给计数用（不静默）
                current = current.note(f"stage:{name}:short_circuit")
                current = current.evolve(short_circuit=name)
                break
        return current

    def _note_skip(self, reason: str) -> None:
        if self._on_skip is None:
            return
        try:
            self._on_skip(reason)
        except Exception:
            self._skip_failures += 1

    def skip_failures(self) -> int:
        """计数回调失败的次数。大于 0 说明计数链路有问题，需要告警。"""
        return self._skip_failures


__all__ = [
    "EXC_TEXT_MAX",
    "Stage",
    "StageOutcome",
    "StagePipeline",
    "StageResult",
    "exc_note",
]
