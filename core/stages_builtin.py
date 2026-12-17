"""内置阶段的**实现**。

按主题拆分说明（本文件是从 ``core/stages.py`` 拆出来的）
----------------------------------------------------------
``core/stages.py`` 保留**框架**（``Stage`` 协议 / ``StageResult`` / ``StagePipeline`` /
超时与异常隔离），本文件放**具体阶段的实现**。

拆分的触发点是主干行数预算：``core/stages.py`` 涨到 586 行、超出 540 的预算。
按项目规矩，**逻辑膨胀要拆分，而不是抬预算**（抬预算只留给数据结构类模块，
且必须在 ``BUDGET_RAISES`` 里记账）。

拆分边界刻意按"框架 vs 实现"划，而不是按阶段一个个拆成文件 ——
六个阶段彼此相似、共用同一套工具函数，拆散了反而更难读。
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from typing import Any, Callable, Mapping, Sequence

from . import keys
from .actions.base import Action, ActionContext
from .collect import (
    KNOWN_MESSAGE_TYPES,
    attachment_kinds,
    compose_audit_text_ex,
    non_text_attachments,
)
from .context import (
    MATERIAL_AUDIT_INCOMPLETE,
    MATERIAL_RAW_PAYLOAD,
    MATERIAL_RAW_RENDERED,
    MATERIAL_WL_PREEMPT,
    ReviewContext,
)
from .ducktype import is_action_result, is_rule_result
from .decision import (
    DISPOSITION_KINDS,
    MATERIAL_IMG_HITS,
    DecisionConfig,
    decide,
    mute_seconds_for_decision,
    table_hits,
    disposition_short_circuit,
    wordlist_summary,
)
from .mute_guard import MuteGuard, WINDOW_SECONDS
from .log import get_logger
#: 原因码 / 失败集合的**唯一出处**是 core（2026-10-18 从 infra 搬回）：
#: 领域层不许反向依赖 infra —— 见 _phash_lab/static_check.py 的层依赖判据。
from .llm_reasons import (
    FAILURE_REASONS,
    REASON_ERROR,
    REASON_NETWORK_DOWN,
    REASON_TIMEOUT,
)
from .rule_names import RULE_LLM
from .models import (
    CODE_FAILED,
    CODE_TIMEOUT,
    ActionKind,
    ActionResult,
    RuleContext,
    RuleResult,
    Verdict,
)
from .stages_context import CONTEXT_ENTRIES_KEY
from .registry import RuleRegistry
from . import stage_budgets
from .stages import Stage, StageOutcome, StageResult, exc_note

_log = get_logger()

#: 默认阶段顺序（契约测试会断言它不被悄悄改动）。
DEFAULT_STAGE_ORDER: tuple[str, ...] = (
    "collect",
    "judge",
    "decide",
    "act",
    "record",
)


# ---------------------------------------------------------------------------
# 采集
# ---------------------------------------------------------------------------


class CollectStage:
    """采集阶段 —— 把消息榨成"可判定的完整文本"。

    依据一手文档，一条消息的内容可能分散在五个地方：

    * ``content``（正文，**卡片消息的文本化摘要也在这里**）；
    * ``ark_data``（结构化卡片的字段）；
    * ``msg_elements``（引用 / 聊天记录 / 并行消息的嵌套文本）；
    * ``attachments``（图片 / 语音 / 视频 / 文件，其中**语音自带 ASR 转写**）；
    * 以及可能的上下文（由 :class:`ContextCollectStage` 补充）。

    本阶段把它们合成 ``materials["audit_text"]``，供所有规则统一消费。
    **规则不直接读 ``envelope.text``** —— 否则卡片、引用、语音转写会永远进不了判定。
    """

    name = "collect"
    enabled_path = None

    async def run(self, context: ReviewContext) -> StageResult:
        envelope = context.envelope
        policy = context.policy
        notes: list[str] = []

        audit_text, incomplete = compose_audit_text_ex(
            envelope,
            include_card=policy.review_card,
            max_len=policy.collect_max_audit_chars,
        )
        materials: dict[str, Any] = {
            "text": envelope.text,
            "audit_text": audit_text,
            # 结构化信号：这条消息有没有被**完整**送审。空元组 = 完整。
            # 消费者（未完整送审通知功能）据此提醒管理员 —— 不是告诉模型。
            MATERIAL_AUDIT_INCOMPLETE: incomplete,
        }

        # 没读全时必须留痕（本项目：跳过/降级必须留痕）。
        # 原因码可读、可计数，邮件与面板都引用同一套码。
        for reason in incomplete:
            notes.append(f"collect:audit_incomplete:{reason}")

        # 未知的 message_type：**不判合规也不判违规**，但必须留痕。
        # 静默忽略会让"平台上了新消息类型，审核因此失效"变成一个查不出来的问题。
        if envelope.message_type not in KNOWN_MESSAGE_TYPES:
            notes.append(f"collect:unknown_message_type:{envelope.message_type}")

        kinds = attachment_kinds(envelope.attachments)
        if kinds:
            materials["attachment_kinds"] = tuple(k.value for k in kinds)
            pending = non_text_attachments(envelope.attachments)
            if pending:
                # 图片/视频本身还没被审 —— 记录待办，等图片审查链落地后由它接手
                notes.append(f"collect:pending_media:{len(pending)}")

        if envelope.card is not None and not policy.review_card:
            notes.append("collect:card_skipped")

        updated = context.evolve(materials=materials)
        for note in notes:
            updated = updated.note(note)
        return StageResult.cont(updated)


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------


#: 哪些规则属于「**模型规则**」—— 即会真的调用大模型、因而**可以被短路跳过**的那一类。
#:
#: 为什么按规则名白名单而不是"猜"：短路是**省钱与提速**的手段，一旦判错就会
#: 让"本该跑模型的消息没跑"（那是静默失效，比多花钱严重得多）。
#: 名字在这里是**具名常量**（`core/rule_names.RULE_LLM`），改名必须同步这里。
MODEL_RULE_NAMES: frozenset[str] = frozenset({RULE_LLM})


def _is_model_rule(rule: Any) -> bool:
    return str(getattr(rule, "name", "")) in MODEL_RULE_NAMES


def _fmt_seconds(value: Any) -> str:
    """把秒数写成**证据文案**里的形态：整数不带小数点，其余用紧凑浮点。

    为什么需要它（2026-10-13）：冷却窗口不再恒为 30 秒（见
    ``core/mute_guard.effective_window``），文案里的秒数必须**与判据同源** ——
    ``int(1.0)`` 写成 "1"、``int(0.5)`` 会写成 "0"（假话）。这里
    ``0.5 -> "0.5"``、``30.0 -> "30"``，两种都不说谎。
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(WINDOW_SECONDS)
    return str(int(number)) if number.is_integer() else f"{number:g}"


