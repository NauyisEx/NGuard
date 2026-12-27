"""审核上下文 —— 阶段之间**唯一**的数据载体。

为什么必须不可变
----------------
旧项目的失效路径是这样的：某个阶段（比如"上下文采集"）为了省事，
把历史发言直接塞进了共享对象；后来另一个阶段（比如"通知"）读了这个字段，
于是"通知里为什么会出现别人的历史发言"变成了一个查不出来的问题。

不可变 + ``evolve()`` 让这种隐式耦合**在语法上就不可能发生**：
阶段只能派生一个新上下文往下传，谁改了什么，看代码就能看出来。

代价是多写几行 ``evolve(...)``。这个代价是值得的。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from .models import (
    ActionResult,
    Decision,
    MessageEnvelope,
    RuleResult,
)
from .policy import EffectivePolicy

#: 采集阶段产出的材料集合的键名。当前只有文本，保留扩展位。
MATERIAL_TEXT = "text"

#: 本地确定性检查未能完整覆盖当前图片时的标记。该标记只阻止写入“通过”去重缓存，
#: 不把未知结果伪装成明确合规。
MATERIAL_LOCAL_CHECK_INCOMPLETE = "local_check_incomplete"

#: 采集阶段如实报告的「送审文本是否完整」——值为原因元组（空 = 完整），
#: 原因码定义在 :mod:`core.collect`（REASON_*）。**唯一定义处在这里**，
#: 产出方（CollectStage）与消费方（未完整送审通知功能）都引用它，避免键名漂移。
MATERIAL_AUDIT_INCOMPLETE = "audit_incomplete"

#: 抢先（先撤再审，规格 §12.4）的**执行台账** —— 由抢先阶段写、`ActStage` 读。
#:
#: 形状（**冻结**，两处必须一起改）::
#:
#:     materials["wl_preempt"] = {
#:         "gate": str,            # "" = 本次真的抢先了；否则是**拒绝原因码**（可见）
#:         "kinds": tuple[str, ...],  # 已抢先**执行过**的动作种类文本（"recall"/"mute"）
#:         "steps": tuple[str, ...],  # 已抢先**执行过**的动作名（ActStage 逐名去重）
#:     }
#:
#: ⚠️ `kinds` 与 `steps` 都是"**真的执行过**"的口径，不是"打算执行"——
#: 把"打算"写进去，一旦阶段被掐断就会出现"动作没做、却被当成做过 ⇒ 永远不做"，
#: 那是最危险的一类静默少做。
MATERIAL_WL_PREEMPT = "wl_preempt"

#: **原始消息留痕**产出的材料（2026-10-05）。四个键成组出现，
#: 由 ``features.raw_feature.RawArchiveStage`` 写、``core.actions.notify`` 读。
#:
#: 为什么键名定义在这里而不是各自的模块里：产出方与消费方**必须**用同一个字面量，
#: 分成两处写必然会漂移，而漂移的后果是"邮件里永远没有原始内容"且**不报错**
#: （本项目已经因同类漂移踩过一次，见 ``MATERIAL_AUDIT_INCOMPLETE`` 的注释）。
MATERIAL_RAW_ARCHIVE = "raw_archive"
"""留痕元信息：``{"id", "payload_chars", "rendered_chars", "truncated", "stored"}``。"""

MATERIAL_RAW_PAYLOAD = "raw_payload_text"
"""**平台原始结构**的 JSON 文本（受邮件上限截断；截断后**不是**合法 JSON）。"""

MATERIAL_RAW_RENDERED = "raw_rendered_text"
"""**未截断**的送审全文（含聊天记录摊平结果）。"""

#: 一次群成员举报聚合出的全部有效目标消息，供群警告与邮件通知合并展示。
MATERIAL_REPORT_BATCH_ENVELOPES = "report_batch_envelopes"


@dataclass(frozen=True)
class ReviewContext:
    """一次审核的完整状态快照。

    不变量：

    * 所有字段都是只读的；修改必须通过 :meth:`evolve` 派生新对象；
    * ``materials`` 由采集阶段填充，判定阶段只读；
    * ``rule_results`` / ``decision`` / ``action_results`` 依次由
      判定 / 决策 / 处置阶段填充，后面的阶段不得回填前面的字段。
    """

    envelope: MessageEnvelope
    policy: EffectivePolicy
    settings: Any = None
    now: float = 0.0
    plan: str = "review"

    #: 自检模式：只跑判定与决策，**不处置、不落记录**。
    #: 单独用一个字段而不是复用 dry_run，是因为两者的语义不同：
    #: dry_run 是"演练（记录但不处置）"，selftest 是"试算（什么都不做）"。
    selftest: bool = False

    #: 模拟模式：**门照跑**（范围/豁免/未配置/命令/去重都参与），但一切写入与
    #: 处置都不发生。与 selftest 的区别只有一处：selftest 在分发层被强制成
    #: ``REVIEW``（绕过所有门），模拟则走**真实分发链**，因而能看到"这条消息
    #: 从某个群进来会被哪道门拦下、放行后又会被怎么处置"。
    #:
    #: 二者的**共同点**：都不处置、都不落记录、都不写缓存/留痕
    #: （``should_act`` / ``should_record`` 在这里同为 ``False``）。
    simulate: bool = False

    #: 含本次在内的累计违规次数（由分发/准备阶段算好，决策阶段用）。
    strike_count: int = 1

    #: 采集阶段产出的材料（文本 / 未来的图片、语音、转发节点…）。
    materials: Mapping[str, Any] = field(default_factory=dict)

    #: 判定阶段产出。
    rule_results: tuple[RuleResult, ...] = ()

    #: 决策阶段产出。
    decision: Decision | None = None

    #: 处置阶段产出。
    action_results: tuple[ActionResult, ...] = ()

    #: 连带撤回目标（采集阶段填充：本次送审的历史发言）。
    #: 用于"骂人言论通常是一段，后半部分也要撤"的场景。
    recall_targets: tuple[Any, ...] = ()

    #: 诊断信息（人类可读，用于自检台与排障）。
    diagnostics: tuple[str, ...] = ()

    #: **短路来源**：某个阶段判定"不必再往下走"时填这里（例如图片复读命中）。
    #:
    #: 为什么不只用 ``diagnostics``：短路意味着**这条消息没有被判定**，
    #: 它必须能变成一条可计数的 skip 原因（"因为复读省下了多少钱"是要看的数）。
    #: 只写诊断串的话，这类跳过会静默消失在统计之外。
    short_circuit: str = ""

    #: 注入给规则的额外依赖（当前只有 LLM 端口）。
    extra: Mapping[str, Any] = field(default_factory=dict)

    #: **本次消息的平台原始 payload**（未经校验，可能是任意结构）。
    #:
    #: 为什么单独一个字段，而不是塞进 ``envelope`` 或 ``materials``：
    #:
    #: * 放进 ``envelope`` 会破坏"``MessageEnvelope`` 是**已校验**数据"这条不变量 ——
    #:   原始结构与其它字段的信任等级根本不同，混在一起后"这段数据过没过校验"
    #:   就只能靠记忆；
    #: * 放进 ``materials`` 会让它被当成"采集产物"，而它其实是**输入**。
    #:
    #: ⚠️ **硬约束**：判定逻辑（``core/rules``）**不得**读取本字段。
    #: 它是未经长度截断 / 类型校验 / 递归深度限制的原始数据，
    #: 读它等于在零信任防线上开后门。它只服务三件事：
    #: **落盘留痕**、**告警邮件**、**事后追溯**。
    #: 判定要用的副本必须由 ``core/collect*`` 从**已校验**的字段里合成。
    raw_payload: Any = None

    #: 本次运行使用的平台端口与通知端口。
    #:
    #: **刻意放在上下文里而不是阶段构造函数里**：QQ 开放平台的客户端对象来自
    #: ``event.bot``，是**每次事件**才拿得到的（同一个平台实例在不同事件上
    #: 可能是不同对象）。把它固定在装配期会让"多机器人实例"直接不可用。
    platform: Any = None
    notifier: Any = None

    # -- 派生 ---------------------------------------------------------------

    def evolve(self, **changes: Any) -> "ReviewContext":
        """派生一个变更后的新上下文。"""
        return replace(self, **changes)

    def note(self, message: str) -> "ReviewContext":
        """追加一条诊断信息。

        ``diagnostics`` 是"为什么这条消息没被处理/被这样处理"的唯一出口，
        自检台与日志都读它。**禁止**用 print 或裸日志代替它。
        """
        text = str(message)
        if not text or text in self.diagnostics:
            return self
        return replace(self, diagnostics=self.diagnostics + (text,))

    def with_materials(self, **items: Any) -> "ReviewContext":
        merged = dict(self.materials)
        merged.update(items)
        return replace(self, materials=merged)

    # -- 便捷只读视图 -------------------------------------------------------

    @property
    def violated(self) -> bool:
        return bool(self.decision and self.decision.violated)

    @property
    def text(self) -> str:
        return self.envelope.text

    @property
    def dry_run(self) -> bool:
        return bool(self.policy.dry_run)

    @property
    def is_observe_only(self) -> bool:
        """只观察不处置（未生效群 / 演练）。"""
        return self.plan == "observe" or self.policy.dry_run

    @property
    def should_act(self) -> bool:
        """处置要求本群允许审核，且本轮有已勾选的动作。"""
        if self.selftest or self.simulate or not self.policy.review_enabled:
            return False
        if not self.decision or not self.decision.actions:
            return False
        return not self.is_observe_only

    @property
    def should_record(self) -> bool:
        """是否应当落记录。

        注意与 ``should_act`` 的区别：**只观察模式下仍然要记录**，
        否则"演练模式跑了一天，什么都没看到"就变成了新的静默失效。
        自检 / 模拟模式是例外 —— 它们连记录都不写
        （模拟是"试算"，与自检同一条纪律：不落库）。
        """
        if self.selftest or self.simulate:
            return False
        return bool(self.decision and self.decision.rule_names)
