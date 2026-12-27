"""分发层 —— 责任链，只回答一个问题：**这条消息该走哪条通道**。

设计要点
--------
1. **分发层不做审核判断**。它不读消息内容、不调用模型、不查缓存内容，
   只根据"平台 / 是否命令 / 是否豁免"做路由决策。
   一旦它开始判断内容，它就会慢慢长成第二个审核引擎 —— 那正是旧项目的病。
2. **每个分发器只表态一次**：返回 ``None`` 表示"我不表态，交给下一个"。
   这条约定让新增分发器永远不会影响既有分发器的行为。
3. **每个决策都必须带原因**（``reason``）。原因会被计数，
   这是"为什么这条消息没被审核"的唯一答案来源。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from .commands import (  # noqa: F401
    CommandRegistry,
    is_admin,
    is_super_admin,
    looks_like_command,
    mentions_all_verified,
)
from . import keys
from .dispatch_types import (  # noqa: F401  (再导出，既有引用点不用改)
    DispatchDecision,
    DispatchPlan,
    coerce_decision,
)
from .log import get_logger
from .models import MessageEnvelope, Role
from .policy import EffectivePolicy

_log = get_logger()


@dataclass(frozen=True)
class DispatchContext:
    """分发所需的外部依赖（只读）。"""

    settings: Any = None
    policy: EffectivePolicy = field(default_factory=EffectivePolicy)
    now: float = 0.0
    commands: CommandRegistry | None = None
    supported_platforms: tuple[str, ...] = ("qq_official", "qq_official_webhook")
    #: 生效实例白名单（``keys.ENABLED_PLATFORM_IDS``）。
    #:
    #: ``None`` = 本次运行**没有**拿到这一项配置（嵌入式调用 / 单测），
    #: :class:`PlatformScopeGate` 因此不表态，行为与引入本门之前完全一致。
    #: 生产环境由 Schema 保证这一项**总是存在**（默认是空列表），
    #: 因此线上永远走"空列表 = 一个都不管"这条规则，不会误落进这个分支。
    enabled_platform_ids: tuple[str, ...] | None = None
    extra: Mapping[str, Any] = field(default_factory=dict)

    #: 「模拟（只跑不执行）」模式（见 :meth:`core.pipeline.GuardPipeline.handle`
    #: 的 ``simulate``）。它只影响**探针身份相关**的那道门 —— 见
    #: :class:`PlatformScopeGate`：模拟用的实例标识是**我们自己造的占位值**，
    #: 拿它去判"这个实例启用了没有"必然得出误导性结论，所以那一道门在模拟时
    #: 不表态（放行），但仍要把"跳过"记进 :attr:`notes`（禁止静默）。
    simulate: bool = False

    #: 分发过程中的"跳过 / 未表态"记账（例如模拟时被刻意跳过的门）。
    #: 由门自己 ``append``；:meth:`core.pipeline.GuardPipeline._dispatch` 读走后
    #: 写进 ``PipelineOutcome`` 的 diagnostics —— 这是"跳过必须可见"的落点。
    #: （``frozen=True`` 只禁止**重新赋值**该字段，不禁止就地 append。）
    notes: list[str] = field(default_factory=list)


@runtime_checkable
class Dispatcher(Protocol):
    """分发器协议。"""

    #: 分发器名（用于日志与诊断）。
    name: str

    #: 优先级，小的先执行。
    priority: int

    def decide(
        self, envelope: MessageEnvelope, ctx: DispatchContext
    ) -> DispatchDecision | None:
        """表态。

        Returns:
            ``DispatchDecision`` 表示"我决定了"；``None`` 表示"我不表态"。
            **不得抛异常** —— 链会兜底，但分发器自己知道原因，能给出更准确的理由。
        """
        ...


class DispatchChain:
    """按优先级依次询问分发器，第一个表态的胜出。"""

    __slots__ = ("_dispatchers", "_default")

    def __init__(
        self,
        dispatchers: Sequence[Dispatcher] = (),
        *,
        default: DispatchDecision | None = None,
    ) -> None:
        self._dispatchers: list[Dispatcher] = []
        for dispatcher in dispatchers:
            self.register(dispatcher)
        self._default = default or DispatchDecision(
            DispatchPlan.REVIEW, "default"
        )

    def register(self, dispatcher: Dispatcher) -> None:
        name = getattr(dispatcher, "name", None)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("分发器必须有非空的 name")
        if not callable(getattr(dispatcher, "decide", None)):
            raise ValueError(f"分发器 {name} 未实现 decide")
        if any(getattr(d, "name", None) == name for d in self._dispatchers):
            raise ValueError(f"分发器名重复：{name}")
        self._dispatchers.append(dispatcher)
        self._dispatchers.sort(key=lambda d: int(getattr(d, "priority", 100)))

    def names(self) -> tuple[str, ...]:
        return tuple(str(getattr(d, "name", "?")) for d in self._dispatchers)

    def resolve(
        self, envelope: MessageEnvelope, ctx: DispatchContext
    ) -> DispatchDecision:
        """依次询问，返回第一个表态；无人表态则返回默认（进入审核）。"""
        for dispatcher in self._dispatchers:
            name = str(getattr(dispatcher, "name", "?"))
            try:
                decision = dispatcher.decide(envelope, ctx)
            except Exception as exc:
                # 分发器自己炸了：跳过它继续，但绝不能因此免审 ——
                # 免审等于给攻击者留了一条"让分发器崩溃"的绕过路径。
                continue
            if decision is None:
                continue
            decision = coerce_decision(decision)
            if decision is None:
                # **不许静默**：门返回了"看起来像决定、但连契约字段都不对"的东西。
                _log.warning(
                    "[N-Guard] 分发门 %s 返回了无法识别的决定（类型 %s），已跳过 —— "
                    "它这次没能表态。若命令/审核不生效，请查这一条。",
                    name,
                    type(decision).__name__,
                )
                continue
            if not decision.reason:
                decision = DispatchDecision(
                    decision.plan, f"{name}:unspecified", decision.handler
                )
            return decision
        return self._default


# ---------------------------------------------------------------------------
# 内置分发器
# ---------------------------------------------------------------------------


class EnabledGate:
    """总开关。关闭时整条链路直接结束。"""

    name = "enabled"
    priority = 5

    def decide(self, envelope: MessageEnvelope, ctx: DispatchContext):
        if not ctx.policy.enabled:
            return DispatchDecision(DispatchPlan.DISABLED, "plugin_disabled")
        return None


class PlatformGate:
    """平台**类型**门：不是本插件支持的平台，直接忽略。

    ⚠️ 它**只看平台类型**（``envelope.platform``，例如 ``qq_official`` 或
    ``qq_official_webhook``），
    与"是哪一个机器人实例"无关 —— 实例维度的判定在
    :class:`PlatformScopeGate`。早前这里的 docstring 写成"平台/实例"，
    与实现不符：实现里从来没有读过 ``platform_id``。已经改正。
    """

    name = "platform"
    priority = 10

    def decide(self, envelope: MessageEnvelope, ctx: DispatchContext):
        supported = ctx.supported_platforms or ()
        if supported and envelope.platform not in supported:
            return DispatchDecision(
                DispatchPlan.IGNORE, f"platform_unsupported:{envelope.platform}"
            )
        return None


class PlatformScopeGate:
    """生效**实例**门：不在白名单里的机器人实例，一律不处理。

    为什么需要它
    ------------
    AstrBot 里可以同时挂多个 QQ 开放平台机器人。官方「唯一身份机制」说明
    **不同 bot 拿到的群 / 用户 openid 都不相同** —— 对一个"新接入"的机器人而言，
    你的插件看到的是一个完全陌生的世界。它不该自动去管，直到你显式启用。

    语义（与 ``keys.ENABLED_PLATFORM_IDS`` 一一对应）：

    * ``None``：本次运行没拿到这一项配置（嵌入式 / 单测）→ **不表态**，
      行为与引入本门之前完全一致；生产由 Schema 保证这一项总存在，走不到这里；
    * 空元组：显式配置为空 → ``platform_scope_empty`` —— **一个都不管**；
    * 非空但本实例不在其中 → ``platform_not_enabled:<id>``。

    ⚠️ 为什么**不**做成"有绑定才放行"（这个取舍必须写清楚）
    --------------------------------------------------
    用户的原话是"新接入的平台如果没有绑定的话一律不管"。这句话**不能**按字面
    实现成"有群绑定 → 放行"：绑定码本身就是在**尚未绑定的群里**发出来的命令
    （见 :mod:`infra.pairing` 的四步流程）。用"有没有绑定"当放行条件，会把
    **第一条绑定**也挡在门外 —— 于是永远绑不上，形成死锁。
    因此落地为"**没有被显式启用**就不管"：默认不管，由用户在面板里勾选启用，
    绑定流程随后照常工作。

    留痕：两种 IGNORE 的原因码**故意不同**，上层 ``GuardPipeline._note_skip``
    会把它们分别计数 —— 否则用户只会看到"什么都不响应"，
    连是"还没启用任何机器人"还是"这个实例没勾上"都分不清。
    """

    name = "platform_scope"
    priority = 12

    def decide(self, envelope: MessageEnvelope, ctx: DispatchContext):
        if ctx.simulate:
            #: ⚠️ 模拟模式**必须跳过这一门**（放行，但记账）。
            #:
            #: 理由：判定"实例在不在白名单里"靠的是 ``envelope.platform_id``，
            #: 而模拟用的入站信封是**我们自己造的探针**（占位实例标识
            #: ``SELFTEST-PLATFORM``，见 ``features.selftest_feature``）。
            #: 拿一个我们编出来的值去问"这个实例启用了没有"，答案必然是
            #: "没启用" ⇒ 面板会显示"消息被这一门拦下了"，而实际上拦下的
            #: 不是任何真实消息，只是探针的身份是假的。那是**误导性结论**。
            #:
            #: 其余门一律照常：它们判的是**消息内容与配置**（是不是命令 /
            #: 群有没有配置 / 有没有命中缓存 / 是不是豁免对象），与"探针的
            #: 实例标识是真是假"无关，因此照跑才有意义。
            ctx.notes.append("gate:platform_scope:skipped:simulate")
            return None
        whitelist = ctx.enabled_platform_ids
        if whitelist is None:
            # 未提供白名单 = 不判定范围（嵌入式/单测）。见类文档说明。
            return None
        if not whitelist:
            return DispatchDecision(DispatchPlan.IGNORE, "platform_scope_empty")
        platform_id = str(getattr(envelope, "platform_id", "") or "")
        if platform_id in whitelist:
            return None
        return DispatchDecision(
            DispatchPlan.IGNORE, f"platform_not_enabled:{platform_id}"
        )


class EventDedupGate:
    """事件去重门：平台**重复推送**同一条消息时跳过。

    为什么需要它（一手依据）：QQ 开放平台官方文档明确写着
    「为确保消息可达，**相同 `msg_id` 可能重复推送**」。

    没有这道门，一条违规消息被推两次会导致：
    违规计数 +2 → **禁言提前升档**；管理员收到重复邮件；重复撤回。

    注意与 :class:`CacheGate` 的区别：那道门按**内容指纹**去重（省钱），
    这道门按**平台消息 ID** 去重（正确性）。两者互补，都要有。

    去重服务属于功能层；未装配时本门**不表态**（返回 ``None``）。
    """

    name = "event_dedup"
    priority = 15

    def decide(self, envelope: MessageEnvelope, ctx: DispatchContext):
        if ctx.simulate:
            #: ⚠️ 模拟模式**必须跳过这一门**（放行，但记账）——两条独立的理由：
            #:
            #: 1. 探针**没有真实消息标识**：模拟用的入站信封是自造的
            #:    （``message_id`` 恒为 ``"SELFTEST"``、``platform_id`` 恒为
            #:    ``"SELFTEST-PLATFORM"``，见 ``features.selftest_feature``）
            #:    ⇒ 拿它去问"这是不是平台的重复推送"**无法有意义地判定**；
            #: 2. 探针 id **固定不变** ⇒ 本门的键是 ``platform_id|message_id``，
            #:    于是每一次模拟都是**同一个键** ⇒ 不跳过就会"**自己撞自己**"：
            #:    第二次起的模拟一律被误报成 ``duplicate_event``，而那与用户想知道
            #:    的"这条消息从某个群进来会怎样"**完全无关**（换文案也没用）。
            #:
            #: ⚠️ **只在 simulate 下跳过**：生产路径与 ``selftest`` 一个字都不改。
            #: （judge 模式在更早的地方就 ``return REVIEW``，根本走不到这一门。）
            ctx.notes.append("gate:event_dedup:skipped:simulate")
            return None
        dedup = ctx.extra.get("event_dedup") if isinstance(ctx.extra, Mapping) else None
        if dedup is None:
            return None
        try:
            if dedup.seen(envelope.platform_id, envelope.message_id):
                return DispatchDecision(DispatchPlan.IGNORE, "duplicate_event")
        except Exception:
            # 去重服务坏了不能导致免审 —— 放行让它继续走审核
            return None
        return None


class CommandGate:
    """命令门：命中已注册命令则转入命令通道。

    ★ 这里**多一道判据**（2026-10-11 用户报的绕过通道）：非管理员发来的
    **仅管理员命令**，**不认**成命令，交回审查通道。

    为什么必须这样
    --------------
    命令命中之后流水线**立刻转命令通道、整条审查链不再跑**。而"以命令名开头"
    这件事本身是可以被**故意利用**的：在违规内容前加一个命令名就能完全绕过审查。
    ``core.commands.arguments_shaped`` 已经把"参数不成形"的普通发言挡在门外。
    ``群守卫设置`` 的字段值允许自由文本，因此由下面的权限判定确保普通成员
    发来的同名文本会回到审查通道。

    ⇒ 补这一层的依据很简单：**这些命令对非管理员永远不合法**，
    所以非管理员发来的、以它们开头的文本**只可能是普通发言** ——
    交回审查既是正确行为，也**不会误伤任何真命令**（真命令只可能来自管理员）。

    ⚠️ 反过来**绝不能**把命令正文送去大模型（用户明确提醒过）：命令里天然含
    「禁言」「拉黑」「撤回」这类字眼，很容易被判定为**对群成员有攻击性**，
    于是管理员自己的正常运维命令反而被误伤；而且每条命令还会平白多一次大模型调用。
    ⇒ 判别必须停在"这是不是一条命令"，不能滑到"这条内容违不违规"。
    """

    name = "command"
    priority = 20

    def decide(self, envelope: MessageEnvelope, ctx: DispatchContext):
        registry = ctx.commands
        if registry is None or not len(registry):
            return None
        #: ★★ 普通成员发"无权限命令"时的去向，**由撤回开关决定**（2026-10-11 用户纠正）：
        #:
        #: * 开关**开** ⇒ ``UNAUTHORIZED_COMMAND``：**直接撤回、不审核**（用户原话"不给解释"）；
        #: * 开关**关** ⇒ **交回审查**（``None``）。
        #:
        #: ⚠️ 我第一版把这两种情况都压成了"不响应、不送审"，只让开关管"撤不撤"。
        #: 用户当场指出不对：**关了开关之后，普通成员只要以「群守卫」开头就完全绕过审核**
        #: —— 那是我自己造出来的一条绕过通道（正是 v0.59.0 刚堵掉的那类）。
        #: ⇒ 现在的口径是"**开关关 = 保守**"：宁可多审一次，不可漏审；
        #:   开关开才用"撤回"这种确定性处置去替代审核。
        recall_unauthorized = False
        try:
            recall_unauthorized = bool(
                ctx.settings.get_bool(keys.RECALL_UNAUTHORIZED_COMMAND, False)
            )
        except Exception:
            recall_unauthorized = False

        def _unauthorized(reason: str, handler: str = ""):
            """无权限命令的去向：开关开 ⇒ 撤回通道；开关关 ⇒ 交回审查。"""
            if recall_unauthorized:
                return DispatchDecision(DispatchPlan.UNAUTHORIZED_COMMAND, reason, handler)
            return None

        command = registry.match(envelope.text)
        if command is not None:
            available = getattr(command, "is_available", None)
            if callable(available):
                try:
                    if not available(envelope, ctx):
                        command = None
                except Exception:
                    # 运行期可用性判定失败时 fail-closed：按普通消息审核。
                    command = None
        if (
            command is not None
            and not bool(getattr(command, "allow_attachments", False))
            and not is_admin(envelope, ctx.settings, ctx.policy)
            and (
                bool(getattr(envelope, "attachments", ()) or ())
                or getattr(envelope, "card", None) is not None
            )
        ):
            # 命令文字可以合法，但附件/卡片本身仍可能是违规内容。
            # 这类消息不能走“无审核命令通道”；交回后续门，普通成员会落到审核。
            _log.info(
                "[N-Guard] 命令「%s」携带额外附件或卡片，按普通内容处理",
                str(getattr(command, "name", "") or "unknown"),
            )
            return None
        if command is None:
            #: ★ 「看着像命令但没命中」也要管：命令名后**直接接一句话**、
            #: 或**数字与 @ 人名粘在一起**（会被切成一个 token ⇒ "参数不成形"），
            #: 这类文本在 v0.59.0 之后会落到审查通道 —— 对**关着开关**的用户来说
            #: 正好就是"照常送审"，这就是我们要的；但**只对普通成员**做区分：
            #: 管理员需要的是"打错提示"（见 features.command_hint），
            #: 提示不能在门里做（门不能回复），所以这里返回 None 交给上层。
            if is_admin(envelope, ctx.settings, ctx.policy) or not looks_like_command(
                envelope.text, registry
            ):
                return None
            #: （⚠️ 不贴用户实测原话：那些消息在群里发过，属于真实发言。）
            if not recall_unauthorized:
                return None                 # 开关关 ⇒ 交回审查
            return DispatchDecision(
                DispatchPlan.UNAUTHORIZED_COMMAND, "unauthorized_command_unmatched", "?"
            )
        name = str(getattr(command, "name", ""))
        need_super = bool(getattr(command, "super_admin_only", False))
        need_admin = need_super or bool(getattr(command, "admin_only", False))

        if need_admin:
            if is_admin(envelope, ctx.settings, ctx.policy):
                #: 有管理员权限（含超级管理员）⇒ 命令通道。
                #: ⚠️ 普通管理员发 `super_admin_only` 命令**也走命令通道** ——
                #: 由命令层给出"需要超级管理员"的**说明**。静默拒绝会让他以为命令坏了，
                #: 而这是权限设计、不是故障。
                return DispatchDecision(DispatchPlan.COMMAND, "command", name)
            #: ★ 普通成员发了一条他**没有权限**的命令：
            #: 「不响应」是**永远**的（用户 2026-10-11 的要求）；
            #: 但**去不去审核**由开关决定 —— 见上面 ``_unauthorized`` 的说明。
            return _unauthorized("unauthorized_command", name)
        #: ★★ 2026-10-12 安全审计：**非管理员命令**必须核对提及。
        #:
        #: 手打的 `@任意文本` 与伪造的 `<@任意文本>` **不是真提及** —— 它们既解析不到人，
        #: 又能把任意内容夹带进"已成形参数"，让整条消息判成命令、**完全跳过内容审核**
        #: （实测：`群守卫我是谁 @违规话术`、`@违规话术 群守卫我是谁` 都命中命令，
        #: 后者还靠 `strip_leading_mentions` 把开头的伪造提及剥掉，剥完就是一条干净命令）。
        #:
        #: 平台对**真提及**会给出结构化 `mentions`（实测 3875/3875 吻合），
        #: 那是成员**无法伪造**的信号 ⇒ 只认它：文本里凡有提及形态，
        #: 每个 `<@id>` 的 id 都必须在 `mentions` 里；任何裸 `@昵称` 一律不可核对。
        #: 有不可核对者 ⇒ **不算命令** ⇒ 返 ``None`` 落到后续门（与 v0.61.0 的
        #: "交回审查"一致），既不执行、也不跳过审核。
        #:
        #: ⚠️ 只对 **`admin_only=False`** 的命令加固：其余命令普通成员本就拿不到
        #: （走上面那条 `_unauthorized`），不构成成员绕过面；而管理员发的真命令
        #: 若被这条误挡，反而会失去回执（那正是 v0.62.0 修过的那类回归）。
        if not mentions_all_verified(
            envelope.text, getattr(envelope, "mentions", ()) or ()
        ):
            _log.info(
                "[N-Guard] 非管理员命令「%s」含无法核对的提及 —— 按普通发言送审，不执行",
                name,
            )
            return None
        return DispatchDecision(DispatchPlan.COMMAND, "command", name)


# 这里曾有一个 ``ScopeGate``（按 ``group_whitelist`` 判断"本群是否在生效范围"）。
# 它已被整体删除：「每群一份配置」本身就是生效范围 —— 没建过配置的群不审核，
# 由群配置功能注入的 ``ConfiguredGate`` 给出 ``group_not_configured`` 原因。
# 再叠一层"生效群"既多余，又容易让人以为"配了这里别处就不用配"。


class ExemptionGate:
    """豁免门：管理员与免审名单。"""

    name = "exemption"
    priority = 40

    def decide(self, envelope: MessageEnvelope, ctx: DispatchContext):
        policy = ctx.policy
        if policy.exempt_group_admin and envelope.role in (Role.OWNER, Role.ADMIN):
            return DispatchDecision(DispatchPlan.IGNORE, "exempt_group_admin")
        if policy.exempt_users and envelope.sender_ref in policy.exempt_users:
            return DispatchDecision(DispatchPlan.IGNORE, "exempt_user")
        return None


class CacheGate:
    """缓存门：复读去重 / 图片哈希缓存命中则跳过。

    去重服务属于后续阶段的功能；未装配时本门**不表态**（返回 ``None``），
    因此它现在就是一个"已就位的空槽"，不需要改动链条即可接入。
    """

    name = "cache"
    priority = 50

    def decide(self, envelope: MessageEnvelope, ctx: DispatchContext):
        dedup = ctx.extra.get("dedup") if isinstance(ctx.extra, Mapping) else None
        if dedup is None:
            return None
        if ctx.simulate:
            #: 模拟＝只跑不执行 ⇒ 必须走**只读**通路：``check(count_hit=False)``
            #: 返回一样的判定，但不递增命中计数、不落盘（见
            #: ``infra.dedup.RepeatDedup.check``）。不这样的话"命中一次"就会
            #: 写一次 ``dedup_cache``，"零写入"是假话。
            #: 与 :class:`PlatformScopeGate` 同风格：**不产生副作用，但要记账**，
            #: 让面板能解释"这一门在模拟里没有副作用"。
            ctx.notes.append("gate:cache:readonly:simulate")
            try:
                verdict = dedup.check(envelope, count_hit=False)
            except TypeError:
                #: 替身 / 旧实现不带只读参数 ⇒ **不表态**（绝不去走会写的那条路）。
                return None
            except Exception:
                return None
        else:
            try:
                verdict = dedup.check(envelope)
            except Exception:
                return None
        if verdict is None:
            return None
        if getattr(verdict, "suppress", False):
            return DispatchDecision(
                DispatchPlan.IGNORE,
                f"dedup_hit:{getattr(verdict, 'fingerprint', '')}",
            )
        return None


#: 内置分发链的构成。新增分发器 = 在这里加一项（或在 Feature 里注册）。
BUILTIN_DISPATCHERS: tuple[Dispatcher, ...] = (
    EnabledGate(),
    PlatformGate(),
    # 紧跟平台类型门：先把"不是 QQ 开放平台"的挡掉，再判断"是不是本插件
    # 该管的那个实例"。它必须排在 EventDedupGate 之前 —— 未启用实例的消息
    # 不该去污染事件去重缓存（也无意义），也不该进入命令通道。
    PlatformScopeGate(),
    EventDedupGate(),
    CommandGate(),
    ExemptionGate(),
    CacheGate(),
)