class JudgeStage:
    """判定阶段 —— 跑规则集合。

    规则通过注册表注入，每条规则独立超时、独立兜底。本阶段只负责
    "把规则跑完并收集结论"，并对**每条规则**的失败留痕。
    """

    name = "judge"
    enabled_path = None

    def __init__(
        self,
        registry: RuleRegistry,
        *,
        rule_extra: Mapping[str, Any] | None = None,
        rule_timeout: float = 8.0,
    ) -> None:
        self._registry = registry
        self._rule_extra: dict[str, Any] = dict(rule_extra or {})
        self._rule_timeout = max(0.1, float(rule_timeout))

    def _timeout_for(self, context: ReviewContext) -> float:
        """单条规则的外层兜底超时 —— **必须宽松于规则自己的超时**。

        ⚠️ 真机事故之一（用户报「违规链接没被处理」，2026-10-03）：外层写死 8 秒，
        而语义判定规则自己的超时是 ``advanced.judge_timeout_seconds``
        （默认 12 秒、**面板上可调**）。``8 < 12`` → **外层永远先到**：

        * 语义判定每次都被记成「规则超时」；
        * 面板上那个"单次模型调用超时"**改了完全没用**（被外层压住）——
          这比"超时"本身更糟：用户以为自己调过、实际那个旋钮没接线；
        * 链接只能靠模型判（没有专门规则）→ 全部失守；
        而关键词 / 词表不依赖模型，所以现象看起来是"**部分功能是好的**"。

        ⚠️ **第二次同形事故（2026-10-06，用户第一问查出来的）**：v0.44.0 给判定层
        加了**多模型降级链**，但这里仍按"一个模型"推导（29 秒），而链要跑完需要
        ``候选数 × 24`` 秒。生产群配了 **1+5 = 6 个候选（144 秒）** ⇒
        第 2 个候选跑 5 秒就被掐断、第 3–6 个**永远不会被调用**。
        **用户以为配了 6 层保险，实际只有效 1 层。**
        ⇒ 预算必须**乘上候选数**（``stage_budgets.judge_candidates``）。

        推导不在本文件里 —— 统一收在 :mod:`core.stage_budgets`
        （同一个坑踩了四次之后才明白：问题不在哪一层写错了值，
        而在"每层各自推导"这件事本身）。
        """
        policy = getattr(context, "policy", None)
        return stage_budgets.judge_rule_budget(
            getattr(context, "settings", None),
            floor=self._rule_timeout,
            #: 候选数从**群策略**取（降级链是分群可配的）——
            #: 取不到就回落到 1，行为与改造前一致。
            candidates=stage_budgets.judge_candidates(policy),
        )

    def timeout_budget(self, context: ReviewContext) -> float:
        """向 :class:`core.stages.StagePipeline` **申报**本阶段需要的上限。

        没有这个申报，阶段流水线会用它自己的默认值（10 秒）来兜底 ——
        而本阶段内部的规则预算随配置可到 29 秒，于是判定结果会被整段丢掉。
        两层限制必须**外松内紧**，这是同一个坑的第二次（第一次是 8 秒 vs 12 秒）。
        """
        return self._timeout_for(context)

    async def run(self, context: ReviewContext) -> StageResult:
        extra = dict(self._rule_extra)
        # **运行期注入优先**：把本次运行的端口（services）合并进来，
        # 这样宿主与测试可以在装配之后替换端口，不需要为了换个假实现
        # 重跑整个装配流程。
        runtime = getattr(context, "extra", None)
        if isinstance(runtime, Mapping):
            extra.update(runtime)

        rule_ctx = RuleContext(
            settings=context.settings,
            # 群配置管辖的字段（提示词 / 判定模型）只能从策略快照拿
            policy=context.policy,
            now=context.now,
            group_strike_count=max(0, context.strike_count - 1),
            extra=extra,
            # 把采集产出的材料（送审文本 / 上下文）交给规则。
            # 规则通过 core.rules.base.audit_text_of 统一读取。
            materials=dict(context.materials),
        )
        try:
            rules = self._registry.select(context.policy)
        except Exception as exc:
            #: 同样带原文（截断）：选不出规则 = **整批规则一条都没跑**，
            #: 只留一个类型名等于把排障推回给"猜"。
            return StageResult.cont(
                context.note(
                    "judge:registry_select_failed:"
                    f"{exc_note(exc, settings=getattr(context, 'settings', None))}"
                )
            )

        results: list[RuleResult] = []
        #: ★ **① 命中即短路**（规格 §3.5 / §12.3）：把**模型规则放到最后跑**，
        #: 本地规则一跑完就检查"是否已经有处置依据、且没人要求从严" ——
        #: 满足就**跳过模型调用**（省时间 + 省钱），并把跳过写成**可见**的结果。
        #:
        #: ⚠️ 三条不许含糊：
        #: * 短路的是**模型调用**，不是处置 —— 撤回/禁言/通知照常执行；
        #: * 跳过**必须可见**：为每个被跳过的规则产出一条 `undecided`（说明原因）
        #:   ＋一条 note（`judge:llm_skipped:wordlist`），否则"省了没有"无法验证、
        #:   也无法发现"短路条件写宽了 ⇒ 该审的没审"；
        #: * **演练模式不短路**：演练要看全貌，跳过模型会让预演结果不完整。
        model_rules = tuple(r for r in rules if _is_model_rule(r))
        local_rules = tuple(r for r in rules if not _is_model_rule(r))
        for rule in local_rules:
            results.append(await self._run_rule(rule, context, rule_ctx))

        skip_reason = ""
        #: ★ v0.68.2：**图片黑名单命中也算"已有处置依据"**。
        #:
        #: 真机事故（2026-10-23）：用户发一张**已拉黑**的 48MP 手机原图，感知指纹
        #: 命中、判定已经是"违规"，但短路判据**只认词表**（`wl_hits`），于是照常调用
        #: 模型 —— 而送审的是 4.63 MiB 原图 base64（16MP 上限让它没法被缩放），
        #: 8 次 12s 超时 + 退避 = **131 秒**才撤回。用户原话：
        #: 「已经拉黑的图片算了感知指纹就不该送大模型啊」。
        #:
        #: ⚠️ 必须**在这里**收集：下面那次 `MATERIAL_IMG_HITS` 的写入在模型**之后**，
        #: 那时再判断已经晚了（模型已经等完了）。两处共用同一个变量，避免"判据一份、
        #: 落库另一份"的漂移。
        image_hits = tuple(
            item
            for result in results
            for item in (getattr(result, "hit_lists", ()) or ())
        )
        if model_rules:
            if context.policy.dry_run:
                skip_reason = ""      # 演练：照常跑完
            elif (not context.policy.notify_only
                  and _ocr_recall_hit(context.materials.get("wl_hits") or ())):
                #: ★ v0.71.0：OCR 命中且**实际会撤回** → 不再调用模型。
                #: 用户定案（2026-11-04）：消息已撤回就不管了；撤回失败也只写失败，
                #: 不补送模型。演练/只上报模式下没有实际撤回，仍按原流程送审。
                skip_reason = "ocr_recall"
            elif disposition_short_circuit(_short_circuit_hits(context)):
                skip_reason = "wordlist"
            elif disposition_short_circuit(image_hits):
                #: 与词表**同一口径**：只有勾了撤回/禁言/警告的图片表才算处置依据；
                #: 只勾「通知」的图片表仍然要送模型（它本来就是个信号表）。
                skip_reason = "image"
        if skip_reason:
            for rule in model_rules:
                name = str(getattr(rule, "name", "unknown"))
                results.append(
                    RuleResult.undecided(
                        name,
                        #: ⚠️ ``reason`` 是**关键字专用**参数（``RuleResult.undecided``
                        #: 的签名是 ``(cls, rule, *, reason="", elapsed_ms=0)``）。
                        #: 2026-10-13 真机事故：这里曾按位置传参 ⇒ **TypeError** ⇒
                        #: 阶段框架捕获 ⇒ 整段 ``rule_results`` 被丢弃 ⇒ ``decide``
                        #: 判成"不违规"、``act`` 无事可做。表象是"命中处置型词表后，
                        #: 除了抢先的撤回/禁言，别的后果（群内通知/通知管理员）
                        #: 全都不发生"，而日志只留下一句 ``stage:judge:error:TypeError``。
                        reason=f"跳过：命中本地规则已给出处置依据（short_circuit:{skip_reason}）",
                    )
                )
        else:
            for rule in model_rules:
                results.append(await self._run_rule(rule, context, rule_ctx))

        #: ★ 把规则层收集的**调用留痕**搬进 materials（阶段间传递的既有通道）。
        #: 落库在 features 层的 `judge_trace` 阶段做 —— core 不许碰 IO。
        materials = dict(context.materials)
        calls = rule_ctx.extra.get("llm_calls") if isinstance(rule_ctx.extra, dict) else None
        if calls:
            materials["llm_calls"] = tuple(calls)
        #: ★ v0.68.0：图片黑名单命中**按表**收进 materials（与 ``wl_hits`` 同形状）。
        #: 与 ``wl_hits`` 一样**无条件写**（空元组也是一条结论）：
        #: 只有无条件写，"没有命中图片表"与"图片规则根本没接上"在决策层
        #: 才分得开。来源是规则结论上的 ``hit_lists`` —— 那是规则层唯一出口。
        #: ⚠️ v0.68.2：**复用上面短路判据用的那份** ``image_hits``，不再算第二遍。
        #: 两处各算一遍 = 同一件事有两个来源，改一处漏一处就是静默不一致。
        #: （``hit_lists`` 只有图片规则会填，而它是本地规则 ⇒ 在模型之前就已就绪。）
        materials[MATERIAL_IMG_HITS] = image_hits
        updated = context.evolve(rule_results=tuple(results), materials=materials)
        if skip_reason:
            updated = updated.note(f"judge:llm_skipped:{skip_reason}")
        return StageResult.cont(updated)

    async def _run_rule(
        self, rule: Any, context: ReviewContext, rule_ctx: RuleContext
    ) -> RuleResult:
        name = str(getattr(rule, "name", "unknown"))
        started = time.monotonic()
        # 外层兜底超时随规则自己的超时走 —— 见 _timeout_for 的真机事故说明。
        budget = self._timeout_for(context)
        try:
            outcome = rule.evaluate(context.envelope, rule_ctx)
            if asyncio.iscoroutine(outcome) or isinstance(outcome, asyncio.Future):
                outcome = await asyncio.wait_for(outcome, timeout=budget)
            else:
                outcome = await asyncio.wait_for(
                    asyncio.sleep(0, result=outcome), timeout=budget
                )
        except asyncio.TimeoutError:
            return RuleResult.undecided(name, reason="规则超时")
        except Exception as exc:
            #: ⚠️ 同样要带**原文（截断）**：只给 ``TypeError`` 时，"这条规则整条没判"
            #: 事后查不出为什么（与 ``core.stages.exc_note`` 同一条纪律 ——
            #: 2026-10-13 真机事故就是因为只有类型名，被迫离线复现才定位）。
            return RuleResult.undecided(
                name,
                reason=(
                    f"规则异常："
                    f"{exc_note(exc, settings=getattr(context, 'settings', None))}"
                ),
            )

        if not is_rule_result(outcome):
            return RuleResult.undecided(name, reason="规则返回类型非法")
        elapsed = int(max(0.0, (time.monotonic() - started) * 1000))
        return replace(outcome, elapsed_ms=elapsed)


