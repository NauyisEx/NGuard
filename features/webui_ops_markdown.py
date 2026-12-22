"""「以机器人身份发 Markdown 消息」这个操作的**具体实现**。

从 :mod:`features.webui_ops_actions` 拆出来（那支已 450+ 行，越过行数预算）——
按项目纪律「逻辑膨胀要拆分，不抬预算」。只放这一个操作，
因为它与 ``do_send`` 共享参数语义、却在**请求构造**上完全不同（Markdown vs 纯文本）。

为什么是**独立的操作**，而不是给 ``send_message`` 加个「模式」开关
------------------------------------------------------------------------
操作台的参数控件只有 ``text / long / int`` 三种（**没有下拉枚举**，见
:class:`features.webui_ops_catalog.OpParam`）。给 ``send_message`` 加"模式"，
要么动前端加下拉（老界面看不到），要么让用户手填 ``markdown`` 字样（必错）。
⇒ 原 ``send_message`` **一行都不动**，两条并列。

★ 图片：**尺寸必须由我们填**
------------------------------
QQ 群聊 Markdown 的图片**必须**带 ``![alt #宽px #高px](url)``；缺尺寸时平台
**不渲染成图片、也不报错**（真机结论，见 ``adapters.qq_markdown`` 模块头）。
因此这里在发送前：

1. 取图片字节（走**既有**的 ``media`` 端口 —— 它自带 SSRF 防护与体积上限，
   **绝不**自己写 urllib 裸取）；
2. 从字节读出真实宽高（``infra.media.read_image_size``，只读文件头、不解码像素）；
3. 把尺寸填进参数图片与**正文里用户手写的图片**；
4. **任何一步失败都如实报错、不发送** —— 绝不退化成"不带尺寸"（那正是静默空白）。

★ **一个框**：图片与按钮都写在正文里（2026-10-08 用户要求）
------------------------------------------------------------------
用户原话：「正文和按钮为什么要分两个框来？能不能正文中间穿插按钮？我直接填 Markdown 原始代码。」
所以本操作**只有一个输入框**（``text``），用户直接粘贴 Markdown 原文：

* **图片**：正文里写 ``![说明](https://…/a.png)`` 即可（尺寸自动补，见下）；
* **按钮**：正文里写一个 ```` ```buttons ```` 围栏块，块内每行 ``文案 | 动作``
  （见 :func:`adapters.qq_markdown.extract_buttons_block`）——
  我们会把它抽出来送 ``keyboard`` 字段，**正文里不留痕迹**。

⚠️ **按钮不能"穿插在正文中间"**：平台把 ``keyboard`` 做成**独立的请求字段**
（``keyboard [Keyboard]``，与 ``markdown`` 平级），正文只是一段字符串 ——
**没有**任何语法能把按钮放进正文的某个位置。官方文档也**未规定**按钮的呈现位置
⇒ 按"由平台决定、不可控"如实告知用户（见 ``docs/MARKDOWN-GUIDE.md``）。

⚠️ 降级与失败一律**如实回报**（见 ``adapters.qq_official.send_group_markdown``）。
"""

from __future__ import annotations

from typing import Any, Mapping

from adapters.qq_markdown import (
    apply_sizes,
    extract_buttons_block,
    iter_images,
    parse_buttons,
    unsized_images,
)
from core.log import get_logger
from core.models import CODE_FAILED, CODE_NOT_SUPPORTED, CODE_PERMISSION_DENIED
from features.webui_ops_platform import (
    clean_message_id,
    clean_quote_ref,
    from_action,
    port_or_error,
    result,
)
from features.webui_ops_quote import resolve_quote_handle
from features.webui_ops_mention import (
    build_at_tag,
    parse_mention_refs,
    prepend_tag,
)
from infra.media import DEFAULT_MAX_BYTES, DEFAULT_TIMEOUT, read_image_size

_log = get_logger()

