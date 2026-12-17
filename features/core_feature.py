"""内置核心功能：分发链 + 五阶段流水线。

这是**唯一**一个"功能"级别的内置模块，它把领域层已有的规则、动作、
分发器、阶段统一挂载到装配上下文上。

其它功能（命令、存储、面板、图片审查…）都是平级的兄弟功能，
按同样的契约挂载 —— 没有任何一个需要改主干。
"""

from __future__ import annotations

from core import keys
from core.actions import build_default_actions
from core.dispatch import BUILTIN_DISPATCHERS
from core.features import FeatureContext, FeatureSpec
from core.mute_guard import MuteGuard
from core.rules import default_rules
from core.stages_builtin import BackfillEnqueueStage, default_stages

#: 核心功能消费的配置键。契约测试会核对它们都在 schema 里存在。
CORE_CONFIG_KEYS: tuple[str, ...] = (
    keys.ENABLED,
    keys.DRY_RUN,
    keys.EXEMPT_USERS,
    keys.EXEMPT_GROUP_ADMIN,
    keys.ADMIN_IDS,
    keys.REVIEW_CARD,
    keys.LLM_ENABLE,
    keys.JUDGE_PROVIDER_ID,
    keys.JUDGE_SYSTEM_PROMPT,
    keys.MIN_SEVERITY,
    keys.ACTIONS,
    keys.PUNISH_ENABLE,
    keys.PUNISH_THRESHOLD,
    keys.REMINDER_TEXT,
    keys.NOTIFY_EMAIL_ENABLE,
    keys.NOTIFY_EMAIL_TO,
    keys.ADV_LIMITS_MAX_TEXT_CHARS,
    keys.ADV_LIMITS_MAX_REF_CHARS,
    keys.ADV_LIMITS_MAX_NAME_CHARS,
    keys.ADV_LIMITS_MAX_MESSAGE_ID_CHARS,
    keys.ADV_LIMITS_MAX_ATTACHMENTS,
    keys.ADV_LIMITS_MAX_CARD_FIELDS,
    keys.ADV_LIMITS_MAX_QUOTED,
    keys.ADV_LIMITS_MAX_NEST_DEPTH,
    keys.ADV_COLLECT_MAX_AUDIT_CHARS,
    keys.ADV_SEVERITY_REGEX,
    keys.ADV_RULES_REGEX_ENABLED,
    keys.ADV_RULES_REGEX_PATTERNS,
    keys.ADV_JUDGE_TIMEOUT_SECONDS,
    keys.ADV_JUDGE_SEVERITY_MIN,
    keys.ADV_JUDGE_SEVERITY_MAX,
    keys.ADV_JUDGE_CATEGORY_LEN,
    keys.ADV_JUDGE_REASON_LEN,
    keys.ADV_JUDGE_SECURITY_PREFIX,
    keys.ADV_JUDGE_SECURITY_SUFFIX,
    keys.ADV_JUDGE_SANITIZE_CHARS,
    keys.ADV_JUDGE_SANITIZE_WORDS,
    keys.ADV_JUDGE_INJECTION_WORDS,
    keys.ADV_PUNISH_DURATIONS,
    keys.ADV_PUNISH_MAX_SECONDS,
    keys.ADV_PUNISH_WINDOW_HOURS,
    keys.ADV_API_TIMEOUT_SECONDS,
    keys.ADV_MUTE_HARD_CAP_SECONDS,
    keys.ADV_STORAGE_RETENTION_DAYS,
)


def provide(ctx: FeatureContext) -> None:
    """提供**共享的**重复禁言防抖（``core.mute_guard.MuteGuard``）。

    为什么必须是**一份**、而且要在"服务阶段"就声明：``ActStage`` 与抢先阶段
    （``core.preempt.PreemptStage``）必须拿到**同一个实例** —— 两个实例 =
    "同一成员 30 秒内不重复禁言"这条保护出现**两个真相**：抢先真的禁言过之后，
    ``act`` 那条路不知道，就会再禁一次（正是 ``core/mute_guard`` 要防的那件事）。

    ⚠️ 这里刻意放在 ``provide`` 而不是 ``install``：装配器**先**收集服务工厂、
    再解析服务、**最后**才跑 ``install``（见 ``core/assembly.FeatureRegistry.build``）。
    在 ``install`` 里调 ``ctx.provide`` 只会登记一个**永远不会被解析**的工厂，
    ``ctx.service("mute_guard")`` 会静默拿到 ``None`` —— 那正是"两个真相"的温床。
    """
    ctx.provide("mute_guard", lambda services: MuteGuard())


def install(ctx: FeatureContext) -> None:
    """挂载核心审核链。"""
    for rule in default_rules():
        ctx.add_rule(rule)
    for action in build_default_actions():
        ctx.add_action(action)
    for dispatcher in BUILTIN_DISPATCHERS:
        ctx.add_dispatcher(dispatcher)

    #: 共享防抖实例：``ActStage`` 与抢先阶段（wordlist_feature 挂的 PreemptStage）
    #: 用**同一个** ``MuteGuard``（见本模块 ``provide`` 的说明）。
    guard = ctx.service("mute_guard")
    if guard is None:
        # 服务没解析出来（理论上不该发生）—— 必须可见，而不是静默各造一份。
        ctx.warn("mute_guard 服务不可用：ActStage 与抢先阶段将各持一份防抖")
        guard = MuteGuard()

    stages = default_stages(
        registry=ctx.rules,
        # 传**可调用对象**而不是快照：后面的功能（例如上下文审核的连带撤回）
        # 还会往 ctx.actions 里追加动作，快照会让它们永远不被执行。
        actions=lambda: tuple(ctx.actions),
        store=ctx.service("store"),
        rule_extra={"llm": ctx.service("llm")},
        mute_guard=guard,
    )
    for stage in stages:
        ctx.add_stage(stage)
    #: ★ 断网补判的**入队**阶段（2026-10-17）：挂在 ``record`` 之后。
    #:
    #: 位置的理由：判定结论要到 judge 结束才完整（含阶段级中止的诊断），而记录
    #: 必须**先**落；挂在这两件事之后，它还能读到所有前置阶段产出的材料
    #: （原始留痕的 payload / 上下文条目 / 词表命中）—— 补判快照才可能自包含。
    #:
    #: ⚠️ 它**只入队**，不改任何既有判定结果与动作；真正的补判在
    #: :mod:`features.backfill_feature` 的后台任务里（网络恢复后）。
    ctx.add_stage(BackfillEnqueueStage(store=ctx.service("store")), after="record")

    ctx.declare_keys(*CORE_CONFIG_KEYS)


CORE_FEATURE = FeatureSpec(
    name="core",
    provide=provide,
    install=install,
    description="内置审核链：分发责任链 + 采集/判定/决策/处置/记录 五阶段",
)