# ---------------------------------------------------------------------------
# 决策与处置
# ---------------------------------------------------------------------------


class DecideStage:
    """决策阶段 —— 把多条规则结论汇总成一个可执行的决定。

    纯计算，不碰外部世界，因此**没有超时风险**。
    """

    name = "decide"
    enabled_path = None

    def __init__(self, config: DecisionConfig | None = None) -> None:
        self._config = config

    async def run(self, context: ReviewContext) -> StageResult:
        config = self._config or decision_config_from_policy(context)
        #: 命中"表"的汇总材料 —— 词表（匹配阶段产出，规格 §13.1）
        #: ＋ 图片黑名单（v0.68.0，``ImageBlacklistRule`` 产出）。
        #: ★ 一定要**无条件传**（两个键在任何路径上都会被写成空元组），
        #: 这样"没有命中"与"还没接上"两种情况不会被混为一谈。
        #: ★ 必须走 :func:`table_hits` 合并：只读 ``wl_hits`` 会让
        #: "图片表勾了撤回/禁言"整条不生效（配了却没有后果）。
        hits = table_hits(context.materials)
        decision = decide(
            context.rule_results,
            config=config,
            strike_count=context.strike_count,
            wordlist_hits=hits,
        )
        updated = context.evolve(decision=decision)
        #: ★ 「只上报」把**强制词表**的动作集收窄成了"只能通知" —— 这件事必须**可见**。
        #:
        #: 不给这条诊断的话，用户看到的是「我明明勾了强制执行 + 撤回，怎么只发了一条通知」，
        #: 而**他查不出原因**：记录里没有、邮件里也没有 —— 这就是"配了却不生效"的观感，
        #: 也就是本项目最忌讳的**静默少做**。
        #: （决策本身是纯函数、不能写诊断，所以由本阶段把"收窄发生了"这件事落到 diagnostics。）
        declared = wordlist_summary(hits)
        if bool(declared["force"]) and not config.allow_disposition:
            dropped = [
                kind.value for kind in declared["actions"] if kind in DISPOSITION_KINDS
            ]
            if dropped:
                updated = updated.note(
                    f"decide:narrowed:observe_only:{'+'.join(dropped)}"
                )
        return StageResult.cont(updated)