#: 取字节失败码 → 人话。**必须带上"下一步"**（只说"失败"，用户无从下手）。
_FETCH_HINTS: dict[str, str] = {
    "missing": "图片地址为空",
    "bad_scheme": "不是 http/https 地址",
    "blocked_host": "该地址指向内网/回环，出于安全已拒绝",
    "timeout": "下载图片超时",
    "http_error": "图片地址返回了 HTTP 错误",
    "network_error": "网络不通，取不到图片",
    "too_large": "图片超过体积上限",
    "empty": "图片地址返回了空内容",
    "error": "下载图片时出错",
}


async def _image_size_of(
    services: Mapping[str, Any], url: str
) -> tuple[tuple[int, int] | None, str]:
    """取图片真实 ``(宽, 高)``。返回 ``(size, 错误说明)``，**永不抛异常**。

    ★ 用**既有的** ``media`` 端口取字节：它已经处理了 SSRF 防护、体积上限、
    超时分类（见 ``infra.media``）。自己写 urllib 裸取会把这些防护一起丢掉。

    ⚠️ 这里下载的是**整张图**（端口按上限限读），而不是只取文件头做一个
    Range 请求 —— Range 要绕开端口的防护自己发，为省几百 KB 丢掉 SSRF/限读
    保护**不划算**；图片本就有 5 MiB 上限，代价可控。
    """
    fetcher = services.get("media")
    if fetcher is None:
        return None, "素材获取服务不可用，无法探测图片尺寸"
    try:
        got = await fetcher.fetch(
            url, max_bytes=DEFAULT_MAX_BYTES, timeout=DEFAULT_TIMEOUT
        )
    except Exception as exc:                                   # noqa: BLE001
        return None, f"下载图片失败（{type(exc).__name__}）：{url}"

    if not getattr(got, "ok", False):
        code = str(getattr(got, "code", "failed"))
        detail = str(getattr(got, "detail", "") or "")
        why = _FETCH_HINTS.get(code, "下载图片失败")
        return None, f"{why}（{code}{'：' + detail if detail else ''}）：{url}"

    size = read_image_size(bytes(getattr(got, "data", b"") or b""))
    if size is None:
        return None, (
            f"取到了字节、但**读不出图片尺寸**（可能不是图片，或格式不支持）：{url}"
        )
    return size, ""


async def _ensure_image_sizes(
    services: Mapping[str, Any], text: str
) -> tuple[str, str]:
    """把正文里**没带尺寸**的图片补上真实尺寸。返回 ``(新正文, 错误说明)``。

    用户完全可能自己写 ``![](url)`` / ``![alt](url)`` —— 那一样会**静默不显示**。
    ⚠️ **补不上就报错（指出是哪张图），绝不放过**。
    """
    refs = unsized_images(text)
    if not refs:
        return text, ""
    sizes: dict[str, tuple[int, int]] = {}
    # 同一个 url 只探测一次（正文里可能贴了多遍）
    for url in dict.fromkeys(ref.url for ref in refs):
        size, why = await _image_size_of(services, url)
        if size is None:
            return text, (
                "正文里有**没带尺寸**的图片 —— 平台不会把它渲染成图片（真机结论："
                "缺 `#宽px #高px` 时平台不报错、只是不显示）。" + why
            )
        sizes[url] = size
    return apply_sizes(text, sizes), ""


