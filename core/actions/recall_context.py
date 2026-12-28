"""连带撤回动作 —— 把「同一段违规」的其它几条历史一起撤掉。

解决什么问题
------------
辱骂通常是**一段话**：「你这个」「傻」「子」「是不是有病」。
只撤回最后一条，前三条还挂在群里 —— 用户看到的就是"提醒发了、话还在"。

因此判定违规时，把**被判定参与本次违规的那几条历史发言**一并撤回。

⚠️ 撤哪些由判定阶段决定，**不是**把送审的历史全撤：
`ContextTargetStage` 只看模型指认的编号，以及触发违规的本地规则复扫命中的历史。
没有任何目标时**不撤**（动作返回 skipped），绝不退回"撤全部" ——
全撤会连用户正常的聊天记录一起删掉。

与普通撤回的三点差异
--------------------
1. **目标是一组消息**，不是一条；
2. **多数目标大概率已超窗**（历史发言通常比当前消息早），
   超窗是**预期内**的，不是失败 —— 所以超窗单独计数，不计入失败；
3. **部分成功就是成功**：撤掉 3 条里的 2 条，比一条都不撤要好。
   只有"全部失败"才算这个动作失败。

只有勾选撤回且满足连带撤回条件时才执行本动作，平台权限仍然适用。
"""

from __future__ import annotations

from typing import Any

from .. import keys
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
from ..policy import RECALL_SCOPE_OFF
from .base import ActionContext
#: ★ 复用**主撤回**的留痕写入路径（``recall.py`` 的 ``_write_recalled_evidence``）——
#: 它带三档失败告警（没 store / 存储不支持 / 写失败）。两处各写一份必然漂移，
#: 而"留痕漏写"正是本次要根除的问题的成因。
from .recall import _write_recalled_evidence

_log = get_logger()

#: 单次连带撤回的条数上限（防止把一整个群的历史都撤了）。
DEFAULT_MAX_TARGETS = 5


