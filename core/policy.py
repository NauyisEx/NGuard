"""策略层 —— 把"配置"翻译成"本群此刻生效的策略"。

为什么要有这一层
----------------
旧项目把分群覆盖的语义散落在 50 个字段上（三态 int、叠加、完全替代、
数值 0 沿用…），每个消费点各自实现一遍，于是同一个字段在不同地方
语义不一致 —— 这是"改 A 坏 B"的温床。

新设计把这件事收敛成两件事：

* :class:`EffectivePolicy` —— 一个**不可变的策略快照**，阶段只读它；
* :class:`PolicyResolver` —— 唯一的"全局默认 + 覆盖"实现处。

**阶段不允许直接读 ``Settings``。** 这样加一个策略字段、或引入分群覆盖，
都不需要改任何阶段代码。

分群策略层在每条消息到达时合并默认模板和本群设置，再判断是否处于每日审核时段。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from . import review_defaults as defaults
from .decision import DEFAULT_ACTIONS
from .ducktype import is_effective_policy
from .models import ActionKind

#: 处置模式取值。
#: 连带撤回范围的两个取值（与内部设置 schema 的 options 一致）。
#: designated = 只撤模型指认参与违规的那几条；window = 窗口内全撤。
RECALL_SCOPE_DESIGNATED = "designated"
RECALL_SCOPE_WINDOW = "window"

@dataclass(frozen=True)
class EffectivePolicy:
    """本群此刻生效的完整策略快照。

    刻意做成"扁平、显式"的一坨字段，而不是层层嵌套的对象图 ——
    阶段读它的时候一眼能看全，也不需要 ``getattr`` 链。
    """

    # -- 总控 ---------------------------------------------------------------
    enabled: bool = True
    dry_run: bool = False

    #: 本群是否已建过配置。未配置的群**不审核**（每群一份配置的直接推论），
    #: 但要能被分发层识别并给出 ``group_not_configured``，而不是悄悄当没发生。
    #: 默认 True：没有策略层的调用方（大量单测、直连场景）行为不变。
    group_configured: bool = True
    #: 本群审核开关（群配置里的），与插件总开关 ``enabled`` 正交。
    review_enabled: bool = True
    #: 本群每天定时审核时段开关与边界（服务器本地时间，HH:MM）。
    review_schedule_enabled: bool = False
    review_schedule_start: str = "23:00"
    review_schedule_end: str = "06:00"
    #: 群策略层计算的当前时段状态；没有启用定时审核时为 True。
    review_schedule_active: bool = True

    # -- 生效范围 -----------------------------------------------------------
    #: 免审成员。**群配置管辖**：由每个群自己的名单决定，不再全局下放。
    exempt_users: tuple[str, ...] = ()
    exempt_group_admin: bool = False

    #: ★ v0.67.0：**本群管理员名单**（成员标识）。由 ``group_admins`` 表填充
    #: （``infra/grouppolicy.py`` 的 ``PolicyResolver.apply`` 注入），
    #: **刻意不写进 ``group_policies``**——那张表"有一行"就等于"这个群归机器人管"，
    #: 为了加个管理员把审核打开是硬伤。
    #: 判定顺序见 :func:`core.commands.is_admin`。
    admin_refs: tuple[str, ...] = ()

    # -- 判定通道 -----------------------------------------------------------
    # 注：删除过 ``group_whitelist``（哪些群生效）与 ``link_*``（链接黑白名单）
    # 字段 —— 前者的职责由「每群一份配置」承担，后者整条链接通道已被移除。
    review_card: bool = True
    collect_max_audit_chars: int = defaults.AUDIT_CHARS

    # -- 图片哈希黑名单 -----------------------------------------------------
    image_blacklist_enable: bool = True
    image_hash_max: int = defaults.HASH_IMAGES
    image_max_bytes: int = defaults.IMAGE_MB * 1024 * 1024
    image_timeout: float = 10.0
    #: 感知哈希（pHash）开关。开 = 除了 sha256 精确比对，还做"同一张图、
    #: 字节可以不同"的相似比对（QQ 会重新编码图片，只比 sha256 必然漏）。
    #: 关 = 行为完全等同改造前（只比 sha256 前缀）。
    image_phash_enable: bool = True
    #: 感知哈希的精度：256 位指纹允许差多少位仍算同一张。见 core/keys.py 的取值依据。
    image_phash_max_distance: int = 16
    # -- 图片送审（视觉判定）------------------------------------------------
    #
    # 字段名与配置键、群配置字段**三者同名** —— 少一层翻译就少一处漂移。
    # 体积一律按 MB 存，换算只在使用点做一次。
    vision_image_max: int = defaults.VISION_IMAGES
    vision_total_max_mb: int = defaults.VISION_TOTAL_MB
    vision_normalize_enable: bool = True
    vision_supported_formats: tuple[str, ...] = ("jpeg", "jpg", "png", "webp", "gif")
    vision_convert_format: str = "jpeg"
    vision_convert_max_side: int = defaults.VISION_MAX_SIDE
    vision_convert_quality: int = 85
    regex_enabled: bool = False
    regex_patterns: tuple[str, ...] = ()
    llm_enabled: bool = True
    judge_provider_id: str = ""
    #: 专用审图模型。与 ``judge_provider_id`` 同一处理方式：**群级字段**，
    #: 全局那份只作为"没有分群策略层"时的直连默认值。带图的消息才用它。
    vision_provider_id: str = ""
    judge_system_prompt: str = ""

    #: 判定模型的**降级顺序**（备用模型链）。**群级字段**。
    #:
    #: 用户 2026-10-05 的要求：第三方中转站经常不稳定，希望"按我要求的顺序"
    #: 依次调用多个模型，前一个不通才用后一个 —— 这样平时能一直用最便宜的那个。
    #:
    #: 与 ``judge_provider_id`` 的关系：**链首仍由** :func:`core.rules.llm_compose.pick_provider`
    #: 决定（它还要处理"带图时换审图模型"），本字段只提供**后续候选**。
    #: 所以空元组 = 与改造前行为完全一致（只用首选，不降级）。
    judge_fallback_providers: tuple[str, ...] = ()

    # -- 决策 ---------------------------------------------------------------
    min_severity: int = 5
    actions: tuple[ActionKind, ...] = DEFAULT_ACTIONS
    punish_enable: bool = True
    punish_threshold: int = 3
    #: 普通禁言固定时长（秒）。0 = 不做普通禁言；独立于递增禁言。
    mute_default_seconds: int = 0
    punish_durations: tuple[int, ...] = (60, 300, 1800, 7200)
    punish_max_seconds: int = 2_592_000
    punish_window_hours: int = 24

    # -- 处置 ---------------------------------------------------------------
    reminder_text: str = ""
    notify_email_enable: bool = False
    notify_email_to: str = ""

    # -- 上下文审核 ---------------------------------------------------------
    context_enabled: bool = False
    context_message_count: int = 5
    context_window_seconds: int = 300
    recall_context: bool = False
    recall_context_max: int = 5
    #: 连带撤回范围（``keys.RECALL_CONTEXT_SCOPE``）。默认 ``window``（窗口内全撤）
    #: —— 用户 2026-10-04 的决定：不把「撤干净」押在模型填不填字段上。
    recall_context_scope: str = RECALL_SCOPE_WINDOW

    # -- 规则通道开关（规则名 → 是否启用）----------------------------------
    #: 由 :func:`from_global` 填充。新增一条规则时，只需在那一处加一行，
    #: 不需要改任何阶段的代码 —— 这是"阶段不读配置"的关键实现。
    rule_flags: Mapping[str, bool] = field(default_factory=dict)

    #: 允许普通群成员引用消息并发送「群守卫举报」。默认关闭，按群显式开启。
    #: 放在字段序列末尾以保持旧位置参数的兼容性。
    allow_member_report: bool = False

    #: 举报命中多条精确相同的有效消息时，只有总数严格小于阈值才聚合处置。
    #: 这些阈值均为**分群配置**：同一发送者重复刷屏可放宽，多发送者更严格。
    report_same_sender_limit: int = 100
    report_multi_sender_limit: int = 30

    def rule_enabled(self, name: str, default: bool = True) -> bool:
        """按规则名回答本策略下这条规则是否启用。

        全局规则标志是总开关，部分规则还受群级开关约束。两者采用 AND，
        这样全局关闭不会被某个群的配置意外重新打开。
        """
        try:
            key = str(name)
            enabled = bool(self.rule_flags.get(key, default))
            group_field = {
                "llm": "llm_enabled",
                "image_blacklist": "image_blacklist_enable",
            }.get(key)
            if group_field is not None:
                enabled = enabled and bool(getattr(self, group_field, True))
            return enabled
        except Exception:
            return bool(default)


@runtime_checkable
class PolicyLayer(Protocol):
    """策略覆盖层。

    全局层之后依次应用；每层只能派生新策略，不得就地修改。
    分群设置和每日时段由 GroupPolicyLayer 应用。
    """

    name: str

    def apply(
        self, policy: EffectivePolicy, envelope: Any, settings: Any
    ) -> EffectivePolicy:
        ...


class PolicyResolver:
    """把配置解析成本群生效的策略。"""

    __slots__ = ("_layers",)

    def __init__(self, layers: Sequence[PolicyLayer] = ()) -> None:
        self._layers: tuple[PolicyLayer, ...] = tuple(layers)

    def resolve(self, envelope: Any, settings: Any) -> EffectivePolicy:
        """解析策略。

        **永不抛异常**：全局层或任何覆盖层出错都跳过该层并继续，
        最终至少返回一份默认策略 —— 绝不能因为"策略算不出来"而免审
        （那等于给攻击者留了一条"让配置读取失败"的绕过路径）。
        """
        try:
            policy = from_global(settings)
        except Exception:
            policy = EffectivePolicy()
        for layer in self._layers:
            try:
                candidate = layer.apply(policy, envelope, settings)
            except Exception:
                continue
            if is_effective_policy(candidate):
                policy = candidate
        return policy

    def layers(self) -> tuple[str, ...]:
        return tuple(getattr(layer, "name", "?") for layer in self._layers)


def with_overrides(policy: EffectivePolicy, **changes: Any) -> EffectivePolicy:
    """派生一个被覆盖的策略（供 PolicyLayer 实现使用）。"""
    return replace(policy, **changes)


def from_global(settings: Any) -> EffectivePolicy:
    """从全局配置构造策略。实现已搬到 :mod:`core.policy_global`（本文件贴着行数上限）。

    这里再导出一次，**调用方一行都不用改**。
    import 放在函数里：两边互相引用，顶层 import 会成环。
    """
    from .policy_global import from_global as _impl

    return _impl(settings)
