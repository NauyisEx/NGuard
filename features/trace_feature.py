"""消息去向留痕功能 —— 把「这条消息到底去哪了」写进日志。

为什么需要它
------------
用户连着问：「为什么我在测试群里发的**违规消息没有被处理**？」

当时能查的只有**计数**（``counters`` 里一串原因）。从计数看得出"有 14 条被
'未配置'拦了、1 条被'豁免'放过"，但**看不出是哪条消息、哪个群、哪个发送者** ——
于是每一次排查都变成先猜一遍。项目纪律不允许这样（禁止静默失效）。

本功能把留痕分成互补的两半（实现都在 :mod:`core.trace`，主干只留一行接线）：

* **没进审核**的（被门拦下 / 校验失败）→ 主干在分发之后立刻记一条
  （``core/pipeline.py`` 里那一行 ``note_dispatch``）；
* **进了审核**的 → 本功能的 :class:`ReviewTraceStage` 在 ``act`` 之后记一条，
  带判定结果与处置动作的执行结果。

于是任何一条消息都必然留下一条"为什么没审"或"审了什么"，不再有第三种情况。

为什么挂在 ``act`` 之后
-----------------------
处置动作在 ``act`` 阶段执行完，``action_results`` 才有内容 ——
用户最想知道的恰恰是「到底撤回/警告了没有、成功没有」。
"""

from __future__ import annotations

from typing import Any

from core.context import ReviewContext
from core.features import FeatureContext, FeatureSpec
from core.stages import StageResult
from core.trace import note_review


class ReviewTraceStage:
    """把审核结果写成一行日志（判定 + 严重度 + 命中规则 + 动作执行结果）。"""

    name = "review_trace"
    #: 常开：这是诊断基础设施，不是可选业务规则。
    enabled_path: str | None = None

    async def run(self, context: ReviewContext) -> StageResult:
        note_review(context)
        return StageResult.cont(context)


def install(ctx: FeatureContext) -> None:
    # 挂在 act 之后：那时判定与处置结果都已就位。
    ctx.add_stage(ReviewTraceStage(), after="act")


TRACE_FEATURE = FeatureSpec(
    name="trace",
    install=install,
    description="消息去向留痕：每条消息都留下一行『为什么没审』或『审了什么』",
)


__all__ = ["TRACE_FEATURE", "ReviewTraceStage", "install"]
