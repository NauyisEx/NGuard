"""撤回动作。

撤回是**唯一**能把违规内容真正从群里移除的手段，因此它必须最先执行 ——
否则会出现"警告已经发出去了，违规消息还挂在那里"的观感事故。

撤回有三个现实约束，全部必须如实处理而不是硬闯：

1. 平台对**时限**有自己的判定（官方文档写"2 分钟"，但 2026-10-06 真机实测
   表明群聊里**没有被执行** —— 见 ``features.moderation_common`` 里那张实测表）。
   ⇒ 所以这里**不在本地按年龄预判**，一律真的发一次，以平台的话为准；
2. 需要机器人具备群管理权限，没有权限会被平台拒绝；
3. 机器人自己发的消息不能靠这条路径撤回。

任何一种失败都返回结构化结果码，让运营能区分"没做"和"做了但没成功"。

★ 撤回成功后必须写本地留痕（2026-10-13 安全审计第二处缺口）
---------------------------------------------------------
平台撤回只改变平台侧；本地 ``raw_messages`` 那一行**一字不动**，
于是"按被引用那条的正文反查"照样会命中刚刚撤掉的消息 —— 用户的原话是
「撤回了之后在数据库内没有标记，导致实际上会匹配到多条」。
所以撤回**被平台接受后**，本动作要调用 ``store.mark_recalled`` 把
``recalled_at`` 写上（实现见 ``infra/storage_raw.py``）。

⚠️ 层次方向：``core/`` **不得** import ``features/`` ——
``features/moderation_common.py::mark_recalled`` 是给 features 层用的共享包装，
这里刻意用 **store 上的方法**。store 从 ``ActionContext.store`` 取。
"""

from __future__ import annotations

from ..ducktype import is_action_result
from ..log import get_logger
from ..models import (
    CODE_DRY_RUN,
    CODE_FAILED,
    CODE_NOT_SUPPORTED,
    CODE_SKIPPED,
    ActionKind,
    ActionResult,
)
from ..ports import CAP_RECALL
from .base import ActionContext

_log = get_logger()


class RecallAction:
    """撤回触发违规的那条消息。"""

    kind = ActionKind.RECALL
    name = "recall"

    async def execute(self, ctx: ActionContext) -> ActionResult:
        if ctx.dry_run:
            return ActionResult.skip(
                self.name, CODE_DRY_RUN, "演练模式：未实际撤回"
            )

        message_id = ctx.envelope.message_id
        if not message_id:
            # 拿不到消息 ID 就没法撤回。这**必须**是一个显式结果，
            # 不能静默跳过 —— 否则用户会以为"撤回功能坏了"。
            return ActionResult.skip(
                self.name, CODE_SKIPPED, "消息缺少 ID，无法撤回"
            )

        platform = ctx.platform
        if platform is None:
            return ActionResult.failure(
                self.name, CODE_NOT_SUPPORTED, "平台适配不可用"
            )

        try:
            if not platform.supports(CAP_RECALL):
                return ActionResult.failure(
                    self.name, CODE_NOT_SUPPORTED, "当前平台不支持撤回"
                )
        except Exception:
            return ActionResult.failure(
                self.name, CODE_NOT_SUPPORTED, "平台能力探测失败"
            )

        age = max(0.0, float(ctx.now) - float(ctx.envelope.timestamp))
        try:
            result = await platform.recall(
                ctx.group_ref, message_id, message_age_seconds=age
            )
        except Exception as exc:
            return ActionResult.failure(self.name, CODE_FAILED, type(exc).__name__)

        normalized = _normalize(result, self.name)
        if normalized.ok:
            # **只有平台接受了才写**：撤回失败时消息还在群里，把它标成"已撤回"
            # 会让"按正文反查"漏掉一条本该被匹配到的消息（比不做更糟）。
            await _write_recalled_evidence(ctx, message_id)
        return normalized