class ActStage:
    """处置阶段 —— 按决策执行动作，顺序由决策层裁定。

    平台端口与通知端口从**上下文**读取，不从构造函数读取 —— 因为它们
    是每次事件才确定的（见 :attr:`ReviewContext.platform`）。
    """

    name = "act"
    enabled_path = None

    def __init__(
        self,
        actions: Sequence[Action] | Callable[[], Sequence[Action]] = (),
        *,
        action_timeout: float = 10.0,
        store: Any = None,
        mute_guard: Any = None,
    ) -> None:
        # 刻意接受**可调用对象**而不是只接受序列：
        # 功能可以往装配上下文里**继续追加动作**（例如上下文功能加连带撤回），
        # 如果这里在装配时就快照成元组，后追加的动作永远不会被执行 ——
        # 表现为"连带撤回配了但没反应"，而且不报任何错。
        self._actions_source = actions
        self._timeout = max(0.1, float(action_timeout))
        #: 存储端口 —— 只为了**给动作留痕**（撤回成功后写 ``recalled_at``，
        #: 以及记录"动作执行证据"）。刻意与 RecordStage 共用同一个 store 实例：
        #: 两处若各持一个连接，测试里的临时库会分裂成两份、断言变得不可信。
        self._store = store
        #: "证据写不进去"的告警只报**一次**（每条流水线）：刷屏的告警等于没有告警。
        self._evidence_warned = False
        #: 重复禁言防抖（见 core/mute_guard.py）。允许注入：单测要能把窗口设小、
        #: 或者造一个假 guard 来验证"跳过时确实写了证据"。
        self._mute_guard = mute_guard if mute_guard is not None else MuteGuard()

    def actions(self) -> list[Action]:
        """取当前的动作列表（支持运行期追加）。"""
        source = self._actions_source
        if callable(source):
            try:
                source = source()
            except Exception:
                return []
        return list(source or ())

    # -- 超时预算：统一委托给 core.stage_budgets --------------------------
    # ⚠️ 真机事故的第三次（同一类，2026-10-03）：动作级兜底写死 10 秒，而
    # `recall_context` 会**串行**撤回最多 `advanced.recall_context_max` 条
    # （默认 5、面板可到 50），每条都是一个独立平台请求、各自带
    # `advanced.api_timeout_seconds`（默认 10 秒、面板可到 120）。
    # 于是默认配置就需要 5×10=50 秒，而兜底只有 10 秒 → 连带撤回每次被记「动作
    # 超时」：前几条撤掉了、后面几条没撤，日志只写"动作超时" ——
    # **报告的结果与实际不一致**；把 api_timeout 调大（面板可到 120）外层反而更紧。
    # 推导已收进 `core/stage_budgets`（三次事故对照表在那里）。

    def timeout_budget(self, context: ReviewContext) -> float:
        """向 :class:`core.stages.StagePipeline` **申报**本阶段需要的上限。

        依据 = ``Σ（本次要跑的动作各自的往返预算）+ 余量``（动作串行，故相加）。
        没有任何动作要跑时退回 ``action_timeout`` —— 收口不放松。
        """
        return stage_budgets.act_stage_budget(
            getattr(context, "settings", None),
            stage_budgets.planned_actions(context),
            floor=self._timeout,
        )

    def _budget_for_action(self, action: Any, context: ReviewContext) -> float:
        """**单个动作**的兜底超时 —— 同样不得紧于它内部要打的那些调用。"""
        return stage_budgets.action_budget(
            getattr(context, "settings", None),
            getattr(action, "kind", None),
            floor=self._timeout,
        )

    async def run(self, context: ReviewContext) -> StageResult:
        if not context.should_act:
            # 诊断必须**如实**：自检不是"无违规"，而是"自检模式下刻意不处置"。
            # 以前这里会把自检记成 no_violation，于是测试面板上写着
            # "无违规"而模型明明判了违规 —— 那会把人绕进去。
            #: ⚠️ ``selftest`` 与 ``simulate`` **必须各用各的原因串**：
            #: 它们都"不处置"，但来源不同（一个绕过门、一个走真实分发链），
            #: 混成一个串会让面板诊断与事后统计分不清是哪种跳过。
            reason = (
                "selftest"
                if context.selftest
                else (
                    "simulate"
                    if context.simulate
                    else (
                        "dry_run"
                        if context.policy.dry_run
                        else (
                            "observe_only"
                            if context.is_observe_only
                            else "no_violation"
                        )
                    )
                )
            )
            return StageResult.cont(context.note(f"act:skipped:{reason}"))

        decision = context.decision
        assert decision is not None  # should_act 已保证
        config = decision_config_from_policy(context)
        actx = ActionContext(
            envelope=context.envelope,
            decision=decision,
            platform=context.platform,
            notifier=context.notifier,
            settings=context.settings,
            # 按群配置的东西（收件人等）只有策略快照知道，动作必须拿到它
            policy=context.policy,
            dry_run=context.policy.dry_run,
            #: 禁言秒数**只有一个来源**：`mute_seconds_for_decision`。
            #: 它内部把"**词表配的固定时长优先于按次数递增**"钉死 ——
            #: 若这里仍用 `mute_seconds_for`，词表配的时长会被递增档位悄悄顶掉
            #: （配了却不按它来）。
            mute_seconds=mute_seconds_for_decision(
                wordlist_summary(table_hits(context.materials)),
                strike_count=context.strike_count,
                config=config,
            ),
            now=context.now,
            recall_targets=tuple(context.recall_targets),
            # 材料一并下传：告警邮件的**图片附件**要用它（字节已在采集期下载好）。
            materials=dict(context.materials),
            # 存储端口：撤回动作要写"已撤回"留痕（否则「按正文反查」还会命中已撤消息）。
            store=self._store,
        )

        wanted = set(decision.actions)
        #: ★ 抢先（规格 §12.4）已经执行过的动作 —— **逐"动作名"去重，不是逐种类**。
        #: 为什么必须是动作名：连带撤回与单条撤回同属 ActionKind.RECALL，但前者要等
        #: 判定之后才算得出 recall_targets（ContextTargetStage 挂在 judge 之后）。
        #: 按种类去重会把连带撤回一起吞掉 = "配了却不生效"。详见 core/preempt.py。
        preempt = context.materials.get(MATERIAL_WL_PREEMPT) or {}
        done_steps = frozenset(str(s) for s in (preempt.get("steps") or ()) if s)
        done_kinds = frozenset(str(k) for k in (preempt.get("kinds") or ()) if k)
        #: ★ 禁止重复禁言（安全审计阻断项，2026-10-13）：同一成员**上次那次禁言
        #: 还没到期** ⇒ 这一次**不再重复禁言**。
        #: 窗口 = ``min(30 秒, 上次禁言秒数)``（见 ``core/mute_guard.effective_window``）
        #: —— 配 1 秒就在 1 秒后可再禁，配 600 秒才退化成原来的 30 秒。
        #:
        #: ⚠️ 三条边界（见 core/mute_guard.py）：
        #: * **只可能影响到 MUTE**：RECALL 一个都不许少（抑制撤回＝静默少做）；
        #: * **只对"词表自带时长"的强制处置生效**：递增禁言的"再禁一次"是有意义的
        #:   （会升级时长），被吞掉就是"配了递增却不生效"；
        #: * 跳过**必须可见**：写一条证据（ok=False / suppressed_recent）+ note + 日志。
        wl_summary = wordlist_summary(table_hits(context.materials))
        suppressed_mute = False
        if (
            ActionKind.MUTE in wanted
            and bool(wl_summary["force"])
            and ActionKind.MUTE in tuple(wl_summary["actions"])
            #: ★ 抢先已经**真的禁言过**（规格 §12.4）⇒ 同一份 MuteGuard 会认为
            #: "刚禁过"，于是这里会**误报**一条 `suppressed_recent` 证据
            #: （明明已经执行了，却被记成"被防抖挡下"）—— 那是**谎报**。
            #: `done_kinds` 只装"真的执行过"的动作（见 core/context.py 的形状说明）。
            and ActionKind.MUTE.value not in done_kinds
        ):
            if not self._mute_guard.allow(
                actx.group_ref,
                actx.sender_ref,
                actx.now,
                #: ★ 交进**本次**要禁的秒数（2026-10-13）：它不改变"这次放不放行"，
                #: 只决定**这次**被记下来的时长 —— 下一次来问的人用它算窗口。
                #: 不传 = 回到"窗口恒为 30 秒"，即用户报的那个"1 秒禁言禁不上"。
                mute_seconds=getattr(actx, "mute_seconds", 0) or 0,
            ):
                wanted.discard(ActionKind.MUTE)
                suppressed_mute = True

        results: list[ActionResult] = []
        for action in self._ordered_actions():
            if action.kind not in wanted:
                continue
            if str(getattr(action, "name", "")) in done_steps:
                # 抢先已经执行过 ⇒ **不许重复执行**（撤回/禁言都是非幂等操作）。
                # 跳过必须可见：下面统一记一条 act:preempt_skip:<n>。
                continue
            #: 动作可声明“本群当前不该跑我”（例如 recall_context 未开启）。
            #: 不跑、也不产生一条假的“失败/跳过”证据 —— 那是配置关闭，不是处置异常。
            applies = getattr(action, "applies", None)
            if callable(applies) and not applies(actx):
                continue
            current = replace(actx, action_results=tuple(results))
            results.append(await self._run_action(action, current, context))
        updated = context.evolve(action_results=tuple(results))
        if done_steps:
            #: 抢先跳过**必须可见**（本项目纪律：跳过/降级/截断一律留痕）。
            updated = updated.note(f"act:preempt_skip:{len(done_steps)}")
        if suppressed_mute:
            updated = updated.note("act:mute_suppressed:recent")
            await self._record_mute_suppressed(actx)
        return StageResult.cont(updated)

    async def _record_mute_suppressed(self, actx: ActionContext) -> None:
        """把"因冷却而没重复禁言"写进证据表 —— **静默跳过等于没做**。

        口径：``ok=False`` + ``code="suppressed_recent"``。
        刻意不用"成功"的口径：这次**确实没有执行** MUTE；
        但也与"平台拒绝"区分开（错误码不同），否则事后查不出
        "是被我们自己的防抖挡下了"还是"平台不让"。
        """
        #: ★ 窗口**从守卫里取**，不是写死 30（2026-10-13）：证据文案里的秒数必须与
        #: 真实判据**同源** —— 1 秒禁言那次写成"已在 30 秒内…"就是把假话写进证据。
        window = self._suppress_window(actx)
        store = self._store
        recorder = getattr(store, "record_action_evidence", None) if store else None
        if not callable(recorder):
            _log.info(
                "[N-Guard] 本群 %s… 的成员 %s… 已在冷却窗口（%s 秒）内，"
                "未重复禁言（存储不支持证据，未落库）",
                str(actx.group_ref or "")[:12],
                str(actx.sender_ref or "")[:12],
                _fmt_seconds(window),
            )
            return
        try:
            kwargs = {
                "group_ref": str(actx.group_ref or ""),
                "sender_ref": str(actx.sender_ref or ""),
                "message_id": str(getattr(actx.envelope, "message_id", "") or ""),
                "action": ActionKind.MUTE.value,
                "ok": False,
                "code": "suppressed_recent",
                "detail": (
                    f"已在 {_fmt_seconds(window)} 秒内禁言过同一成员，"
                    "本次未重复禁言（撤回不受影响，已照常执行）"
                ),
                "mute_seconds": int(getattr(actx, "mute_seconds", 0) or 0),
                "dry_run": bool(getattr(actx, "dry_run", False)),
            }
            try:
                await recorder(**kwargs, status="skipped")
            except TypeError:
                await recorder(**kwargs)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 冷却证据写入失败：%s", type(exc).__name__)
        _log.info(
            "[N-Guard] 群 %s… 成员 %s… 已在冷却窗口（%s 秒）内，跳过重复禁言（撤回照常）",
            str(actx.group_ref or "")[:12],
            str(actx.sender_ref or "")[:12],
            _fmt_seconds(window),
        )

    def _suppress_window(self, actx: ActionContext) -> float:
        """本次被挡下时**实际生效**的冷却窗口（秒）—— 供证据与日志文案用。

        ★ 为什么不写死 ``WINDOW_SECONDS``（2026-10-13）：窗口跟随上次禁言时长
        （见 ``core.mute_guard.effective_window``）。文案写死 30 的话，用户配 1 秒
        那一次的**证据**会写成"已在 30 秒内…"，而证据是事后唯一能回答
        "为什么没禁"的东西 —— 把假话写进证据比不写更糟。

        探测失败（注入的替身没有 ``window_in_force``）或读取失败 ⇒ **记 warning 并
        退回默认值**，绝不因此抛异常（证据写不进去不该把阶段带崩，与
        ``_record_mute_suppressed`` 已有的兜底口径一致）；但**失败必须可见**。
        """
        probe = getattr(self._mute_guard, "window_in_force", None)
        if not callable(probe):
            _log.warning(
                "[N-Guard] 防抖窗口探测失败（%s 没有 window_in_force）——"
                "证据文案退回默认 %s 秒",
                type(self._mute_guard).__name__,
                _fmt_seconds(WINDOW_SECONDS),
            )
            return float(WINDOW_SECONDS)
        try:
            return float(probe(actx.group_ref, actx.sender_ref))
        except Exception as exc:  # noqa: BLE001
            _log.warning(
                "[N-Guard] 防抖窗口读取失败（%s）—— 证据文案退回默认 %s 秒",
                type(exc).__name__,
                _fmt_seconds(WINDOW_SECONDS),
            )
            return float(WINDOW_SECONDS)

    def _ordered_actions(self) -> list[Action]:
        from .decision import ACTION_ORDER

        rank = {kind: index for index, kind in enumerate(ACTION_ORDER)}
        return sorted(
            self.actions(), key=lambda a: rank.get(a.kind, len(ACTION_ORDER))
        )

    async def _run_action(
        self, action: Any, actx: ActionContext, context: ReviewContext
    ) -> ActionResult:
        """执行一个动作，并把**执行证据**落盘。

        ★ 为什么把留痕放在这里（2026-10-13 安全审计 🔴）：
        处置结果原先**只进 trace / 告警邮件**，从不落库 ⇒ 事后**无法回答**
        「谁被禁了、多久、到底做没做成功」。而"成功路径也要留证据"是本项目的
        明确纪律（只在失败时记 ID ⇒ 事后无法自证做过什么）。

        之所以选这里做**唯一**落盘点：`_run_action` 是**每个动作结果的必经之处**
        （成功、超时、异常、返回类型非法四条路都从这里出），
        在动作各自内部各写一次必然漏 —— 而"漏"的表现是"证据时有时无"，
        比没有证据更糟（会让人误信一份不完整的账）。
        """
        result = await self._compute_action_result(action, actx, context)
        await self._record_evidence(action, actx, result)
        return result

    async def _compute_action_result(
        self, action: Any, actx: ActionContext, context: ReviewContext
    ) -> ActionResult:
        step = str(getattr(action, "name", "unknown"))
        # 兜底随"这个动作内部要打几次平台调用"走 —— 见 _round_trip_budgets 的说明。
        budget = self._budget_for_action(action, context)
        try:
            outcome = action.execute(actx)
            if asyncio.iscoroutine(outcome) or isinstance(outcome, asyncio.Future):
                outcome = await asyncio.wait_for(outcome, timeout=budget)
        except asyncio.TimeoutError:
            return ActionResult.failure(step, CODE_TIMEOUT, "动作超时")
        except Exception as exc:
            return ActionResult.failure(step, CODE_FAILED, type(exc).__name__)

        if not is_action_result(outcome):
            return ActionResult.failure(step, CODE_FAILED, "动作返回类型非法")
        return outcome

    async def _record_evidence(
        self, action: Any, actx: ActionContext, result: ActionResult
    ) -> None:
        """把这一次动作的结果写进 `action_evidence` 表（成功与失败都写）。

        ⚠️ 三条不许违反：
        * **不改变处置结论**：写证据失败/存储不支持，都**不许**影响 `result`
          （把"证据写不进去"报成"动作失败"就是谎报）；
        * **不静默**：能力缺失与写入异常都要 warning，且每条流水线**至少报一次**
          （用实例标志限流，避免刷屏 —— 刷屏的告警等于没有告警）；
        * 存储为 `None`（单测/直连场景）时**不算异常**，静默跳过即可。
        """
        store = self._store
        if store is None:
            return
        recorder = getattr(store, "record_action_evidence", None)
        if not callable(recorder):
            if not self._evidence_warned:
                self._evidence_warned = True
                _log.warning(
                    "[N-Guard] 存储不支持动作执行证据（record_action_evidence）—— "
                    "本次处置**没有落库证据**，事后无法回答『谁被禁了多久、有没有生效』"
                )
            return
        kwargs = {
            "group_ref": str(getattr(actx, "group_ref", "") or ""),
            "sender_ref": str(getattr(actx, "sender_ref", "") or ""),
            "message_id": str(getattr(actx.envelope, "message_id", "") or ""),
            "action": str(getattr(action, "name", "") or result.step or ""),
            "ok": bool(result.ok),
            "code": str(result.code or ""),
            "detail": str(result.detail or ""),
            "mute_seconds": int(getattr(actx, "mute_seconds", 0) or 0),
            "dry_run": bool(getattr(actx, "dry_run", False)),
        }
        try:
            try:
                await recorder(**kwargs, status=str(getattr(result, "status", "") or ""))
            except TypeError:
                # 兼容旧测试替身/旧存储端口（没有 status 形参）：
                # 生产存储已支持 status；这里只影响测试替身，不改变生产口径。
                await recorder(**kwargs)
        except Exception as exc:  # noqa: BLE001
            if not self._evidence_warned:
                self._evidence_warned = True
                _log.warning(
                    "[N-Guard] 动作执行证据写入失败（%s）—— 本次处置没有落库证据",
                    type(exc).__name__,
                )


