"""操作台的**每个操作具体做什么**。

从 :mod:`features.webui_ops_view` 拆出（参见那边与 ``webui_ops_platform`` 的说明）。
本模块只回答一个问题：**这个操作落到平台上是什么动作**。
参数校验、结果包装、状态判定都在 ``webui_ops_platform``，调度与页面在
``webui_ops_view`` —— 三层各自可独立阅读与测试。

一条贯穿全模块的纪律
--------------------
**每一次"提前拒绝"都必须说得出原因，且那原因是真的。** 本模块有两处主动预检：

1. 主动发消息前查该群 ``allow_proactive_msg`` —— 关掉了就**不发那次注定失败的请求**；
2. 撤回前若已知消息年龄超窗，**直接回 ``expired``**（端口层也有这道判断）。

两处都遵守同一条底线：**查不到就不拦**（``None`` ≠ ``False``）。
"查不到"是信息缺失，据它拒绝会让本来能成功的操作被我们自己挡掉。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.models import CODE_FAILED, CODE_OK, CODE_PERMISSION_DENIED
from core.group_profile import (
    clean_owner_ref,
    clean_profile_count,
    clean_profile_tags,
    clean_profile_text,
    parse_admin_permissions,
    read_profile_field,
)
from core.log import get_logger
from features.webui_ops_platform import (
    clean_message_id,
    clean_quote_ref,
    clean_ref,
    from_action,
    port_or_error,
    result,
)
from features.webui_ops_quote import resolve_quote_handle
#: ⚠️ 这里**只**需要校验函数：本动作已经**不再拼 @ 标签**了（纯文本通道不渲染，
#: 见下方「拒发闸」的说明）。``build_at_tag`` / ``prepend_tag`` 只在
#: ``webui_ops_markdown`` 里用（那条通道才渲染 @）。
from features.webui_ops_mention import check_mention_ref
from features.moderation_common import mark_recalled
from features.webui_ops_markdown import do_send_markdown

_log = get_logger()

#: 「本次操作的目标标识」在**结果体**里的键名 —— 只给日志用。
#:
#: 为什么需要它（2026-10-17 只读核查）：``audit()``（``features.webui_ops_view``）
#: 只能从结果体里取字段，而结果体原先**不含任何目标标识** —— 于是
#: 「面板操作台：recall_message 群=… 结果=成功」这条日志事后**指认不出撤的是哪一条**。
#: 本项目把"成功路径没留证据"列为缺陷，所以成功时把目标带进结果体。
#:
#: ⚠️ 它**只进日志**：``webui_ops_view.run_op`` 在 ``audit()`` 之后立刻把它
#: ``pop`` 掉，因此**不会**随 JSON 回到前端。键名带 ``__`` 前缀，
#: 与前端会渲染的字段（``detail``/``code``/…）天然不撞。
AUDIT_TARGET_KEY = "__audit_target__"

#: 接收设置 → 人话。**这是最常被问的问题的答案**：
#: 若是 ``only_mention``，机器人只收 @ 它的消息，全量审核自然不会触发。
_RECV_HINTS: dict[str, str] = {
    "all": "接收全部消息 —— 全量审核能正常触发。",
    "only_mention": "只接收 @ 机器人的消息 —— **普通消息收不到**，"
                    "全量审核不会触发（只有被 @ 时才会）。",
    "mention_and_context": "接收 @ 机器人的消息及其上下文。",
}


def recv_hint(setting: str) -> str:
    return _RECV_HINTS.get(str(setting or ""), "")


# ---------------------------------------------------------------------------
# 发消息
# ---------------------------------------------------------------------------


async def do_send(services: Mapping[str, Any], op_id: str, group: str,
                  v: Mapping[str, Any]) -> dict[str, Any]:
    port, error = await port_or_error(services, op_id, group_ref=group)
    if error is not None:
        return error

    text = str(v.get("text") or "")

    # ⚠️ 这两个 ID **不是一回事**（2026-10-05 修，用户报"粘贴了 ID 却没有引用效果"）：
    #
    # | 参数 | 值形态 | 作用 |
    # | :--- | :--- | :--- |
    # | ``quote_ref`` | ``REFIDX_…``（约 135 字符） | 决定这条消息**显示成引用** |
    # | ``reply_to``  | ``ROBOT1.0_…``（5 分钟内） | 决定这次发送**算被动回复** |
    #
    # 旧实现只有一个 ``reply_to``，提示语却写着"填了就是引用那条消息的被动回复" ——
    # 于是用户拿 ``ROBOT1.0_…`` 去当引用用，且代码**根本没发**
    # ``message_reference`` ⇒ 平台照常收下、照常发出、就是不显示引用。
    raw_quote = str(v.get("quote_ref") or "").strip()
    raw_reply = str(v.get("reply_to") or "").strip()

    #: 容错迁移：把"可引用 ID 误填进被动回复字段"自动纠正过来。
    #:
    #: 为什么值得做：**老界面上那个字段的标签就写着「引用回复的消息 ID」**，
    #: 用户把 ``REFIDX_…`` 填进去是完全合情合理的 —— 而那样只会变成一次
    #: "被动回复"（还没引用效果）。与其让用户吃这个哑巴亏，不如**看懂他的意图**：
    #: 形如 ``REFIDX_`` 的值只可能是引用用的，不可能是被动回复凭据。
    #: 这和"解析不了就当没填"是相反的做法 —— 后者正是用户第三次反馈的形态。
    if not raw_quote and raw_reply.startswith("REFIDX_"):
        raw_quote, raw_reply = raw_reply, ""
        _log.info("[N-Guard] 操作台：可引用 ID 被填进了「被动回复」字段，已自动按引用处理")

    quote_ref = clean_quote_ref(raw_quote)
    if raw_quote and not quote_ref:
        # 不是完整 ID —— 试**短句柄**（``1`` = 最近一条 / ``#2926`` = 记录号）。
        # 这是本轮的关键改动：让用户**不必碰那个 135 字符的值**
        # （见 features/webui_ops_quote.resolve_quote_handle 的说明）。
        quote_ref, why = await resolve_quote_handle(
            services, group_ref=group, token=raw_quote
        )
        if why:
            # 解析不了**明确报错**，绝不静默当成"没填" ——
            # 悄悄当空值发出去，用户会以为引用生效了（这就是本次的形态）。
            return result(op_id, ok=False, code=CODE_FAILED, detail=why,
                          extra={"mode": "未发送", "quote_ref": False})
        _log.info("[N-Guard] 操作台：引用用短句柄 %r 解析成功（尾 %s）",
                  raw_quote, str(quote_ref)[-6:])

    reply_to = raw_reply
    if raw_reply:
        # ⚠️ 这里是**唯一**一处严格校验 ``reply_to`` 的地方。
        #    为什么不在 ``params_of`` 里校验（曾经就是那样，结果是坏的）：
        #    * 老界面那个格子的标签叫「引用回复的消息 ID」，用户把 ``REFIDX_…``
        #      填进来 —— ``clean_message_id`` 会当场清空它（REFIDX 含 ``+`` ``/``），
        #      于是**上面那条容错迁移永远看不到这个值**，等于白写；
        #    * 清空之后还会被报成"**你没填**"，而不是"填得不对"。
        #    ⇒ 严格校验放在这里，因为只有这里能说清**该填哪个格子**。
        reply_to = clean_message_id(raw_reply)
        if not reply_to:
            return result(
                op_id, ok=False, code=CODE_FAILED,
                detail="「被动回复的消息 ID」填的值不合法（应为 `ROBOT1.0_…` 形态，"
                       "5 分钟内有效）。它**与引用无关** —— "
                       "如果你是想引用某条消息，请填「引用哪条消息」（填序号 1 即可）。",
                extra={"mode": "未发送", "quote_ref": bool(quote_ref)},
            )

    #: ⚠️⚠️ **这个动作已经不再对外提供「＠某人」**（2026-10-10 用户拍板，v0.57.0 起）。
    #:
    #: 原因是一条**实测结论**（新格式与旧格式都在测试群验过，用户目视确认）：
    #: **纯文本通道（``msg_type=0``）平台不解析 @ 标签** ——
    #: ``<qqbot-at-user id="…" />`` 与旧的 ``<@openid>`` 都只会显示成**一段字面代码**；
    #: 同样的标签放进 **Markdown**（``msg_type=2``）才渲染成 @气泡。
    #: 官方《文本交互》写着"支持文本消息"，但真机不是（又一次"文档 ≠ 真机"）。
    #:
    #: 所以「以机器人身份发消息」里那格**已被删掉**（`webui_ops_catalog.py`）：
    #: 留一个永远用不了、填了还会让群里多出一段代码的入口，比没有入口更糟。
    #: **要 @ 人请用「以机器人身份发 Markdown 消息」**（那一格有下拉，且实测能渲染）。
    #:
    #: 下面这段**不是**"照抄正确做法"的备用实现，而是一道**拒发闸**。
    #: 参数已不在目录里 ⇒ ``params_of`` 只搬运**已声明**的参数 ⇒ 正常路径走不到它；
    #: 但两种现实必须挡住：
    #:   (a) 旧前端还在浏览器缓存里、仍然渲染那格并把它提交上来；
    #:   (b) 将来有人把参数加回目录，却不知道"纯文本不渲染"这个事实。
    #: 这两种情况都必须**当场拒发并指路**，而不是把标签拼进纯文本发出去 ——
    #: 那正是用户看到的"群里一段代码"（2026-10-10，``msg_type=0`` 不解析 @ 标签）。
    #:
    #: ★ 两段的**顺序**是有意的，别调换：
    #:   先 ``check_mention_ref``（对着**本群名录**定向查全表）→ 再以"通道不支持"为由拒。
    #:   这样「名录外 / 形态非法」与「通道不支持」是两个**互不掩盖**的原因；
    #:   e2e ⑨ 正是靠这一点证明"校验确实放行了排在下拉 100 名之外的人"
    #:   （若校验没放行，拒绝语会变成"不在见过的成员里" —— 那是**谎报**）。
    mention_ref_raw = str(v.get("mention_ref") or "").strip()
    mention_tag = ""
    if mention_ref_raw:
        why = await check_mention_ref(services, group_ref=group, member_ref=mention_ref_raw)
        if why:
            return result(op_id, ok=False, code=CODE_FAILED, detail=why,
                          extra={"mode": "未发送", "quote_ref": bool(quote_ref)})
        #: ★ 校验过了，但**这条通道发不出 @** ⇒ 如实拒发（绝不放一段没效果的代码进群）。
        return result(
            op_id, ok=False, code=CODE_FAILED,
            detail="**纯文本通道不会把 @ 标签渲染成 @气泡** ——"
                   "平台只在 Markdown（``msg_type=2``）里解析 @ 标签，"
                   "纯文本（``msg_type=0``）发出去只会是**一段字面代码**"
                   "（新旧两种标签形态都在测试群真机验过：同样只显示成代码）。\n"
                   "这个人本身是**能 @ 的**；要 @ 人请改用"
                   "「**以机器人身份发 Markdown 消息**」里的「＠某人」那一格"
                   "（那条通道实测能渲染出 @气泡）。",
            extra={"mode": "未发送", "mention": False, "mention_refused": True},
        )

    #: 平台响应与"实际发了什么"的回收桶（见 `_call_capture` 的说明）。
    trace: dict[str, Any] = {}

    #: 结果里如实回报**用了哪种方式**，并说明"引用到底有没有生效" ——
    #: 这正是本次用户看不出问题的那个点（消息发出来了，但没人知道没引用上）。
    extra: dict[str, Any] = {
        "chars": len(text),
        "quote_ref": bool(quote_ref),
        "passive": bool(reply_to),
        #: 「到底 @ 了没有」必须可自证（本项目：别把这类信息只挂在失败路径上）。
        "mention": bool(mention_tag),
        "mode": ("被动回复" if reply_to else "主动发送")
                + (" + 引用" if quote_ref else "")
                + (" + ＠某人" if mention_tag else ""),
    }

    if reply_to:
        # 降级（被动失败改主动）时，动作层给出的 detail 里会写明"引用已保留"——
        # ``from_action`` 原样搬运，不在这里覆盖。
        action = await port.send_group_passive(group, text, reply_to,
                                               quote_ref=quote_ref, trace=trace)
    else:
        allowed = await proactive_allowed(port, group)
        if allowed is False:
            # 已知该群关了主动消息 —— 不发这一次注定失败的请求，直接给可操作的原因。
            # （也少一次无谓的风控暴露。）
            return result(
                op_id, ok=False, code=CODE_PERMISSION_DENIED,
                detail="该群已关闭「允许主动发送」—— 平台会直接拒收主动消息",
                extra={
                    "mode": "主动发送",
                    "platform_hint": "可以改用「被动回复」：填一个 5 分钟内的"
                                     "消息 ID（「原始记录」里越新的越合适）。",
                },
            )
        action = await port.send_group(group, text, quote_ref=quote_ref, trace=trace)

    extra.update(trace)
    #: ⚠️ **只填了「被动回复的消息 ID」、没填「引用哪条消息」时，
    #:   结果里必须说清"这次不会有引用效果"。**
    #:
    #:   为什么：平台把这两件事做成了两个字段，而**旧版操作台那个字段的标签
    #:   就写着「引用回复的消息 ID」** —— 用户照着标签填、消息也确实发出去了、
    #:   就是没有引用。他没有任何办法知道"填错字段了"，只能一遍遍来问。
    #:   （2026-10-05 实际发生的第二次反馈就是这个。）
    extra["note"] = _send_note(quote_ref=quote_ref, reply_to=reply_to, action=action)
    _log.info(
        "[N-Guard] 面板发消息：群=%s 模式=%s 引用=%s 被动=%s 平台回应=%s",
        group or "（未指定）",
        extra["mode"],
        #: 回显**指纹**（``REFIDX_`` 之后前 8 位）。**不要改回"尾 6 位"** ——
        #: 实测那 6 位在 400 条真实记录里**只有 1 种取值**（每群固定），
        #: 它只会让人以为"对上了就引对了"。见 quote_ref_fingerprint。
        (f"有（指纹 {trace.get('sent_reference_fp')}）" if quote_ref else "无"),
        "有" if reply_to else "无",
        ("成功 id=" + str(trace.get("result_id"))[:18]) if action.ok
        else f"失败 {action.code}",
    )
    return from_action(op_id, action, extra=extra)


def _send_note(*, quote_ref: str, reply_to: str, action: Any) -> str:
    """给用户看的"这次到底做了什么"。

    ⚠️ **四种组合都要说话，包括"两个都没填"。**
    （2026-10-05 第三次反馈就是这么来的：用户什么都没填、点了执行，
    结果告诉他"成功"，他以为引用成功了 —— 因为**界面没有告诉他没带引用**。）

    只在"会让人误解的组合"上说话是不够的 —— 最需要说明的恰恰是
    "你以为带了、其实什么也没带"那一种。
    """
    if not action.ok:
        # 失败时 ``detail`` 已经承载了平台的真实原因，这里不重复。
        return ""
    if reply_to and not quote_ref:
        return (
            "ℹ️ 注意：这只填了「被动回复的消息 ID」，**不会产生引用效果** —— "
            "平台把「引用」和「被动回复」做成了两个不同的字段。"
            "要让消息显示成引用某条消息，请在最上面的「引用哪条消息」（或"
            "「原始记录」页那一行的「引用回复」按钮）里挑一条。"
        )
    if quote_ref and not reply_to:
        return (
            "ℹ️ 这是**主动发送 + 引用**（没带被动回复凭据）。"
            "若 QQ 里没看到引用，多半是因为这条消息已超出平台的 5 分钟被动回复窗口 —— "
            "请在「引用哪条消息」里挑一条**带「✓ 可直接引用」标记**的（那是 5 分钟内的）。"
        )
    if quote_ref and reply_to:
        return (
            "✅ 已按「被动回复 + 引用」发送（两个字段都带上了）。"
            "若 QQ 里仍未显示引用，请把这条结果反馈 —— 那就不是填错字段的问题了。"
        )
    # 两个都没填：**必须说**，否则用户会把"成功"当成"引用成功了"。
    return (
        "ℹ️ 本次是**主动发送，未带引用**（两个 ID 都是空的）。"
        "你看到的「成功」只表示消息发出去了。"
        "要让这条消息显示成引用某条消息，请在最上面的「引用哪条消息」里挑一条"
        "（优先挑带「✓ 可直接引用」标记的），然后重发。"
    )


async def proactive_allowed(port: Any, group: str) -> bool | None:
    """该群是否允许主动消息。``None`` = **查不到，不拦**（见模块文档）。"""
    probe = getattr(port, "group_profile", None) if port is not None else None
    if not callable(probe):
        return None
    try:
        profile = await probe(group)
    except Exception:
        return None
    if not bool(getattr(profile, "bot_state_ok", False)):
        # 状态没查到 ≠ 不允许。据"没查到"去拒绝，会把本来能发成功的操作挡掉。
        return None
    return bool(getattr(profile, "allow_proactive_msg", False))


# ---------------------------------------------------------------------------
# 撤回
# ---------------------------------------------------------------------------


async def do_recall(services: Mapping[str, Any], op_id: str, group: str,
                    v: Mapping[str, Any]) -> dict[str, Any]:
    port, error = await port_or_error(services, op_id, group_ref=group)
    if error is not None:
        return error

    # ⚠️ 用 ``clean_message_id`` 而**不是** ``clean_ref``：两者字符集不同
    #    （message_id 含 ``.`` 与 ``!``）。曾经用 clean_ref ⇒
    #    **1149 个真实 message_id 100% 被拒**，用户看到的是
    #    "复制了两个都说不是平台下发的 message_id"。
    message_id = clean_message_id(v.get("message_id"))
    if not message_id:
        return result(op_id, ok=False, code=CODE_FAILED,
                      detail="消息 ID 非法或为空。"
                             "请到「原始记录」页复制「消息 ID」列（那里可直接点复制），"
                             "或直接用那一行的「撤回」按钮（推荐，不必手工复制）。")

    age_raw = str(v.get("age_seconds") or "").strip()
    age = float(age_raw) if age_raw else None
    try:
        action = await port.recall(group, message_id, age)
    except TypeError:
        # 端口签名差异（老版本只有两个参数）：退化为不带年龄。
        # **不猜第三个参数的含义** —— 猜错会算错撤回窗口，那是个静默错误。
        action = await port.recall(group, message_id)
    #: ★ 撤回**被平台接受**之后立刻留痕（v0.62.3）。与群命令那条路**共用同一实现**
    #: （``features.moderation_common.mark_recalled``）—— 两条路各写一份必然漂移，
    #: 而漂移的症状是"从面板撤过的消息，命令那条路还把它当候选"，最难查。
    #: ⚠️ 留痕**失败不改本结果**：平台已经接受了，报"撤回失败"就是谎报；
    #: 失败只在存储层记 warning（可见，但不误导）。
    extra: dict[str, Any] = {}
    if bool(getattr(action, "ok", False)):
        await mark_recalled(services, group, message_id)
        #: ★ 成功时把**目标消息 ID** 带进结果体 —— 只给 ``audit()`` 写日志用
        #: （``run_op`` 在 audit 之后立刻 pop 掉，绝不回给前端）。
        #: 没有它，"面板撤回成功"这条日志事后指认不出撤的是哪一条
        #: （见 :data:`AUDIT_TARGET_KEY` 的说明）。失败路径不带：
        #: 那时 ``detail``/``code`` 已说清原因，日志口径保持既有一字不变。
        extra[AUDIT_TARGET_KEY] = message_id
    return from_action(op_id, action, extra=extra)


# ---------------------------------------------------------------------------
# 禁言 / 解禁
# ---------------------------------------------------------------------------


async def do_mute(services: Mapping[str, Any], op_id: str, group: str,
                  v: Mapping[str, Any]) -> dict[str, Any]:
    port, error = await port_or_error(services, op_id, group_ref=group)
    if error is not None:
        return error

    member = clean_ref(v.get("member_ref"))
    if not member:
        return result(op_id, ok=False, code=CODE_FAILED,
                      detail="成员标识非法（只能是平台下发的成员 openid）")

    minutes = int(v.get("minutes") or 0)
    seconds = minutes * 60
    action = await port.mute(group, member, seconds)
    return from_action(op_id, action, extra={
        "minutes": minutes,
        "seconds": seconds,
        # 0 分钟是有语义的（解除禁言），结果里必须写清这次到底是什么，
        # 否则事后看日志会以为"禁言了 0 分钟"什么都没做。
        "mode": "解除禁言" if seconds == 0 else f"禁言 {minutes} 分钟",
    })


# ---------------------------------------------------------------------------
# 群资料
# ---------------------------------------------------------------------------


async def query_profile(services: Mapping[str, Any], group: str) -> dict[str, Any]:
    """查群资料 —— 既是一个操作，也是操作台的**前置状态展示**。"""
    port, error = await port_or_error(services, "group_profile", group_ref=group)
    if error is not None:
        return error
    try:
        profile = await port.group_profile(group)
    except Exception as exc:
        _log.warning("[N-Guard] 操作台查群资料失败：%s", type(exc).__name__)
        return result("group_profile", ok=False, code=CODE_FAILED,
                      detail=f"查询失败：{type(exc).__name__}")

    setting = clean_profile_text(read_profile_field(profile, "recv_msg_setting"), max_len=32)
    permissions = parse_admin_permissions(read_profile_field(profile, "admin_permissions"))
    return result(
        "group_profile",
        ok=read_profile_field(profile, "ok") is True,
        code=clean_profile_text(read_profile_field(profile, "code"), max_len=64) or CODE_FAILED,
        detail=clean_profile_text(read_profile_field(profile, "detail"), max_len=2000),
        extra={
            # ⚠️ 两个接口**各自独立成败**，分开如实展示：
            #    /info 因白名单未开通而失败，不该掩盖 /bot_state 的接收设置 ——
            #    后者恰恰是排查"机器人收不到消息"的关键信息。
            "info_ok": read_profile_field(profile, "info_ok") is True,
            "bot_state_ok": read_profile_field(profile, "bot_state_ok") is True,
            "name": clean_profile_text(read_profile_field(profile, "name"), max_len=128),
            "member_num": clean_profile_count(read_profile_field(profile, "member_num")),
            "tags": list(clean_profile_tags(read_profile_field(profile, "tags"))),
            "class_text": clean_profile_text(read_profile_field(profile, "class_text"), max_len=256),
            "recv_msg_setting": setting,
            "recv_msg_hint": recv_hint(setting),
            "member_role": clean_profile_text(read_profile_field(profile, "member_role"), max_len=32),
            "allow_proactive_msg": read_profile_field(profile, "allow_proactive_msg") is True,
            "joined_at": clean_profile_text(read_profile_field(profile, "joined_at"), max_len=64),
            "owner_openid": clean_owner_ref(read_profile_field(profile, "owner_openid")),
            "owner_union_openid": clean_owner_ref(read_profile_field(profile, "owner_union_openid")),
            "admin_permissions": [
                {"permission": item.permission, "group_authorized": item.group_authorized}
                for item in permissions
            ],
            "admin_permissions_known": all(item.group_authorized is not None for item in permissions),
        },
    )


# ---------------------------------------------------------------------------
# 重新送审（⚠️ 已下线：操作台不再暴露它）
# ---------------------------------------------------------------------------


async def do_recheck(services: Mapping[str, Any], op_id: str, group: str,
                     v: Mapping[str, Any]) -> dict[str, Any]:
    """重新送审：**复用自检那条已验证的路径**（只判定、不处置、不落记录）。

    ⚠️ **已不再由操作台暴露**（2026-10-16 用户诉求④：「重新送审一段文字」
    与「测试」页**同源、功能重复**）。``features.webui_ops_catalog`` 里那条
    op 已删除；``DISPATCH`` 里换成了 :func:`refuse_recheck` 拒发闸。
    本函数**保留供测试页 / 内部复用** —— 它封装的正是"零信任校验 → 判定"
    这条已验证的链路，删掉会让未来想复用的人另写一份（绕过零信任）。

    为什么不另写一条判定链路：那条路走的是**真实的零信任校验**
    （``build_probe_raw`` 造 ``RawInbound``，由校验层自己清洗）。
    另写一条必然会绕过其中某一环 —— 而绕过零信任是本项目明令禁止的。
    """
    from features.selftest_feature import run_selftest

    body = await run_selftest(
        services, str(v.get("text") or ""), group_ref=group,
        sender_name=str(v.get("sender_name") or ""),
    )
    if not isinstance(body, Mapping):
        return result(op_id, ok=False, code=CODE_FAILED, detail="送审返回了意外的结果")
    if not body.get("ok"):
        return result(op_id, ok=False, code=CODE_FAILED,
                      detail=str(body.get("error") or "送审失败"))
    return result(
        op_id, ok=True, code=CODE_OK, detail="只判定、未处置、未落记录",
        extra={
            "verdict": dict(body.get("verdict") or {}),
            # ⚠️ ``judged`` 必须一起带出去：为假表示**没有真的调用大模型**
            #    （关键词短路 / 模型未配置）。只说"合规"会骗人 ——
            #    那正是本项目最忌讳的假成功，面板据此标警告色。
            "judged": bool(body.get("judged")),
            "llm_note": str(body.get("llm_note") or ""),
            "note": str(body.get("note") or ""),
            "rules": list(body.get("rules") or []),
            "accepted": bool(body.get("accepted")),
            "plan": str(body.get("plan") or ""),
        },
    )


async def refuse_recheck(services: Mapping[str, Any], op_id: str, group: str,
                         v: Mapping[str, Any]) -> dict[str, Any]:
    """**拒发闸**：操作台的「重新送审一段文字」已下线（2026-10-16 用户诉求④）。

    它**永远不执行送审**，只把用户指到「测试」页。

    为什么保留这个 ``DISPATCH`` 键、而不是把键一起删掉
    --------------------------------------------------
    与 :func:`do_send` 里 ``mention_ref`` 的"兜底拒发闸"同一思路（见那里的说明）：
    两种现实必须挡住 ——

    (a) **旧前端**：浏览器缓存里的旧 ``app.js`` 仍会提交
        ``op_id="recheck_text"``（前端按目录生成卡片，但缓存里的是旧目录）；
    (b) **将来**：有人把这条 op 加回目录，却不知道"它与「测试」页重复"。

    两种情况都该**当场拒发并指路**，而不是执行一次与被删功能重复的送审。

    ⚠️ 走不到它也算正常：``webui_ops_view.run_op`` 先在目录里查 ``op_id``，
    查不到会直接回「未知操作」⇒ 正常请求路径到不了这里。**这正是它作为"第二道
    防线"的定位** —— 与 ``mention_ref`` 那道闸一样，是给"目录被改回去"留的保险。
    """
    return result(
        op_id, ok=False, code=CODE_FAILED,
        detail="「重新送审一段文字」已并入「测试」页 —— 请到面板的「测试」标签页"
               "输入内容并跑一次判定（那里还会把送给大模型的提示词、模型原始回复"
               "与逐条规则一并摊开）。",
        extra={"moved_to": "selftest"},
    )


async def query_mute_state(services: Mapping[str, Any], group: str) -> dict[str, Any]:
    """查询群禁言状态（只读）。

    ⚠️ 查不到时**如实说"查不到"**，绝不返回一个空列表冒充"没有人被禁言" ——
    那会让用户以为某人没被禁言，从而做出相反的处置。
    """
    port, error = await port_or_error(services, "mute_state", group_ref=group)
    if error is not None:
        return error
    probe = getattr(port, "mute_state", None)
    if not callable(probe):
        return result("mute_state", ok=False, code=CODE_FAILED,
                      detail="当前平台适配不支持查询禁言状态")
    try:
        state = await probe(group)
    except Exception as exc:
        _log.warning("[N-Guard] 查询群禁言状态失败：%s", type(exc).__name__)
        return result("mute_state", ok=False, code=CODE_FAILED,
                      detail=f"查询失败：{type(exc).__name__}")
    if state is None:
        return result(
            "mute_state", ok=False, code=CODE_FAILED,
            detail="查询失败（平台未返回内容）",
            extra={"platform_hint": "常见原因：机器人不是群管理员，"
                                    "或该接口未对当前应用开放。"},
        )

    members = []
    for item in state.get("members") or ():
        members.append({
            "member_ref": str(getattr(item, "get", lambda *_: "")("member_openid") or ""),
            "name": str(getattr(item, "get", lambda *_: "")("username") or ""),
            "expire_at": str(getattr(item, "get", lambda *_: "")("mute_expire_at") or ""),
        })
    mode = str(state.get("global_mode") or "")
    return result(
        "mute_state", ok=True, code=CODE_OK,
        detail=("当前没有人被禁言" if not members
                else f"当前有 {len(members)} 人被禁言"),
        extra={
            "global_mode": mode,
            "global_mode_hint": _GLOBAL_MODE_HINTS.get(mode, ""),
            "muted_count": len(members),
            "members": members,
        },
    )


#: 全员禁言模式 → 人话。
_GLOBAL_MODE_HINTS: dict[str, str] = {
    "none": "未开启全员禁言",
    "always": "**全员禁言中** —— 普通成员都不能发言",
    "schedule": "设置了定时 / 周期性的全员禁言",
}


#: 操作 id → 实现。**新增操作时只需在这里登记一行**（外加 catalog 里一条声明）。
DISPATCH: dict[str, Any] = {
    "send_message": do_send,
    #: Markdown 发送是**独立操作**（实现见 ``features.webui_ops_markdown``）：
    #: 它靠模块拆分守住行数预算，且与 ``do_send`` 的请求构造完全不同。
    "send_markdown": do_send_markdown,
    "recall_message": do_recall,
    "mute_member": do_mute,
    "group_profile": lambda services, op_id, group, v: query_profile(services, group),
    #: ⚠️ 「重新送审一段文字」已下线（并入「测试」页，2026-10-16）。
    #: 这里**保留键、换成拒发闸** —— 旧前端/将来加回目录时会被明确拒发并指路，
    #: 而不是执行一次与被删功能重复的送审（与 ``mention_ref`` 兜底闸同思路）。
    "recheck_text": refuse_recheck,
    "mute_state": lambda services, op_id, group, v: query_mute_state(services, group),
}


__all__ = [
    "DISPATCH", "do_mute", "do_recall", "do_recheck", "do_send",
    "do_send_markdown", "refuse_recheck",
    "proactive_allowed", "query_mute_state", "query_profile", "recv_hint",
]