#: 配置类问题的**单发限流**：同一个问题在本进程内只喊一次。
#:
#: 为什么需要（2026-10-15 独立验证者实测）：本函数现在有**两个调用方** ——
#: 主撤回（每个事件 1 条）与**连带撤回**（每个事件最多 ``recall_context_max`` 条）。
#: 缺 store / 存储不支持 ``mark_recalled`` 时逐条告警，一个事件会刷出 **5–6 条
#: 完全相同的 WARNING** —— 噪声会淹没真信号（本项目反复记过"告警必须能自证、
#: 不能被自己淹掉"）。这两种都是**配置问题**（进程内恒定的性质），喊一次就够。
#: 与 ``infra/perceptual.py`` 的 ``_warned``、``StagePipeline._evidence_warned`` 同一套做法。
#:
#: ⚠️ **写失败**不加限流：那是每次都要看的真错误（且比配置问题罕见得多）。
_warned: set[str] = set()


def _warn_once(key: str, message: str, *args: object) -> None:
    """同一类**配置**问题在本进程内只打一次 WARNING。"""
    if key in _warned:
        return
    _warned.add(key)
    _log.warning(message, *args)


async def _write_recalled_evidence(ctx: ActionContext, message_id: str) -> None:
    """撤回被平台接受后，把本地 ``raw_messages.recalled_at`` 写上。

    ★ 为什么必须做：见模块 docstring（"撤回成功后必须写本地留痕"）。不写的话，
    已撤回的消息仍会被「按正文反查」当成候选 —— 撤了跟没撤一样。

    ★ store 怎么拿：``ctx.store`` 是 ``ActionContext`` 上的**真字段**
    （见 ``base.py``），直接取，**不用** ``getattr(ctx, "store", None)`` ——
    带默认值的 getattr 会把"装配时漏传 store"这种真 bug 藏起来，表现成
    "留痕偶尔不写"。为 ``None`` 说明装配漏传，必须**可见**（记 warning）。
    ``core/`` 不能 import ``features/``（那层是给 features 用的包装），
    也不能指望动作层自己去造 store —— 注入由装配层（``ActStage``）负责。

    ★ 失败不改撤回结论：平台已经接受了，留痕写失败只是让这条消息可能被反查
    再次命中；如实记 warning 即可。
    """
    store = ctx.store
    if store is None:
        # 装配漏传 store —— 不是撤回失败，但必须可见（否则证据层静默不工作）。
        #: 单发限流（连带撤回一次会给多条历史写留痕）。
        _warn_once(
            "no_store",
            "[N-Guard] 撤回成功但动作上下文没有 store，未写 recalled_at"
            "（首条 message_id=%s；同类不再重复告警）",
            message_id,
        )
        return
    # 探测**第三方存储能力**：用 getattr 合适（store 不保证实现了 mark_recalled）。
    marker = getattr(store, "mark_recalled", None)
    if not callable(marker):
        _warn_once(
            "no_marker",
            "[N-Guard] 撤回成功但存储不支持 mark_recalled，未写 recalled_at"
            "（首条 message_id=%s）；该消息仍会被「按正文反查」匹配到（同类不再重复告警）",
            message_id,
        )
        return
    try:
        # ``mark_recalled`` 返回"确实被新标记的行数"：0 是正常情况
        # （已标记过 / 本地没有对应行），幂等，不告警。
        await marker(group_ref=ctx.group_ref, message_id=message_id)
    except Exception as exc:
        _log.warning(
            "[N-Guard] 撤回留痕写入失败（不影响撤回结论，平台已接受）：%s",
            type(exc).__name__,
        )


def _normalize(result: object, step: str) -> ActionResult:
    """把平台返回的结果归一到本动作名下。

    平台返回的 ``step`` 是它自己的命名（``recall``），这里统一成动作名，
    避免日志里出现两套叫法。
    """
    if not is_action_result(result):
        return ActionResult.failure(step, CODE_FAILED, "平台返回类型非法")
    return ActionResult(
        step=step, ok=result.ok, code=result.code, detail=result.detail
    )