async def _resolve_quote_and_reply(
    services: Mapping[str, Any], op_id: str, group: str, v: Mapping[str, Any]
) -> tuple[str, str, dict[str, Any] | None]:
    """解析 ``quote_ref`` / ``reply_to`` —— 与 ``do_send`` **完全同语义**。

    刻意不复用 ``do_send`` 内部那段：那会把「纯文本发消息」的行为一起改到
    （本轮的硬约束是"``send_message`` 一行不动"）。这里独立实现，
    但**逐字对齐**它的容错与报错，避免两条路径对同一个输入给不同结论。
    """
    raw_quote = str(v.get("quote_ref") or "").strip()
    raw_reply = str(v.get("reply_to") or "").strip()

    # 老界面那个格子叫「引用回复的消息 ID」，用户把 REFIDX_… 填进来是合理的。
    if not raw_quote and raw_reply.startswith("REFIDX_"):
        raw_quote, raw_reply = raw_reply, ""
        _log.info("[N-Guard] 操作台(Markdown)：可引用 ID 被填进「被动回复」字段，已按引用处理")

    quote_ref = clean_quote_ref(raw_quote)
    if raw_quote and not quote_ref:
        quote_ref, why = await resolve_quote_handle(services, group_ref=group, token=raw_quote)
        if why:
            return "", "", result(op_id, ok=False, code=CODE_FAILED, detail=why,
                                  extra={"mode": "未发送"})

    reply_to = raw_reply
    if raw_reply:
        reply_to = clean_message_id(raw_reply)
        if not reply_to:
            return "", "", result(
                op_id, ok=False, code=CODE_FAILED,
                detail="「被动回复的消息 ID」填的值不合法（应为 `ROBOT1.0_…` 形态，"
                       "5 分钟内有效）。它**与引用无关** —— "
                       "如果你是想引用某条消息，请填「引用哪条消息」（填序号 1 即可）。",
                extra={"mode": "未发送", "quote_ref": bool(quote_ref)},
            )
    return quote_ref, reply_to, None


