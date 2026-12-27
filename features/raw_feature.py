"""**原始消息留痕** —— 把平台原始结构与未截断的送审全文落盘。

为什么要有这个功能（2026-10-05 用户的原始诉求）
-----------------------------------------------
用户先问了一个具体问题：「群里那条转发过来的聊天记录，有没有办法拿到完整信息？
或者你把 QQ 方面发的原始信息给我。」排查的结论是：

* 内容**确实到了**（日志里有摊平的 ``=== 消息 N === [消息内容] …``），
  但**只留了前 200 字**（``core.trace_text.TEXT_KEEP``，2026-10-18 前是 ``log_text_len``），
  其余当时在内存里、事后取不回；
* 平台原始 payload（``raw_message.raw_data``）**从来没落过盘** ——
  连"平台到底发了什么"都无从复核；
* 于是用户的要求是：**原始消息也落盘，越多越好**，并且**告警邮件要附原始内容**。

本功能就是那件事的落地。

它做了什么
----------
1. 拿 ``context.raw_payload``（适配层从平台原始事件里原样带出来的整个结构）；
2. **重新合成一次未截断的送审文本** —— 注意不是复用 ``materials["audit_text"]``：
   那一份被 ``collect_max_audit_chars`` 截过（默认 20000 字），而复用它就等于
   "把刚刚修好的截断问题又搬进数据库"；
3. 两份一起落进 ``raw_messages``（``infra/storage_raw.py``）；
4. 把「原始结构文本 + 未截断全文」放进 ``materials``，供告警邮件使用。

三个**刻意的取舍**（都不是随手写的）
------------------------------------
1. **不在判定链上**：本阶段产出的一切都**不参与**判定 ——
   ``RawArchiveStage`` 在 ``collect`` 之后跑，而规则只读 ``audit_text``。
   原始结构是未经校验的数据，让它回流进判定就等于绕过 L1 零信任。
2. **落盘失败绝不影响审核**：与持久化的既有约定一致 ——
   写不进去就记一笔并如实报 ``stored=False``，消息照常审。
3. **不静默**：截断、失败、跳过都会通过 ``context.note`` 与日志说出来。
   用户这次要的正是"事后能查"，而"悄悄没存"会让这个功能本身变成又一个坑。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from core.collect import compose_audit_text_ex
from core.context import (
    MATERIAL_RAW_ARCHIVE,
    MATERIAL_RAW_PAYLOAD,
    MATERIAL_RAW_RENDERED,
)
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from core.stages import StageResult
from infra.storage_raw import DEFAULT_MAX_PAYLOAD_CHARS, DEFAULT_MAX_ROWS

_log = get_logger()

#: 邮件里原始内容的默认上限（KB）。邮件不是数据库：正文过大会被收件方拒收或截断。
DEFAULT_MAIL_MAX_KB = 256

RAW_CONFIG_KEYS: tuple[str, ...] = (
    keys.RAW_ARCHIVE_ENABLE,
    keys.ADV_RAW_MAX_KB,
    keys.ADV_RAW_MAX_ROWS,
    keys.ADV_RAW_MAIL_ENABLE,
    keys.ADV_RAW_MAIL_MAX_KB,
)


def _kb_to_chars(kb: int) -> int:
    """KB → 字符数上限。

    中文一个字 3 字节（UTF-8），所以**不能**直接用 ``kb * 1024`` 当字符数 ——
    那会让"512KB"实际允许存到 1.5MB。按 3 字节/字保守换算，
    同时给一个下限（否则配置 1KB 会算出 341 字符、把正常消息全截掉）。
    """
    return max(1024, int(kb) * 1024 // 3)


async def archive_message(
    store: Any,
    settings: Any,
    envelope: Any,
    *,
    policy: Any = None,
    raw_payload: Any = None,
    rendered: str | None = None,
    skip_reason: str = "",
) -> dict[str, Any]:
    """把一条消息的**原始结构 + 未截断送审全文**落进 ``raw_messages``。

    **本函数是"原始留痕"的唯一写入实现** —— 阶段层（:class:`RawArchiveStage`）
    与分发层（:mod:`core.raw_sink`）都调它，避免两份实现漂移。

    为什么需要分发层也能调（2026-10-09，用户报「撤销说找不到这条消息」）
    ------------------------------------------------------------------
    留痕原先**只**写在阶段层，而"复读/同图去重"（``CacheGate``）与
    "豁免"（``ExemptionGate``）都在**分发层**就返回了 —— 这些消息
    **一次都没被存过**。于是引用它们发「群守卫撤回」时，本地反查必然落空，
    用户看到的是"我明明看到机器人收到了这条消息，它却说没有"。

    **去重省的是"送审"，豁免省的是"判定"，两者都不该省掉"记录"** ——
    与 :mod:`core.history_sink` 同一条教训（那里修的是上下文历史）。

    **绝不抛异常**：写不进去只如实返回 ``reason``，消息照常处理。

    Returns:
        ``{stored, truncated, bytes, reason, rendered}`` —— ``rendered`` 是
        本次合成（或调用方传入）的未截断全文，供阶段层做邮件副本。
    """
    if settings is not None and not settings.get_bool(keys.RAW_ARCHIVE_ENABLE, True):
        return {
            "stored": False, "truncated": False, "bytes": 0,
            "reason": "disabled", "rendered": rendered or "",
        }

    # ``max_len=0`` = 不限长（见 core.collect.compose_audit_text_ex）。
    # 刻意**重新合成**而不是复用 audit_text：那一份被 collect_max_audit_chars
    # 截过，复用等于把截断问题搬进数据库。
    if rendered is None:
        rendered, _reasons = compose_audit_text_ex(
            envelope,
            include_card=bool(getattr(policy, "review_card", True)),
            max_len=0,
        )
    else:
        _reasons = ()

    max_chars = DEFAULT_MAX_PAYLOAD_CHARS
    #: None = 不裁剪。只有 settings 存在且读到配置时才裁剪；不要在
    #: “拿不到配置”时退回硬编码 20,000 —— 那会在生产里静默误删历史。
    max_rows: int | None = None
    if settings is not None:
        max_chars = _kb_to_chars(
            settings.get_int(
                keys.ADV_RAW_MAX_KB, DEFAULT_MAX_PAYLOAD_CHARS // 1024,
                minimum=1,
            )
        )
        max_rows = settings.get_int(
            keys.ADV_RAW_MAX_ROWS, DEFAULT_MAX_ROWS, minimum=100)

    result: dict[str, Any] = {
        "stored": False, "truncated": False, "bytes": 0,
        "reason": "no_store", "rendered": rendered,
    }
    if store is None or not hasattr(store, "add_raw_message"):
        return result
    try:
        raw_result = await store.add_raw_message(
            group_ref=str(getattr(envelope, "group_ref", "") or ""),
            platform=str(getattr(envelope, "platform", "") or ""),
            platform_id=str(getattr(envelope, "platform_id", "") or ""),
            sender_ref=str(getattr(envelope, "sender_ref", "") or ""),
            sender_name=str(getattr(envelope, "sender_name", "") or ""),
            message_id=str(getattr(envelope, "message_id", "") or ""),
            #: 本条消息自己的「可引用 ID」（``REFIDX_…``）。落成独立一列，
            #: 删除撤回命令才能按引用反查到它 —— 那正是本表存在的理由之一。
            quote_ref=str(getattr(envelope, "quote_ref", "") or ""),
            message_type=int(getattr(envelope, "message_type", 0) or 0),
            message_ts=float(getattr(envelope, "timestamp", 0.0) or 0.0),
            payload=raw_payload,
            rendered=rendered,
            extra=_with_skip_reason({
                "attachments": [
                    {
                        "kind": str(getattr(a.kind, "value", a.kind) or ""),
                        "filename": str(getattr(a, "filename", "") or ""),
                        "url": str(getattr(a, "url", "") or ""),
                        "size": int(getattr(a, "size", 0) or 0),
                        "width": int(getattr(a, "width", 0) or 0),
                        "height": int(getattr(a, "height", 0) or 0),
                    }
                    for a in (getattr(envelope, "attachments", ()) or ())
                ],
                "audit_incomplete": list(_reasons),
                # 判定时实际用的截断长度 —— 与本表的全文对照，
                # 一眼看出"模型当时看到的是不是全部"。
                "audit_max_chars": int(
                    getattr(policy, "collect_max_audit_chars", 0) or 0
                ),
                # 成员身份用于举报资格复核；即使原始 payload 被裁剪也能读取。
                "role": str(
                    getattr(getattr(envelope, "role", None), "value",
                            getattr(envelope, "role", "") or "")
                    or ""
                ),
                "role_source": str(getattr(envelope, "role_source", "") or ""),
                "raw_available": raw_payload is not None,
            }, skip_reason),
            max_payload_chars=max_chars,
            max_rows=max_rows,
            trim_source="skip_archive" if skip_reason else "inbound",
        )
    except Exception as exc:
        _log.warning("[N-Guard] 原始消息落盘异常：%s", type(exc).__name__)
        result["reason"] = "error"
        return result

    if isinstance(raw_result, Mapping):
        result["stored"] = bool(raw_result.get("stored"))
        result["truncated"] = bool(raw_result.get("truncated"))
        result["bytes"] = int(raw_result.get("bytes") or 0)
        result["reason"] = str(raw_result.get("reason") or "")
    return result


def _with_skip_reason(extra: dict[str, Any], skip_reason: Any) -> dict[str, Any]:
    """把「为什么没送审」并进 ``extra`` —— **只在非空时写这个键**。

    ⚠️ 必须**合并**、不能替换：``extra`` 里已有 ``attachments`` 等元数据，
    整体覆盖会让"附件信息"凭空消失（那正是 2026-10-15 那类"面板上看不见图"的坑）。
    空串不写键 ⇒ 老行的 JSON 形状保持不变（升级前后可比）。
    """
    reason = str(skip_reason or "").strip()
    if reason:
        extra["skip_reason"] = reason
    return extra


class RawArchiver:
    """``services["raw_archiver"]`` 的实现：给分发层一个"补落盘"的入口。

    刻意做成**薄封装**：真正要落的字段与口径全在 :func:`archive_message`，
    这里只做"参数搬运"，避免两处各写一份 add_raw_message 调用。
    """

    def __init__(self, store: Any = None) -> None:
        self._store = store

    async def __call__(
        self, envelope: Any, settings: Any, policy: Any = None, raw_payload: Any = None,
        *, skip_reason: str = "",
    ) -> dict[str, Any]:
        return await archive_message(
            self._store, settings, envelope, policy=policy, raw_payload=raw_payload,
            skip_reason=skip_reason,
        )


class RawArchiveStage:
    """把原始结构 + 未截断全文落盘，并把它们交给下游（邮件）。"""

    name = "raw_archive"
    enabled_path = None

    def __init__(self, store: Any = None) -> None:
        self._store = store

    async def run(self, context: Any) -> StageResult:
        #: ★ 自检 / 模拟模式**必须短路**（2026-10-16 修的现存 bug）：
        #: 本阶段会往 ``raw_messages`` **落盘**，而测试台的承诺是"不落记录"。
        #: 原先只认"留痕总开关"，于是自检台每跑一次就写一行（探针 message_id
        #: ``SELFTEST``）—— "不落记录"是假的。跳过必须**可见**，故留下原因串。
        if bool(getattr(context, "selftest", False)) or bool(
            getattr(context, "simulate", False)
        ):
            which = "simulate" if getattr(context, "simulate", False) else "selftest"
            return StageResult.cont(context.note(f"raw_archive:skipped:{which}"))

        settings = getattr(context, "settings", None)
        if settings is not None and not settings.get_bool(keys.RAW_ARCHIVE_ENABLE, True):
            return StageResult.cont(context)

        envelope = context.envelope
        payload = getattr(context, "raw_payload", None)

        # ---- 落盘（与分发层的"补落盘"共用同一个实现，见 archive_message）------
        result = await archive_message(
            self._store,
            settings,
            envelope,
            policy=getattr(context, "policy", None),
            raw_payload=payload,
        )
        full_text = str(result.get("rendered") or "")

        # ---- 给邮件用的副本（受邮件上限保护）--------------------------------
        mail_enabled = True
        mail_max = DEFAULT_MAIL_MAX_KB
        if settings is not None:
            mail_enabled = settings.get_bool(keys.ADV_RAW_MAIL_ENABLE, True)
            mail_max = settings.get_int(
                keys.ADV_RAW_MAIL_MAX_KB, DEFAULT_MAIL_MAX_KB, minimum=0)
        if mail_enabled and mail_max > 0:
            limit = _kb_to_chars(mail_max)
            materials = dict(context.materials)
            materials[MATERIAL_RAW_PAYLOAD] = _json_text(payload, limit)
            materials[MATERIAL_RAW_RENDERED] = (
                full_text if len(full_text) <= limit else full_text[:limit]
            )
            context = context.evolve(materials=materials)

        materials = dict(context.materials)
        materials[MATERIAL_RAW_ARCHIVE] = {
            "stored": bool(result.get("stored")),
            "truncated": bool(result.get("truncated")),
            "bytes": int(result.get("bytes") or 0),
            "reason": str(result.get("reason") or ""),
            "payload_chars": len(_json_text(payload, 0)),
            "rendered_chars": len(full_text),
            "raw_available": payload is not None,
        }
        updated = context.evolve(materials=materials)

        # ---- 如实留痕（不静默）----------------------------------------------
        if payload is None:
            # 平台原始结构没取到 —— 这正是"以后要查却发现没有"的源头，必须说出来
            updated = updated.note("raw:no_payload")
        if result.get("truncated"):
            updated = updated.note(f"raw:truncated:{result.get('bytes')}B")
        if result.get("stored"):
            updated = updated.note(
                f"raw:stored:{result.get('bytes')}B/{len(full_text)}字"
            )
        elif result.get("reason") not in ("", "no_store", "disabled"):
            updated = updated.note(f"raw:not_stored:{result.get('reason')}")
        return StageResult.cont(updated)


def _json_text(value: Any, max_chars: int) -> str:
    """把任意结构序列化成 JSON 文本；``max_chars<=0`` 表示不限长。"""
    if value is None:
        return ""
    import json

    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return ""
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars]
    return text


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------


def provide(ctx: FeatureContext) -> None:
    ctx.provide("raw_archive", lambda services: services.get("store"))
    #: 给**分发层**用的"补落盘"入口 —— 被去重/豁免拦下的消息也要留痕，
    #: 否则引用它发「群守卫撤回」时本地反查必然落空（见 archive_message 的说明）。
    ctx.provide("raw_archiver", lambda services: RawArchiver(services.get("store")))


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*RAW_CONFIG_KEYS)
    store = ctx.service("store")
    if store is None:
        # 没有存储就没有"留痕"这件事可言。**如实告知**，不静默跳过。
        ctx.warn("原始消息留痕已跳过：存储未就绪（没有数据库就无法留痕）")
        return
    # 挂在 collect 之后：此时 ``audit_text`` 已合成、附件已解析、判定要用的一切都已就位。
    #
    # ⚠️ **不要指望"挂得早"就能覆盖阶段内短路**（2026-10-17 更正）。
    # 这里原先写着"且**早于本阶段之后**的所有判定 —— 因此被**阶段内**短路（图片复读等）的
    # 消息也已存下来了"。那句话在**真实装配顺序**下是**错的**：多个功能都用
    # ``after="collect"`` 这一个锚点，而装配规则是"**后注册的更靠近锚点**"
    # （见 ``core/features.py`` 的 ``add_stage`` 与"同锚点平局规则"），
    # 于是注册得晚的 ``wordlist`` / ``image_hash`` 把本阶段一路往后挤。实测顺序：
    #   collect → wordlist → image_hash → **image_dedup** → … → context → **raw_archive** …
    # ⇒ 图片复读一旦短路，本阶段**根本不会被执行**，那些消息一行都没进 ``raw_messages``
    #   —— 正是用户 2026-10-17 报的「图片发第二遍后撤回说找不到消息」的真因。
    #
    # ✅ 现在的兜底**不靠顺序巧合**：由 ``core/pipeline.py`` 的**短路分支**统一补落盘
    # （``short_circuit_reason()`` → ``remember_raw_message``；"该不该落"的清单在
    # ``core/raw_sink.py``）。本阶段只负责"进过审核链的那些消息"这一半。
    #
    # ⚠️ 但这**覆盖不到分发层**：``CacheGate``（复读/同图去重）与
    # ``ExemptionGate``（免审）在**阶段之前**就 return 了 —— 那些消息
    # 原先一条都没存过，而这正是「群守卫撤回」报"查不到记录"的根因
    # （2026-10-09）。补漏在 ``core/raw_sink.py``，与这里共用
    # :func:`archive_message` 这一份实现。
    ctx.add_stage(RawArchiveStage(store), after="collect")


RAW_ARCHIVE_FEATURE = FeatureSpec(
    name="raw_archive",
    provide=provide,
    install=install,
    description="原始消息留痕：把平台原始结构与未截断全文落盘，并交给告警邮件",
)


__all__ = [
    "DEFAULT_MAIL_MAX_KB",
    "RAW_ARCHIVE_FEATURE",
    "RAW_CONFIG_KEYS",
    "RawArchiveStage",
    "RawArchiver",
    "archive_message",
    "install",
    "provide",
]
