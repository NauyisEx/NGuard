"""决策引擎 —— 把多条规则的结论汇总成一个可执行的决定。

职责边界很清晰：

* **规则**只回答"这条消息有没有问题、多严重"；
* **决策**回答"所以我们要做什么"。

把这两件事分开，是为了让"改处置策略"永远不需要碰规则代码。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .models import ActionKind, Decision, RuleResult, Verdict
from .rule_names import RULE_WORDLIST

#: 默认动作集：警告 + 撤回 + 邮件通知。
DEFAULT_ACTIONS: tuple[ActionKind, ...] = (
    ActionKind.WARN,
    ActionKind.RECALL,
    ActionKind.NOTIFY,
)

#: 处置动作的执行顺序 —— **顺序是一等公民**。
#: 先撤掉违规内容再发言，否则会出现「提醒已发出、违规消息还挂在那里」的观感事故。
ACTION_ORDER: tuple[ActionKind, ...] = (
    ActionKind.RECALL,
    ActionKind.WARN,
    ActionKind.MUTE,
    ActionKind.NOTIFY,
)

#: 「**处置型**」动作 —— 会真的对群里的内容 / 成员动手的那几个。
#:
#: 与它相对的是「**信号型**」动作（只有 :attr:`ActionKind.NOTIFY`）：通知一条，
#: 群里什么都没变。这个区分在 v0.64.0 有两处**必须一致**的用处：
#:
#: 1. :func:`wordlist_short_circuit` —— 只有"处置型"才算"已有处置依据"，
#:    只勾通知的表**必须照常送模型**（它本来就是个信号）；
#: 2. :func:`decide` 的强制分支 —— "强制 + 只勾通知" = 词表**没有处置依据**，
#:    于是它只贡献一条通知、并且**没资格替别的规则挡掉群策略**（用户 2026-10-13 口径）。
#:
#: ⚠️ 两处若各写一份"哪几个算处置"，就会出现"短路判据与决定构造不一致"——
#: 表现是"本该送审的没送审"或"本该只通知的却被撤回了"。所以只在这里定义一次。
DISPOSITION_KINDS: frozenset[ActionKind] = frozenset(
    {ActionKind.WARN, ActionKind.RECALL, ActionKind.MUTE}
)

_ACTION_BY_NAME = {
    "warn": ActionKind.WARN,
    "recall": ActionKind.RECALL,
    "mute": ActionKind.MUTE,
    "notify": ActionKind.NOTIFY,
}


@dataclass(frozen=True)
class DecisionConfig:
    """决策所需配置的快照。由内部设置默认值与 Web 面板保存值提供。"""

    min_severity: int = 5
    actions: tuple[ActionKind, ...] = DEFAULT_ACTIONS

    #: **非处置型动作**：仅在收到「可疑」信号（例如命中敏感词表）时执行。
    #:
    #: 典型值是 ``(NOTIFY,)`` —— 通知管理员人工复核。
    #: 刻意与 ``actions`` 分开：可疑不等于违规，**不能**因此撤回或禁言，
    #: 也不该计入违规次数（否则用户会被冤枉着升级处罚）。
    suspect_actions: tuple[ActionKind, ...] = ()

    punish_enable: bool = True
    punish_threshold: int = 3
    #: 普通禁言固定时长（秒）。递增阶梯没有生效时的兜底；0 = 不普通禁言。
    mute_default_seconds: int = 0
    punish_durations: tuple[int, ...] = (60, 300, 1800, 7200)
    punish_max_seconds: int = 2_592_000

    #: 「**只上报**」收窄：为 ``False`` 时**连"强制"词表也不许处置**（最多只能通知）。
    #:
    #: 用户 2026-10-13 口径（原话照抄）：
    #: 「群设为「只上报」（机器人不撤不禁，只告知人），但词表勾了强制+撤回。
    #:   命中时该不该真动手？」→ **只上报管用**。
    #:
    #: ★ 为什么必须收在 **config** 里、由决策层只读（不许让 ``decide`` 自己去看 policy）
    #: ------------------------------------------------------------------
    #: 本项目有一个**历史击穿点**：``punish_enable`` 当初只在"群动作"上收窄，
    #: 而 ``decide`` 在达到阈值时会把 MUTE **补回**动作集 ⇒「只上报」被击穿。
    #: 修法就是"收窄在决策配置这一层完成，决策层只读已收窄的值"。
    #:
    #: 这里是**同一个坑的第二次**：``force`` 命中时动作来自**词表**、不走
    #: ``config.actions`` ⇒ 它原本会**整条绕开**收窄，"只上报"对强制词表完全失效。
    #: ⇒ 所以加这个字段，把"能不能处置"这件事变成 config 上的一个显式值。
    allow_disposition: bool = True

    # ⚠️ v0.63.0 的五个「直接处置通道」字段（`blacklist_direct_recall` / `danger_*`）
    # 已**整体移除**：它们的语义被**词表自己带的后果 + 是否强制**取代（v0.64.0，规格 §3）。
    # 同一个效果只保留一处开关 —— 这是本次"删冗余"的核心目的。


def parse_actions(tokens: Sequence[str]) -> tuple[ActionKind, ...]:
    """把配置里的动作名列表解析成枚举元组（未知项忽略）。"""
    out: list[ActionKind] = []
    for token in tokens:
        kind = _ACTION_BY_NAME.get(str(token).strip().lower())
        if kind is not None and kind not in out:
            out.append(kind)
    return tuple(out)


def build_decision_config(settings: Any) -> DecisionConfig:
    """从配置构造决策配置。``settings`` 为 ``None`` 时返回全默认值。"""
    if settings is None:
        return DecisionConfig()

    from . import keys

    tokens = settings.get_items(keys.ACTIONS, ("warn", "recall", "notify"))
    actions = parse_actions(tokens) or DEFAULT_ACTIONS

    durations = tuple(
        d
        for d in settings.get_int_list(
            keys.ADV_PUNISH_DURATIONS, (60, 300, 1800, 7200)
        )
        if d > 0
    ) or (60, 300, 1800, 7200)

    return DecisionConfig(
        min_severity=settings.get_int(keys.MIN_SEVERITY, 5, minimum=0, maximum=10),
        actions=actions,
        punish_enable=settings.get_bool(keys.PUNISH_ENABLE, True),
        punish_threshold=settings.get_int(
            keys.PUNISH_THRESHOLD, 3, minimum=1),
        punish_durations=durations,
        punish_max_seconds=settings.get_int(
            keys.ADV_PUNISH_MAX_SECONDS, 2_592_000, minimum=60),
    )


def mute_seconds_for(strike_count: int, config: DecisionConfig) -> int:
    """按累计违规次数计算禁言时长。

    规则：达到 ``punish_threshold`` 次后开始禁言，每多一次往后取一档；
    档位用完则停在最后一档。最终结果被 ``punish_max_seconds`` 封顶。

    ``strike_count`` 是**含本次在内**的违规次数。
    """
    if not config.punish_enable or config.punish_threshold <= 0:
        return 0
    if strike_count < config.punish_threshold:
        return 0
    index = min(strike_count - config.punish_threshold, len(config.punish_durations) - 1)
    seconds = config.punish_durations[max(index, 0)]
    return int(min(seconds, config.punish_max_seconds))


#: 图片黑名单命中（每张表一项）。**键名的唯一出处**在这里。
#: 项形状与词表侧的 ``wl_hits``（键名出处：``features/wordlist_feature.py``
#: 的 ``MATERIAL_WL_HITS``）**刻意一致**，所以两边能拼成一份直接喂
#: :func:`wordlist_summary` —— 图片表的勾选与词表勾选在真机上表现一致。
MATERIAL_IMG_HITS = "img_hits"


def table_hits(materials: Any) -> tuple[Mapping[str, Any], ...]:
    """把**词表命中**与**图片黑名单命中**合成一份"命中表"列表。

    决策层与处置层要的只是"命中了哪些表、每张表勾了什么后果"，与"命中物
    是文字还是图片"**无关** ⇒ 合并成一份。

    ⚠️ 必须是**唯一**入口：每个消费点各写一遍 ``if 词表 ... elif 图片``，
    迟早会漏改一处 —— 那时表现是"图片表勾的禁言不生效"这种半套语义，
    而且不报错（本项目的静默少做红线）。

    刻意**不**做去重：两边表 id 分属不同的表定义表，不可能撞；而"一条消息
    命中同一张表的多个词 / 多张图"在产出端已经按表收敛过了。
    """
    if not isinstance(materials, Mapping):
        return ()
    found: list[Mapping[str, Any]] = []
    #: ``"wl_hits"`` 用字面量而不是再定义一次常量：那份常量已经存在于
    #: ``features/wordlist_feature.MATERIAL_WL_HITS``，在 core 里再写一份
    #: 就是"两份名单"，改一处漏一处。
    for key in ("wl_hits", MATERIAL_IMG_HITS):
        raw = materials.get(key)
        if isinstance(raw, (list, tuple)):
            found.extend(item for item in raw if isinstance(item, Mapping))
    return tuple(found)


def wordlist_summary(hits: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """把匹配阶段产出的 ``wl_hits``（规格 §13.1）汇总成**决策所需的一份结论**。

    规则（规格 §13.3，逐条对应）：
    * **动作 = 各命中表勾选后果的并集**（撤回 / 群内通知 / 通知管理员 / 禁言）—— 同一动作只算一次；
      ★ 「群内通知」= ``WARN`` 动作（文案取群策略里的「群内警告文案」，表名由 ``{category}`` 带出），
      **命中的那个词与原文一个字都不进群**；
    * **有任一表 ``force=1`` ⇒ 本条按"强制"走**（忽略群策略）；
    * **禁言秒数取「要求禁言的那几份表」里的最大值**（并集语义 + 取更严的一侧）；
      ⚠️ **没勾禁言的表不参与** —— 见下面那行的真机事故说明；
    * **记录严重度取最大值**（真实取值，**不篡改** —— 不为了让谁过阈值而改写）；
    * 有任一表 ``escalate_llm=1`` ⇒ 要求从严（供 LLM 规则与"命中即短路"判定用）。

    刻意做成**纯函数**：不碰 policy/settings，输入只有 hits ⇒ 可以单测、可以证伪。
    ⚠️ 群策略的收窄（只上报等）**不在这里** —— 它在
    :func:`core.stages_builtin.decision_config_from_policy`，那里是唯一落点。
    """
    want_recall = want_notify = want_mute = want_warn = False
    force = escalate = False
    severity = 0
    mute_seconds = 0
    names: list[str] = []
    for item in hits or ():
        if not isinstance(item, Mapping):
            continue
        want_recall = want_recall or bool(item.get("recall"))
        want_notify = want_notify or bool(item.get("notify"))
        #: 「群内通知」（= `WARN` 动作，文案取群策略里的「群内警告文案」）——
        #: 2026-10-13 用户要求新增的第 4 类后果。它存在的理由很具体：
        #: 词表一旦勾了「强制」，动作集就等于**词表自己那几个**、群里的警告**反而不发了**；
        #: 所以"命中后在群里说一句"必须能由**词表自己**勾选。
        want_warn = want_warn or bool(item.get("warn"))
        force = force or bool(item.get("force"))
        escalate = escalate or bool(item.get("escalate_llm"))
        severity = max(severity, int(item.get("severity") or 0))
        #: ★ **只有勾了禁言的那份表**，它的 `mute_seconds` 才参与取最大值。
        #:
        #: ⚠️ 2026-10-13 **真机事故**（用户报）：他在「危险词」表里把禁言设成 **1 秒**，
        #: 但同一个成员第二次违规被禁了 **600 秒（10 分钟）**。
        #: 根因就是这一行原先**无条件**对所有命中表取最大值：
        #: 那条消息同时命中了**全局**的「黑名单」表，而黑名单**没勾禁言**、
        #: 它的 `mute_seconds` 列里却存着建表默认值 `600`
        #: ⇒ `max(1, 600) = 600`，用户配的 1 秒被"抬"成了 10 分钟。
        #:
        #: 语义上很清楚：**没勾禁言的表，它的"禁言时长"在本次判定里根本不存在**
        #: —— 那个列值只是"它被勾上时打算用多久"，不勾就与本次无关。
        #: 只有多份表**都要求禁言**时，取最大（更严）的那个才是对的。
        if item.get("mute"):
            want_mute = True
            mute_seconds = max(mute_seconds, int(item.get("mute_seconds") or 0))
        name = str(item.get("name") or "")
        if name:
            names.append(name)
    actions: list[ActionKind] = []
    if want_recall:
        actions.append(ActionKind.RECALL)
    if want_warn:
        #: 紧跟撤回之后，与 `ACTION_ORDER` 的先后一致（顺序是一等公民）。
        actions.append(ActionKind.WARN)
    if want_mute:
        actions.append(ActionKind.MUTE)
    if want_notify:
        actions.append(ActionKind.NOTIFY)
    return {
        "actions": tuple(actions),
        "force": force,
        "escalate": escalate,
        "severity": severity,
        "mute_seconds": mute_seconds,
        "names": tuple(names),
    }


def wordlist_short_circuit(hits: Sequence[Mapping[str, Any]]) -> bool:
    """命中词表后**是否可以跳过模型**（规格 §3.5 / §12.3 / §13.4 的"①"）。

    判据 = **存在勾了 `recall` 或 `mute` 的表**，且**没有任何命中表**勾了
    `escalate_llm`（「告知大模型」）。

    ⚠️ **`notify` 不算处置依据**（2026-10-13 用户确认，也是规格 §13.4 的原文：
    「存在 `recall or mute` 的表」）：
    只勾「通知管理员」的表是**信号表** —— 它的本意就是"让模型再审一遍，
    由模型按群策略触发常态处置"。若把它也算成"已有处置依据"而跳过模型，
    这条消息就**没有任何东西在审**：通知里写着"命中词表 X"，而 X 本该由模型
    按群策略处置，结果什么都不会发生 —— 那是最典型的静默少做。
    ⇒ "只勾通知" = **必须照常送模型**。

    三条不许含糊：
    * 勾了「告知大模型」⇒ **不短路** —— 那条通路的本意就是让模型再审一遍、从严；
    * 一张后果都没勾的表（退化配置）⇒ **不短路** —— 它给不出任何处置依据，
      此时跳过模型就等于"这条消息没人判"（那是最危险的静默失效）；
    * 它只是一个**纯函数**：真正的"跳过"动作由 :class:`core.stages_builtin.JudgeStage`
      执行，并且**必须留下可见的跳过原因**（否则"省了没有"无法验证）。
    """
    has_effect = False
    for item in hits or ():
        if not isinstance(item, Mapping):
            continue
        if item.get("escalate_llm"):
            return False
        if item.get("recall") or item.get("mute"):
            has_effect = True
    return has_effect


#: ★ v0.68.2：同一个判据**也用于图片黑名单**（命中即短路，见 JudgeStage）。
#: 名字里带 ``wordlist`` 是历史包袱；语义其实是「**这批命中是否已经给出了处置依据**」，
#: 与命中的是哪类表无关 —— 图片表的 ``hit_lists`` 与词表 ``wl_hits`` 形状完全一致。
#: 保留旧名做别名，避免既有调用点/测试因为改名而失效。
disposition_short_circuit = wordlist_short_circuit


def mute_seconds_for_decision(
    summary: Mapping[str, Any],
    *,
    strike_count: int,
    config: DecisionConfig,
) -> int:
    """本次**实际**要禁言的秒数。

    优先级（2026-11-02 用户拍板 A 方案）：
    1. 词表/图片表自带固定时长（大于 0）；
    2. 本群递增档位（``punish_enable`` 且达到 ``punish_threshold``）；
    3. 本群普通禁言固定时长（``mute_default_seconds``；递增开启但未达阈值时也生效）；
    4. 都没有 → 0（动作层按“跳过/未执行”处理，不再谎报失败）。

    ★ 词表时长优先于递增是刻意钉死的：用户配了时长、结果却由 ``strike_count``
    决定，就是“配了却不按它来”的静默失效。词表时长会被 ``punish_max_seconds`` 封顶
    （平台 30 天上限由动作层再钳一次，并如实说明“已钳位”）。
    """
    if ActionKind.MUTE in tuple(summary.get("actions") or ()):
        seconds = max(0, int(summary.get("mute_seconds") or 0))
        cap = int(config.punish_max_seconds or 0)
        if cap > 0:
            seconds = min(seconds, cap)
        if seconds > 0:
            return seconds
    ladder = mute_seconds_for(strike_count, config)
    if ladder > 0:
        return ladder
    return max(0, int(config.mute_default_seconds or 0))


def forced_decision(
    hits: Sequence[Mapping[str, Any]],
    *,
    severity: int = 0,
    category: str = "",
    reason: str = "",
    rule_names: tuple[str, ...] = (),
    suspect: bool = False,
    actions: Sequence[ActionKind] | None = None,
) -> Decision:
    """**强制命中词表**时那份决定的**唯一构造处**。

    为什么必须单独抽出来（而不是在 :func:`decide` 里就地拼一个）
    ----------------------------------------------------------------
    「**抢先**（先撤再审，规格 §12.4）」发生在**判定之前** —— 那时还没有任何规则
    结论，但"强制命中"的处置依据**已经齐了**（后果并集、固定禁言时长、严重度
    全在 ``wl_hits`` 里）。抢先那边要拿一份 :class:`Decision` 去驱动动作。
    如果"抢先的决定"与"判定后的决定"各自拼一遍，两处就会各自演化 ——
    本项目已经用血换过这条教训：**同一个效果两处实现 = 必然漂移**。

    语义（规格 §13.3 的"强制"行，逐条对应）：
    * 动作 = 各命中表勾选后果的**并集**（群 ``actions`` / ``punish_*`` **不参与**）；
    * 递增禁言也**不参与** —— 词表自带固定时长（``mute_seconds``），
      由 :func:`mute_seconds_for_decision` 取出并封顶；
    * 严重度取"规则结论"与"词表配置"的**最大值**（真实取值，不篡改）；
    * ``category`` / ``reason`` 缺省时由表名拼出 —— **抢先路径没有规则结论可引用**，
      所以那两处必须能自己站得住。

    前置条件：**只在"真的强制"时调用**（``force=1`` 且至少勾了一个后果）。
    调用方 :func:`decide` 与 :mod:`core.preempt` 都各自判过这个条件 ——
    这里不再判一次，避免"两处判据"又变成两处真相。

    Args:
        actions: **已经收窄过**的动作集合。``None`` = 用词表勾选的原始并集。
            存在的理由：``decide`` 必须先施加「只上报」收窄（见
            :attr:`DecisionConfig.allow_disposition`）**再**构造决定 ——
            "能不能处置"这件事只能在 config 那一层决定，不能让本函数回头去读 policy。
    """
    summary = wordlist_summary(hits)
    names = "、".join(str(n) for n in summary["names"]) or "（未命名）"
    chosen = tuple(summary["actions"]) if actions is None else tuple(actions)
    return Decision(
        violated=True,
        severity=max(int(severity or 0), int(summary["severity"] or 0)),
        category=category or f"命中词表「{names}」（强制）",
        reason=reason or f"强制词表命中：{names}",
        actions=chosen,
        rule_names=rule_names,
        suspect=suspect,
    )


def decide(
    results: Sequence[RuleResult],
    *,
    config: DecisionConfig,
    strike_count: int = 1,
    wordlist_hits: Sequence[Mapping[str, Any]] = (),
) -> Decision:
    """汇总规则结论。

    Args:
        results: 本轮全部规则结果（含 ``UNDECIDED`` / ``PASS``）。
        config: 决策配置。
        strike_count: 含本次在内的累计违规次数，用于判断是否升级到禁言。
        wordlist_hits: 命中词表的汇总材料（规格 §13.1）。★ v0.64.0 新增：
            它是"词表自带后果 + 是否强制"的**唯一入口**，取代了 v0.63 的
            "五个分群开关"。放在参数里（而不是让 decide 去读 materials），
            是为了让本函数保持**纯函数**、可单测、可证伪。

    Returns:
        一个 :class:`Decision`。``violated=True`` 表示**达到处置阈值**，
        而不是"有规则报了违规"—— 低于阈值的违规只记录不处置。
    """
    results = tuple(results or ())
    violations = [r for r in results if r.verdict is Verdict.VIOLATION]
    suspects = [r for r in results if r.verdict is Verdict.SUSPECT]
    rule_names = tuple(r.rule for r in violations)
    summary = wordlist_summary(wordlist_hits)
    #: 词表**声明了**强制且有后果（= "强制命中"这件事本身，与下面收窄后的
    #: ``forced`` 区分开：收窄可能把动作削成"只能通知"，但记录里**仍要认出是哪份表**）。
    forced_declared = bool(summary["force"]) and bool(summary["actions"])
    #: ⚠️ 「**只上报**」是**例外**（用户 2026-10-13 确认，原话：群设为「只上报」
    #: （机器人不撤不禁，只告知人），但词表勾了强制+撤回 —— 命中时**该不该真动手**？
    #: ⇒ **只上报管用**）。所以强制命中的动作集**必须先过 config 的收窄**：
    #: ``force`` 的动作来自词表、不走 ``config.actions``，于是它原本会**整条绕开**
    #: "只上报"，让这个模式对强制词表完全失效 —— 这是 `punish_enable` 那个
    #: 历史击穿点（`decide` 把 MUTE 补回动作集）的**第二次**。
    #:
    #: 收窄后的形态刻意与 :attr:`EffectivePolicy.effective_actions` **同口径**：
    #: 「只上报」= **只告知人** ⇒ 动作集塌成 ``(NOTIFY,)``。
    #: 不塌成"空集"是刻意的：空集意味着**连告知都没有** —— 那就成了"命中之后
    #: 什么都没发生"，是静默失效（用户选的那一档原话是"强制词表**最多只能通知**"）。
    forced_actions = tuple(summary["actions"])
    if not config.allow_disposition and forced_actions:
        forced_actions = (ActionKind.NOTIFY,)
    forced = bool(summary["force"]) and bool(forced_actions)
    #: ★ 「强制」但**一个处置型动作都没勾**（只勾了「通知管理员」）——用户 2026-10-13 口径：
    #: 「理论上应该只通知管理员，而不触发普通违规」。
    #:
    #: 这一档**不是强制**（它没有处置依据可强制），但也不是普通违规：
    #: 它**只贡献一条通知**。逐条边界见下面两处分支。
    forced_signal_only = forced and not any(
        kind in DISPOSITION_KINDS for kind in forced_actions
    )

    if not violations:
        # 没有违规，但可能有「可疑」信号（例如命中敏感词表）。
        # 此时只执行**非处置型动作**：不改 `violated`、不填 `rule_names`。
        # 两者都是刻意的 —— 可疑不是违规，不能因此撤回/禁言，也不该计入违规次数
        # （计进去会让用户被冤枉着升级处罚）。
        if suspects and config.suspect_actions:
            top_suspect = suspects[0]
            return Decision(
                violated=False,
                severity=0,
                category=top_suspect.category,
                reason=top_suspect.reason,
                actions=config.suspect_actions,
                rule_names=(),
                suspect=True,
            )
        return Decision.allow(rule_names=rule_names)

    top = max(violations, key=lambda r: (r.severity, r.rule))
    #: 记录来源：**强制命中词表**时优先取词表那条规则结论 —— 记录里要能看出
    #: "因为哪份表"，否则事后只看到一条普通违规、查不出是哪个词表触发的。
    source = top
    if forced_declared:
        wl_violations = [r for r in violations if str(r.rule) == RULE_WORDLIST]
        if wl_violations:
            source = max(wl_violations, key=lambda r: (r.severity, r.rule))
    #: ★ 强制 ⇒ **命中即处置**（不受处置阈值影响）；非强制 ⇒ 照旧按阈值判定。
    #: 为什么强制要与阈值解耦：否则管理员把阈值调高就会出现"词表配了却什么都没发生"，
    #: 而那正是本项目最忌讳的静默失效。
    #: ⚠️ 同时**不改记录的 severity**（取真实的最大值）—— 不为了让谁过阈值而篡改。
    violated = forced or top.severity >= config.min_severity
    if not violated:
        # 有违规但未达阈值：如实记录严重度，但不触发任何处置
        return Decision(
            violated=False,
            severity=top.severity,
            category=top.category,
            reason=top.reason,
            rule_names=rule_names,
            suspect=any(r.suspect for r in violations),
        )

    if forced_signal_only:
        # ---- 强制 + **只勾了「通知管理员」**：只通知，且不替别人挡处置 ----------
        #
        # 用户 2026-10-13 的两句话决定了两条分支（原话照抄在下面，别自己改口径）：
        #
        # ① 「理论上应该只通知管理员，而不触发普通违规」
        #    ⇒ 词表是**唯一**违规来源时，动作就只有通知 —— 不用群动作把消息撤了/
        #      禁了（那是用户**没勾**的东西）。
        # ② 「模型照常审。若模型判出违规，就按群策略正常处置并记违规」
        #    ⇒ 词表**没资格替别的规则挡掉群策略**：有别的规则独立判出违规时，
        #      那部分照旧按群 `min_severity` / 群动作 / 递增禁言处置，
        #      词表的「通知」作为**附加提醒**并入动作集。
        #
        # ⚠️ 四条边界（缺一条就会变成静默失效或误伤）：
        #  * 「别的规则」= **除词表之外**的规则结论 —— 词表自己那条**不算**。
        #    否则"只勾通知"永远会掉进分支②，等于①从来没生效过；
        #  * 分支②同样要过群的**处置阈值**：别的规则的违规没到 `min_severity`，
        #    按群策略本就不处置 ⇒ 结果与分支①一致（只通知）；
        #  * 词表那条违规**不参与**上面的阈值判断 —— 否则一个 severity=10 的
        #    "只通知"表会永远把自己顶过阈值，于是"只通知"同样永远不成立；
        #  * 两条分支**都写违规记录**（用户确认：「记（现在就是这样）」）——
        #    "只通知"约束的是**处置**，不是记录；违规次数照计。
        others = tuple(r for r in violations if str(r.rule) != RULE_WORDLIST)
        top_other = max(others, key=lambda r: (r.severity, r.rule)) if others else None
        if top_other is not None and top_other.severity >= config.min_severity:
            # 分支②：别的规则也确实该处置 ⇒ 按群策略正常处置 + 词表的通知。
            actions = list(config.actions)
            if ActionKind.NOTIFY not in actions:
                # ⚠️ 必须补上：用户勾了「通知管理员」，群里动作里有没有通知都得发。
                # 漏这一句就是"配了却不通知"（静默少做）。
                actions.append(ActionKind.NOTIFY)
            if config.punish_enable and mute_seconds_for(strike_count, config) > 0:
                if ActionKind.MUTE not in actions:
                    actions.append(ActionKind.MUTE)
            return Decision(
                violated=True,
                severity=top.severity,
                category=top.category,
                reason=top.reason,
                actions=tuple(actions),
                rule_names=rule_names,
                suspect=any(r.suspect for r in violations),
            )
        # 分支①：只通知。动作**就是（已收窄的）词表动作集** —— 正常配置下 = 只有
        # NOTIFY；「只上报」模式下也 = 只有 NOTIFY（收窄把处置塌成了通知）。
        return Decision(
            violated=True,
            severity=max(source.severity, int(summary["severity"] or 0)),
            category=source.category,
            reason=source.reason,
            actions=tuple(forced_actions),
            rule_names=rule_names,
            suspect=any(r.suspect for r in violations),
        )

    if forced:
        #: 强制：**动作就是词表勾选的那几个**（群动作不参与，见规格 §13.3）。
        #: 递增禁言也**不参与** —— 词表自带固定时长（`mute_seconds`），
        #: 由 :func:`mute_seconds_for_decision` 取出并封顶。
        #: 构造收在 :func:`forced_decision` —— 抢先（§12.4）那边用的是**同一个**构造，
        #: 避免"判定前"与"判定后"两份决定各自演化。
        #: ★ 必须把**已收窄**的 ``forced_actions`` 传进去：让本函数去读 policy、
        #: 或者让 ``forced_decision`` 自己重新展开 ``summary["actions"]``，
        #: 都会把"只上报"的收窄又绕过去（那是同一个击穿点的第三次）。
        return forced_decision(
            wordlist_hits,
            severity=source.severity,
            category=source.category,
            reason=source.reason,
            rule_names=rule_names,
            suspect=any(r.suspect for r in violations),
            actions=forced_actions,
        )

    actions = list(config.actions)
    if config.punish_enable and mute_seconds_for(strike_count, config) > 0:
        if ActionKind.MUTE not in actions:
            actions.append(ActionKind.MUTE)

    return Decision(
        violated=True,
        severity=source.severity,
        category=source.category,
        reason=source.reason,
        actions=tuple(actions),
        rule_names=rule_names,
        suspect=any(r.suspect for r in violations),
    )