class RecordStage:
    """记录阶段 —— 落盘违规记录。

    **只观察模式下也要记录**（只是标记 dry_run），否则"演练跑了一天
    什么都没看到"就成了新的静默失效。

    **必须检查写入结果**（本项目纪律：禁止假成功）。
    存储未就绪时 ``add_violation`` 返回 ``False`` 而不是静默成功 ——
    如果我们不看这个返回值，就会变成"以为记下了、实际没记"，
    而后果是递增禁言永远不升级，且没有任何线索可查。
    """

    name = "record"
    enabled_path = None

    def __init__(self, store: Any = None) -> None:
        self._store = store

    async def run(self, context: ReviewContext) -> StageResult:
        if not context.should_record:
            #: 模拟模式**必须留痕**（跳过要可见），且原因与 selftest 分开 ——
            #: 否则面板上会出现"跑了模拟、什么都没显示"的静默观感。
            #: selftest 保持原样（既有诊断契约不变）。
            if context.simulate:
                return StageResult.cont(context.note("record:skipped:simulate"))
            return StageResult.cont(context)
        if self._store is None:
            return StageResult.cont(context.note("record:no_store"))

        decision = context.decision
        assert decision is not None
        try:
            changed = await self._store.add_violation(
                envelope=context.envelope,
                severity=decision.severity,
                category=decision.category,
                reason=decision.reason,
                rule_names=decision.rule_names,
                dry_run=context.policy.dry_run,
                timestamp=context.now,
            )
        except Exception as exc:
            return StageResult.cont(
                context.note(f"record:failed:{type(exc).__name__}")
            )
        if not changed:
            # **不许当成成功。** 这一步必须显式留痕，因为在「只上报」这类
            # 无人值守的部署里，它是"禁言升级悄悄失效"的唯一线索。
            return StageResult.cont(context.note("record:not_changed"))
        return StageResult.cont(context.note("record:stored"))