async def do_send_markdown(services: Mapping[str, Any], op_id: str, group: str,
                           v: Mapping[str, Any]) -> dict[str, Any]:
    """发一条 Markdown 消息。**永不抛异常**（由 ``_execute`` 兜底，这里也自成闭环）。"""
    port, error = await port_or_error(services, op_id, group_ref=group)
    if error is not None:
        return error

    #: Markdown 是 QQ 开放平台群聊独有的能力。取不到方法 ⇒ **fail-closed** 如实说，
    #: 绝不回落到纯文本（那会让"我明明点了 Markdown"变成一次静默的纯文本发送）。
    sender = getattr(port, "send_group_markdown", None)
    if not callable(sender):
        return result(
            op_id, ok=False, code=CODE_NOT_SUPPORTED,
            detail="当前平台不支持发送 Markdown 消息（该能力仅 QQ 开放平台群聊可用）。",
        )

    text = str(v.get("text") or "")

    # ★ 按钮：从正文里抽出 ```buttons 块（抽出后正文**不留痕迹**）。
    #   闭合 / 唯一性 / 空块 都由 extract_buttons_block 判（见它的说明）。
    text, buttons_body, block_error = extract_buttons_block(text)
    if block_error:
        return result(op_id, ok=False, code=CODE_FAILED, detail=block_error,
                      extra={"mode": "未发送"})
    if buttons_body.strip():
        _keyboard, btn_error = parse_buttons(buttons_body)
        if btn_error:
            # 提前在面板这层报错（带行号），而不是等平台拒 —— 用户能照着行号直接改。
            return result(
                op_id, ok=False, code=CODE_FAILED,
                detail=f"```buttons 块内有错：{btn_error}（行号按块内从 1 数）",
                extra={"mode": "未发送", "has_buttons": True},
            )

    # ★ 图片：正文里手写的无尺寸图片，补真实尺寸（补不上则**报错不发**）
    text, size_error = await _ensure_image_sizes(services, text)
    if size_error:
        return result(op_id, ok=False, code=CODE_FAILED, detail=size_error,
                      extra={"mode": "未发送", "has_image": True})

    if not text.strip():
        return result(
            op_id, ok=False, code=CODE_FAILED,
            detail="正文是空的（是不是只填了 ```buttons 块？）—— 按钮必须跟正文一起发。",
            extra={"mode": "未发送"},
        )

    quote_ref, reply_to, bad = await _resolve_quote_and_reply(services, op_id, group, v)
    if bad is not None:
        return bad

    #: 「＠某人」：标签拼在 **Markdown 正文最前面**（平台没有独立的"提及"字段，
    #: 文档明确 markdown 消息也支持 @）。这里允许多个成员，输入值可按行或逗号分隔。
    #: 必须在 `params_of` 的 ``clean_text`` 之后拼（否则标签会被一起截掉），
    #: 只校验 openid 形态，不要求本地名录已经见过该成员。用户可以从原始记录取得
    #: 成员标识，平台最终决定该标识能否在当前群渲染成真实 @。
    mention_tag = ""
    mention_refs: tuple[str, ...] = ()
    mention_ref_raw = str(v.get("mention_ref") or "").strip()
    if mention_ref_raw:
        mention_refs, why = parse_mention_refs(mention_ref_raw)
        if why:
            return result(op_id, ok=False, code=CODE_FAILED, detail=why,
                          extra={"mode": "未发送", "mention": False})
        if not mention_refs:
            return result(
                op_id, ok=False, code=CODE_FAILED,
                detail="没有识别到成员标识。请填写一个或多个群成员 openid。",
                extra={"mode": "未发送", "mention": False},
            )
        mention_tag = " ".join(build_at_tag(ref) for ref in mention_refs)
        text, why = prepend_tag(text, mention_tag, is_markdown=True)
        if why:
            #: 装不下 ⇒ **拒绝发送**。Markdown 尤其不能砍：会把图片语法切成半截，
            #: 平台把剩下那半截当**纯文字**发进群（垃圾），而且 `has_image`
            #: 是在拼接**之后**算的 ⇒ 连"含图不降级"那道防线也会被绕过。
            return result(op_id, ok=False, code=CODE_FAILED, detail=why,
                          extra={"mode": "未发送", "mention": False})

    trace: dict[str, Any] = {}
    extra: dict[str, Any] = {
        "chars": len(text),
        "markdown": True,
        "has_image": bool(iter_images(text)),
        "has_buttons": bool(buttons_body.strip()),
        "quote_ref": bool(quote_ref),
        "passive": bool(reply_to),
        #: 「到底 @ 了没有」必须可自证。
        "mention": bool(mention_tag),
        "mention_count": len(mention_refs),
        "mode": ("被动回复" if reply_to else "主动发送")
                + (" + 引用" if quote_ref else "")
                + (f" + ＠{len(mention_refs)}人" if mention_refs else ""),
    }

    if not reply_to:
        # 惰性 import：``webui_ops_actions`` 顶部会 import 本模块登记 DISPATCH，
        # 这里若也在顶部 import 它就会成环。函数内 import 不影响运行期行为。
        from features.webui_ops_actions import proactive_allowed

        allowed = await proactive_allowed(port, group)
        if allowed is False:
            return result(
                op_id, ok=False, code=CODE_PERMISSION_DENIED,
                detail="该群已关闭「允许主动发送」—— 平台会直接拒收主动消息",
                extra={
                    "mode": "主动发送",
                    "platform_hint": "可以改用「被动回复」：填一个 5 分钟内的消息 ID。",
                },
            )

    action = await sender(
        group, text,
        buttons=buttons_body, quote_ref=quote_ref, reply_to=reply_to, trace=trace,
        has_user_mentions=bool(mention_refs),
    )
    extra.update(trace)
    _log.info(
        #: ``字数`` 是 2026-10-10 补的：用户报"发出去变成 123123"时，
        #: 日志里**没有任何出站痕迹**，只能靠猜 —— 以后"到底发了多长"一眼可见。
        "[N-Guard] 面板发 Markdown：群=%s 模式=%s 字数=%d 图片=%s 按钮=%s 平台回应=%s",
        group or "（未指定）",
        extra["mode"],
        extra["chars"],
        "有" if extra["has_image"] else "无",
        "有" if extra["has_buttons"] else "无",
        ("成功 id=" + str(trace.get("result_id"))[:18]) if action.ok
        else f"失败 {action.code}",
    )
    return from_action(op_id, action, extra=extra)


__all__ = ["do_send_markdown"]