class RecallContextAction:
    """撤回**被判定参与违规**的那几条历史发言（目标由判定阶段给出）。"""

    kind = ActionKind.RECALL
    name = "recall_context"

    def __init__(self, *, max_targets: int = DEFAULT_MAX_TARGETS) -> None:
        self._default_max = max(1, int(max_targets))

    def applies(self, ctx: ActionContext) -> bool:
        """只有本群开启“连带撤回”时才登记这个动作；否则不要产生无意义证据。"""
        policy = getattr(ctx, "policy", None)
        scope = str(getattr(policy, "recall_context_scope", RECALL_SCOPE_OFF) or RECALL_SCOPE_OFF)
        return scope != RECALL_SCOPE_OFF

    async def execute(self, ctx: ActionContext) -> ActionResult:
        if ctx.dry_run:
            return ActionResult.skip(
                self.name, CODE_DRY_RUN, "演练模式：未连带撤回"
            )

        targets = tuple(ctx.recall_targets or ())
        if not targets:
            # 没开上下文审核、本次没判违规、或没有历史参与违规 ——
            # 不是失败，是“无需连带撤回”。
            return ActionResult.skip(
                self.name, CODE_SKIPPED, "无连带撤回目标（未开上下文/无历史/目标已排除）"
            )

        platform = ctx.platform
        if platform is None:
            return ActionResult.failure(self.name, CODE_NOT_SUPPORTED, "平台适配不可用")
        try:
            if not platform.supports(CAP_RECALL):
                return ActionResult.failure(
                    self.name, CODE_NOT_SUPPORTED, "当前平台不支持撤回"
                )
        except Exception:
            return ActionResult.failure(self.name, CODE_NOT_SUPPORTED, "平台能力探测失败")

        # ① **先剔掉不该再发请求的，再截断** —— 顺序反了预算会被已撤的那些吃掉
        #    （"配了 5 条却只撤到 2 条新的"）。剔掉两类：
        #    * **本条触发消息**：由普通撤回 / 抢先处置负责，本动作从不撤它；
        #    * **我们已经撤过的**（``raw_messages.recalled_at``）：撤过的东西再撤一次
        #      只会被平台拒，白耗平台配额 —— QQ 开放平台对撤回有**频率与总量上限**
        #      且**未公布**（2026-10-15 用户反馈）。
        skip, lookup_note = await self._skip_ids(ctx, targets)
        keep: list[Any] = []
        for target in targets:
            message_id = str(getattr(target, "message_id", "") or "")
            if not message_id or message_id in skip:
                continue
            keep.append(target)
        candidates = tuple(keep)
        skipped = len(targets) - len(candidates)

        limit = min(len(candidates), self._max_targets(ctx))
        ok = expired = failed = 0
        for target in candidates[:limit]:
            message_id = str(getattr(target, "message_id", ""))
            age = getattr(target, "age_seconds", None)
            try:
                result = await platform.recall(ctx.group_ref, message_id, age)
            except Exception:
                failed += 1
                continue
            if getattr(result, "ok", False):
                ok += 1
                # ★★ **连带撤回自己撤成功的，也必须写本地留痕**（2026-10-15 补）。
                # 漏写的后果正是本次要根除的那个问题：这条历史在库里 `recalled_at`
                # 仍为 0 ⇒ 同一发送者**下一次**违规时它又被选为目标 ⇒ 又发一次请求，
                # 平台配额被重复消耗（上限未公布）。独立验证者用最小复现抓到了这一条。
                await _write_recalled_evidence(ctx, message_id)
            elif getattr(result, "code", "") in ("expired", "not_supported"):
                # 超窗是**预期内**的（历史发言通常比当前消息早），单独计数
                expired += 1
            else:
                failed += 1

        detail = f"成功 {ok} / 超窗 {expired} / 失败 {failed}（共 {limit} 条）"
        if skipped:
            #: **跳过的条数必须出现在 detail 里** —— 否则"只撤了 2 条"看起来像漏撤，
            #: 运维会去查一个根本不存在的缺陷（本项目反复记过"少做了要变成数量"）。
            detail += (
                f"；另有 {skipped} 条未发请求"
                "（无 message_id / 本条触发消息 / 已撤回过）"
            )
        if lookup_note:
            detail += f"；{lookup_note}"
        if limit == 0:
            # 全部目标都是本条触发消息/已撤回过：本轮没有新的平台请求，
            # 但按既有契约仍算成功（不是失败，也不是“无目标”错误）。
            return ActionResult.success(self.name, detail)
        # 部分成功即成功；只有"一条都没撤成且确有失败"才算失败
        success = ok > 0 or (failed == 0)
        if success:
            return ActionResult.success(self.name, detail)
        return ActionResult.failure(self.name, CODE_FAILED, detail)

    async def _skip_ids(
        self, ctx: ActionContext, targets: tuple[Any, ...]
    ) -> tuple[set[str], str]:
        """本次**不该再发撤回请求**的 message_id 集合 + 需要如实说明的留痕。

        两类：

        1. **本条触发消息** —— 由普通撤回（或抢先处置）负责；
        2. **我们已经撤过的** —— 查 ``raw_messages.recalled_at``（撤回被平台接受后
           由 ``core/actions/recall.py`` / 群命令 / 操作台按钮写入，幂等）。

        ★ **查不出来时放行**（不跳过）并**留痕**：宁可多花一次请求，也不能因为
        "查不到"就把该撤的违规内容留在群里。但**不许把"查不到"当成"没撤过"
        悄悄放行** —— 那与本项目「查不到 ≠ 没有」的规矩相冲，所以要**说出来**。
        """
        current = str(getattr(ctx.envelope, "message_id", "") or "")
        skip: set[str] = {current} if current else set()
        ids = [
            str(getattr(target, "message_id", "") or "") for target in targets
        ]
        ids = [item for item in ids if item and item not in skip]
        if not ids:
            return skip, ""

        store = ctx.store
        if store is None:
            #: 装配漏传 store ⇒ 判断不了"撤没撤过"。允许（单测 / 直连场景），
            #: 但要**可见** —— 与 ``core/actions/recall.py`` 对 store 缺失的处理一致。
            _log.warning(
                "[N-Guard] 动作上下文没有 store，无法判断连带撤回目标是否已撤过"
                "（本次按未撤过处理）"
            )
            return skip, "撤回留痕不可用，已按未撤过处理"
        lookup = getattr(store, "recalled_message_ids", None)
        if not callable(lookup):
            #: 第三方存储能力探测失败必须**可见**（不静默退化成"没撤过"）。
            return skip, "存储不支持撤回留痕查询，已按未撤过处理"
        recalled = await lookup(group_ref=ctx.group_ref, message_ids=tuple(ids))
        if recalled is None:
            return skip, "撤回留痕查询失败，已按未撤过处理"
        return skip | {str(item) for item in recalled}, ""

    def _max_targets(self, ctx: ActionContext) -> int:
        """上限现读**本群生效策略**；改完面板立即生效（不需要重启）。

        2026-11-04 真机缺陷：这里是按 `advanced.recall_context_max`（全局 settings）
        读取的，而面板上「连带撤回最多撤几条」是**分群配置**（EffectivePolicy），
        所以用户改分群值完全被忽略 —— 实际按全局/默认 5 条撤。
        正确来源是策略快照；settings 只作为旧调用/测试的兜底。
        """
        policy = getattr(ctx, "policy", None)
        try:
            value = int(getattr(policy, "recall_context_max", 0) or 0)
        except (TypeError, ValueError):
            value = 0
        if value >= 1:
            return value
        settings = ctx.settings
        if settings is None:
            return self._default_max
        try:
            return settings.get_int(
                keys.ADV_RECALL_CONTEXT_MAX, self._default_max, minimum=1)
        except Exception:
            return self._default_max
