"""超时预算的**单一推导处** —— 「外层必须 ≥ 内层」只在这里实现一次。

为什么必须集中在一处（这是真事故换来的）
----------------------------------------
2026-10-03 一天之内，**同一个坑踩了三次**，每次的表象都不一样：

===========  ==========================  ==========================
第几次        外层（写死/推导）            内层（随配置走）
===========  ==========================  ==========================
①（v0.23.2）  ``JudgeStage._rule_timeout``  ``advanced.judge_timeout_seconds``
             **8 秒**                      默认 **12 秒**、面板可到 120
②（v0.23.3）  ``StagePipeline.stage_timeout``  规则预算 12×2+5 = **29 秒**
             **10 秒**
③（本模块）    ``ActStage.action_timeout``   连带撤回 N 条 × api_timeout
             **10 秒**                     默认 5×10 = **50 秒**
④（v0.45.4）  同②，但内层从"1 个模型"变成  ``judge_fallback_providers`` 配的
             **一条降级链**（v0.44.0）       **N 个候选**，每个 12×2 秒
             **29 秒**                    默认 1+5 = 6 个候选 ⇒ **144 秒**
===========  ==========================  ==========================

三次的现象**完全一样**：功能"看起来没反应"。
三次的根因也完全一样：**外层比内层紧，外层先到，内层永远等不到自己那一步。**

第一次的教训是"把外层放宽"，第二次是"让阶段能申报"，第三次才明白：
**问题不在于哪一层写错了值，而在于"每层各自推导"这件事本身。**
三处代码、三份推导、三个地方都可能写出比内层更紧的数 —— 而且它们之间
**没有互相校验**。所以这里把它们收成一处：

* 内层超时从**配置**读（``advanced.*``）；
* 外层预算**由内层的往返次数推出来**，不是写死的常数；
* 每一层都调用本模块，于是"外松内紧"是**结构上成立**的，而不是靠人记得。

### ④ 是本模块自己没跟上（2026-10-06 用户第一问查出来的）

v0.44.0 给判定层加了**多模型降级链**（配 N 个模型，前一个超时就用下一个），
但"单条规则兜底"仍按**一个模型**推导（``12×2+5 = 29 秒``）。
而链要跑完需要 ``N × 24`` 秒 —— 生产群实际配了 **1+5 = 6 个候选（144 秒）**，
于是：

* 第 1 个候选跑完 24 秒 ⇒ 只剩 5 秒；
* 第 2 个候选跑到 5 秒被**外层掐断**；
* 第 3–6 个候选**永远不会被调用**。

**用户以为配了 6 层保险，实际只有效 1 层**，而且外层掐断时整条规则被记为
"规则超时"（而非"未判定"），连降级链的"全部失败"告警都不会发。
⇒ 修法：外层预算**乘上候选数**（``judge_chain_budget``）。
**"往返次数要数出来，不能估"** —— 这条纪律从 ③ 延续到这里。

再加任何超时，请先读本模块的 :func:`describe_layers`，并补一个契约测试。

配置读不到时的方向
------------------
**一律退回偏紧的旧值，绝不退回偏松的值。** 理由：读配置失败时如果放开超时，
一条卡住的平台调用会把整条消息处理线拖住（而消息处理线是共享的）；
退回偏紧最多让这一次动作被记为超时而丢弃 —— 那至少是**可见**的。
「宁可少做一次，不可拖死全局」，且必须留痕（各调用方自己记 ``note_skip``）。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

from . import review_defaults as defaults
from . import keys
#: 退避阶梯与断网预算的**唯一实现**在 core（2026-10-18 从 infra 搬回）。
#: 领域层不许反向依赖 infra —— 见 _phash_lab/static_check.py 的层依赖判据。
from .llm_retry_policy import backoff_ladder, network_deadline_seconds
from .models import ActionKind

#: 外层给内层留的**余量**（秒）：建连接、鉴权、序列化、日志、重试之间的间隔。
#: 为什么是 5 秒：实测一次 DeepSeek 直连判定（含建连）**3.27 秒**，
#: 其中网络往返占大头；5 秒足以覆盖"超时那一刻的连接收尾"。
MARGIN_SECONDS = 5.0

#: ⚠️ 旧常量 ``LLM_RETRIES = 2.0`` 已删除（2026-10-17）。
#:
#: 它原本的意思是"LLM 端口失败会重试一次 ⇒ 内层超时要 ×2"。现在重试已经不是
#: "固定 2 次"：断网 / 超时会**在同一个候选上**按退避阶梯重试，直到用完
#: ``advanced.judge_network_deadline_seconds``（推导见 :func:`judge_call_budget`）。
#: 再留一个"×2"的常数只会让预算与实际行为脱钩 —— 那正是本模块存在的理由（见 ④）。

#: 平台/媒体/邮件这三类内层超时的默认值（秒）——与内部设置 schema 一致。
DEFAULT_API_TIMEOUT = 10.0
DEFAULT_MAIL_TIMEOUT = 10.0

#: 连带撤回的条数上限默认值 —— 与内部设置 schema 的
#: ``advanced.recall_context_max`` 一致。
DEFAULT_RECALL_CONTEXT_MAX = 5


def _float_setting(
    settings: Any, key: str, default: float, *, minimum: float,
    maximum: float | None = None,
) -> float:
    """读一个 float 配置。**任何异常都退回 default**（见模块说明的方向）。"""
    if settings is None:
        return default
    try:
        return float(
            settings.get_float(key, default, minimum=minimum, maximum=maximum)
        )
    except Exception:
        return default


def _int_setting(
    settings: Any, key: str, default: int, *, minimum: int,
    maximum: int | None = None,
) -> int:
    if settings is None:
        return default
    try:
        return int(settings.get_int(key, default, minimum=minimum, maximum=maximum))
    except Exception:
        return default


def api_timeout(settings: Any) -> float:
    """平台调用超时（``advanced.api_timeout_seconds``）。"""
    return _float_setting(
        settings, keys.ADV_API_TIMEOUT_SECONDS, DEFAULT_API_TIMEOUT,
        minimum=1.0,
    )


def mail_timeout(settings: Any) -> float:
    """SMTP 发送超时（``advanced.notify_smtp_timeout``）。"""
    return _float_setting(
        settings, keys.ADV_NOTIFY_SMTP_TIMEOUT, DEFAULT_MAIL_TIMEOUT,
        minimum=1.0,
    )


def judge_timeout(settings: Any) -> float:
    """**单次**模型调用超时（``advanced.judge_timeout_seconds``）。"""
    return _float_setting(
        settings, keys.ADV_JUDGE_TIMEOUT_SECONDS, defaults.JUDGE_TIMEOUT, minimum=1.0)


def recall_context_max(settings: Any) -> int:
    """连带撤回最多撤几条（``advanced.recall_context_max``）。"""
    return _int_setting(
        settings, keys.ADV_RECALL_CONTEXT_MAX, DEFAULT_RECALL_CONTEXT_MAX,
        minimum=1,
    )


# ---------------------------------------------------------------------------
# 命令层预算
# ---------------------------------------------------------------------------

#: 一条群内命令**最多**会做几次平台往返（用于推导命令层超时）。
#:
#: 取 2 的理由：撤回是 1 次（``recall``，失败不重试）；
#: 禁言/解禁是"每个被 @ 的人 1 次"，但**不按人数乘** ——
#: ``api_timeout`` 是**单次上限**而不是期望耗时（正常一次往返 0.3–1 秒），
#: 按人数乘会得出"禁言 10 人 = 100 秒"这种离谱的预算，反而让
#: "平台卡住"时机器人半天不吭声。2 次往返 + 余量足够覆盖常见用法。
COMMAND_PLATFORM_CALLS = 2.0


def command_budget(settings: Any, *, floor: float = 5.0) -> float:
    """群内命令的兜底超时（``pipeline._run_command`` 用）。

    ⚠️ 为什么需要它（2026-10-06，与模块文档 ④ 同一天发现的**同形问题**）：
    命令层的超时原先写死 **5 秒**（``Pipeline(command_timeout=5.0)``），
    而平台调用超时默认 **10 秒**（``advanced.api_timeout_seconds``，面板可调）。
    ``5 < 10`` ⇒ **命令会在平台调用返回之前被掐断**，用户看到的是
    「命令执行超时，请稍后重试」——而那条撤回/禁言**可能已经生效了**
    （平台请求已经发出去），于是他会再发一次，导致重复操作。

    这是"外层比内层紧"的**第三次**（前两次见模块文档 ①②③④）：
    这次犯在命令层，因为**在此之前没有任何一条群内命令需要调平台** ——
    "命令不碰平台"那条约定让这个预算从来没人踩到。
    本轮新增的「引用撤回 / 禁言」正是第一批要调平台的命令。

    ``floor`` 是构造期给定的下限，返回值**不会低于它**（外松内紧）。
    """
    return max(
        float(floor),
        api_timeout(settings) * COMMAND_PLATFORM_CALLS + MARGIN_SECONDS,
    )


# ---------------------------------------------------------------------------
# 判定层预算
# ---------------------------------------------------------------------------


def judge_call_budget(settings: Any) -> float:
    """**一个候选**一次判定最多能花多久 = 单次超时 + 等重试的总预算（时间推导）。

    ⚠️ 它只是"**如果这个候选独占整条消息的网络预算**"的上界 —— 真正的
    网络预算 ``judge_network_deadline_seconds`` 是**整次判定（跨候选）共享**的，
    所以整条链不是 ``N × 本值``（那样会把共享预算重复计 N 次，得出假上界）。
    链的推导见 :func:`judge_chain_budget`。
    """
    return judge_timeout(settings) + retry_wait_budget(settings)


def retry_wait_budget(settings: Any) -> float:
    """一次判定里"等网络回来"最多花多久（**不含**每次调用自身的 ``timeout``）。

    为什么是 ``max(退避阶梯合计, 网络预算)`` —— 两个上界取大者才**不会低估**：

    * 重试循环的判据是"``已用时间 + 下一档等待 >= 预算`` 就停"，且**末档会重复使用**
      （见 ``infra/llm._chat_ex``），所以真正决定等待长度的是
      ``advanced.judge_network_deadline_seconds``；
    * 当用户把阶梯配得比预算还长时，睡下去的那几轮也不能不算 —— 取 ``max`` 两者都覆盖。

    ⚠️ 本函数**不自己解析字符串**：退避阶梯全项目只有一处实现
    （:func:`core.llm_retry_policy.backoff_ladder`）。
    另写一份解析必然漂移 —— 表现是"重试按 A 跑、预算按 B 算"，外层照样会掐断。
    """
    ladder = backoff_ladder(settings)
    return max(sum(ladder), network_deadline_seconds(settings))


#: 降级链里**最多**认几个候选。用于预算推导的上限钳制 ——
#: 面板对 ``judge_fallback_providers`` 的条数没有硬上限，若有人填了 50 个，
#: 外层预算会推到 50×24+5 = 1205 秒（20 分钟），把消息处理线拖住。
#: 取 10：远超"按价格排序的几档"，同时让最坏预算有界（10×24+5 = 245 秒）。
MAX_CHAIN_CANDIDATES = 10


def judge_chain_budget(settings: Any, candidates: int = 1) -> float:
    """整条**降级链**最坏能花多久 = **网络预算（只花一次）** + 候选数 × 单次超时。

    为什么"网络预算只花一次"（2026-10-17 独立验证的反证）：
    ``judge_network_deadline_seconds`` 是**整次判定共享**的 —— 断网时换候选毫无意义，
    把预算乘上候选数只会把"等 7 分钟才告警"推迟 N 倍。运行时由
    ``infra.llm_outage.message_elapsed`` 跨候选记账，所以这里也只能算一次。
    每个候选仍然至少要跑一次调用（≤ ``judge_timeout``），故乘数是候选数。

    ``max(..., judge_call_budget)`` 只兜一个边界：用户把退避阶梯配得比网络预算
    还长时，单候选的上界（①+Σ阶梯）会更大，链预算不能反而小于单候选。

    ⚠️ **候选数是数出来的**（``judge_provider_id`` + ``judge_fallback_providers``
    的条数），不是估的 —— 与 ③「连带撤回的往返次数是数出来的」同一条纪律。
    """
    count = max(1, min(int(candidates or 1), MAX_CHAIN_CANDIDATES))
    return max(
        network_deadline_seconds(settings) + count * judge_timeout(settings),
        judge_call_budget(settings),
    )


def relay_total_timeout(settings: Any) -> float | None:
    """中转站模式的总预算。未启用时返回 None，保持旧预算推导不变。"""
    if settings is None:
        return None
    try:
        if not settings.get_bool(keys.LLM_RELAY_ENABLED, False):
            return None
        value = float(settings.get_float(
            keys.ADV_RELAY_TOTAL_TIMEOUT_SECONDS, 30.0))
    except Exception:
        return None
    return max(5.0, min(120.0, value))


def judge_rule_budget(settings: Any, *, floor: float,
                      candidates: int = 1) -> float:
    """``JudgeStage`` 里**单条规则**的兜底超时。

    ``floor`` 是构造期给定的下限（``JudgeStage(rule_timeout=…)``）。
    返回值 = ``max(floor, 整条降级链的最坏耗时 + 余量)`` ——
    **外层绝不允许比内层紧**（这是本模块存在的全部理由）。

    ⚠️ ``candidates`` 必须传**实际配置的候选数**（含首选）。
    默认 1 只是"没配降级链"时的正确值；配了链却漏传，就等于回到模块文档 ④ 那个缺陷
    （外层 29 秒掐断 6 个候选的链）。调用方见
    ``core.stages_builtin.JudgeStage._timeout_for``。
    """
    relay_budget = relay_total_timeout(settings)
    if relay_budget is not None:
        return max(float(floor), relay_budget + MARGIN_SECONDS)
    return max(
        float(floor),
        judge_chain_budget(settings, candidates) + MARGIN_SECONDS,
    )


# ---------------------------------------------------------------------------
# 处置层预算
# ---------------------------------------------------------------------------


def action_round_trips(settings: Any) -> Mapping[ActionKind, float]:
    """每个动作**一次执行**最多能用多久（秒）= 往返次数 × 单次往返超时。

    往返次数是**数出来的**，不是估的：

    * ``WARN`` / ``MUTE`` —— 各一次平台调用；
    * ``RECALL`` —— **两次动作都会跑**：单条撤回 1 次 + 连带撤回最多 N 次
      （N = ``advanced.recall_context_max``）。它们同属 ``ActionKind.RECALL``，
      所以预算必须合在一起算，否则连带撤回必然被外层掐断；
    * ``NOTIFY`` —— 一次 SMTP 发送（超时是 ``advanced.notify_smtp_timeout``，
      与平台调用不是同一个旋钮）。
    """
    api = api_timeout(settings)
    return {
        ActionKind.RECALL: api * (1.0 + float(recall_context_max(settings))),
        ActionKind.WARN: api,
        ActionKind.MUTE: api,
        ActionKind.NOTIFY: mail_timeout(settings),
    }


def action_budget(settings: Any, kind: ActionKind, *, floor: float) -> float:
    """**单个动作**的兜底超时。"""
    if not isinstance(kind, ActionKind):
        return float(floor)
    cost = action_round_trips(settings).get(kind)
    if cost is None:
        return float(floor)
    return max(float(floor), cost + MARGIN_SECONDS)


def act_stage_budget(
    settings: Any, kinds: Iterable[ActionKind], *, floor: float
) -> float:
    """``ActStage`` 整段的兜底超时 = 各动作预算之和 + 余量。

    动作是**串行**执行的（``ActStage.run`` 的循环），所以是**相加**而不是取最大。
    未选中的动作不花时间，调用方应只把"真的会执行"的种类传进来。
    """
    budgets = action_round_trips(settings)
    total = 0.0
    seen = False
    for kind in kinds:
        cost = budgets.get(kind)
        if cost is None:
            continue
        seen = True
        total += cost
    if not seen:
        return float(floor)
    return max(float(floor), total + MARGIN_SECONDS)


def accumulated_actions_budget(
    settings: Any, kinds: Iterable[ActionKind], *, floor: float
) -> float:
    """**逐个动作各自的兜底之和** + 一次阶段余量。

    它存在的唯一理由：让"**动作卡住**"表现为**一条动作失败结果**，
    而不是**整段阶段被外层掐断**。

    与外层 :func:`act_stage_budget` 的区别（两者都要外松内紧）
    ---------------------------------------------------------
    ``act_stage_budget`` 把各动作的**成本**相加后**只加一次** ``MARGIN_SECONDS``；
    而每个动作自己那条兜底是 ``cost_k + MARGIN_SECONDS``（见 :func:`action_budget`）。
    于是 ``act_stage_budget`` 会比"内层各自兜底之和"**少 (n-1) 个余量** ——
    动作数一多，外层就会先到：

    * 对 ``ActStage``：外层先到 ⇒ 整段结果被丢弃，**后面的动作一条都不执行**
      （并且看不到任何"动作级失败"，日志里只有 ``stage:act:timeout``）；
    * 对 ``PreemptStage``（抢先）更狠：阶段被掐断 ⇒ 它写进 ``materials`` 的
      "已执行过哪些动作"也一并丢失 ⇒ ``ActStage`` 会**再执行一遍**
      （重复撤回 / 重复禁言，正是 ``core/mute_guard.py`` 要防的那件事）。

    ⚠️ 所以：**任何"先算一份可执行动作集合、再逐个跑"的阶段，都该用本函数**，
    而不是 :func:`act_stage_budget`。

    没有任何动作要跑时退回 ``floor``（收口不放松，与 :func:`act_stage_budget` 一致）。
    """
    total = 0.0
    seen = False
    for kind in kinds:
        if not isinstance(kind, ActionKind):
            continue
        seen = True
        total += action_budget(settings, kind, floor=floor)
    if not seen:
        return float(floor)
    return max(float(floor), total + MARGIN_SECONDS)


def planned_actions(context: Any) -> set[ActionKind]:
    """本次**真的会执行**的动作种类。

    未选中的动作不花时间，也不该占预算 —— 否则"只勾了通知"的群
    会被按"撤回 + 禁言 + 通知"来算，白白放宽八倍。

    自检模式与"不该处置"的消息一律返回空集合：它们不会执行任何动作。
    """
    if getattr(context, "selftest", False) or not getattr(
        context, "should_act", False
    ):
        return set()
    decision = getattr(context, "decision", None)
    if decision is None:
        return set()
    try:
        return set(decision.actions)
    except Exception:
        return set()


def judge_candidates(policy: Any) -> int:
    """本次要试几个模型 = 首选 1 个 + ``judge_fallback_providers`` 的条数。

    **必须与真正发给端口的候选链同源**：实际候选链由
    ``core.rules.llm_compose.fallbacks_of`` 决定（它还负责"带图时不降级"
    那条裁剪）。这里刻意**数用户配的原文**（``configured_chain``）——
    预算是"允许的最长等待"，取**上界**是安全的（宽松只是允许，不是强等）；
    取小了才会掐断链路（模块文档 ④）。

    取不到策略 / 没配（老配置）时返回 1 —— 与改造前**完全一致**。
    """
    if policy is None:
        return 1
    try:
        from .rules.llm_compose import configured_chain

        return 1 + len(configured_chain(policy))
    except Exception:
        # 解析失败**按最保守处理**：不放大预算（回到改造前的行为），
        # 绝不因为"读配置出错"而把外层预算放大到不可控。
        return 1


# ---------------------------------------------------------------------------
# 自检与文档
# ---------------------------------------------------------------------------


def describe_layers(settings: Any, *, candidates: int = 1) -> list[tuple[str, str, float]]:
    """把当前的超时分层打印给人看：``(层名, 位置, 秒数)``，**由内到外**。

    用途有两个：

    1. 面板/日志里如实展示"这套配置下各层各允许多久" ——
       用户改了 ``judge_timeout_seconds`` 或加长了降级链之后能立刻看到联动；
    2. 契约测试用它断言**单调不减**（外层 ≥ 内层），
       以后谁再加一层写死了紧的数，会当场变红。

    ⚠️ ``candidates`` 要传**实际候选数**：本表是用户判断"我这条链要花多久"的
    唯一依据，少乘 N 就会重演模块文档 ④（表上写 29 秒、实际要 144 秒）。

    ⚠️ 第 ⑦ / ⑧ 层必须与**实现里真正用的推导**同一个函数 —— 这是同一个坑的
    第五次：`ActStage.timeout_budget` 已改用 :func:`accumulated_actions_budget`
    （逐个动作各自留余量），本表若还印 ``act_stage_budget``（只留一次余量），
    就会出现"**表上写 95 秒、实际 110 秒**"—— 用户按表判断就会误以为
    "动作多的时候外层也够"，正是模块文档 ④ 记的那种不一致。
    """
    rule = judge_rule_budget(settings, floor=8.0, candidates=candidates)
    count = max(1, min(int(candidates or 1), MAX_CHAIN_CANDIDATES))
    act_kinds = (ActionKind.WARN, ActionKind.RECALL, ActionKind.MUTE, ActionKind.NOTIFY)
    return [
        ("① 单次模型调用", keys.ADV_JUDGE_TIMEOUT_SECONDS, judge_timeout(settings)),
        ("② 单次平台调用", keys.ADV_API_TIMEOUT_SECONDS, api_timeout(settings)),
        ("③ 单次邮件发送", keys.ADV_NOTIFY_SMTP_TIMEOUT, mail_timeout(settings)),
        ("④ 一个候选（含断网重试：单次超时 + 退避阶梯合计）",
         "推导：① + max(Σ退避, 网络预算)", judge_call_budget(settings)),
        ("⑤ 整条降级链（最坏）", f"推导：网络预算 + {count} × ①",
         judge_chain_budget(settings, candidates)),
        ("⑥ 单条规则兜底", "JudgeStage._timeout_for", rule),
        ("⑦ 单个动作兜底（撤回通道）", "ActStage._budget_for_action",
         action_budget(settings, ActionKind.RECALL, floor=10.0)),
        ("⑧ 处置阶段兜底（4 个动作）", "ActStage.timeout_budget",
         accumulated_actions_budget(settings, act_kinds, floor=10.0)),
        ("⑨ 抢先阶段兜底（撤回+禁言）", "PreemptStage.timeout_budget",
         accumulated_actions_budget(
             settings, (ActionKind.RECALL, ActionKind.MUTE), floor=10.0
         )),
    ]


__all__ = [
    "DEFAULT_API_TIMEOUT",
    "DEFAULT_MAIL_TIMEOUT",
    "DEFAULT_RECALL_CONTEXT_MAX",
    "MARGIN_SECONDS",
    "MAX_CHAIN_CANDIDATES",
    "COMMAND_PLATFORM_CALLS",
    "accumulated_actions_budget",
    "act_stage_budget",
    "action_budget",
    "action_round_trips",
    "api_timeout",
    "command_budget",
    "describe_layers",
    "judge_call_budget",
    "judge_candidates",
    "judge_chain_budget",
    "judge_rule_budget",
    "relay_total_timeout",
    "judge_timeout",
    "mail_timeout",
    "planned_actions",
    "recall_context_max",
    "retry_wait_budget",
]