# ---------------------------------------------------------------------------
# 断网补偿判定（补判）—— 入队
# ---------------------------------------------------------------------------
#
# 用户 2026-10-17：「偶尔有**几秒到数十秒网络断开**，然后再自动连接。」
# 断网期间语义判定拿不到结论 —— 那些消息**既不是违规也不是合规，只是没判**。
# 这一阶段只做一件事：**把"没判"的消息放进补判队列**，由
# ``features/backfill_feature.py`` 的后台任务在网络恢复后补判并按结果照常处置。
#
# ⚠️ 三条边界（每条都有对应的灾难）：
# * **不改变本次判定与动作**：入队只是记账。若在这里顺手改 ``rule_results``
#   或往 ``decision`` 里塞动作，就会变成"同一条消息处置两次"；
# * **入队失败不许抛**：补队列是附加价值，崩掉流水线等于让审核整体失效；
#   ⇒ 只 ``note_skip`` + 一条 warning（跳过必须可见）；
# * **``simulate`` / ``selftest`` 一律不入队**：那两条路的承诺是"零写入"，
#   在它们身上写一行队列就是假承诺（本项目点名的红线）。


def _backfill_reasons() -> frozenset[str]:
    """补判的**允许集合**（只这三类）—— 定义一处，并在导入时自证。

    为什么只这三类：它们都是"**这次没拿到**"（网络断了 / 超时 / 调用出错），
    网络恢复后**同一条消息值得再判一次**。其余四类重试没有意义：

    * ``rate_limited`` —— 该退避的是调用节奏，不是这条消息；
    * ``content_filter`` —— 平台拒的是**提示词**，同一份提示词再发一次还是被拒；
    * ``empty`` —— 模型回了空，不是"网络没通"（端口内部已重试过）；
    * ``not_configured`` —— 配置问题，重试一百次也还是没有模型。

    ★ 为什么在**导入时** assert 而不是靠注释：
    这里靠的是"原因码的名字"这个跨模块契约。谁把某个常量改个名、或者把某一类
    错挪到 ``FAILURE_REASONS`` 之外，集合就会**静默变少** —— 表现是
    "那一类断网消息再也不会补判"，而且不报任何错。断言让它当场炸。
    """
    codes = frozenset({REASON_NETWORK_DOWN, REASON_TIMEOUT, REASON_ERROR})
    assert len(codes) == 3, f"补判允许集合必须恰好三类，实际 {sorted(codes)}"
    unknown = codes - FAILURE_REASONS
    assert not unknown, (
        "补判允许集合里有原因码不在 core.llm_reasons.FAILURE_REASONS 里："
        f"{sorted(unknown)} —— 要么常量改名了、要么它根本不是失败原因"
    )
    return codes


#: 断网补判认的原因码集合（:func:`_backfill_reasons` 的产物，**唯一来源**）。
BACKFILL_REASONS: frozenset[str] = _backfill_reasons()

#: LLM 规则把原因码包在**全角括号**里：``判定调用失败（network_down）``。
#: 见 ``core/rules/llm.py`` 的 ``detail = f"判定调用失败（{reason}）"``。
_REASON_OPEN = "（"
_REASON_CLOSE = "）"

#: 没有原因码、但**等价于超时**的两种说法。
#:
#: * ``判定调用失败或超时`` —— 端口没交出原因（``chat_ex`` 抛异常 / 老实现），
#:   这一支在 ``core/rules/llm.py`` 里就是"失败或超时"，按超时补判是**上界**；
#: * ``规则超时`` —— ``JudgeStage._run_rule`` 的外层兜底到了，规则整条没结论。
_TIMEOUT_TEXTS: frozenset[str] = frozenset({"判定调用失败或超时", "规则超时"})

#: 阶段级中止的诊断前缀（那时 ``rule_results`` 可能整段为空，见
#: ``core/stages.StagePipeline.run`` 的两条 except）。判据用**前缀**而不是等值：
#: ``stage:judge:error:`` 后面跟的是异常类型 + 原文（截断）。
_STAGE_TIMEOUT_PREFIX = "stage:judge:timeout"
_STAGE_ERROR_PREFIX = "stage:judge:error:"


def _llm_failure_code(reason: Any) -> str:
    """从 ``RuleResult.reason`` 里取出**原因码**（取不到返回空串）。

    刻意只认"末尾全角括号包住的那一段"，而不是 ``in`` 子串匹配：
    子串匹配会让**任何**一句人话里出现 ``timeout`` 就被误判成"该补判" ——
    那是"把不该重试的东西重试一遍"：白烧一次模型调用，还可能拖住真正要处置的消息。
    """
    text = str(reason or "").strip()
    if not text.endswith(_REASON_CLOSE) or _REASON_OPEN not in text:
        return ""
    code = text.rsplit(_REASON_OPEN, 1)[1][: -len(_REASON_CLOSE)]
    return code.strip()


def backfill_reason_of(
    results: Sequence[Any] = (), diagnostics: Sequence[Any] = ()
) -> str:
    """这条消息**该不该入队**：该 ⇒ 返回原因码；不该 ⇒ 空串。

    两条判据（都落在**结构**上，不是字符串包含）：

    ① 存在 ``rule == RULE_LLM`` 且 ``verdict is UNDECIDED`` 的规则结果，
       且它的原因码在 :data:`BACKFILL_REASONS` 里；
    ② 诊断里出现 ``stage:judge:timeout`` / ``stage:judge:error:`` 前缀 ——
       阶段级中止时 ``rule_results`` 可能**整段为空**（外层掐断 / 异常），
       只看 ① 会漏掉这一类。

    刻意**不看** ``PASS`` / ``VIOLATION``：那是判完了，与补判无关；
    也刻意不看别的规则（词表 / 图片哈希是本地规则，断网不影响它们）。
    """
    for result in results or ():
        if str(getattr(result, "rule", "")) != RULE_LLM:
            continue
        if getattr(result, "verdict", None) is not Verdict.UNDECIDED:
            continue
        text = str(getattr(result, "reason", "") or "")
        code = _llm_failure_code(text)
        if code in BACKFILL_REASONS:
            return code
        if text.strip() in _TIMEOUT_TEXTS:
            return REASON_TIMEOUT
    for note in diagnostics or ():
        text = str(note or "")
        if text.startswith(_STAGE_TIMEOUT_PREFIX):
            return REASON_TIMEOUT
        if text.startswith(_STAGE_ERROR_PREFIX):
            return REASON_ERROR
    return ""


