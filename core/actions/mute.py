"""禁言动作。

禁言时长由决策层按「累计违规次数」算出（见 :func:`core.decision.mute_seconds_for`），
本动作只负责把它送出去，并处理三个平台现实约束：

1. QQ 开放平台的禁言时长有硬上限（**30 天 = 2592000 秒**，见
   :data:`MAX_MUTE_SECONDS`），超限请求会被平台拒绝 ——
   因此上游已经钳制过一次，这里再钳一次（防御性，不依赖上游正确）。
   **钳位必须如实写进结果的 detail**：不许静默截短 —— 否则运营看到"禁言 30 天"
   会以为是完整执行了自己填的时长，事后无法解释"为什么只禁了 30 天"；
2. 需要机器人具备群管理权限，且**只能操作普通成员**（群主/管理员/机器人禁不了）；
3. ``seconds <= 0`` 在本动作里表示**本轮不需要禁言**，直接跳过（见下）。

⚠️ 关于「解除禁言」（2026-10-05 澄清，**此处曾与代码不符**）
------------------------------------------------------------
本模块的旧注释写着「``seconds <= 0`` 表示**解除禁言**，是一个合法且有意义的调用」，
但代码实际是**跳过**（``CODE_SKIPPED`` "未达到禁言阈值"）—— 注释与行为不一致。

以代码为准，理由：自动处置链条里 ``mute_seconds`` 为 0 只意味着
"未达到禁言阈值"，**不是**"要去解禁"；把两者混起来会让每次未达阈值都去打一次解禁请求。

**解除禁言是由面板「操作台」人工发起的**（那里显式勾选"填 0 = 解除禁言"）。
平台侧用的是另一个 ``op``（``del``），见 ``adapters.qq_official.OP_MUTE_DEL``。
"""

from __future__ import annotations

from ..ducktype import is_action_result
from ..models import (
    CODE_DRY_RUN,
    CODE_FAILED,
    CODE_NOT_SUPPORTED,
    CODE_SKIPPED,
    ActionKind,
    ActionResult,
)
from ..ports import CAP_MUTE
from .base import ActionContext

#: 平台禁言时长的**硬上限**：30 天。
#:
#: 这是 QQ 开放平台对 ``set_group_ban`` 的约束，**不是**可配置的策略值 ——
#: 所以它是本模块的常量，而不是从 ``policy.punish_max_seconds`` 读来的
#: （那个是"我们最多愿意禁多久"，与本上限是两回事）。
#: 上游 ``core.decision.mute_seconds_for`` 已按此钳过一次；这里再钳一次是防御性
#: 冗余（不依赖上游正确），且**必须如实把钳位写进 detail**。
MAX_MUTE_SECONDS = 2592000


class MuteAction:
    """禁言违规成员。"""

    kind = ActionKind.MUTE
    name = "mute"

    async def execute(self, ctx: ActionContext) -> ActionResult:
        if ctx.dry_run:
            return ActionResult.skip(
                self.name, CODE_DRY_RUN, f"演练模式：未禁言（本应 {ctx.mute_seconds} 秒）"
            )

        requested = int(ctx.mute_seconds or 0)
        if requested <= 0:
            # 决策层没给出时长 —— 没有普通固定时长/未达递增阈值。
            # 这不是失败，是“本轮不需要禁言”，必须与“禁言失败”区分开。
            return ActionResult.skip(
                self.name, CODE_SKIPPED, "本次适用的禁言时长为 0 秒，已跳过禁言"
            )

        # 平台硬上限钳位：超限请求会被平台拒绝，所以先钳到上限再发。
        # ⚠️ 钳了就必须说出来（见下面 detail 拼接），不许静默钳位。
        seconds = min(requested, MAX_MUTE_SECONDS)
        clamped = seconds != requested

        if not ctx.sender_ref:
            return ActionResult.skip(self.name, CODE_SKIPPED, "缺少成员标识")

        platform = ctx.platform
        if platform is None:
            return ActionResult.failure(self.name, CODE_NOT_SUPPORTED, "平台适配不可用")

        try:
            if not platform.supports(CAP_MUTE):
                return ActionResult.failure(
                    self.name, CODE_NOT_SUPPORTED, "当前平台不支持禁言"
                )
        except Exception:
            return ActionResult.failure(self.name, CODE_NOT_SUPPORTED, "平台能力探测失败")

        try:
            result = await platform.mute(ctx.group_ref, ctx.sender_ref, seconds)
        except Exception as exc:
            return ActionResult.failure(self.name, CODE_FAILED, type(exc).__name__)

        if not is_action_result(result):
            return ActionResult.failure(self.name, CODE_FAILED, "平台返回类型非法")

        detail = str(result.detail or "")
        if clamped:
            # 如实说明"实际发出去的是多少、原本请求的是多少"。
            # 成功与失败都要带上 —— 失败时更不能让人以为"平台拒绝了 999 天"。
            note = (
                f"已按平台硬上限钳位：请求 {requested} 秒 → 实发 {seconds} 秒"
                f"（上限 {MAX_MUTE_SECONDS} 秒）"
            )
            detail = f"{detail}；{note}" if detail else note
        return ActionResult(
            step=self.name, ok=result.ok, code=result.code, detail=detail
        )
