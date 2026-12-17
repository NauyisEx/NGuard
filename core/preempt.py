"""抢先处置 —— 把"处置型词表命中"的动作提到**判定之前**执行（规格 §12.3 ② / §12.4）。

为什么（真实现象，不是推测）
--------------------------
阶段顺序是 ``collect → judge → decide → act → record``，**撤回在 ``act`` 执行**，
于是它必须等**整个 judge 跑完**（本地规则 + 一次模型调用）。实测：

===========  ==================
路径           到达 → 撤回完成
===========  ==================
命令「群守卫撤回」  **0.32 秒**
词表命中          **0.86 秒**（模型慢/超时/走降级链时更久，单次默认 12 秒）
===========  ==================

命令那条快，是因为它在 ``core/dispatch.py`` 里就转了命令通道、**整条审核链不跑**。
要治的不是那 0.5 秒，而是"**模型卡住时已确定的撤回一直干等**"。

本模块只做一件事：本地匹配一命中、判定层还没跑，就**先把处置做了**。
模型判定照常跑；**通知邮件仍等模型结论**（邮件要带模型结论）。

为什么独立成一个阶段，而不是塞进 JobgeStage
----------------------------------------
``JudgeStage`` 的超时预算只按"规则"推导（见 ``core/stage_budgets``）。把动作塞进去，
就要在同一个预算里同时容纳"模型往返"与"平台往返"两种完全不同的耗时，
而这个项目已经因为"外层比内层紧"出过四次事故（见 ``core/stage_budgets`` 模块文档）。
独立阶段 ⇒ **各自申报自己的预算**，互不挤压。

⚠️ 与规格 §12.3 的一处**有意偏差**（必须如实记录，不许含糊）
--------------------------------------------------------
规格写的是"模型判定与撤回**并行**"。本实现是**串行：先撤完、再跑判定**。
理由：真并行需要把撤回丢进一个 task、让判定先跑，而 ``StagePipeline`` 的超时一旦
触发，那个 task 会被**取消在半路** —— 撤回是**非幂等**操作，"取消了"意味着
"撤了没有"变成不确定（本项目纪律：不确定必须如实说成不确定，不能按失败报）。
串行把不确定性彻底消掉（抢先在**自己的预算内**跑完或超时，判定阶段不受影响），
而用户体感要的"撤得快"完全一样：**撤回在 0.3 秒级完成，不再等模型**。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Mapping, Sequence

from . import stage_budgets
from .actions.base import ActionContext
from .context import MATERIAL_WL_PREEMPT
from .decision import (
    forced_decision,
    mute_seconds_for_decision,
    wordlist_summary,
)
from .models import CODE_SKIPPED, ActionKind
from .stages import StageResult
from .stages_builtin import ActStage, decision_config_from_policy

#: 抢先阶段的阶段名（``StagePipeline`` 与诊断串都用它）。
#:
#: ⚠️ 与 :data:`core.stages_builtin.DEFAULT_STAGE_ORDER` 无关：抢先阶段**不在**默认
#: 五阶段序列里，它由 ``features/wordlist_feature.py`` 用 ``before="judge"``
#: 挂在判定之前（见那里的说明）。
PREEMPT_STAGE_NAME = "preempt"

#: **只抢先"处置型"里的这两个**（``recall`` / ``mute``）。
#:
#: * ``NOTIFY`` **不抢先** —— 规格 §13.4：通知仍等模型结论（邮件要带模型结论）；
#: * ``WARN`` 也不抢先 —— 它 2026-10-13 起**确实成了词表后果**（「群内通知」），
#:   但"抢先"的意义是"**把不可逆的动作提前**"（撤回 / 禁言），
#:   而在群里说一句**等模型结论**才对：邮件与群内文案应当**同一份事实**
#:   （模型刚判出别的问题时，抢先发出的那句话就成了半截信息）。
#:   ⇒ 与 ``NOTIFY`` 同理，它也留在 ``act`` 阶段执行。
#: * 顺序固定 ⇒ :func:`preempt_plan` 的返回顺序是**确定的**（可单测、可证伪）。
PREEMPT_KINDS: tuple[ActionKind, ...] = (ActionKind.RECALL, ActionKind.MUTE)

#: 闸门拒绝原因码（顺序固定、可计数）。**唯一取值处**，调用方只做比较。
GATE_SELFTEST = "selftest"
#: 模拟模式（只跑不执行）的拒绝原因码。**刻意与 selftest 分开**：
#: 两者的来源与语义不同（一个走的是绕过门的试算路径，一个走的是真实分发链），
#: 事后按原因码统计时混成一个串就分不清"是哪种跳过"了。
GATE_SIMULATE = "simulate"
GATE_REVIEW_DISABLED = "review_disabled"
GATE_DRY_RUN = "dry_run"
GATE_OBSERVE_ONLY = "observe_only"
GATE_NO_DISPOSITION = "no_disposition"


def preempt_plan(hits: Sequence[Mapping[str, Any]]) -> tuple[ActionKind, ...]:
    """从 ``wl_hits``（规格 §13.1）算出**本次可以抢先执行**的动作种类。

    判据 = :func:`core.decision.wordlist_summary` 的 ``force`` 为真，且动作集里
    至少有一个 :data:`PREEMPT_KINDS` 里的东西。返回顺序**按 :data:`PREEMPT_KINDS`**
    （确定性 —— 不随命中表的顺序漂移）。

    为什么只认 ``force``（不许含糊）
    -------------------------------
    非强制表的处置动作**根本不来自词表** —— ``decide`` 那条路径用的是**群策略**
    （``config.actions`` / ``punish_*``）。在判定之前就执行它们，等于**替群策略
    提前动手**（群 ``min_severity`` 还没判、别的规则结论还没出）——那是越权，
    也是"把'省钱/省时'做成'不按配置干活'"。
    ⇒ 抢先的依据只能是**用户显式配置的处置依据**：``force=1`` 的命中表。

    纯函数：输入只有 hits ⇒ 可单测、可证伪（不读 policy / settings）。
    """
    summary = wordlist_summary(hits)
    if not summary["force"]:
        return ()
    wanted = set(summary["actions"])
    return tuple(kind for kind in PREEMPT_KINDS if kind in wanted)


def preempt_gate(
    *,
    selftest: bool,
    review_enabled: bool,
    dry_run: bool,
    observe_only: bool,
    plan: Sequence[ActionKind],
    simulate: bool = False,
) -> str:
    """闸门（规格 §12.4 第 2 条）：返回 ``""`` = 允许抢先，否则是**拒绝原因码**。

    顺序**固定**（可计数、可断言）：``selftest`` → ``simulate`` →
    ``review_disabled`` → ``dry_run`` → ``observe_only`` → ``no_disposition``。

    刻意做成**纯函数**：不读 policy 的属性链（属性由调用方传进来）——
    这样每条拒绝路径都能用一个布尔单独证伪，而不是"某处 getattr 取错了"。

    ⚠️ **闸门照旧**（规格原话）：演练模式 / 只上报 / 分群审核开关关 ⇒
    **一律不抢先**。抢先只是把动作**提前**，**不改变"这时到底该不该处置"** ——
    闸门放松就是"演练模式真的撤了消息"，那是本项目绝不能出的形态。
    """
    if selftest:
        return GATE_SELFTEST
    if simulate:
        #: 模拟 = 只跑不执行。抢先**是**最不可逆的处置（撤回/禁言），
        #: 因此在模拟里**必须先于**其余条件被挡下 —— 用**独立的**原因码，
        #: 不复用 selftest（见 :data:`GATE_SIMULATE` 的说明）。
        return GATE_SIMULATE
    if not review_enabled:
        return GATE_REVIEW_DISABLED
    if dry_run:
        return GATE_DRY_RUN
    if observe_only:
        return GATE_OBSERVE_ONLY
    if not tuple(plan):
        return GATE_NO_DISPOSITION
    return ""


class PreemptStage(ActStage):
    """抢先阶段 —— 判定**之前**执行"处置型词表命中"的动作（规格 §12.4）。

    它**继承** :class:`~core.stages_builtin.ActStage` 并复用其执行/留痕机器
    （``actions()`` / ``_ordered_actions()`` / ``_budget_for_action()`` /
    ``_run_action()`` / ``_record_mute_suppressed()``）—— 刻意**不复制**：
    撤回要写 ``recalled_at``、动作结果要落 ``action_evidence``、MUTE 要过防抖，
    这些逻辑必须与 ``act`` 阶段**只有一份**实现，否则两处必然漂移。

    与 ``ActStage`` 的三点差异：
    * 它读 ``materials["wl_hits"]`` 决定要不要跑、跑哪几类，而不是 ``decision.actions``；
    * 它把**执行台账**写进 ``materials["wl_preempt"]``（供 ``ActStage`` 逐名去重）；
    * 它的超时预算用 :func:`core.stage_budgets.accumulated_actions_budget`（见下）。
    """

    name = PREEMPT_STAGE_NAME
    enabled_path = None

    def __init__(
        self,
        actions: Sequence[Any] | Any = (),
        *,
        store: Any = None,
        mute_guard: Any = None,
        action_timeout: float = 10.0,
    ) -> None:
        super().__init__(
            actions, action_timeout=action_timeout, store=store, mute_guard=mute_guard
        )

    # -- 闸门 / 计划 -------------------------------------------------------

    def _hits(self, context: Any) -> tuple[Mapping[str, Any], ...]:
        return tuple(context.materials.get("wl_hits") or ())

    def gate_reason(self, context: Any) -> str:
        """本次抢先是允许（``""``）还是被闸门拒绝（**原因码**）。"""
        policy = getattr(context, "policy", None)
        return preempt_gate(
            selftest=bool(getattr(context, "selftest", False)),
            #: 模拟模式同样**不抢先**（只跑不执行）——见 :data:`GATE_SIMULATE`。
            simulate=bool(getattr(context, "simulate", False)),
            review_enabled=bool(getattr(policy, "review_enabled", True)),
            dry_run=bool(getattr(policy, "dry_run", False)),
            #: 「只观察」有**两个来源，都要挡**：
            #: * ``plan == "observe"`` —— 本群未生效（分发层判的）；
            #: * ``policy.notify_only`` —— 群被设为「只上报」（机器人不撤不禁，只告知人）。
            #:   用户 2026-10-13 确认「**只上报管用**」⇒ 抢先**更**不能动手：
            #:   它比 ``act`` 更早触发，一旦这里漏了，动作会**先于**任何收窄发生。
            #:   ⚠️ 决策层（``DecisionConfig.allow_disposition``）**也**已经收窄了强制
            #:   动作集 —— 两处**都要有**：只靠对方等于没有防线（这正是本项目
            #:   "同一效果两处实现"与"纵深防御"的边界：**判据同源、落点分开**）。
            observe_only=(
                str(getattr(context, "plan", "") or "") == "observe"
                or bool(getattr(policy, "notify_only", False))
            ),
            plan=preempt_plan(self._hits(context)),
        )

    def planned_kinds(self, context: Any) -> tuple[ActionKind, ...]:
        """本次**真的会执行**的动作种类 —— ``run()`` 与 ``timeout_budget()``
        **必须调同一个方法**（否则"申报的预算"与"实际要跑的动作"会漂移，
        这正是 ``core/stage_budgets`` 记的那类事故的温床）。"""
        if self.gate_reason(context):
            return ()
        return preempt_plan(self._hits(context))

    def timeout_budget(self, context: Any) -> float:
        """抢先阶段的兜底超时。

        ★ 用 :func:`core.stage_budgets.accumulated_actions_budget` 而不是
        ``act_stage_budget``：后者把各动作成本相加后**只加一次**余量，
        会比"内层各自兜底之和"少 ``(n-1)`` 个余量 ⇒ 动作一多外层就先到。
        对抢先阶段尤其狠：阶段被掐断 ⇒ 它写进 ``materials`` 的"已执行过哪些动作"
        也一并丢失 ⇒ ``ActStage`` 会**再执行一遍**（重复撤回/重复禁言）。
        详见 ``accumulated_actions_budget`` 的 docstring。
        """
        return stage_budgets.accumulated_actions_budget(
            getattr(context, "settings", None),
            self.planned_kinds(context),
            floor=self._timeout,
        )

    # -- 证据留痕：加"抢先"标记（规格 §12.4 第 4 条）----------------------

    async def _record_evidence(self, action: Any, actx: ActionContext, result: Any) -> None:
        """复写证据落盘，把 ``detail`` 前缀上"抢先处置"标记。

        规格 §12.4 第 4 条要求 ``action_evidence`` **含"抢先"标记** ——
        否则事后只看到一条 ``recall ok`` 的证据，查不出"为什么模型还没判就撤了"。
        只改 `detail`（`ok` / `code` / `step` 一字不动，不影响任何判定）。
        """
        marker = "抢先处置（先撤再审）"
        detail = str(getattr(result, "detail", "") or "")
        marked = replace(result, detail=f"{marker}：{detail}" if detail else marker)
        await super()._record_evidence(action, actx, marked)

    # -- 执行 --------------------------------------------------------------

    async def run(self, context: Any) -> StageResult:
        hits = self._hits(context)
        gate = self.gate_reason(context)

        #: 无论走哪条路，**都要**把台账写进 materials（形状冻结，见 core/context.py）。
        #: 拒绝时也要写：`ActStage` 靠它区分"抢先拒绝（该由 act 照常执行）"与
        #: "抢先执行过（act 必须跳过）"。
        if gate:
            updated = self._with_ledger(context, gate=gate, kinds=(), steps=())
            #: 跳过**必须可见**（本项目纪律：跳过/降级一律留痕）。
            return StageResult.cont(updated.note(f"preempt:skipped:{gate}"))

        plan = set(self.planned_kinds(context))
        assert plan, "闸门允许时 planned_kinds 必非空（no_disposition 已被闸门拦下）"

        config = decision_config_from_policy(context)
        actx = ActionContext(
            envelope=context.envelope,
            decision=forced_decision(hits),
            platform=context.platform,
            notifier=context.notifier,
            settings=context.settings,
            policy=context.policy,
            #: 闸门已经挡掉演练 ⇒ 这里**恒为 False**（动作不会再看到 dry_run）。
            dry_run=False,
            mute_seconds=mute_seconds_for_decision(
                wordlist_summary(hits),
                strike_count=context.strike_count,
                config=config,
            ),
            now=context.now,
            recall_targets=tuple(context.recall_targets),
            materials=dict(context.materials),
            store=self._store,
        )

        notes: list[str] = []
        results: list[Any] = []
        executed_kinds: list[ActionKind] = []
        executed_steps: list[str] = []
        for action in self._ordered_actions():
            if action.kind not in plan:
                continue
            #: 抢先只跑**真正的撤回/禁言**。`recall_context` 同属 RECALL，但它要等
            #: `ContextTargetStage`（judge 之后）算目标；这里按名字排除，否则它会在
            #: 判定前被提前执行并产生“无连带撤回目标”的假证据。
            if str(getattr(action, "name", "")) not in ("recall", "mute"):
                continue
            applies = getattr(action, "applies", None)
            if callable(applies) and not applies(actx):
                continue
            if action.kind is ActionKind.MUTE and not self._mute_guard.allow(
                actx.group_ref,
                actx.sender_ref,
                actx.now,
                #: ★ 与 ``ActStage`` 同口径：把**本次**要禁的秒数交进去 ——
                #: 它决定"这次"被记下来的时长，下次来问的人用它算窗口
                #: （见 ``core.mute_guard.effective_window``）。两个调用点必须一致，
                #: 否则"抢先"与"判定后"两条路会得出不同的防抖窗口。
                mute_seconds=getattr(actx, "mute_seconds", 0) or 0,
            ):
                #: 与 ActStage 同口径：被防抖挡下要留证据 + note（静默跳过＝没做）。
                await self._record_mute_suppressed(actx)
                notes.append("preempt:mute_suppressed:recent")
                continue

            current = replace(actx, action_results=tuple(results))
            result = await self._run_action(action, current, context)
            results.append(result)

            code = str(getattr(result, "code", "") or "")
            #: ★ 只有"**真的执行过**"的动作才进台账（见 core/context.py 的形状说明）。
            #: ``skipped`` = 这个动作**什么都没做**（缺消息 ID / 无连带撤回目标 /
            #: 未达禁言阈值），它**没有**产生任何平台副作用 ⇒ 进台账会让 `ActStage`
            #: 永远跳过它。最典型的受害者是**连带撤回**：抢先时 ``recall_targets``
            #: 还没算出来（``ContextTargetStage`` 挂在 judge 之后），若按"跑了就算"
            #: 记进 steps，`ActStage` 就会把连带撤回一起跳过 —— "配了却不生效"。
            #: ⇒ 计入台账的是"成功 **或** 真失败"；``skipped`` 只留一条可见的 note。
            if code == CODE_SKIPPED:
                notes.append(
                    f"preempt:action_skipped:{action.name}:{code}"
                )
                continue

            executed_steps.append(str(getattr(action, "name", "") or ""))
            if action.kind not in executed_kinds:
                executed_kinds.append(action.kind)
            if not result.ok:
                #: **失败不许当成功**：act 阶段**不会重试**它 ⇒ 不留痕就事后查不出。
                notes.append(f"preempt:failed:{action.kind.value}:{code}")

        updated = self._with_ledger(
            context, gate="", kinds=tuple(executed_kinds), steps=tuple(executed_steps)
        )
        for kind in executed_kinds:
            updated = updated.note(f"preempt:executed:{kind.value}")
        for note in notes:
            updated = updated.note(note)
        return StageResult.cont(updated)

    # -- 台账 --------------------------------------------------------------

    @staticmethod
    def _with_ledger(
        context: Any,
        *,
        gate: str,
        kinds: Sequence[ActionKind],
        steps: Sequence[str],
    ) -> Any:
        """把执行台账写进 ``materials``（形状冻结，见 :data:`MATERIAL_WL_PREEMPT`）。

        ``kinds`` 存**动作种类文本**（``"recall"`` / ``"mute"``）—— ``ActStage``
        的防抖判据要跟 ``ActionKind.MUTE.value`` 比较，两处必须是同一套字面量。
        """
        materials = dict(context.materials)
        materials[MATERIAL_WL_PREEMPT] = {
            "gate": str(gate or ""),
            "kinds": tuple(kind.value for kind in kinds),
            "steps": tuple(str(step) for step in steps),
        }
        return context.evolve(materials=materials)


# ---------------------------------------------------------------------------
# 给 ``ActStage`` 看的说明：为什么去重必须按**动作名**而不是动作种类
# ---------------------------------------------------------------------------
#
# 连带撤回（``core/actions/recall_context.py`` 的 ``RecallContextAction``）与
# 单条撤回（``RecallAction``）**同属 ``ActionKind.RECALL``**，但前者的
# ``recall_targets`` 要等 ``core/stages_context.ContextTargetStage``
# （它挂在 ``judge`` **之后**）才算得出来。
#
# 若 ``ActStage`` 按**种类**去重（``ActionKind.RECALL in done_kinds`` ⇒ 跳过所有
# RECALL 动作），抢先撤了本条消息就会把**连带撤回一起吞掉** ⇒ 群里那一段话只撤了
# 最后一条、前几条还挂着 —— 用户看到的是"配了却不生效"的**静默少做**。
#
# 按**动作名**去重则只跳过抢先真的执行过的那条（``"recall"``），
# ``"recall_context"`` 名字不同 ⇒ 照旧在 ``act`` 里执行（此时 ``recall_targets``
# 已经由 ``ContextTargetStage`` 算好了）。

__all__ = [
    "GATE_DRY_RUN",
    "GATE_NO_DISPOSITION",
    "GATE_OBSERVE_ONLY",
    "GATE_REVIEW_DISABLED",
    "GATE_SELFTEST",
    "GATE_SIMULATE",
    "PREEMPT_KINDS",
    "PREEMPT_STAGE_NAME",
    "PreemptStage",
    "preempt_gate",
    "preempt_plan",
]