def _entry_snapshot(entry: Any) -> dict[str, Any]:
    """把一条历史条目压成**可 JSON 的**最小快照（补判时还要用它撤回）。

    刻意只留 ``message_id`` / ``text`` / ``timestamp`` / ``sender_name``：
    快照会落进 SQLite 并可能保留数小时，"多存一个字段就多一份隐私暴露面"
    （与 ``core.models.HistoryEntry`` 的取向一致）。
    """
    return {
        "message_id": str(getattr(entry, "message_id", "") or ""),
        "text": str(getattr(entry, "text", "") or ""),
        "timestamp": float(getattr(entry, "timestamp", 0.0) or 0.0),
        "sender_name": str(getattr(entry, "sender_name", "") or ""),
    }


def _image_urls_of(envelope: Any) -> list[str]:
    """本条消息里**图片**的地址（只存地址，不存字节 —— 字节没法进队列）。"""
    urls: list[str] = []
    for attachment in getattr(envelope, "attachments", ()) or ():
        kind = getattr(attachment, "kind", None)
        if str(getattr(kind, "value", kind) or "") != "image":
            continue
        url = str(getattr(attachment, "url", "") or "")
        if url:
            urls.append(url)
    return urls


class BackfillEnqueueStage:
    """把"断网没判成"的消息放进补判队列（挂在 ``record`` 之后）。

    为什么挂在 ``record`` 之后而不是 ``judge`` 之后：
    * 判定结论要到 ``judge`` 结束才完整（含阶段级中止的诊断）；
    * 记录必须**先**落（``record``），补判队列是第二本账 —— 顺序反了的话，
      "补判入队"会先于"违规记录"，而两者的 dry_run 语义不同，混起来难查；
    * 挂在最后还有一个好处：它读得到**所有**前置阶段产出的材料
      （原始留痕的 payload / 上下文条目 / 词表命中），快照才可能自包含。
    """

    name = "backfill_enqueue"
    enabled_path = None

    def __init__(self, store: Any = None) -> None:
        #: 存储端口。``None`` 时运行期回落到 ``context.extra["store"]``
        #: （这里刻意**允许**降级：补判队列写不进去不该影响审核；
        #: 但缺失会留一条 warning，不静默）。
        self._store = store
        #: 「存储不支持补判队列」只报**一次**：断网期间每条消息都会走这条路，
        #: 逐条 WARNING 会把日志刷爆，而刷屏的告警等于没有告警
        #: （同 ``ActStage._evidence_warned`` 的做法）。
        self._no_store_warned = False

    def _store_of(self, context: ReviewContext) -> Any:
        if self._store is not None:
            return self._store
        extra = getattr(context, "extra", None)
        if isinstance(extra, Mapping):
            return extra.get("store")
        return None

    async def run(self, context: ReviewContext) -> StageResult:
        settings = getattr(context, "settings", None)
        enabled = True
        if settings is not None:
            try:
                enabled = bool(
                    settings.get_bool(keys.ADV_JUDGE_BACKFILL_ENABLE, True)
                )
            except Exception:
                # 读配置失败 ⇒ 按默认（开）走，但**必须可见**（不许静默）。
                return StageResult.cont(context.note("backfill:config_read_failed"))
        if not enabled:
            # 关掉也留一条诊断：否则"为什么断网后没有补判"在面板上查不出来。
            return StageResult.cont(context.note("backfill:skipped:disabled"))
        if getattr(context, "selftest", False):
            return StageResult.cont(context.note("backfill:skipped:selftest"))
        if getattr(context, "simulate", False):
            return StageResult.cont(context.note("backfill:skipped:simulate"))

        reason = backfill_reason_of(
            context.rule_results, getattr(context, "diagnostics", ())
        )
        if not reason:
            return StageResult.cont(context)

        store = self._store_of(context)
        enqueue = getattr(store, "enqueue_backfill", None)
        if not callable(enqueue):
            if not self._no_store_warned:
                self._no_store_warned = True
                _log.warning(
                    "[N-Guard] 断网补判未入队：存储不支持 enqueue_backfill"
                    "（断网期间「没判成」的消息**不会**在恢复后补判；"
                    "同类告警只报这一次；群=%s）",
                    str(getattr(context.envelope, "group_ref", "") or "")[:12],
                )
            return StageResult.cont(context.note("backfill:no_store"))

        envelope = context.envelope
        materials = context.materials if isinstance(context.materials, Mapping) else {}
        entries = materials.get(CONTEXT_ENTRIES_KEY) or ()
        try:
            added = await enqueue(
                platform=str(getattr(envelope, "platform", "") or ""),
                platform_id=str(getattr(envelope, "platform_id", "") or ""),
                group_ref=str(getattr(envelope, "group_ref", "") or ""),
                message_id=str(getattr(envelope, "message_id", "") or ""),
                sender_ref=str(getattr(envelope, "sender_ref", "") or ""),
                sender_name=str(getattr(envelope, "sender_name", "") or ""),
                message_ts=float(getattr(envelope, "timestamp", 0.0) or 0.0),
                text=str(getattr(envelope, "text", "") or ""),
                image_urls=_image_urls_of(envelope),
                # ★ 上下文条目必须一起快照（坑 2）：只存"有上下文"而不存内容，
                # 补判时连带撤回会因为拿不到 message_id **永久丢失**，
                # 而且表现为 ``skipped /「无需连带撤回」`` —— 不报错。
                context_entries=[_entry_snapshot(e) for e in entries],
                # ★ 词表命中必须一起快照（坑 1）：否则 ``mute_seconds_for_decision``
                # 只能走"按次数递增"那一档 —— 用户配的 1 秒会变成 600 秒
                # （core/decision.py 记着同一起真机事故）。
                wl_hits=list(table_hits(materials)),
                # 邮件用的两份原文：都是受 ``raw_archive_mail_max_kb`` 限制的副本，
                # 拿不到就是空串（补判邮件会**明说**不含原文，见 backfill_feature）。
                raw_payload=str(materials.get(MATERIAL_RAW_PAYLOAD) or ""),
                raw_rendered=str(materials.get(MATERIAL_RAW_RENDERED) or ""),
                judge_reason=reason,
                now=float(context.now or 0.0) or None,
            )
        except Exception as exc:  # noqa: BLE001 - 入队失败绝不许打断流水线
            _log.warning(
                "[N-Guard] 断网补判入队失败（%s）：本条不会补判",
                type(exc).__name__,
            )
            return StageResult.cont(
                context.note(f"backfill:enqueue_failed:{type(exc).__name__}")
            )
        if added:
            # 入队**不改变**任何既有结论 —— 只记一条可见诊断。
            return StageResult.cont(context.note(f"backfill:enqueued:{reason}"))
        # 已存在（平台重复推送同一条 / 上一轮已入过队）：如实记"重复"，不当成功。
        return StageResult.cont(context.note("backfill:duplicate"))

# ---------------------------------------------------------------------------
# 装配工具
# ---------------------------------------------------------------------------


