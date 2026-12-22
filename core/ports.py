"""端口（Ports）—— 领域层对外部世界的抽象接口。

这是**依赖倒置**的落点：

    core/（领域） ──依赖──▶ core.ports（抽象）
    adapters/（平台）、infra/（基础设施） ──实现──▶ core.ports

因此领域层永远不需要知道「撤回」到底是走 aiocqhttp 的 ``delete_msg``
还是 QQ 开放平台的 ``DELETE /v2/groups/{openid}/messages/{id}``。

**硬性约定**：所有端口方法的实现**都不允许把异常抛给领域层**。
失败必须返回结构化结果（``ActionResult`` / ``None``），
因为流水线里任何一个未捕获异常都会让整条消息处理挂掉。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from .models import (
    ActionResult,
    DedupVerdict,
    GroupProfile,
    HistoryEntry,
    JudgeVerdict,
    MediaResult,
    MessageEnvelope,
)


#: 邮件附件。放在端口层而不是 ``core.models``：它只在"发信"这一条链路上出现，
#: 不是领域模型的一部分（``core/models.py`` 的行数预算也已接近上限）。
#:
#: ``data`` 是**原始字节**（不是路径）—— 图片是从消息里下载到内存的，
#: 没有落盘；让端口自己去读文件会把"临时文件的生命周期"这个麻烦引进领域层。
@dataclass(frozen=True)
class MailAttachment:
    """一封邮件里附带的一个文件。"""

    filename: str
    data: bytes
    #: MIME 类型，例如 ``image/jpeg``。取不到时用 ``application/octet-stream``。
    mime: str = "application/octet-stream"

    def size(self) -> int:
        return len(self.data or b"")


# ---------------------------------------------------------------------------
# 平台能力
# ---------------------------------------------------------------------------

#: 本插件会消费的平台能力全集。
#: 只有真正被业务用到的能力才登记在此 —— 能力矩阵一旦臃肿，
#: 「哪些能力可用」这件事就会变得没人能一眼看清。
#:
#: 2026-10-02 独立评审后清理：``get_group_info`` 与 ``send_group_proactive``
#: 被移除 —— 它们**从来没有任何消费点**，只是让能力矩阵看起来更丰富。
#: 平台确实提供这些能力（见 ``docs/PLATFORM-CAPABILITY.md``），
#: 但"平台能做"与"我们要用"是两件事，后者才该出现在代码里。
#:
#: 2026-10-02 后续（同一日）：``get_group_info`` **重新引入**为
#: :data:`CAP_GROUP_INFO`。当时的删除判断没有错 —— 它确实没有消费点；
#: 现在出现了真实消费点（控制台要显示群聊名称，用户明确要求），
#: 因此按同一条纪律"有消费点才登记"把它加回来。留下这段历史是为了
#: 说明：**能力矩阵的增减都由"有没有人用"决定，而不是由平台有没有决定**。
CAP_SEND_GROUP = "send_group"
CAP_RECALL = "recall"
CAP_MUTE = "mute"
CAP_REMOVE_MEMBER = "remove_member"
CAP_GROUP_INFO = "group_info"
#: ★ v0.67.0（用户 2026-10-20 要求）：**入群申请的人工审批**。
#: 平台侧要求"机器人是该群管理员"，且只给"拉列表 + 同意/拒绝"两个接口 ——
#: **没有**新申请推送（要事件 Intent，AstrBot 没开）。所以本能力 = "可拉可批"。
CAP_JOIN_REVIEW = "join_review"

CAPABILITY_KEYS: tuple[str, ...] = (
    CAP_SEND_GROUP,
    CAP_RECALL,
    CAP_MUTE,
    CAP_REMOVE_MEMBER,
    CAP_GROUP_INFO,
    CAP_JOIN_REVIEW,
)

#: 入群审批准入动作（与平台字段逐字一致，别自己另造词）。
JOIN_OP_APPROVE = "approve"
JOIN_OP_DECLINE = "decline"


@dataclass(frozen=True)
class JoinRequestPage:
    """入群申请的**一页**。

    ``items`` 里是平台原始字段（不做改名）—— 上层负责落库与展示，
    **改名/裁剪只发生在展示层**：接口字段是外部契约，多一层映射就多一处漂移。

    ``code`` 用与 :class:`ActionResult` 同一套码（``permission_denied`` /
    ``not_enabled`` / ``not_supported`` / ``timeout`` …），面板据此给人话。
    """

    ok: bool = False
    code: str = ""
    detail: str = ""
    items: tuple[Mapping[str, Any], ...] = ()
    next_cursor: str = ""


@runtime_checkable
class PlatformPort(Protocol):
    """平台适配端口。"""

    #: 归一化平台名，例如 ``"qq_official"``。
    name: str

    def supports(self, capability: str) -> bool:
        """该平台是否支持某项能力。

        **必须 fail-closed**：能力未知、平台未知、参数非法一律返回 ``False``。
        宁可少做一个动作并如实告知，也不要发一个注定失败的请求。
        """
        ...

    async def send_group(
        self, group_ref: str, text: str, *, quote_ref: str = ""
    ) -> ActionResult:
        """向群聊发送纯文本消息。``quote_ref`` 非空时同时带引用（见下）。"""
        ...

    async def send_group_passive(
        self,
        group_ref: str,
        text: str,
        reply_to_message_id: str,
        *,
        quote_ref: str = "",
    ) -> ActionResult:
        """以「被动回复」形式发消息（QQ 开放平台对主动发送有限制）。

        实现应在被动失败时自动降级为主动发送，并在 ``detail`` 中如实说明降级。

        ⚠️ ``reply_to_message_id``（能不能发）与 ``quote_ref``（显不显示引用）
        是**两个独立的参数**，别合并：

        * ``reply_to_message_id`` —— 被动回复的凭据（事件 ``d.id``，5 分钟内），
          **本身不产生引用效果**；
        * ``quote_ref`` —— 被引用消息的「可引用 ID」（``REFIDX_…``），
          **决定这条消息是否显示成引用**；
        * 降级为主动发送时**只丢前者、保留后者**（两者本就无关，
          把引用一起丢掉会让用户看到"引用时有时无"且查不出原因）。
        """
        ...

    async def recall(
        self,
        group_ref: str,
        message_id: str,
        message_age_seconds: float | None = None,
    ) -> ActionResult:
        """撤回消息。

        Args:
            message_age_seconds: 消息已存在时长（秒）。**仅供实现参考 / 记日志，
                不得据此在本地拦下撤回**（2026-10-06 实测：官方文档的"2 分钟"
                在群聊里没有被执行，150 秒与 5702 秒的消息撤回都成功）。
                能不能撤由平台回答；平台若拒绝会回 ``40064004`` ⇒ 归成
                ``expired``，如实返回即可。
        """
        ...

    async def mute(self, group_ref: str, member_ref: str, seconds: int) -> ActionResult:
        """禁言群成员。``seconds <= 0`` 表示解除禁言。"""
        ...

    async def remove_member(self, group_ref: str, member_ref: str) -> ActionResult:
        """移除一个群成员。调用方必须在执行前完成严格确认。"""
        ...

    async def join_requests(
        self, group_ref: str, *, cursor: str = "", limit: int = 20
    ) -> JoinRequestPage:
        """拉取**入群申请**（一页）。

        ⚠️ **实现不得抛异常**；失败要给出 ``code``（平台未开通 / 不是管理员 / 超时…），
        面板据此说人话 —— **绝不允许把失败显示成"没有申请"**。
        """
        ...

    async def decide_join_request(
        self,
        group_ref: str,
        member_ref: str,
        *,
        op: str,
        join_request_id: str,
        reject_reason: str = "",
        blacklist: bool = False,
    ) -> ActionResult:
        """同意 / 拒绝一条入群申请（``op`` 取 :data:`JOIN_OP_APPROVE` / :data:`JOIN_OP_DECLINE`）。

        ``join_request_id`` **必须带上**：平台用它识别"哪一次申请"，
        不带就可能批到同一成员的另一次申请（这也是我们**幂等**的第二道保险）。
        """
        ...

    async def group_profile(self, group_ref: str) -> GroupProfile:
        """取群资料（群名称/人数/机器人接收设置/机器人角色）。

        **实现不得抛异常**：能力未开通返回 ``ok=False, code=CODE_NOT_ENABLED``，
        平台不支持返回 ``CODE_NOT_SUPPORTED``。面板要据 ``code`` 给出人话解释。
        """
        ...


# ---------------------------------------------------------------------------
# LLM
# ---------------------------------------------------------------------------


@runtime_checkable
class LlmPort(Protocol):
    """大模型调用端口 —— 刻意做得很薄。

    prompt 的构造、提示词注入防护、输出解析与校验**全部属于领域层职责**
    （见 ``core/rules/llm_rule.py``），这里只负责"把两段文本发出去、把文本收回来"。

    这样做的理由：换模型供应商时，防护逻辑一行都不用动。
    """

    async def chat(
        self,
        *,
        system_prompt: str,
        prompt: str,
        timeout: float,
        image_urls: Sequence[str] = (),
        provider_id: str = "",
        fallbacks: Sequence[str] = (),
    ) -> str | None:
        """返回模型回复的原始文本；任何失败（超时 / 未配置 / 异常）返回 ``None``。

        Args:
            provider_id: 用哪个模型。**由策略层解析后传进来**（"每群一份配置"下
                模型是群级字段）；留空表示"用端口自己的默认"。
            image_urls: 图片地址。**已核实** AstrBot 的 ``Provider.text_chat``
                本身就支持这个参数 —— 因此图片语义审查**不需要新增端口**，
                只需要把地址透传下去即可。空元组表示纯文本调用。
            fallbacks: **备选模型（有序，顺序即优先级）**。首选不成功时依次尝试。

                ⚠️ **这个参数必须留在契约里**，哪怕某个实现并不用它 ——
                判定层（:mod:`core.rules.llm`）只认 :class:`LlmPort`，
                它无从知道自己背后是"单模型实现"还是"降级链实现"。
                若契约不写这一项，降级链就得靠 ``**kwargs`` 兜住，
                而那会让"传错了参数名"变成静默失效。

                单模型实现（:class:`infra.llm.AstrBotLlm`）**安全忽略**它：
                于是"没装配降级链"与"装配了但没有备选"行为完全一致，
                都是只用首选 —— 这是刻意的向后兼容。

                空元组 = 不降级（行为与改造前逐字相同）。

        **绝不抛异常。**
        """
        ...


# ---------------------------------------------------------------------------
# 通知
# ---------------------------------------------------------------------------


@runtime_checkable
class NotifierPort(Protocol):
    """通知端口。当前版本只有邮件，保留扩展位。"""

    async def send_mail(
        self,
        *,
        subject: str,
        body: str,
        to: str = "",
        attachments: Sequence[MailAttachment] = (),
        force: bool = False,
    ) -> ActionResult:
        """发送邮件。未启用 / 未配置收件人时应返回 ``skipped`` 而非 ``failed``。

        ``attachments`` 默认空元组 —— 老调用方（含面板的"测试发信"）一行都不用改。
        实现方对**单封邮件的附件总量**要自己设上限：超大附件会让 SMTP 直接超时，
        而超时在这里表现为"通知没发出去"，运维会误判成插件坏了。

        ``force=True``：**旁路"邮件通知总开关"**。2026-10-06 新增，专为
        **模型运维告警**服务 —— 用户可能想关掉违规告警邮件却保留"模型坏了"的告警，
        所以后者有独立开关（``advanced.judge_alert_enable``），不能再被总开关连带关闭。
        除该场景外**不要**用 ``force``：违规告警仍应尊重总开关。
        """
        ...


# ---------------------------------------------------------------------------
# 持久化
# ---------------------------------------------------------------------------


@runtime_checkable
class StorePort(Protocol):
    """持久化端口：违规记录与计数。

    选择 SQLite 而非 JSON 的原因：本插件要做「累计违规 → 升级处置」，
    需要并发安全的写入与按时间窗查询。
    """

    async def add_violation(
        self,
        *,
        envelope: MessageEnvelope,
        severity: int,
        category: str,
        reason: str,
        rule_names: Sequence[str],
        dry_run: bool,
        timestamp: float,
    ) -> None:
        """记录一条违规。失败应吞掉并计数，不影响主流程。"""
        ...

    async def count_violations(
        self, *, group_ref: str, sender_ref: str, since: float
    ) -> int:
        """统计某成员在时间窗内的违规次数（不含演练记录）。"""
        ...

    async def purge_older_than(self, cutoff: float) -> int:
        """清理过期记录，返回删除行数。"""
        ...


# ---------------------------------------------------------------------------
# 时钟
# ---------------------------------------------------------------------------


@runtime_checkable
class ClockPort(Protocol):
    """时间源。抽出来是为了让测试可以注入确定的时间。"""

    def now(self) -> float:
        ...


# ---------------------------------------------------------------------------
# 复读去重
# ---------------------------------------------------------------------------


@runtime_checkable
class DedupPort(Protocol):
    """复读去重端口。

    语义约定（**违反其中任何一条都会产生一条绕过审核的通道**）：

    * ``check`` 命中且未达上限 → ``suppress=True``，本次跳过审核；
    * ``check`` 命中且**已达上限** → ``suppress=False`` + ``force_review=True``，
      本次强制重新送审（防止靠复读无限豁免）；
    * ``store`` **只允许在「全部规则均判定通过」时调用** —— 未判定（超时/失败）
      一律不缓存，否则一次偶发失败会被永久固化；
    * 判定为违规或可疑时**必须调用 ``drop``**，移除已有缓存项。

    所有方法都**不得抛异常**。
    """

    def check(self, envelope: MessageEnvelope) -> DedupVerdict:
        ...

    def store(self, envelope: MessageEnvelope) -> None:
        ...

    def drop(self, envelope: MessageEnvelope) -> None:
        ...

    def clear(self, group_ref: str = "") -> int:
        """清空缓存，返回清除条数。``group_ref`` 为空表示清全部。"""
        ...

    def stats(self) -> Mapping[str, Any]:
        """缓存状态快照（供面板与诊断使用）。"""
        ...


# ---------------------------------------------------------------------------
# 发言历史（上下文审核）
# ---------------------------------------------------------------------------


@runtime_checkable
class HistoryPort(Protocol):
    """同一发送者的近期发言历史。

    存在的理由：**把违规话拆成多条发**是最常见的绕过手法之一
    （「你」「是」「傻」「子」分成四条，每条单独看都没问题）。
    只审单条消息永远抓不到它。

    **隐私约定**：只保留判定所需的最小字段（文本 + 昵称 + 时间 + ID），
    并强制 TTL 与条数上限。历史缓存不是聊天记录归档。

    所有方法都**不得抛异常**。
    """

    def remember(self, envelope: MessageEnvelope) -> None:
        """记下一条发言。应在**采集之后**调用，这样本条不会出现在自己的上下文里。"""
        ...

    def recent(
        self,
        *,
        platform_id: str,
        group_ref: str,
        sender_ref: str,
        limit: int,
        window_seconds: int,
        before: float | None = None,
    ) -> tuple[HistoryEntry, ...]:
        """取该发送者最近的发言（时间升序，最早的在前）。

        Args:
            before: 只取**早于**该时间戳的发言（通常是当前消息的时间），
                避免把当前消息自己算进上下文。
        """
        ...

    def clear(self, group_ref: str = "") -> int:
        """清空历史，返回清除条数。"""
        ...

    def stats(self) -> Mapping[str, Any]:
        ...


# ---------------------------------------------------------------------------
# 素材获取
# ---------------------------------------------------------------------------


@runtime_checkable
class MediaPort(Protocol):
    """获取素材字节（当前用于图片哈希）。

    为什么必须**当场**取：平台给的附件 URL 有时效（``file_info`` 带 ``ttl``），
    过期就取不到了。因此素材处理必须在消息到达的当下完成，
    不能排进"稍后异步处理"的队列。

    **必须按字节上限截断**：URL 来自不可信来源，不设上限等于开放了一个
    内存耗尽攻击面。

    所有方法都**不得抛异常**。
    """

    async def fetch(self, url: str, *, max_bytes: int, timeout: float = 10.0) -> MediaResult:
        ...
