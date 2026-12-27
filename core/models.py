"""领域模型 —— 纯数据结构，零平台依赖。

本模块不得 import astrbot / botpy / 任何平台 SDK。

约定：所有模型都是 **frozen dataclass**（不可变）。
不可变的好处是可以在多个协程之间自由传递而不用担心被就地改写，
这对一个「一条消息同时触发多条规则、多条规则并发评估」的流水线非常重要。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Mapping, Sequence

# ---------------------------------------------------------------------------
# 枚举
# ---------------------------------------------------------------------------


class Verdict(str, Enum):
    """单条规则对一条消息的判定结论。"""

    PASS = "pass"              # 明确合规
    VIOLATION = "violation"    # 明确违规 —— 唯一构成处置依据的结论
    SUSPECT = "suspect"        # 可疑但不构成处置依据（例如疑似提示词注入）
    UNDECIDED = "undecided"    # 未判定：规则未启用 / 超时 / 失败 / 模型输出非法

    @property
    def is_decided(self) -> bool:
        """是否给出了有效结论（PASS / VIOLATION / SUSPECT 都算）。"""
        return self is not Verdict.UNDECIDED


class ActionKind(str, Enum):
    """处置动作种类。顺序即默认执行顺序（先轻后重）。"""

    WARN = "warn"
    RECALL = "recall"
    MUTE = "mute"
    NOTIFY = "notify"


class Role(str, Enum):
    """群成员角色。归一化后的取值，原始字符串一律不直接使用。"""

    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"
    UNKNOWN = "unknown"


# Stable provenance values stored with member role observations. These are
# implementation labels, never copied from a platform payload.
ROLE_SOURCE_QQ_GROUP_MESSAGE = "qq_group_message.author.member_role"
ROLE_SOURCE_GROUP_MESSAGE = "group_message.role"
PROFILE_SOURCE_QQ_GROUP_MESSAGE = "qq_group_message.author"
PROFILE_SOURCE_GROUP_MESSAGE = "group_message.sender_name"


class AttachmentKind(str, Enum):
    """附件种类。由平台给的内容类型（MIME）归一化而来。"""

    IMAGE = "image"
    VOICE = "voice"
    VIDEO = "video"
    FILE = "file"
    UNKNOWN = "unknown"


#: 操作结果码。**所有**平台调用与处置动作都必须落到其中一个码上。
#: 新增码时必须同时更新 tests/test_models.py 里的全集断言。
CODE_OK = "ok"
CODE_NOT_SUPPORTED = "not_supported"
CODE_EXPIRED = "expired"
CODE_PERMISSION_DENIED = "permission_denied"
CODE_RATE_LIMITED = "rate_limited"
CODE_TIMEOUT = "timeout"
CODE_FAILED = "failed"
CODE_SKIPPED = "skipped"
CODE_DRY_RUN = "dry_run"
CODE_DISABLED = "disabled"

#: **「能力未开通」不是「故障」。**
#:
#: QQ 开放平台的错误码 11253 含义是「应用无接口访问权限 —— 该接口仅白名单机器人可用」。
#: 本项目刻意把它与 ``permission_denied`` / ``failed`` **分开**：授权收紧是一种
#: 合理的部署姿态（甚至时常是更安全的默认），如实说"这个能力还没有"，而不是
#: 把它当成错误去告警 —— 那会把合理部署误判成故障。
CODE_NOT_ENABLED = "not_enabled"

ALL_RESULT_CODES = frozenset(
    {
        CODE_OK,
        CODE_NOT_SUPPORTED,
        CODE_EXPIRED,
        CODE_PERMISSION_DENIED,
        CODE_RATE_LIMITED,
        CODE_TIMEOUT,
        CODE_FAILED,
        CODE_SKIPPED,
        CODE_DRY_RUN,
        CODE_DISABLED,
        CODE_NOT_ENABLED,
    }
)


# ---------------------------------------------------------------------------
# 入站消息
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RawInbound:
    """**未经校验**的入站消息。

    每个字段都是 ``Any``，因为调用方（平台适配层）是直接从 AstrBot 事件对象上
    "抄" 出来的，其类型完全不可信 —— 可能是 ``None``、``int``、超长字符串，
    甚至是框架内部对象。

    这里刻意不做任何清洗。校验由 :mod:`core.validator` 统一负责，
    这样「零信任」只有一个入口，便于审计与测试。
    """

    platform: Any = None
    platform_id: Any = None
    group_ref: Any = None
    sender_ref: Any = None
    sender_name: Any = None
    message_id: Any = None
    text: Any = None
    timestamp: Any = None
    role: Any = None

    #: 以下四项来自 QQ 开放平台的事件体，**全部不可信**：
    #: ``message_type``（0 文本 / 3 卡片 / 101 并行 / 102 聊天记录 / 103 引用）、
    #: ``attachments``（图片/语音/视频/文件）、``ark_data``（结构化卡片）、
    #: ``msg_elements``（引用与嵌套内容，**递归结构**）。
    message_type: Any = None
    attachments: Any = None
    ark_data: Any = None
    msg_elements: Any = None

    #: 平台结构化给出的「被 @ 用户列表」（``[]User``，不含 @ 机器人自身）。
    #: 比从正文里正则抠 ``<@openid>`` 可靠，因此优先使用（见
    #: ``core/collect_mention.py``）。同样是**不可信输入**，逐项白名单校验。
    mentions: Any = None

    #: 「被引用消息标识」的**原始候选值**，同样不可信。
    #: 适配层若能**直接**给出（例如私有协议的反查结果）就填这里；QQ 开放平台
    #: 不暴露此字段，官方适配器恒不填 —— 此时由 :mod:`core.collect_quote`
    #: 从 ``msg_elements`` 的引用元素里**尽力提取**（可能为空）。
    quoted_message_id: Any = None

    #: **本条消息自己的「可引用 ID」**（QQ 开放平台叫 ``msg_idx``，形如 ``REFIDX_…``）。
    #:
    #: ⚠️ 它与 :attr:`message_id`（``ROBOT1.0_…``）是**两个不同的值，互不通用**：
    #:
    #: * ``message_id`` = 事件 ``d.id`` ⇒ 用于**被动回复**的 ``msg_id``；
    #: * ``quote_ref``  = ``message_scene.ext`` 的 ``msg_idx`` ⇒
    #:   用于**引用展示**的 ``message_reference.message_id``。
    #:
    #: 2026-10-05 用户报「粘贴上相应的 ID 之后，并没有引用那条消息」，
    #: 根因就是把前者当成了后者、且发送时**根本没有发** ``message_reference``。
    #: 已用运行库数据自证语义，依据见
    #: :func:`adapters.qq_content.extract_quote_ref`。
    quote_ref: Any = None

    #: **平台原始 payload 本体**（QQ 开放平台的 ``raw_message.raw_data``，
    #: 一个完整的 dict：``attachments`` / ``ark_data`` / ``msg_elements`` 全在里面）。
    #:
    #: 为什么要把**整个**原始结构带出来，而不是继续只取子字段：
    #: 半年前那次"转发聊天记录到底能拿到多少"的排查，只能靠日志里被截断的
    #: 渲染文本反推 —— 因为**原始结构从来没有落过盘**。事后想复核
    #: "平台到底发了什么"，一个字都找不到。
    #:
    #: 使用纪律（**硬约束**）：
    #: * 它**未经** :mod:`core.validator` 清洗，**绝不允许**被判定逻辑读取 ——
    #:   那等于在零信任防线上开一个后门（绕过了长度截断、类型校验、
    #:   递归深度限制）。它只服务 **留痕 / 追溯 / 邮件附件** 三件事；
    #: * 因此它**不会**进入 :class:`MessageEnvelope`，而是走
    #:   :attr:`core.context.ReviewContext.raw_payload` —— 让"未校验数据"
    #:   与"已校验模型"在类型上就分开，而不是靠注释提醒。
    raw_data: Any = None
    member_nickname: Any = None
    sender_avatar: Any = None
    role_source: Any = None


@dataclass(frozen=True)
class MessageEnvelope:
    """**已校验**的入站消息 —— 领域层内部流通的唯一消息形态。

    不变量（由 :func:`core.validator.validate_inbound` 保证，测试逐条断言）：

    * ``platform`` / ``platform_id`` / ``group_ref`` / ``sender_ref`` 均为非空字符串；
    * 所有字符串字段均已剥离控制字符与不可见字符，并截断到配置上限；
    * 不存在孤立代理项（lone surrogate），可安全编码为 UTF-8；
    * ``timestamp`` 为 float，且落在 ``[0, now + 300]`` 区间内；
    * ``role`` 一定是 :class:`Role` 的成员。
    """

    platform: str
    platform_id: str
    group_ref: str
    sender_ref: str
    sender_name: str
    message_id: str
    text: str
    timestamp: float
    role: Role = Role.UNKNOWN

    #: 平台的消息内容类型（0 文本 / 3 卡片 / 101 并行 / 102 聊天记录 / 103 引用）。
    #: **未知取值不丢弃**：采集阶段会照常审 content 与附件，只是记一条诊断。
    message_type: int = 0

    #: 附件（图片 / 语音 / 视频 / 文件）。
    attachments: tuple[Attachment, ...] = ()

    #: 结构化卡片。非卡片消息为 ``None``。
    card: Card | None = None

    #: 引用 / 聊天记录 / 并行消息里提取出的文本片段（嵌套已摊平）。
    quoted: tuple[str, ...] = ()

    #: 平台结构化给出的「被 @ 成员标识」（逐项白名单校验、去重、有上限）。
    #: 优先于从正文正则抠取；为空表示平台没给或没 @ 到人（见
    #: ``core/collect_mention.py::resolve_mentioned_ids``）。
    mentions: tuple[str, ...] = ()

    #: 引用/聊天记录的内容是否**因为上限没读完**。
    #: 为什么需要它：超限时静默丢弃会让调用方把 ``quoted`` 当成被引用内容的全集，
    #: 于是基于片段给出"没问题" —— 那个结论本身是错的。这个布尔会变成一条
    #: **给管理员的信号**（"这条没被完整审核，请人工看一眼"），而不是写进送审文本
    #: 去告诉模型（见 ``core/collect.py::compose_audit_text_ex``）。
    quoted_truncated: bool = False

    #: 引用/聊天记录**没读完**的**细分原因**（``core.collect_nested`` 的 ``REASON_*``：
    #: ``depth`` / ``count`` / ``budget`` / ``text`` / ``over_cap``）。
    #: 为什么单列一个字段：一个布尔说不清是"**单段超长被截**"还是"**段数 / 嵌套层数
    #: 超限**"，而上层给管理员的告警邮件必须说对归因 —— 把前者写成后者，管理员会看到
    #: "1（上限 20）"却收到告警，直接判定成误报（2026-10-07 用户报的真实缺陷）。
    #: **不变量**：与 :attr:`quoted_truncated` 恒等价（``bool(reasons) == truncated``）。
    quoted_truncated_reasons: tuple[str, ...] = ()

    #: **发送者自己的正文是否被单段上限截短**（``core.validator.sanitize_text`` 处）。
    #:
    #: 为什么必须单列：此前 ``sanitize_text`` 结尾 ``text[:max_len]`` 是**静默截断** ——
    #: 正文后半段从没进过模型、也从没被告警（2026-10-07 真机实测 8 条超 2000 字，
    #: 最长 15149 字）。这正是本项目最忌讳的"看起来审过了、实际只审了半截"。
    #: 有了它，上层才能产出 ``REASON_TEXT_CLIPPED`` 如实告知管理员。
    text_truncated: bool = False

    #: 「被引用消息标识」：从 ``msg_elements`` 的引用元素里**尽力提取**并用白名单
    #: （``[A-Za-z0-9_\\-]{1,64}``）校验后的值。**可能为空** —— 平台没有「按 id
    #: 反查消息」的接口，官方也未承诺引用元素一定带可反查标识（见
    #: ``docs/PLATFORM-CAPABILITY.md``）。它只用于本地「最近带图消息」缓存的反查键；
    #: 为空时上层如实降级为"请直接发图"，绝不假装成功。
    quoted_message_id: str = ""

    #: :attr:`quoted_message_id` 的**判定档**（``core.collect_quote`` 的 ``QK_*``）：
    #: ``refidx`` = 拿到了**可反查**的标识；``opaque`` = 平台给了但**不可反查**；
    #: ``""`` = 这条消息压根不是引用。
    #:
    #: ★ 为什么必须单列（2026-10-12 用户实测）：旧代码只有"有值 / 无值"两态，
    #: 于是把「**引用了、但平台没给可反查的标识**」与「**没引用**」混成同一句
    #: 「没看到你引用了哪条消息」—— 用户被指向错误的方向（他确实引用了）。
    #: **归因错误的提示比没有提示更糟。**
    #:
    #: 判定在 ``core.validator.validate_inbound`` 里产生：先走权威路径
    #: （``message_scene.ext`` 的 ``ref_msg_idx``），再退回 ``msg_elements`` 的
    #: 引用元素尽力提取；两条都拿不到、但这消息**显示成引用**（``message_type == 103``）时
    #: 记 ``opaque`` —— 只说"这次没给可用标识"，绝不说"你没引用"。
    quoted_ref_kind: str = ""

    #: **用于按正文反查的被引用正文**（尽力取得，可能为空）。
    #:
    #: 来源优先级（2026-10-13 实测后定）：msg_elements 两种形态都试
    #: （结构化 ⇒ content 即正文；扁平串 ⇒ 第一个 [消息内容]）
    #: ＞ parallel_message.msg_nodes[*].content（用户指出；带 @显示名，
    #: 与库里的 <@openid> 形态有偏差，故只作兜底）。
    #: 实测唯一命中率 77.5% vs 69.5%；**不做并集**（多了只会多出歧义）。
    quoted_target_text: str = ""

    #: 被引用目标的结构化附件（引用元素自带、已按采集层规则校验）。
    #: 可用于提取图片文件名做本地回查，或让引用拉黑直接下载被引用图片。
    quoted_target_attachments: tuple[Attachment, ...] = ()

    #: **本条消息自己的「可引用 ID」**（``REFIDX_…``，已按实测字符集校验）。
    #:
    #: 用途只有一个：当**别的**消息要引用本条时，把本值填进
    #: ``message_reference.message_id``。面板「原始记录」把它显示出来、
    #: 并提供"引用回复"一键入口，正是为了不让人去手工搬运这 135 个字符。
    #:
    #: 与 :attr:`message_id` **不是一回事**（前者给引用、后者给被动回复），
    #: 详见 :attr:`core.models.RawInbound.quote_ref` 的说明。
    quote_ref: str = ""
    member_nickname: str = ""
    sender_avatar: str = ""
    role_source: str = ""
    #: 超过附件数量上限的部分不得被当作已审核，避免缓存残缺的结论。
    omitted_attachments: int = 0

    @property
    def identity_key(self) -> str:
        """复合身份键 ``<platform_id>:<group_ref>``。

        QQ 开放平台给的是**不透明 openid**，永远不等于真实群号，
        因此绝不能拿它跟任何"真实号"做等值比较，只能整体作为键使用。
        """
        return f"{self.platform_id}:{self.group_ref}"

    @property
    def sender_key(self) -> str:
        """发送者复合键 ``<platform_id>:<group_ref>:<sender_ref>``。"""
        return f"{self.platform_id}:{self.group_ref}:{self.sender_ref}"


# ---------------------------------------------------------------------------
# 规则判定
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RuleResult:
    """一条规则对一条消息的判定结果。

    ``suspect`` 的语义是「疑似提示词注入或结构性可疑」。它**不影响是否处置**，
    但会**禁止写缓存** —— 否则攻击者可以先发一条被模型误判为合规的注入消息，
    再反复发同样的内容命中缓存从而完全绕过审核。
    """

    rule: str
    verdict: Verdict = Verdict.UNDECIDED
    severity: int = 0
    category: str = ""
    reason: str = ""
    suspect: bool = False
    elapsed_ms: int = 0

    #: LLM 判定指出的「参与本次违规的历史条目编号」（1 起，顺序与送审上下文一致）。
    #: 放在这里而不是塞进 ``materials``：它是**本条规则的产出**，
    #: 下游（连带撤回目标阶段）只需按规则结论读取，不必猜测哪个阶段写了 materials。
    #: 只有语义判定规则会填；本地规则恒为空。
    context_violations: tuple[int, ...] = ()

    #: 图片黑名单按表汇总。决策层将它与文字、OCR 命中合并，
    #: 每种动作只执行一次，禁言时长取勾选禁言的表中的最大值。
    hit_lists: tuple[Mapping[str, Any], ...] = ()

    # -- 构造快捷方式（保证字段填法一致，避免各处手写出错）----------------

    @classmethod
    def passed(cls, rule: str, *, elapsed_ms: int = 0) -> "RuleResult":
        return cls(rule=rule, verdict=Verdict.PASS, elapsed_ms=elapsed_ms)

    @classmethod
    def violation(
        cls,
        rule: str,
        *,
        severity: int,
        category: str,
        reason: str = "",
        suspect: bool = False,
        elapsed_ms: int = 0,
        context_violations: Sequence[int] = (),
        hit_lists: Sequence[Mapping[str, Any]] = (),
    ) -> "RuleResult":
        return cls(
            rule=rule,
            verdict=Verdict.VIOLATION,
            severity=int(severity),
            category=str(category)[:64],
            reason=str(reason)[:256],
            suspect=bool(suspect),
            elapsed_ms=elapsed_ms,
            context_violations=tuple(int(i) for i in context_violations),
            hit_lists=tuple(dict(item) for item in hit_lists),
        )

    @classmethod
    def suspect_hit(
        cls, rule: str, *, category: str, reason: str = "", elapsed_ms: int = 0
    ) -> "RuleResult":
        return cls(
            rule=rule,
            verdict=Verdict.SUSPECT,
            category=str(category)[:64],
            reason=str(reason)[:256],
            suspect=True,
            elapsed_ms=elapsed_ms,
        )

    @classmethod
    def undecided(
        cls, rule: str, *, reason: str = "", elapsed_ms: int = 0
    ) -> "RuleResult":
        return cls(
            rule=rule,
            verdict=Verdict.UNDECIDED,
            reason=str(reason)[:256],
            elapsed_ms=elapsed_ms,
        )


@dataclass(frozen=True)
class JudgeVerdict:
    """LLM 语义判定的**结构化输出**。

    模型返回的原始文本是**不可信**的：可能畸形、可能被提示词注入诱导。
    只有成功解析并通过严格字段校验（含 ``violation`` 必须是真 bool）之后，
    才会被构造成本对象。任何一步失败都意味着「未判定」，而不是「合规」。
    """

    violation: bool
    severity: int
    category: str
    reason: str

    #: 模型指出的「参与本次违规的历史条目编号」（1 起，对应送审上下文的 #N）。
    #: 解析时**容错**：字段缺失 / 类型畸形 / 编号越界一律丢弃并留痕，绝不抛异常。
    context_violations: tuple[int, ...] = ()


@dataclass(frozen=True)
class DedupVerdict:
    """复读去重的查询结果。

    ``force_review`` 的语义是「命中次数已达上限，本次强制重新送审」。
    它与 ``suppress`` **互斥**：达到上限时 ``suppress`` 必须为 ``False``，
    否则复读豁免会变成一条永久绕过审核的通道。
    """

    hit: bool = False
    suppress: bool = False
    fingerprint: str = ""
    force_review: bool = False
    hits: int = 0

    @classmethod
    def miss(cls) -> "DedupVerdict":
        return cls(hit=False, suppress=False)

    @classmethod
    def suppressed(cls, fingerprint: str, hits: int) -> "DedupVerdict":
        return cls(hit=True, suppress=True, fingerprint=fingerprint, hits=hits)

    @classmethod
    def review_again(cls, fingerprint: str, hits: int) -> "DedupVerdict":
        return cls(
            hit=True,
            suppress=False,
            fingerprint=fingerprint,
            force_review=True,
            hits=hits,
        )


@dataclass(frozen=True)
class HistoryEntry:
    """一条历史发言（用于上下文审核）。

    **只保留判定所需的最小字段。** 刻意不存整个 ``MessageEnvelope`` ——
    历史缓存是"为了判定"而存在的，多存一个字段就多一份隐私暴露面。
    """

    message_id: str
    sender_name: str
    text: str
    timestamp: float


@dataclass(frozen=True)
class RecallTarget:
    """一条待撤回的历史消息。"""

    message_id: str
    age_seconds: float
    text: str = ""


@dataclass(frozen=True)
class Attachment:
    """一条消息携带的附件（图片 / 语音 / 视频 / 文件）。

    依据一手文档：图片、语音、视频、文件**不通过 ``message_type`` 表示**，
    而是通过附件数组，用 ``content_type`` 区分。
    """

    kind: AttachmentKind = AttachmentKind.UNKNOWN
    content_type: str = ""
    url: str = ""
    filename: str = ""
    size: int = 0
    width: int = 0
    height: int = 0
    #: 语音消息**平台自带**的 ASR 参考结果 —— 语音审查不必自建 STT。
    asr_text: str = ""
    #: 语音的 WAV 版本地址（SILK 转码后）。
    wav_url: str = ""


@dataclass(frozen=True)
class Card:
    """结构化卡片（ARK）消息。

    ``ark_type`` 是**有限枚举**，但平台会不断加新类型，因此绝不能穷举它。
    真正能用的是 **``content`` 里的文本化摘要** 与 **``fields`` 的自由键值对** ——
    这两者对新卡片类型天然免疫。
    """

    ark_type: str = ""
    ark_name: str = ""
    prompt: str = ""
    fields: tuple[tuple[str, str], ...] = ()

    @property
    def field_text(self) -> str:
        """把 ``fields`` 摊平成一行行文本（供送审用）。"""
        return "\n".join(f"{key}: {value}" for key, value in self.fields if value)


@dataclass(frozen=True)
class MediaResult:
    """一次素材获取的结果。

    素材（图片）必须**在消息当下**取字节：平台给的附件 URL 有时效
    （``file_info`` 带 ``ttl``），过期就取不到了 —— 所以不能"稍后异步处理"。
    """

    ok: bool = False
    data: bytes = b""
    code: str = "ok"
    detail: str = ""

    @classmethod
    def success(cls, data: bytes) -> "MediaResult":
        return cls(ok=True, data=data, code="ok")

    @classmethod
    def failure(cls, code: str, detail: str = "") -> "MediaResult":
        return cls(ok=False, code=code, detail=detail)


# ---------------------------------------------------------------------------
# 决策与执行
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    """决策引擎对全部规则结论的汇总结果。"""

    violated: bool = False
    severity: int = 0
    category: str = ""
    reason: str = ""
    actions: tuple[ActionKind, ...] = ()
    rule_names: tuple[str, ...] = ()
    suspect: bool = False

    @classmethod
    def allow(cls, *, rule_names: tuple[str, ...] = ()) -> "Decision":
        return cls(violated=False, rule_names=rule_names)


@dataclass(frozen=True)
class ActionResult:
    """单个处置动作的执行结果。

    ``step`` 是动作名（``recall`` / ``mute`` / ``warn`` / ``notify``），
    ``code`` 必须落在 :data:`ALL_RESULT_CODES` 中。
    """

    step: str
    ok: bool
    code: str = CODE_OK
    detail: str = ""
    #: 本轮“无需执行/未达条件”的跳过（不是失败）。动作证据与总览必须区分。
    skipped: bool = False

    @property
    def status(self) -> str:
        """``ok`` / ``skipped`` / ``failed`` —— 证据与总览的唯一口径。"""
        if self.ok:
            return "ok"
        return "skipped" if self.skipped else "failed"

    @classmethod
    def success(cls, step: str, detail: str = "") -> "ActionResult":
        return cls(step=step, ok=True, code=CODE_OK, detail=detail)

    @classmethod
    def skip(cls, step: str, code: str = CODE_SKIPPED, detail: str = "") -> "ActionResult":
        """“本轮不需要做/条件未满足”——**不是失败**，不计入失败数。"""
        if code not in ALL_RESULT_CODES:
            code = CODE_SKIPPED
        return cls(step=step, ok=False, code=code, detail=detail, skipped=True)

    @classmethod
    def failure(cls, step: str, code: str, detail: str = "") -> "ActionResult":
        if code not in ALL_RESULT_CODES:
            code = CODE_FAILED
        return cls(step=step, ok=False, code=code, detail=detail)


@dataclass(frozen=True)
class GroupAdminPermission:
    """机器人群管理员权限快照，None 表示平台没有给出可用的授权状态。"""

    permission: str
    group_authorized: bool | None = None


@dataclass(frozen=True)
class GroupProfile:
    """一次「群资料」查询的结果（``/info`` 与 ``/bot_state`` 合并）。

    ⚠️ 两个接口**各自独立成败**：``/info`` 拿不到群名不该让
    ``/bot_state`` 的接收设置也一起丢掉 —— 后者恰恰是排查
    "群里发消息机器人没收到" 的关键信息。所以用 ``info_ok`` /
    ``bot_state_ok`` 分别记录，``code`` 只表示**主**错误码。
    """

    group_ref: str = ""
    ok: bool = False
    info_ok: bool = False
    bot_state_ok: bool = False
    code: str = CODE_FAILED
    detail: str = ""
    name: str = ""
    member_num: int = 0
    finger_memo: str = ""
    class_text: str = ""
    tags: tuple[str, ...] = ()
    recv_msg_setting: str = ""
    member_role: str = ""
    allow_proactive_msg: bool = False
    joined_at: str = ""
    fetched_at: float = 0.0
    owner_openid: str = ""
    owner_union_openid: str = ""
    admin_permissions: tuple[GroupAdminPermission, ...] = ()


@dataclass(frozen=True)
class PipelineOutcome:
    """一次完整流水线处理的结果。用于日志、计数与自检台展示。"""

    accepted: bool = False
    envelope: MessageEnvelope | None = None
    decision: Decision | None = None
    results: tuple[RuleResult, ...] = ()
    action_results: tuple[ActionResult, ...] = ()
    skip_reason: str = ""
    warnings: tuple[str, ...] = ()

    #: 分发结果（``DispatchPlan`` 的值）。空串表示尚未走到分发。
    plan: str = ""

    #: 命令通道的回复文本（非命令消息为空串）。
    command_reply: str = ""

    #: Durable command audit row. The platform reply path fills its delivery code.
    command_audit_id: int = 0

    #: **普通成员发无权限命令**这条路的结果（见 ``DispatchPlan.UNAUTHORIZED_COMMAND``）。
    #: 取值是**如实口径**，不许压成一句"处理了"：
    #:   * ``""``            —— 没走这条路
    #:   * ``"disabled"``    —— 开关没开 ⇒ 只是不响应，没有撤回
    #:   * ``"recalled"``    —— 平台**已接受**撤回请求（⚠️ 不等于"消息一定没了"）
    #:   * ``"recall_failed:<原因>"`` —— 撤回失败（平台拒绝 / 无权限 / 超时…）
    #: 为什么要区分"已接受"与"一定生效"：本项目栽过 —— 平台受理 ≠ 效果发生。
    unauthorized_recall: str = ""

    #: 各阶段留下的诊断信息（"为什么被这样处理"的唯一答案来源）。
    diagnostics: tuple[str, ...] = ()

    @property
    def violated(self) -> bool:
        return bool(self.decision and self.decision.violated)


@dataclass(frozen=True)
class RuleContext:
    """传给规则评估的只读上下文。

    刻意只放「规则需要知道、但不该自己去找」的东西：配置快照、时间源、
    本群的历史计数，以及**采集阶段产出的材料**。
    规则**不允许**直接访问平台或数据库。
    """

    settings: Any = None
    #: 本群此刻生效的策略快照。
    #:
    #: 为什么规则层需要它：**提示词与判定模型是"每群一份配置"管辖的字段**，
    #: 从 ``settings`` 读到的是全局值 —— 于是群配置里写的提示词**永远不会生效**。
    #: 加这个字段之前就是这样：群配置的 `judge_system_prompt` 被算出来了，
    #: 但语义判定读的是全局那个，群里的那份被丢掉（真机上验证过）。
    #: 规则仍**不允许**读 settings 里那些"群管辖"的键。
    policy: Any = None
    now: float = 0.0
    group_strike_count: int = 0
    extra: Mapping[str, Any] = field(default_factory=dict)

    #: 采集阶段产出的材料。当前有 ``audit_text``（合成后的送审文本）
    #: 与 ``context``（同一发送者的近期发言）；将来会加图片等。
    materials: Mapping[str, Any] = field(default_factory=dict)
