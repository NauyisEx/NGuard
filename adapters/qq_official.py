"""QQ 开放平台适配器 —— 平台 SDK 的**唯一**出入口之一。

职责有两个，边界很清楚：

1. **入站翻译**：把 AstrBot 的事件对象翻译成 ``RawInbound``（**不做任何校验**，
   校验是 ``core.validator`` 的事，这里只负责"取出来"）；
2. **出站调用**：实现 ``core.ports.PlatformPort``，把领域层的抽象调用翻译成
   具体的平台 API。

关于 QQ 开放平台的三条现实约束（都来自旧项目实测，不是推测）
-----------------------------------------------------------

* **撤回与禁言没有被 AstrBot 核心封装**，必须自建 ``botpy.http.Route`` 直打 HTTP。
* **平台给的是不透明 openid**，永远不等于真实群号 —— 因此本模块里
  不存在任何"把群号当数字比较"的逻辑。
* **群成员列表**仍受平台接入范围限制。移除成员使用官方批量接口，但是否能调用由
  机器人管理员权限和平台白名单决定。

**所有方法都不抛异常**：失败返回结构化的 ``ActionResult``。
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from core.collect_quote import quote_ref_fingerprint
from core.group_profile import (
    clean_owner_ref,
    clean_profile_count,
    clean_profile_tags,
    clean_profile_text,
    parse_admin_permissions,
    read_profile_field,
)
from core.log import get_logger
from adapters.qq_content import (  # noqa: F401
    extract_quote_ref,
    extract_raw_payload,
    extract_rich_fields,
    rich_extraction_stats,
)
from adapters.qq_markdown import iter_images, parse_buttons
from adapters.qq_role import resolve_role
from core.models import (
    CODE_EXPIRED,
    CODE_FAILED,
    CODE_NOT_ENABLED,
    CODE_NOT_SUPPORTED,
    CODE_OK,
    CODE_PERMISSION_DENIED,
    CODE_TIMEOUT,
    ActionResult,
    GroupProfile,
    RawInbound,
    ROLE_SOURCE_QQ_GROUP_MESSAGE,
)
from core.ports import (
    CAP_GROUP_INFO,
    CAP_JOIN_REVIEW,
    CAP_MUTE,
    CAP_REMOVE_MEMBER,
    CAP_RECALL,
    CAP_SEND_GROUP,
    JOIN_OP_APPROVE,
    JOIN_OP_DECLINE,
    JoinRequestPage,
)
from adapters.platform_ids import (
    QQ_OFFICIAL_PLATFORMS,
    QQ_OFFICIAL_WEBSOCKET,
)

_log = get_logger()

PLATFORM_QQ_OFFICIAL = QQ_OFFICIAL_WEBSOCKET

#: 禁言接口的 ``op`` 取值（**平台契约，三种互不通用**，2026-10-05 查证官方文档）。
#: 抽成常量是为了让"填 0 却发 add"这种错误在代码里**看得见** ——
#: 原先它写死在 payload 字面量里，不对比文档根本发现不了。
OP_MUTE_ADD = "add"        #: 增加禁言
OP_MUTE_UPDATE = "update"  #: 更新禁言到期时间
OP_MUTE_DEL = "del"        #: 解除禁言

#: Markdown 请求体里的 ``force_verify_image_resource``（官方 MessageMarkdown 字段）。
#:
#: 官方说明：「是否校验图片转存结果，当为 true 时，如果出现图片转存失败，则会返回错误，
#: 消息不会发送。**默认为 false**」。
#:
#: 为什么必须显式传 ``True``（2026-10-08 的教训）：默认 ``false`` 时图片转存失败
#: **不报错** —— 平台回 ``ok``、消息照发，群里却是一片空白。那正是用户报的
#: "图片没显示"里最难查的一类（接口层面看不出任何异常）。
#: 传 ``True`` 把这类**静默失败**变成**明确错误**，由发送方如实回报给用户。
VERIFY_IMAGE_RESOURCE = True

#: 能力矩阵。**fail-closed**：没写 True 的一律视为不支持。
CAPABILITIES: dict[str, bool] = {
    CAP_SEND_GROUP: True,
    CAP_RECALL: True,
    CAP_MUTE: True,
    CAP_REMOVE_MEMBER: True,
    CAP_GROUP_INFO: True,
    #: ★ v0.67.0：入群申请「可拉可批」。**前提是机器人是该群管理员** ——
    #: 这个前提不能在这里判（没接口能查自己的角色），所以能力标 True，
    #: 真调失败时由平台回的错误码如实反映（面板会显示"需要群管理员"）。
    CAP_JOIN_REVIEW: True,
}

#: 平台错误码 → 本项目的结构化结果码。
_ERROR_CODE_MAP: dict[int, str] = {
    40062003: CODE_PERMISSION_DENIED,
    11253: CODE_PERMISSION_DENIED,
    40103011: CODE_PERMISSION_DENIED,
    40103012: CODE_PERMISSION_DENIED,
    50105002: CODE_PERMISSION_DENIED,
    40064004: CODE_EXPIRED,
    # -- 发送消息（2026-10-05 按官方错误码表补，逐个对照 `bot.qq.com` 的
    #    「发送群聊消息」接口文档；原先这些码全落到笼统的 ``failed``，
    #    用户在面板上只能看到一句 "ServerError"，无从判断该做什么）---------
    #: 消息 ID 已过期，不能回复 / 回复消息 msg_id 已过期 / 被动回复时间或次数超限。
    #: 三者的**下一步是同一个**：换一条新消息回，或改用主动发送 ——
    #: 所以归一类。这几种在"手工挑一条旧消息去被动回复"时最常见。
    304103: CODE_EXPIRED,
    40034005: CODE_EXPIRED,
    40034128: CODE_EXPIRED,
    #: 请求参数 msg_id 无效或越权 —— 填错了 ID（例如把 ``REFIDX_…`` 当成了
    #: ``msg_id``，或者那条消息不是这个机器人收到的）。
    40034024: CODE_FAILED,
    #: 消息被去重 —— 「相同的 msg_id + msg_seq 重复发送会失败」。
    #: 平台给的排查建议就是"请确保每次请求使用不同的 msgseq 值"。
    40054005: CODE_FAILED,
    #: 主动消息超过频控（60/分钟机器人、20/分钟单群、1000/天每群）。
    40034100: CODE_PERMISSION_DENIED,
    #: 机器人不是群成员 / 机器人被禁言 —— 都不是参数问题，是**当前不能发**。
    40034101: CODE_PERMISSION_DENIED,
    40054002: CODE_PERMISSION_DENIED,
    40054003: CODE_PERMISSION_DENIED,
    #: 主动消息发送失败，无权限（该群关了「允许主动发送」）。
    40034105: CODE_PERMISSION_DENIED,
    #: 消息长度超限 / 不允许发送 URL。
    40054007: CODE_FAILED,
    40054010: CODE_FAILED,
}

#: **群资料接口专用**的错误码映射。
#:
#: 为什么不复用 ``_ERROR_CODE_MAP``：**同一个平台错误码在不同接口上语义不同。**
#: 11253 在撤回 / 禁言路径上表示"这个应用没有该操作权限"（适合当 ``permission_denied``
#: 报出来）；而在 ``/info`` 与 ``/bot_state`` 上，官方含义是"该接口仅白名单机器人
#: 可用" —— 那是"**还没拿到这个能力**"，不是"坏了"。全局改掉会污染撤回 / 禁言的
#: 既有语义，因此只在群资料这条路径上单独判定为 :data:`CODE_NOT_ENABLED`。
_GROUP_INFO_ERROR_MAP: dict[int, str] = {
    11253: CODE_NOT_ENABLED,
}


# ---------------------------------------------------------------------------
# 入站翻译
# ---------------------------------------------------------------------------


def _safe_get(event: Any, name: str, default: Any = None) -> Any:
    """安全调用事件方法。取不到或抛异常一律返回默认值。"""
    getter = getattr(event, name, None)
    if not callable(getter):
        return default
    try:
        return getter()
    except Exception:
        return default


def _raw_author_field(raw_payload: Any, name: str) -> Any:
    """从 QQ 原始事件体读取 author 字段，结构异常时返回 None。"""
    try:
        if not isinstance(raw_payload, Mapping):
            return None
        author = raw_payload.get("author")
        if not isinstance(author, Mapping):
            return None
        return author.get(name)
    except Exception:
        return None


def _role_observation_source(raw_payload: Any) -> str:
    """标明角色确实来自官方 author.member_role 字段。"""
    value = _raw_author_field(raw_payload, "member_role")
    if isinstance(value, str) and len(value) <= 32 and value.casefold() in {
        "member", "admin", "owner",
    }:
        return ROLE_SOURCE_QQ_GROUP_MESSAGE
    return ""


# ---------------------------------------------------------------------------
# 富内容提取
# ---------------------------------------------------------------------------
#
# 提取逻辑已**按预算规矩拆到** ``adapters/qq_content.py``（平台字段路径与
# 归一化消息链的翻译），并保留再导出，调用方无需知道内部结构。
#
# 那里记录了已核实的 AstrBot 事件结构（commit 9d4f523）：
# ``message_obj.raw_message.raw_data`` 里才有 ``attachments`` / ``ark_data``。

def event_to_raw(event: Any) -> RawInbound:
    """把 AstrBot 事件翻译成未校验的原始字段。

    **这里刻意不做任何清洗或默认值兜底** —— 所有字段原样取出，
    由 ``core.validator`` 统一做零信任校验。这样"哪些字段可能畸形"
    只有一个地方需要审计。
    """
    if event is None:
        return RawInbound()

    message_obj = getattr(event, "message_obj", None)
    sender_ref = _safe_get(event, "get_sender_id", "")

    # 角色解析的取值优先级**只在 adapters/qq_role.resolve_role 里定义一次**，
    # 核心是「平台事件体的 author.member_role 优先于被写死的 event.role」——
    # 顺序与理由见该函数的文档（顺序颠倒了会让群主被判成普通成员）。
    role = resolve_role(event, message_obj, sender_ref)

    message_id = getattr(message_obj, "message_id", None) if message_obj else None
    timestamp = getattr(message_obj, "timestamp", None) if message_obj else None

    text = _safe_get(event, "get_message_str", None)
    if text is None:
        text = getattr(event, "message_str", None)

    rich = extract_rich_fields(event)

    #: **整个**平台原始 payload —— 单独取一份，供"原始消息落盘"与
    #: 告警邮件的原始内容用。**不进判定链**（见 RawInbound.raw_data 的说明）。
    #: 顺带从它里面抠出「本条消息的可引用 ID」（``msg_idx`` → ``REFIDX_…``）——
    #: 那个值只在 payload 的 ``message_scene.ext`` 里，事件对象上没有独立字段。
    raw_payload = extract_raw_payload(event)
    member_nickname = _raw_author_field(raw_payload, "member_nickname")
    sender_avatar = _raw_author_field(raw_payload, "avatar")
    role_source = _role_observation_source(raw_payload)

    return RawInbound(
        platform=_safe_get(event, "get_platform_name", PLATFORM_QQ_OFFICIAL),
        platform_id=_safe_get(event, "get_platform_id", ""),
        group_ref=_safe_get(event, "get_group_id", ""),
        sender_ref=sender_ref,
        sender_name=_safe_get(event, "get_sender_name", ""),
        member_nickname=member_nickname,
        sender_avatar=sender_avatar,
        role_source=role_source,
        message_id=message_id,
        text=text,
        timestamp=timestamp,
        role=role,
        message_type=rich.get("message_type"),
        attachments=rich.get("attachments"),
        ark_data=rich.get("ark_data"),
        msg_elements=rich.get("msg_elements"),
        mentions=rich.get("mentions"),
        quote_ref=extract_quote_ref(raw_payload),
        raw_data=raw_payload,
    )


# ---------------------------------------------------------------------------
# 出站调用
# ---------------------------------------------------------------------------


def _default_route_factory(method: str, path: str, **params: str) -> Any:
    """默认的 Route 构造器：延迟 import botpy。

    延迟 import 有两个好处：一是本模块在没有 botpy 的环境里也能被导入与单测；
    二是 import 失败时返回 ``None`` 而不是抛异常，让上层如实降级为
    ``not_supported`` 而不是崩溃。
    """
    try:
        from botpy.http import Route  # 平台 SDK：只允许出现在本层
    except Exception:
        return None
    try:
        return Route(method, path, **params)
    except Exception:
        return None


class QQOfficialPlatform:
    """QQ 开放平台端口实现。"""

    name = PLATFORM_QQ_OFFICIAL

    def __init__(
        self,
        bot: Any,
        *,
        platform_name: str = PLATFORM_QQ_OFFICIAL,
        platform_id: str = "",
        api_timeout: float = 10.0,
        mute_hard_cap_seconds: int = 2_592_000,
        route_factory: Any = None,
        on_sent: Any = None,
    ) -> None:
        self._bot = bot
        self.name = (
            platform_name
            if platform_name in QQ_OFFICIAL_PLATFORMS
            else PLATFORM_QQ_OFFICIAL
        )
        self.platform_id = str(platform_id or "")
        self._timeout = max(1.0, float(api_timeout))
        self._mute_cap = max(60, int(mute_hard_cap_seconds))
        # Route 构造可注入：默认走 botpy，测试可注入替身。
        # 这样"撤回/禁言"这两条最关键、也最难验证的路径可以脱离平台被测试到。
        self._route_factory = route_factory or _default_route_factory
        #: 出站回调：把「我发出了一条消息」告诉宿主（宿主决定要不要落盘）。
        #:
        #: ⚠️ 为什么挂在这里而不是各个调用点（2026-10-06）：
        #: 机器人发消息的调用点有**四处**（警告 / 命令回复 / 面板主动 / 面板被动），
        #: 逐处去加一行"记得落盘"，迟早会漏一处 —— 而漏掉的表现是
        #: "这条消息我撤不了"（用户看不出为什么）。
        #: 适配器的 ``_send`` 是**唯一的收口**，挂在这里不可能漏。
        #: 回调**同步**调用且**绝不允许抛异常**（发送成功不该因为记录失败而回滚）。
        self._on_sent = on_sent

    # -- 能力 ---------------------------------------------------------------

    def supports(self, capability: str) -> bool:
        """fail-closed：未知能力一律不支持。"""
        if not isinstance(capability, str):
            return False
        return bool(CAPABILITIES.get(capability, False))

    # -- 发送 ---------------------------------------------------------------

    async def send_group(
        self, group_ref: str, text: str, *, quote_ref: str = "",
        trace: dict[str, Any] | None = None,
    ) -> ActionResult:
        """主动发送。``quote_ref`` 非空时**同时**带引用。"""
        return await self._send(group_ref, text, reply_to=None,
                                quote_ref=quote_ref, trace=trace)

    async def send_group_passive(
        self,
        group_ref: str,
        text: str,
        reply_to_message_id: str,
        *,
        quote_ref: str = "",
        trace: dict[str, Any] | None = None,
    ) -> ActionResult:
        """被动回复；失败自动降级为主动发送，并在 detail 中如实说明。

        ⚠️ ``reply_to_message_id`` 与 ``quote_ref`` 是**两个不同的东西**
        （2026-10-05 修，这正是"粘贴了 ID 却没有引用效果"的成因）：

        | 参数 | 填什么 | 作用 |
        | :--- | :--- | :--- |
        | ``reply_to_message_id`` | 事件 ``d.id``（``ROBOT1.0_…``），**5 分钟内** | 这次发送算**被动回复**（不占主动额度）。**它本身不产生引用效果。** |
        | ``quote_ref`` | 被引用消息的 ``msg_idx``（``REFIDX_…``） | 这条消息**显示成引用**那条消息 |

        降级时**只丢被动凭据、保留引用** —— 引用能不能显示与"算不算被动回复"
        无关，因为后者失败就顺手把引用也丢掉，才是真正让人莫名其妙的地方。
        """
        result = await self._send(
            group_ref, text, reply_to=reply_to_message_id,
            quote_ref=quote_ref, trace=trace,
        )
        if result.ok or not reply_to_message_id:
            return result
        fallback = await self._send(group_ref, text, reply_to=None,
                                    quote_ref=quote_ref, trace=trace)
        if fallback.ok:
            return ActionResult(
                step="send_group",
                ok=True,
                code=fallback.code,
                detail=(
                    f"被动回复没能生效（{result.code}：{result.detail or '平台未说明'}），"
                    "已改为主动发送。" + ("引用已保留。" if quote_ref else "")
                ),
            )
        return fallback

    # -- 发送（Markdown）----------------------------------------------------

    async def send_group_markdown(
        self,
        group_ref: str,
        markdown_text: str,
        *,
        buttons: str = "",
        quote_ref: str = "",
        reply_to: str | None = None,
        trace: dict[str, Any] | None = None,
        has_user_mentions: bool = False,
    ) -> ActionResult:
        """以 **Markdown**（``msg_type=2``）发送，可附**内嵌键盘**按钮。

        这是与 :meth:`send_group` / :meth:`send_group_passive` **并列的第三条**
        发送路径 —— 后两者的行为一字未动，纯文本路径零回归。

        ⚠️ **图片不在这里拼**：``markdown_text`` 必须由调用方**拼好**，且里面每张图
        都必须带尺寸提示 ``![alt #宽px #高px](url)``（**真机结论：缺尺寸平台不渲染、
        且不报错**）。探测尺寸要取网络字节，属上层职责（见 ``features.webui_ops_markdown``）。

        平台契约（2026-10-08 官方文档，见 ``adapters/qq_markdown`` 模块头）：
        传了 ``markdown`` 后 ``content`` / ``ark`` 必须为空；markdown 与 ``media``
        不能同一请求混发（图片只能内嵌 ``![](url)``）；``keyboard`` 可与 markdown 同带。
        请求体里另带 :data:`VERIFY_IMAGE_RESOURCE`（转存失败**明确报错**，消灭静默失败）。

        **降级链（每一步都可见，绝不静默）** —— 按「先保内容、再保按钮、
        最后保被动凭据」逐步退化，见 :func:`_degrade_plan`：

        1. markdown + 按钮 + 被动凭据（被动凭据仅在调用方给了 ``reply_to`` 时才有）；
        2. 丢了被动凭据、仍保 markdown 与按钮；
        3. 丢了按钮、仍保 markdown；
        4. 降级为**纯文本**（``msg_type=0``）—— ⚠️ 含图片或成员 @ 时不做这一步；
        5. 每次退化都在 ``detail`` 里写明「上一步为什么被拒」+ 平台原始 code 与原话。

        ⚠️ **含图片的 markdown 不降级为纯文本**：纯文本会把 ``![图片 #..px..](url)``
        **原文当字面量发出去**（群里看到一堆符号），那不是"降级"，是发垃圾。
        这种情况**直接如实失败**、把平台原因交给用户。

        ⚠️ ``timeout`` **不触发降级**：超时意味着消息**可能已经发出**，
        重发会把同一条内容刷两遍（本项目对"超时 ≠ 没发出去"有专门纪律）。
        """
        if not self._usable():
            return ActionResult.failure("send_group", CODE_NOT_SUPPORTED, "平台客户端不可用")
        if not isinstance(markdown_text, str) or not markdown_text.strip():
            return ActionResult.failure("send_group", CODE_FAILED, "消息内容为空")

        keyboard, btn_error = parse_buttons(buttons)
        if btn_error:
            # 按钮文本非法 ⇒ **直接拒绝**。绝不去猜用户意图、更不静默丢按钮 ——
            # 悄悄少发一个按钮，用户要看到结果才知道，而那时已经发出去了。
            return ActionResult.failure("send_group", CODE_FAILED, btn_error)

        content = markdown_text
        sink: dict[str, Any] = trace if isinstance(trace, dict) else {}
        if trace is not None:
            _mark_sent_trace(trace, reply_to=reply_to, quote_ref=quote_ref, markdown=True)

        #: 尝试计划：**先保内容、再保按钮、最后保被动凭据**，逐步退化。
        #: 每退一步都在最终 ``detail`` 里写明「上一步为什么被拒」——绝不静默。
        #: ⚠️ 含图片或成员 @ 时不包含纯文本步骤，避免图片语法或 @ 标签被原样发出。
        has_image = bool(iter_images(content))
        plan = _degrade_plan(
            keyboard=keyboard, reply_to=reply_to, has_image=has_image,
            has_user_mentions=has_user_mentions,
        )
        notes: list[str] = []
        last: ActionResult | None = None
        for index, step in enumerate(plan):
            action = await self._send_once(
                group_ref, content, step=step, quote_ref=quote_ref, sink=sink,
            )
            if action.ok:
                self._report_outbound(group_ref, content, sink, action)
                return ActionResult(step="send_group", ok=True, code=action.code,
                                    detail="".join(notes))
            last = action
            if action.code == CODE_TIMEOUT:
                # ⚠️ 超时**不降级**：消息可能已经发出，重发会把同一条刷两遍。
                return action
            if index + 1 < len(plan):
                notes.append(_degrade_note(step, plan[index + 1], action, quote_ref=quote_ref))
        if has_image:
            notes.append(
                "（本条含图片，**未**降级为纯文本 —— 那会把 `![图片 #..px..](url)` "
                "当字面量发到群里。请检查图片地址是否仍可访问。）"
            )
        if has_user_mentions:
            notes.append("（本条含成员 @，未降级为纯文本，以免 @ 标签变成普通文字。）")
        return ActionResult(
            step="send_group", ok=False, code=last.code,
            detail="".join(notes) + f"所有发送方式都被平台拒绝：{last.detail or last.code}",
        )

    async def _send_once(
        self, group_ref: str, content: str, *,
        step: dict[str, Any], quote_ref: str, sink: dict[str, Any],
    ) -> ActionResult:
        """按一个「尝试形态」（``step``）发一次。

        ``step`` 描述这次用 markdown 还是纯文本、带不带按钮与被动凭据 ——
        由 :func:`_degrade_plan` 排出，本方法只负责照它构造请求。
        """
        if step["mode"] == "text":
            kwargs: dict[str, Any] = {
                "group_openid": str(group_ref), "content": content, "msg_type": 0,
            }
        else:
            kwargs = {
                "group_openid": str(group_ref), "msg_type": 2,
                "markdown": {
                    "content": content,
                    #: 转存失败时**明确报错**（官方字段，默认 false ⇒ 会静默失败）。
                    #: 见 :data:`VERIFY_IMAGE_RESOURCE` 的说明。
                    "force_verify_image_resource": VERIFY_IMAGE_RESOURCE,
                },
            }
            if step["keyboard"]:
                kwargs["keyboard"] = step["keyboard"]
        _apply_reply_and_reference(
            kwargs, reply_to=(step["reply_to"] or None), quote_ref=quote_ref
        )
        return await self._call(
            "send_group", self._bot.api.post_group_message, capture=sink, **kwargs
        )

    async def _send(
        self,
        group_ref: str,
        text: str,
        *,
        reply_to: str | None,
        quote_ref: str = "",
        trace: dict[str, Any] | None = None,
    ) -> ActionResult:
        """真正发出一条消息。

        ``trace`` 非空时，把**这次实际发出去的字段**与**平台回了什么**写进去 ——
        见 :meth:`_call_capture` 的说明（这是 2026-10-05 "改了还是没引用"
        那次事故补上的可观测性）。
        """
        if not self._usable():
            return ActionResult.failure("send_group", CODE_NOT_SUPPORTED, "平台客户端不可用")
        if not isinstance(text, str) or not text.strip():
            return ActionResult.failure("send_group", CODE_FAILED, "消息内容为空")

        kwargs: dict[str, Any] = {
            "group_openid": str(group_ref),
            "content": text,
            "msg_type": 0,
        }
        if reply_to:
            # 被动回复的凭据。官方文档：从 ``GROUP_AT_MESSAGE_CREATE`` 等事件的
            # ``d.id`` 取，**5 分钟内有效**；``msg_seq`` 与它联合使用，
            # 「相同的 msg_id + msg_seq 重复发送会失败」。
            kwargs["msg_id"] = str(reply_to)
            kwargs["msg_seq"] = _msg_seq()
        if quote_ref:
            # **引用展示**靠的是这个字段，不是上面那个 —— 官方文档：
            # 「引用回复。填写后以引用形式展示，关联上下文」。
            # 少了它就只是被动回复，客户端不会画引用气泡 ⇒ 用户看到的是
            # "粘贴了 ID 但没引用"。
            kwargs["message_reference"] = {"message_id": str(quote_ref)}

        #: ⚠️ **必须自己保证有一个回收桶**（2026-10-06 被新测试当场抓住）。
        #:
        #: ``trace`` 是调用方**可选**传的（面板发送传、命令回复与违规警告**不传**）。
        #: 而"出站消息登记"需要平台响应里的 ``id`` 与 ``ext_info.ref_idx`` ——
        #: 全都从**这个桶**里取。原先写成"直接把调用方那个 ``trace`` 传下去"，
        #: 于是不传 trace 的三条路径（命令回复 / 违规警告 / 撤回提醒）
        #: **拿到的永远是空 dict** ⇒ 登记时 ``message_id`` 为空 ⇒
        #: 落盘被跳过 ⇒ **"机器人自己发的消息撤不了"这个问题根本没被修好**，
        #: 而表面上一切正常（消息照发、日志无异常）。
        #:
        #: 这与本项目早先那次"``_call`` 把 ``capture`` pop 掉却没传下去"是同一形态：
        #: **可观测性/副作用的钩子依赖了调用方不一定给的东西。**
        sink: dict[str, Any] = trace if isinstance(trace, dict) else {}

        if trace is not None:
            #: ⚠️ 回显**指纹**（``REFIDX_`` 之后前 8 位），不是尾部。
            #: 实测：400 条真实值里，**尾 6 位只有 1 种取值**（后段是每群固定的），
            #: 而前 8 位 400/400 各不相同。回显尾部会让人以为"对上了就是引对了"——
            #: **一个像验证、其实没验证的信号比没有更糟**。详见
            #: :func:`core.collect_quote.quote_ref_fingerprint`。
            #: ⚠️ 抽成 :func:`_mark_sent_trace` 是为了让**证伪注入点保持唯一** ——
            #: 全仓只有一处 ``quote_ref_fingerprint(...)``，于是
            #: "回显退化成尾 6 位"这种回归会被一处注入同时覆盖纯文本与 Markdown 两条路径。
            _mark_sent_trace(trace, reply_to=reply_to, quote_ref=quote_ref)

        result = await self._call(
            "send_group", self._bot.api.post_group_message, capture=sink, **kwargs
        )
        #: ⚠️ 这一行是**唯一**把"我刚发了一条消息"告诉宿主的地方。
        #:
        #: 2026-10-06 它**真的丢过一次**：跑证伪脚本时进程被 SIGTERM 掐掉，
        #: `finally` 里的还原没执行，于是它被留在注入形态（一个裸 ``pass``）。
        #: 而这种损坏**不会报错**：消息照发、日志干净，只是"机器人自己发的
        #: 消息再也不落盘" ⇒ **用户报的那个问题悄悄复发**。
        #: ⇒ 现在证伪脚本启动时会先检查源码是否干净，并接管 SIGTERM 做还原。
        self._report_outbound(group_ref, text, sink, result)
        return result

    def _report_outbound(
        self, group_ref: str, text: str, trace: dict[str, Any] | None, result: Any
    ) -> None:
        """把"我刚发出去一条消息"交给宿主。**只记成功的那次**，且绝不抛。

        * 失败时**不记**：发失败的消息在客户端根本不存在，记下来只会让
          "引用撤回"去撤回一条不存在的消息；
        * 回调抛异常**只记日志**：发送已经成功了，记录失败不该影响用户看到的结果。
        """
        sink = getattr(self, "_on_sent", None)
        if sink is None or not callable(sink):
            return
        if not bool(getattr(result, "ok", False)):
            return
        payload = trace or {}
        try:
            sink(
                str(group_ref or ""),
                str(text or ""),
                str(payload.get("result_id") or ""),
                str(payload.get("ref_idx") or ""),
                platform_id=self.platform_id,
                platform=self.name,
            )
        except Exception as exc:
            _log.warning("[N-Guard] 出站消息登记失败（发送本身已成功）：%s", type(exc).__name__)


    # -- 撤回 ---------------------------------------------------------------

    async def recall(
        self,
        group_ref: str,
        message_id: str,
        message_age_seconds: float | None = None,
    ) -> ActionResult:
        if not self.supports(CAP_RECALL):
            return ActionResult.failure("recall", CODE_NOT_SUPPORTED, "当前平台不支持撤回")

        # ⚠️ 这里**曾经**有一道"已知超窗就直接返回、不发请求"的本地预检
        #    （``if age > self._recall_window: return failure(expired, …)``）。
        #
        #    它在 2026-10-06 被实测推翻：官方文档写着「发送超过 2 分钟的消息
        #    不可撤回」并给了专用错误码 ``40064004``，但真机上 **150 秒**的
        #    全新消息与 **5702 秒（1.58 小时）** 的旧消息，平台都回了 ``ok``；
        #    而**形态非法的 ID** 会被明确拒掉（``40061001 请求参数无效``）——
        #    也就是说平台并非"对谁都回 ok"，它只是**不执行那个 2 分钟**。
        #    完整实测表见 ``features/moderation_common.RECALL_WINDOW_SECONDS``。
        #
        #    ⇒ 现在**一律真的发一次，以平台的话为准**。
        #      平台若真拒绝，会回 ``40064004`` ⇒ ``_classify`` 归成 ``expired``。
        #
        #    ⚠️ 而且**连那个配置开关也一起删掉了**（``advanced.recall_window_seconds``）。
        #      两个原因，第二个是真机上现学的：
        #      1. 它被声明的唯一用途（"已知超窗时省掉一次注定失败的请求"）
        #         已被证伪 —— 那意味着它**只可能**拦掉平台本来允许的撤回，
        #         没有任何一种情形下能帮到用户；
        #      2. 改默认值是**没用的**：设置库里存着旧版本写进去的 120，
        #         `get_int(..., 0, ...)` 读到的是**库里的 120**，
        #         于是 v0.47.0 出厂后真机上**依旧被拦**（真机验证当场抓到的）。
        #         ⇒ 一个"改默认值也不生效、且只会帮倒忙"的开关，不该留着。
        #      残留的设置行是无害的：面板由 `_conf_schema.json` 驱动，
        #      代码也不再读它 —— 它既不可见、也不生效（不像"静默失效的配置"，
        #      那是指**代码读它但被忽略**）。
        if isinstance(message_age_seconds, (int, float)):
            _log.debug(
                "[N-Guard] 撤回 %s（已存在 %.0f 秒）—— 时限由平台判定",
                str(message_id)[:18], float(message_age_seconds),
            )

        route = self._route(
            "DELETE",
            "/v2/groups/{group_openid}/messages/{message_id}",
            group_openid=str(group_ref),
            message_id=str(message_id),
        )
        if route is None:
            return ActionResult.failure("recall", CODE_NOT_SUPPORTED, "botpy 不可用")
        return await self._call("recall", self._bot.api._http.request, route)

    # -- 禁言 ---------------------------------------------------------------

    async def mute(self, group_ref: str, member_ref: str, seconds: int) -> ActionResult:
        """禁言 / 解除禁言。

        ⚠️ ``op`` 的三种取值**互不通用**，这是平台契约（2026-10-05 查证官方文档）：

        | op | 含义 |
        | :-- | :--- |
        | ``add`` | 增加禁言 |
        | ``update`` | 更新禁言到期时间 |
        | ``del`` | 解除禁言 |

        此前本方法**无论时长一律发 ``op="add"``**，且 ``seconds<=0`` 时
        还带了个**空字符串**的 ``mute_expire_at`` —— 那等于"增加禁言，
        但到期时间非法"，平台必然报错；面板上只看到一句 ``ServerError``。

        为什么直到 2026-10-05 才暴露：自动处置路径（``core.actions.mute``）
        在 ``seconds<=0`` 时**直接跳过**（"未达到禁言阈值"），
        所以"解除禁言"这个分支**从来没被走到过** ——
        直到面板「操作台」把"填 0 = 解除禁言"开放给人工调用。
        """
        if not self.supports(CAP_MUTE):
            return ActionResult.failure("mute", CODE_NOT_SUPPORTED, "当前平台不支持禁言")

        try:
            duration = int(seconds)
        except (TypeError, ValueError):
            return ActionResult.failure("mute", CODE_FAILED, "禁言时长非法")

        # 防御性钳制：不依赖上游一定算对了
        duration = max(0, min(duration, self._mute_cap))

        route = self._route(
            "POST",
            "/v2/groups/{group_openid}/restrict_chat_setting",
            group_openid=str(group_ref),
        )
        if route is None:
            return ActionResult.failure("mute", CODE_NOT_SUPPORTED, "botpy 不可用")

        member: dict[str, Any] = {"member_openid": str(member_ref)}
        if duration <= 0:
            # 解除禁言：**必须 ``op="del"``**，且**不带 ``mute_expire_at``**。
            # 官方文档说 del 时该字段"可传空串"，而它本身又是选填的 ——
            # 索性不带：省掉一个"格式要求 RFC3339 / 例外允许空串"的服务器特判。
            member["op"] = OP_MUTE_DEL
            note = "已解除禁言"
        else:
            member["mute_expire_at"] = (
                datetime.now(timezone.utc) + timedelta(seconds=duration)
            ).isoformat()
            # 已在禁言中的成员应当用 ``update``（``add`` 是"增加"，对已禁言者语义不符）。
            # 查不到状态就退回 ``add`` —— **不因为"查不到"而拒绝执行**。
            already = await self._is_muted(group_ref, str(member_ref))
            member["op"] = OP_MUTE_UPDATE if already else OP_MUTE_ADD
            note = f"已禁言 {duration} 秒"
            if already:
                note += "（原已在禁言中，改为更新到期时间）"

        action = await self._call(
            "mute", self._bot.api._http.request, route, json={"members": [member]}
        )
        if not action.ok:
            return action
        # 成功时也带上**这次到底做了什么** —— 人工操作时"禁言"与"更新到期时间"
        # 是两件不同的事，只说"成功"会让人不知道生效的是哪个语义。
        return ActionResult(step="mute", ok=True, code=CODE_OK, detail=note)

    async def remove_member(self, group_ref: str, member_ref: str) -> ActionResult:
        """移除一个群成员。

        QQ 接口名称是 ``batch_remove_members``，这里始终只提交一个成员。
        单人提交是操作台的安全约束，避免把平台的批量能力暴露成误删入口。
        """
        if not self.supports(CAP_REMOVE_MEMBER):
            return ActionResult.failure(
                "remove_member", CODE_NOT_SUPPORTED, "当前平台不支持移除群成员"
            )
        member = str(member_ref or "").strip()
        group = str(group_ref or "").strip()
        if not group or not member:
            return ActionResult.failure("remove_member", CODE_FAILED, "群或成员标识为空")
        route = self._route(
            "POST",
            "/v2/groups/{group_openid}/batch_remove_members",
            group_openid=group,
        )
        if route is None:
            return ActionResult.failure("remove_member", CODE_NOT_SUPPORTED, "botpy 不可用")
        action, payload = await self._call_raw(
            "remove_member", self._bot.api._http.request, route,
            json={"member_openids": [member]},
        )
        if not action.ok:
            return action
        status = str(payload.get("remove_members_result") or "").strip().lower()
        if status != "success":
            return ActionResult.failure(
                "remove_member", CODE_FAILED,
                (f"平台返回移除结果：{status}" if status
                 else "平台未返回明确的移除结果，无法确认成员是否已移除"),
            )
        return ActionResult.success("remove_member", "已向 QQ 平台提交移除请求")

    # -- 入群申请（人工审批）------------------------------------------------

    async def join_requests(
        self, group_ref: str, *, cursor: str = "", limit: int = 20
    ) -> JoinRequestPage:
        """拉取一页入群申请。**永不抛异常**，失败用 ``code`` 说明原因。"""
        if not self.supports(CAP_JOIN_REVIEW):
            return JoinRequestPage(
                ok=False, code=CODE_NOT_SUPPORTED, detail="当前平台不支持入群审批"
            )
        route = self._route(
            "GET",
            "/v2/groups/{group_openid}/join_request_list",
            group_openid=str(group_ref),
        )
        if route is None:
            return JoinRequestPage(
                ok=False, code=CODE_NOT_SUPPORTED, detail="botpy 不可用"
            )
        try:
            #: ★ v0.67.3：**不再本地钳到 50**。之前这里是 `min(50, int(limit))`，
            #: 而面板上「每页条数」可以填到更大的值 ⇒ 用户填 200、实际只要 50 条，
            #: 一句提示都没有（"存进去看着成功、实际少做了一部分"）。
            #: 平台允许多少由平台说了算：**把用户要的值发出去**，超了它会回错，
            #: 我们把错如实报出来（见下面的 except 分支），不替它设自限。
            #: 只兜住"0 / 负数 / 非数字"这类无意义值。
            size = max(1, int(limit or 20))
        except (TypeError, ValueError):
            size = 20
        params: dict[str, Any] = {"limit": size}
        token = str(cursor or "").strip()
        if token:
            params["cursor"] = token
        action, data = await self._call_raw(
            "join_requests", self._bot.api._http.request, route, params=params
        )
        if not action.ok:
            return JoinRequestPage(ok=False, code=action.code, detail=action.detail)
        raw_items = data.get("list") if isinstance(data, Mapping) else None
        rows: list[Mapping[str, Any]] = []
        if isinstance(raw_items, list):
            for item in raw_items:
                if isinstance(item, Mapping):
                    rows.append(dict(item))
        return JoinRequestPage(
            ok=True,
            code=CODE_OK,
            items=tuple(rows),
            next_cursor=_str_field(data, "next_cursor"),
        )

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
        """同意 / 拒绝一条入群申请。"""
        if not self.supports(CAP_JOIN_REVIEW):
            return ActionResult.failure("join_decide", CODE_NOT_SUPPORTED, "当前平台不支持入群审批")
        action_name = str(op or "").strip()
        if action_name not in (JOIN_OP_APPROVE, JOIN_OP_DECLINE):
            return ActionResult.failure(
                "join_decide", CODE_FAILED, "op 只能是 approve 或 decline"
            )
        request_id = str(join_request_id or "").strip()
        if not request_id:
            #: 没有它就等于"批这个人当前那一条"，可能是另一次申请 —— 宁可拒绝。
            return ActionResult.failure(
                "join_decide", CODE_FAILED, "缺少申请标识（join_request_id），已拒绝执行"
            )
        route = self._route(
            "POST",
            "/v2/groups/{group_openid}/approval_join_request/{member_openid}",
            group_openid=str(group_ref),
            member_openid=str(member_ref),
        )
        if route is None:
            return ActionResult.failure("join_decide", CODE_NOT_SUPPORTED, "botpy 不可用")
        body: dict[str, Any] = {"op": action_name, "join_request_id": request_id}
        if action_name == JOIN_OP_DECLINE:
            reason = str(reject_reason or "").strip()
            if reason:
                body["reject_reason"] = reason[:64]
            #: 默认**不拉黑**（用户没说"拒绝即拉黑"）；要拉黑必须显式传。
            body["add_to_member_blacklist"] = bool(blacklist)
        action = await self._call(
            "join_decide", self._bot.api._http.request, route, json=body
        )
        if not action.ok:
            return action
        return ActionResult(
            step="join_decide",
            ok=True,
            code=CODE_OK,
            detail="已同意入群" if action_name == JOIN_OP_APPROVE else "已拒绝入群",
        )

    async def _is_muted(self, group_ref: str, member_ref: str) -> bool:
        """该成员当前是否处于禁言中。**查不到一律返回 False**（不阻断主流程）。"""
        state = await self.mute_state(group_ref)
        if not state:
            return False
        return member_ref in state.get("muted_openids", ())

    async def mute_state(self, group_ref: str) -> Mapping[str, Any] | None:
        """查询群禁言状态。**失败返回 ``None``**（调用方须容忍，绝不抛）。

        官方契约（2026-10-05 查证）：``GET /v2/groups/{group_openid}/restrict_chat_setting``，
        30 QPM，需机器人具备群管理员身份。响应：

        * ``global_rule`` —— 全员禁言规则（``mode``: none / always / schedule）；
        * ``members[]`` —— **当前处于禁言中的**用户（不含已过期），
          每项含 ``member_openid`` / ``mute_expire_at`` / ``username``。

        Returns:
            ``{"global_mode": str, "muted_openids": tuple[str, ...], "members": tuple[Mapping, ...]}``；
            取不到时 ``None``。
        """
        route = self._route(
            "GET",
            "/v2/groups/{group_openid}/restrict_chat_setting",
            group_openid=str(group_ref),
        )
        if route is None:
            return None
        try:
            raw = await asyncio.wait_for(
                self._bot.api._http.request(route), timeout=self._timeout
            )
        except Exception as exc:
            # 查询失败**不影响写操作**（调用方会退回 add / 不预检），但要留痕。
            _log.info("[N-Guard] 查询群禁言状态失败：%s", type(exc).__name__)
            return None

        data = _as_mapping(raw)
        if not data:
            return None
        rule = data.get("global_rule")
        mode = ""
        if isinstance(rule, Mapping):
            mode = _str_field(rule, "mode")
        members_raw = data.get("members")
        members: list[Mapping[str, Any]] = []
        if isinstance(members_raw, (list, tuple)):
            members = [m for m in members_raw if isinstance(m, Mapping)]
        return {
            "global_mode": mode,
            "muted_openids": tuple(
                _str_field(m, "member_openid") for m in members
                if _str_field(m, "member_openid")
            ),
            "members": tuple(members),
        }

    # -- 群资料 -------------------------------------------------------------

    async def group_profile(self, group_ref: str) -> GroupProfile:
        """取群资料：``/info``（群名/人数/标签）+ ``/bot_state``（接收设置/角色）。

        设计要点（与领域约定一致，勿改）：

        * **两个接口各自独立成败**。``/info`` 因为未开通白名单而失败，不该让
          ``/bot_state`` 的 ``recv_msg_setting`` 也一起丢掉 —— 后者恰恰是排查
          "群里发消息机器人没收到" 的关键信息。所以分开记录 ``info_ok`` /
          ``bot_state_ok``，且只在**都失败**时才让 ``code`` 表示失败。
        * **永不抛异常**。未开通白名单返回 ``CODE_NOT_ENABLED``；平台不支持
         返回 ``CODE_NOT_SUPPORTED`` —— 面板据 ``code`` 给人话解释。
        """
        ref = (
            clean_owner_ref(group_ref.strip())
            if type(group_ref) is str and len(group_ref) <= 128
            else ""
        )
        now = time.time()
        if not ref.strip():
            # 空 ref 直接返回，不发任何请求（省一次必然失败的风控暴露）
            return GroupProfile(
                group_ref=ref, ok=False, code=CODE_FAILED,
                detail="group_ref 为空或无效", fetched_at=now,
            )
        if not self._usable():
            return GroupProfile(
                group_ref=ref, ok=False, code=CODE_NOT_SUPPORTED,
                detail="平台客户端不可用", fetched_at=now,
            )

        info_ok, info_code, info_detail, info = await self._fetch_group_json(
            "/v2/groups/{group_openid}/info", ref
        )
        bs_ok, bs_code, bs_detail, bs = await self._fetch_group_json(
            "/v2/groups/{group_openid}/bot_state", ref
        )

        detail = f"info={info_code}；bot_state={bs_code}"
        if not info_ok and info_detail:
            detail += f"（info: {info_detail}）"
        if not bs_ok and bs_detail:
            detail += f"（bot_state: {bs_detail}）"

        # code 只表示"主"结果。**未开通白名单要盖过 OK**：如果 /info 因白名单
        # 未开通而失败、只是 /bot_state 成功，把主码报成 OK 会让面板以为一切正常，
        # 群名缺失就变成一条静默失效 —— 这正是本项目明令禁止的。因此只要有一边是
        # ``not_enabled``，主码就如实报 ``not_enabled``；``ok`` / ``info_ok`` /
        # ``bot_state_ok`` 仍然分别承载"到底拿到了什么"。
        if not info_ok and not bs_ok and CODE_NOT_ENABLED not in (info_code, bs_code):
            code = info_code  # 两边都失败且都不是白名单问题 → 按先后取第一个错误码
        elif CODE_NOT_ENABLED in (info_code, bs_code) and not (info_ok and bs_ok):
            code = CODE_NOT_ENABLED
        else:
            code = CODE_OK

        return GroupProfile(
            group_ref=ref,
            ok=info_ok or bs_ok,
            info_ok=info_ok,
            bot_state_ok=bs_ok,
            code=code,
            detail=detail,
            name=clean_profile_text(read_profile_field(info, "group_name"), max_len=128),
            member_num=_int_field(info, "group_member_num"),
            finger_memo=clean_profile_text(read_profile_field(info, "group_finger_memo"), max_len=2000),
            class_text=clean_profile_text(read_profile_field(info, "group_class_text"), max_len=256),
            tags=_tags_field(read_profile_field(info, "group_tags")),
            recv_msg_setting=clean_profile_text(read_profile_field(bs, "recv_msg_setting"), max_len=32),
            member_role=clean_profile_text(read_profile_field(bs, "member_role"), max_len=32),
            allow_proactive_msg=_bool_field(bs, "allow_proactive_msg"),
            joined_at=clean_profile_text(read_profile_field(bs, "joined_at"), max_len=64),
            fetched_at=now,
            owner_openid=clean_owner_ref(read_profile_field(info, "owner_openid")),
            owner_union_openid=clean_owner_ref(read_profile_field(info, "owner_union_openid")),
            admin_permissions=parse_admin_permissions(read_profile_field(bs, "admin_permissions")),
        )

    async def _fetch_group_json(
        self, path: str, ref: str
    ) -> tuple[bool, str, str, Mapping[str, Any]]:
        """发一次 GET 并归一成 Mapping。返回 ``(ok, code, detail, data)``。

        单次失败**只影响这一次**，绝不外抛 —— 这是"两个接口独立成败"的实现底座。
        """
        route = self._route("GET", path, group_openid=ref)
        if route is None:
            return False, CODE_NOT_SUPPORTED, "botpy 不可用", {}
        request = getattr(getattr(getattr(self._bot, "api", None), "_http", None),
                          "request", None)
        if not callable(request):
            return False, CODE_NOT_SUPPORTED, "平台接口不可用", {}
        try:
            raw = await asyncio.wait_for(request(route), timeout=self._timeout)
        except asyncio.TimeoutError:
            return False, CODE_TIMEOUT, "平台调用超时", {}
        except Exception as exc:
            return False, _classify_group_info(exc), type(exc).__name__, {}
        try:
            data = _as_mapping(raw)
            if data:
                return True, CODE_OK, "", data
        except Exception:
            # SDK wrappers can fail while exposing json() or Mapping metadata.
            pass
        # 解析不出 Mapping：如实失败并带上原始类型名，不猜结构、不静默。
        return False, CODE_FAILED, type(raw).__name__, {}

    # -- 内部 ---------------------------------------------------------------

    def _usable(self) -> bool:
        return self._bot is not None and getattr(self._bot, "api", None) is not None

    def _route(self, method: str, path: str, **params: str) -> Any:
        try:
            return self._route_factory(method, path, **params)
        except Exception:
            return None

    async def _call(self, step: str, func: Any, *args: Any, **kwargs: Any) -> ActionResult:
        """统一调用包装：超时 + 异常捕获 + 错误码分类。**永不抛异常。**

        不关心平台回了什么内容的调用点用这个；需要**自证**的调用点
        （例如"引用到底生效没有"）用 :meth:`_call_capture`。

        ⚠️ ``capture`` 要从 kwargs 里**取出来再传下去** —— 先 pop 掉却不传，
        等于"调用方给了回收桶、我们把它扔了"：``trace`` 永远是空的，
        而**表面上一切正常**（消息照发、结果照回 ok）。
        2026-10-05 第一版就是这么写的，被新加的断言当场抓住。
        """
        capture = kwargs.pop("capture", None)
        action, _payload = await self._call_capture(
            step, func, *args, capture=capture, **kwargs
        )
        return action

    async def _call_raw(
        self, step: str, func: Any, *args: Any, **kwargs: Any
    ) -> tuple[ActionResult, Mapping[str, Any]]:
        """调用平台，并把**响应体**一起交出来（失败时给空 Mapping）。

        抽出来的理由：``_call`` 只关心成不成，``_call_capture`` 只挑 ``id`` /
        ``ref_idx``，而"入群申请列表"要的是**整个响应体**。让第三处再抄一遍
        超时与异常分类，就会出现"同一个失败在三条路径上被解释成三种码"。
        """
        if not callable(func):
            return ActionResult.failure(step, CODE_NOT_SUPPORTED, "平台接口不可用"), {}
        try:
            raw = await asyncio.wait_for(func(*args, **kwargs), timeout=self._timeout)
        except asyncio.TimeoutError:
            return ActionResult.failure(step, CODE_TIMEOUT, "平台调用超时"), {}
        except Exception as exc:
            code = _classify(exc)
            if code == CODE_FAILED:
                _log.warning("[N-Guard] 平台调用 %s 失败：%s", step, type(exc).__name__)
            # ⚠️ 详情要带上**平台真正说的话**（见 ``_describe`` 的说明）。
            return ActionResult.failure(step, code, _describe(exc)), {}
        return ActionResult.success(step), _as_mapping(raw)

    async def _call_capture(
        self, step: str, func: Any, *args: Any, capture: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> tuple[ActionResult, dict[str, Any]]:
        """同 :meth:`_call`，但**把平台响应里的要点交出来**。

        ### 为什么必须要有它（2026-10-05 的教训）

        用户报「粘贴上 ID 之后并没有引用那条消息」，反复发生两轮。
        排查时发现：**发送成功时我们什么都没留下** ——
        `_call` 把平台响应整个丢掉了（`return ActionResult.success(step)`），
        日志只记一句"结果=成功"。

        于是出现最坏的局面：**用户说"没引用"，我既不知道"到底带没带引用字段发出"，
        也不知道"平台收下后回了什么"** —— 只能猜。而猜出来的结论，
        用户下次一试又不对，来回好几轮。

        ⇒ 规矩：**凡"我们向外部系统发了什么、它回了什么"，都要能被看到。**
        这里把两件事都交出来：
        * 请求侧（由调用方通过 ``capture`` 预填，见 :meth:`_send`）；
        * 响应侧（本方法解析 ``id`` / ``ext_info.ref_idx`` 补上）。

        ``ref_idx`` 是平台在**发消息响应**里给的「引用消息索引」——
        它是三个 ID 之外的第四个值，可用于交叉核对这次发送有没有被平台
        当成引用处理（官方文档：MessageExtInfo.ref_idx）。
        """
        sink: dict[str, Any] = capture if capture is not None else {}
        action, data = await self._call_raw(step, func, *args, **kwargs)
        if not action.ok:
            return action, sink

        # 平台响应要点（取不到就留空，**不猜、不造**）。
        if data:
            sink["result_id"] = _str_field(data, "id")
            ext = data.get("ext_info")
            if isinstance(ext, Mapping):
                sink["ref_idx"] = _str_field(ext, "ref_idx")
        return ActionResult.success(step), sink


#: 异常详情里保留的最大字符数。够放平台的一句话（含错误码与 message），
#: 又不至于把一整页 HTML 灌进面板。
_MAX_DETAIL_CHARS = 200


def _describe(exc: BaseException) -> str:
    """把异常整理成**给人看的一行详情**：``类名: 平台原话``。

    为什么不能只给类名（2026-10-05 用户反馈"填 0 为什么提示错误"）：
    面板上只显示 ``ServerError`` 时，用户既不知道是参数错、权限不够还是平台改了契约，
    只能来问 —— 而平台其实**在异常里说了原因**，只是被丢掉了。
    """
    text = str(exc or "").strip().replace("\n", " ")
    name = type(exc).__name__
    if not text or text == name:
        return name
    if len(text) > _MAX_DETAIL_CHARS:
        text = text[:_MAX_DETAIL_CHARS] + "…"
    return f"{name}: {text}"


def _classify(exc: BaseException) -> str:
    """把平台异常分类成结构化结果码。"""
    text = str(exc)
    for raw_code, mapped in _ERROR_CODE_MAP.items():
        if str(raw_code) in text:
            return mapped
    if "permission" in text.lower() or "forbidden" in text.lower():
        return CODE_PERMISSION_DENIED
    return CODE_FAILED


def _classify_group_info(exc: BaseException) -> str:
    """群资料路径专用的异常分类。

    先查 ``_GROUP_INFO_ERROR_MAP``（11253 → not_enabled），未命中再退回通用分类。
    把这一步单独抽出，是为了让"同一错误码在不同接口语义不同"这件事**显式可见**，
    而不是散落在调用点。
    """
    text = str(exc)
    for raw_code, mapped in _GROUP_INFO_ERROR_MAP.items():
        if str(raw_code) in text:
            return mapped
    return _classify(exc)


def _as_mapping(result: Any) -> Mapping[str, Any]:
    """把平台响应**防御式**归一成 Mapping。

    botpy 的 ``_http.request`` 在不同版本可能返回 Mapping、带 ``.json()`` 的对象、
    或 JSON 字符串；字段结构同样不可全信。这里只负责"拿到一个 Mapping"，
    取不到的字段由调用方按默认值兜底 —— **不猜结构**。
    三种形态都失败时返回 ``{}``（调用方据此判为 failed 并记录原始类型名）。
    """
    if isinstance(result, Mapping):
        return result
    try:
        getter = getattr(result, "json", None)
    except Exception:
        return {}
    if callable(getter):
        try:
            parsed = getter()
        except Exception:
            parsed = None
        if isinstance(parsed, Mapping):
            return parsed
    if type(result) not in (str, bytes, bytearray):
        return {}
    try:
        parsed = json.loads(result)
    except Exception:
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def _str_field(data: Mapping[str, Any], key: str) -> str:
    value = read_profile_field(data, key)
    return value if type(value) is str else ""


def _int_field(data: Mapping[str, Any], key: str) -> int:
    return clean_profile_count(read_profile_field(data, key))


def _bool_field(data: Mapping[str, Any], key: str) -> bool:
    value = read_profile_field(data, key)
    if type(value) is bool:
        return value
    if type(value) is int:
        return value != 0
    if type(value) is float:
        return math.isfinite(value) and value != 0
    if type(value) is str and len(value) <= 16:
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return False


def _tags_field(value: Any) -> tuple[str, ...]:
    """``group_tags`` → a bounded tuple of sanitized strings."""
    return clean_profile_tags(value)


def _degrade_plan(
    *, keyboard: dict[str, Any], reply_to: str | None, has_image: bool = False,
    has_user_mentions: bool = False,
) -> list[dict[str, Any]]:
    """排出「Markdown 发送」的尝试顺序（从最完整形态到最简形态）。

    优先级由**用户诉求**决定，不由实现方便决定：

    * **Markdown 是主诉求**（用户点的就是这个操作）⇒ 一直保留到最后一步才放弃；
    * **按钮是附加项** ⇒ 第二优先放弃；
    * **被动凭据**只影响「这次算不算被动回复」（不占主动额度），
      与正文/按钮/引用都无关 ⇒ **最先**可放弃，且丢它时引用照旧保留。

    最后一步通常是**纯文本**（``msg_type=0``）—— 它是"至少把内容发出去"的兜底。

    ``has_image=True`` 或 ``has_user_mentions=True`` 时不含纯文本兜底。
    图片语法或 @ 标签作为字面量发到群里会改变用户原本要求的内容。

    连续重复的形态会被去掉（例如既无按钮又无被动凭据时）。
    """
    passive = str(reply_to or "")
    plan: list[dict[str, Any]] = [
        {"mode": "markdown", "keyboard": keyboard, "reply_to": passive},
    ]
    if passive:
        plan.append({"mode": "markdown", "keyboard": keyboard, "reply_to": ""})
    if keyboard:
        plan.append({"mode": "markdown", "keyboard": {}, "reply_to": passive})
        if passive:
            plan.append({"mode": "markdown", "keyboard": {}, "reply_to": ""})
    if not has_image and not has_user_mentions:
        plan.append({"mode": "text", "keyboard": {}, "reply_to": ""})

    deduped: list[dict[str, Any]] = []
    for step in plan:
        if not deduped or deduped[-1] != step:
            deduped.append(step)
    return deduped


def _degrade_note(
    cur: dict[str, Any], nxt: dict[str, Any], action: ActionResult, *, quote_ref: str
) -> str:
    """把「这一步为什么被拒、下一步改成了什么」写成一句人话（带平台原话）。"""
    why = f"{action.code}：{action.detail or '平台未说明'}"
    if cur["mode"] == "markdown" and nxt["mode"] == "text":
        return f"Markdown 被平台拒绝（{why}），已降级为**纯文本**重发。"
    if cur["keyboard"] and not nxt["keyboard"]:
        return f"按钮被平台拒绝（{why}），已去掉按钮继续发送。"
    if cur["reply_to"] and not nxt["reply_to"]:
        keep = "（引用已保留）" if quote_ref else ""
        return f"被动回复没生效（{why}），已改为主动发送{keep}。"
    return f"平台拒绝了这一步（{why}），已尝试下一种方式。"


def _mark_sent_trace(
    trace: dict[str, Any], *, reply_to: str | None, quote_ref: str, markdown: bool = False
) -> None:
    """把「这次实际发了什么」写进 ``trace``（纯文本与 Markdown 两条路径**共用**）。

    ⚠️ **不要在这里退回"回显尾 6 位"**：实测 400 条真实 ``REFIDX_`` 里，
    尾 6 位只有 1 种取值（后段每群固定），而前 8 位 400/400 各不相同 ——
    回显尾部会让人**以为对上了就是引对了**。一个"像验证、其实没验证"的信号
    比没有更糟。详见 :func:`core.collect_quote.quote_ref_fingerprint`。

    抽成一处还有个副作用（是好事）：让证伪脚本的注入点保持**唯一**
    （全仓只有这一行 ``quote_ref_fingerprint(...)``），于是"回显退化"这种回归
    被一处注入就能同时覆盖两条发送路径。
    """
    trace.update(
        sent_passive=bool(reply_to),
        sent_reference=bool(quote_ref),
        sent_reference_fp=quote_ref_fingerprint(quote_ref) if quote_ref else "",
    )
    if markdown:
        trace["sent_markdown"] = True


def _apply_reply_and_reference(
    kwargs: dict[str, Any], *, reply_to: str | None, quote_ref: str
) -> None:
    """把「被动回复」与「引用展示」两个**互不相同**的凭据写进请求体。

    这两个字段是**两件事**（2026-10-05 的核心教训，见 :meth:`send_group_passive`）：

    * ``msg_id`` + ``msg_seq`` → 这次发送**算不算被动回复**（不占主动额度）；
    * ``message_reference`` → 这条消息**显不显示成引用**。

    抽成一处只为让「markdown 路径」与「纯文本路径」不会各写一遍而漂移；
    ``_send`` 仍保留它自己的内联写法（**不动既有行为**）。
    """
    if reply_to:
        kwargs["msg_id"] = str(reply_to)
        kwargs["msg_seq"] = _msg_seq()
    if quote_ref:
        kwargs["message_reference"] = {"message_id": str(quote_ref)}


def _msg_seq() -> int:
    """被动回复的序号。用时间戳取模，避免引入随机数依赖。"""
    return int(time.time() * 1000) % 10000 or 1


# ---------------------------------------------------------------------------
# 按事件取端口
# ---------------------------------------------------------------------------


class PlatformCache:
    """按 ``(平台, 实例 id)`` 缓存平台端口。

    QQ 开放平台的客户端对象来自 ``event.bot``。同一个平台实例在不同事件上
    拿到的是同一个 bot 对象，因此按 ``(platform, platform_id)`` 缓存是安全且
    必要的（每次事件都新建会丢掉 bot 上的连接状态）。

    缓存键包含 platform_id，因此**多机器人实例天然隔离** ——
    这是旧项目踩过"两个 QQ 账号对同一条违规各撤回一次"之后加的约束。
    """

    def __init__(self, **options: Any) -> None:
        self._options = options
        self._cache: dict[str, QQOfficialPlatform] = {}
        self._last_key = ""

    def for_event(self, event: Any) -> QQOfficialPlatform | None:
        platform = _safe_get(event, "get_platform_name", "") or PLATFORM_QQ_OFFICIAL
        if platform not in QQ_OFFICIAL_PLATFORMS:
            return None
        platform_id = str(_safe_get(event, "get_platform_id", "") or "")
        key = f"{platform}:{platform_id}"
        bot = getattr(event, "bot", None)
        cached = self._cache.get(key)
        if cached is not None and (bot is None or cached._bot is bot):
            self._last_key = key
            return cached

        if bot is None:
            return None
        try:
            port = QQOfficialPlatform(
                bot,
                platform_name=platform,
                platform_id=platform_id,
                **self._options,
            )
        except Exception as exc:
            _log.warning("[N-Guard] 构造平台端口失败（已忽略）：%s", exc)
            return None
        self._cache[key] = port
        self._last_key = key
        return port

    def select(
        self, platform_id: str = "", platform_name: str = ""
    ) -> QQOfficialPlatform | None:
        """按已知实例选端口，或在缓存只有一个匹配端口时返回它。"""
        ports = [
            port for port in self._cache.values()
            if (not platform_id or port.platform_id == platform_id)
            and (not platform_name or port.name == platform_name)
        ]
        return ports[0] if len(ports) == 1 else None

    def latest(self) -> QQOfficialPlatform | None:
        """最近见到的可用端口。群操作通过 :meth:`select` 选取绑定实例。"""
        if not self._last_key:
            return None
        return self._cache.get(self._last_key)

    def latest_key(self) -> str:
        """最近一次端口的缓存键（调试用）。没有则空串。"""
        return self._last_key

    def clear(self) -> None:
        self._cache.clear()
        self._last_key = ""

    def __len__(self) -> int:
        return len(self._cache)