def _ocr_recall_hit(hits: Any) -> bool:
    """OCR 命中项里是否有**实际会执行的撤回**。

    只认带 ``ocr=True`` 的项；普通文字词表的短路仍走原判据。
    调用方先排除 dry_run；这里再排除 notify_only（只上报不会真撤回）。
    """
    try:
        for item in hits or ():
            if not isinstance(item, Mapping):
                continue
            if item.get("ocr") and item.get("recall"):
                return True
    except Exception:
        return False
    return False


def _short_circuit_hits(context: ReviewContext) -> tuple[Any, ...]:
    """送给通用短路判据的命中项。

    ``notify_only`` 下 OCR 命中不会真撤回，不能让它触发“已有处置依据”的
    通用短路；普通文字词表仍按原契约处理（不扩大本次改动范围）。
    """
    hits = tuple(context.materials.get("wl_hits") or ())
    if getattr(context.policy, "notify_only", False):
        return tuple(item for item in hits if not (isinstance(item, Mapping) and item.get("ocr")))
    return hits


def decision_config_from_policy(context: ReviewContext) -> DecisionConfig:
    """从策略快照构造决策配置。

    刻意**不**从 ``Settings`` 重新读一遍 —— 决策必须与分发/范围判断
    使用同一份策略快照，否则会出现"范围判断用的旧配置、处置用的新配置"。

    动作集合取 ``policy.effective_actions`` 而不是 ``policy.actions``：
    在「只上报」模式下，需要管理员权限的动作会被**在这里**收窄掉，
    于是它们根本不会被尝试，也就不会产生注定失败的 API 调用。
    """
    policy = context.policy
    return DecisionConfig(
        min_severity=policy.min_severity,
        actions=policy.effective_actions,
        # ⚠️ v0.64.0：敏感词专属的「可疑信号动作集」**配置项**已删（敏感词改由
        # 「词表实体」表达）。但**仍有**规则会产出 `Verdict.SUSPECT` ——
        # `core/rules/llm.py:233` 的「疑似提示词注入」（模型判合规但内容带注入特征）。
        #
        # ★ 删的是**开关**，不是**保护**（2026-10-13）：
        # 旧配置项的默认值是 `(NOTIFY,)`，也就是说"疑似注入 ⇒ 通知管理员"这条
        # **默认行为本来就存在**。如果这里顺手传 `()`，等于**静默拿掉一条安全通知** ——
        # 那正是本项目最忌讳的"静默少做"（用户要的是少几个旋钮，不是少一层告警）。
        # ⇒ 固定成 `(NOTIFY,)`：不再可配，但保护照旧。
        # （仍会记录 suspect 标记、禁止写缓存；`core/decision.py` 的 suspect 分支不动。）
        suspect_actions=(ActionKind.NOTIFY,),
        # ⚠️ **递增禁言必须跟着处置模式一起收窄。**
        #
        # 只收窄 `actions` 是不够的：`decide()` 在达到 punish_threshold 时会把
        # MUTE **补回** 动作集合，于是「只上报」模式下依然会禁言 ——
        # 收窄在决策层被击穿，"限制爆炸半径"这个核心承诺就落空了。
        punish_enable=policy.punish_enable and not policy.notify_only,
        punish_threshold=policy.punish_threshold,
        mute_default_seconds=getattr(policy, "mute_default_seconds", 0),
        punish_durations=policy.punish_durations,
        punish_max_seconds=policy.punish_max_seconds,
        #: ★ 「只上报」**必须能压住"强制词表"**（用户 2026-10-13 定案："只上报管用"）。
        #:
        #: ⚠️ 这一行是"配了却不生效"的**活教材**：`allow_disposition` 字段本身、
        #: 它内部的收窄逻辑、以及 4 条用例**都先写好了**，但这个桥**从来没传过它**
        #: ⇒ 用户的裁决在生产里**根本没生效**，而用例全绿（它们直接构造
        #: `DecisionConfig`）。这就是本项目的"**测的是替身、不是真实路径**"。
        #: ⇒ 现在补上，并且有一条**走真实桥**的契约用例钉死它
        #: （`tests/test_wordlist_decision_contract.py::test_observe_only_is_wired_from_policy`）。
        #:
        #: 为什么必须收在**这一层**：`force` 命中的动作来自**词表**、不走
        #: `config.actions` ⇒ 不收窄就是**整条绕开**"只上报"，
        #: 而 `punish_enable` 那个历史击穿点（`decide` 把 MUTE 补回动作集）已经证明过
        #: "收窄漏一处 = 承诺落空"。
        allow_disposition=not policy.notify_only,
        # ---- v0.63.0 的五个「直接处置通道」字段已移除 ----------------------
        #
        # 它们被"**词表自带后果 + 是否强制**"取代（v0.64.0，规格 §3/§13.3）：
        # 强制与否是**词表自己的属性**（`word_list_defs.force`），经
        # `materials["wl_hits"]` 传进决策层，**不再经过这里**。
        # ⇒ 本函数现在的职责只剩"把群策略快照翻译成 DecisionConfig"。
        # ⚠️ 「只上报」的收窄现在落在**三处**，缺一不可：
        #    ① `actions=policy.effective_actions`（群动作塌成只通知）；
        #    ② `punish_enable`（递增禁言不许把 MUTE 补回来）；
        #    ③ `allow_disposition`（**强制词表**的动作集也要塌成只通知）。
        #    前两处是历史击穿点，第三处是它的第二次 —— 每一处都必须有**走真实桥**
        #    的用例（只测 `decide` 的函数级用例**测不出漏接线**）。
    )


def default_stages(
    *,
    registry: RuleRegistry,
    actions: Sequence[Action] | Callable[[], Sequence[Action]] = (),
    store: Any = None,
    rule_extra: Mapping[str, Any] | None = None,
    mute_guard: Any = None,
) -> tuple[Stage, ...]:
    """构造默认阶段序列：采集 → 判定 → 决策 → 处置 → 记录。

    返回**元组而不是流水线**，是为了让功能装配层能把它当作一组扩展点来收集，
    与规则/动作/分发器保持一致的装配方式。

    ``actions`` 支持传可调用对象 —— 见 :class:`ActStage` 的说明。

    ``mute_guard`` 允许装配层注入**一份共享的**重复禁言防抖（见
    ``core.mute_guard``）：抢先阶段（``core.preempt``）与 ``ActStage`` 必须用
    **同一个实例** —— 两个实例 = "同一成员 30 秒内不重复禁言"出现两个真相。
    **不传时行为完全不变**（``ActStage`` 自己造一个）。

    注意这里没有 ``platform`` / ``notifier`` 参数 —— 它们是每次事件才确定的，
    通过 :class:`ReviewContext` 传入。
    """
    return (
        CollectStage(),
        JudgeStage(registry, rule_extra=rule_extra),
        DecideStage(),
        ActStage(actions, store=store, mute_guard=mute_guard),
        RecordStage(store),
    )


def build_default_stages(
    *,
    registry: RuleRegistry,
    actions: Sequence[Action] | Callable[[], Sequence[Action]] = (),
    store: Any = None,
    rule_extra: Mapping[str, Any] | None = None,
    mute_guard: Any = None,
    stage_timeout: float = 10.0,
    on_skip: Callable[[str], None] | None = None,
) -> Any:
    """构造默认阶段流水线。"""
    from .stages import StagePipeline

    return StagePipeline(
        default_stages(
            registry=registry,
            actions=actions,
            store=store,
            rule_extra=rule_extra,
            mute_guard=mute_guard,
        ),
        stage_timeout=stage_timeout,
        on_skip=on_skip,
    )


__all__ = [
    "ActStage",
    "BACKFILL_REASONS",
    "BackfillEnqueueStage",
    "CollectStage",
    "DEFAULT_STAGE_ORDER",
    "DecideStage",
    "JudgeStage",
    "RecordStage",
    "backfill_reason_of",
    "build_default_stages",
    "decision_config_from_policy",
    "default_stages",
]
