"""采集层 —— 把一条消息**榨成可判定的文本**。

这个模块回答用户提出的那个问题：「QQ 上线各种稀奇古怪的卡片格式怎么办？」

答案不是穷举卡片类型（平台加一种就漏一种），而是**三层兜底**：

1. **``content`` 本身就是兜底**。官方文档的示例里，一条小程序卡片的消息体是
   ``{"message_type": 3, "content": "[卡片消息] 小程序\\n摘要: [每日打卡]…"}`` ——
   平台已经替我们做了文本化摘要。**只审 content 就能覆盖绝大多数卡片**。
2. **``ark_data`` 的字段白名单 + 兜底**。用已知的"承载文本"的键名取值；
   若一个都没有，再从任意字符串值里取几条 —— 新卡片类型只要还带文字就能被审到。
3. **未知类型不丢弃、不静默**。``message_type`` 出现没见过的值时不判合规也不判违规，
   交给上层记一条诊断；同时只要还有可审内容就照常审。

另外两类也在这里处理：

* **附件**：语音附件平台自带 ``asr_refer_text``（ASR 参考结果），
  所以语音审查**不需要自建 STT**；文件名也可并入待审文本。
* **引用 / 聊天记录 / 并行消息**：``msg_elements`` 是**递归结构**，
  必须限深限条数地摊平（否则恶意构造的深层嵌套会打爆栈或耗时）。

**安全前提**：本模块的输入全部来自平台事件，一律按敌意数据处理 ——
每一项都做类型检查、长度截断与条数限制，绝不假设结构正确。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from . import review_defaults as defaults
from .models import Attachment, AttachmentKind, Card, MessageEnvelope

# **再导出**：递归摊平已按「逻辑膨胀要拆文件」拆到 core/collect_nested.py，
# 但这里保留这些名字，好让调用方（core/collect_quote.py 与既有测试）
# 一行都不用改 —— from .collect import parse_msg_elements 仍然可用。
from . import collect_fields
from .collect_nested import (  # noqa: F401
    DEFAULT_MAX_NEST_DEPTH,
    DEFAULT_MAX_QUOTED,
    REASON_BUDGET,
    REASON_COUNT,
    REASON_DEPTH,
    REASON_OVER_CAP,
    REASON_TEXT,
    parse_msg_elements,
)

#: 内容类型（MIME）→ 附件种类。前缀匹配（``image/`` / ``video/`` / ``audio/``）。
_EXACT_CONTENT_TYPES: dict[str, AttachmentKind] = {
    "image/jpeg": AttachmentKind.IMAGE,
    "image/jpg": AttachmentKind.IMAGE,
    "image/png": AttachmentKind.IMAGE,
    "image/gif": AttachmentKind.IMAGE,
    "image/webp": AttachmentKind.IMAGE,
    "image/bmp": AttachmentKind.IMAGE,
    "image/heic": AttachmentKind.IMAGE,
    "image/heif": AttachmentKind.IMAGE,
    "video/mp4": AttachmentKind.VIDEO,
    "voice": AttachmentKind.VOICE,
    "file": AttachmentKind.FILE,
}

_PREFIX_CONTENT_TYPES: tuple[tuple[str, AttachmentKind], ...] = (
    ("image/", AttachmentKind.IMAGE),
    ("video/", AttachmentKind.VIDEO),
    ("audio/", AttachmentKind.VOICE),
)

#: 卡片字段里**承载文本**的键名白名单。其余键（头像 / 预览图 / 图标）是噪音。
_TEXT_BEARING_KEYS: frozenset[str] = frozenset(
    {
        "tag",
        "tags",
        "title",
        "desc",
        "description",
        "summary",
        "content",
        "text",
        "label",
        "name",
        "nickname",
        "source",
        "address",
        "jump_url",
        "prompt",
    }
)

DEFAULT_MAX_ATTACHMENTS = defaults.ATTACHMENTS
DEFAULT_MAX_CARD_FIELDS = defaults.CARD_FIELDS
# DEFAULT_MAX_QUOTED / DEFAULT_MAX_NEST_DEPTH 已随递归摊平逻辑搬到
# core/collect_nested.py（见上方再导出）。

#: **已知**的 ``message_type`` 取值（依据一手文档）。
#: 出现此集合之外的值时不判合规也不判违规，而是记一条诊断 ——
#: 平台加新类型时我们要能**看见**它，而不是静默漏审。
#: 注意这不是"支持列表"：任何类型的 ``content`` 与附件都照常审。
KNOWN_MESSAGE_TYPES: frozenset[int] = frozenset({0, 3, 101, 102, 103})


# ---------------------------------------------------------------------------
# 解析（全部零信任）
# ---------------------------------------------------------------------------


def _clip(value: Any, limit: int) -> str:
    if isinstance(value, str):
        return value.strip()[:limit]
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)[:limit]
    return ""


def _as_int(value: Any, *, default: int = 0, minimum: int = 0, maximum: int = 10**9) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return max(minimum, min(maximum, value))
    if isinstance(value, float) and float(value).is_integer():
        return max(minimum, min(maximum, int(value)))
    if isinstance(value, str):
        try:
            return max(minimum, min(maximum, int(value.strip())))
        except (TypeError, ValueError):
            return default
    return default


def classify_content_type(raw: Any) -> AttachmentKind:
    """把平台给的内容类型归一成附件种类。**未知一律 UNKNOWN，不猜。**"""
    token = _clip(raw, 64).lower()
    if not token:
        return AttachmentKind.UNKNOWN
    exact = _EXACT_CONTENT_TYPES.get(token)
    if exact is not None:
        return exact
    for prefix, kind in _PREFIX_CONTENT_TYPES:
        if token.startswith(prefix):
            return kind
    return AttachmentKind.UNKNOWN


def parse_message_type(raw: Any) -> int:
    """解析 ``message_type``。取值非法时回退 0（按普通文本处理）。"""
    return _as_int(raw, default=0, minimum=0, maximum=10**6)


def parse_attachments(
    raw: Any,
    *,
    max_items: int = DEFAULT_MAX_ATTACHMENTS,
    url_len: int = 2048,
    filename_len: int = 256,
) -> tuple[Attachment, ...]:
    """解析附件数组。非数组 / 元素非对象一律忽略。"""
    if not isinstance(raw, (list, tuple)):
        return ()
    out: list[Attachment] = []
    for item in raw[: max(0, int(max_items))]:
        if not isinstance(item, Mapping):
            continue
        content_type = _clip(item.get("content_type"), 64)
        out.append(
            Attachment(
                kind=classify_content_type(content_type),
                content_type=content_type,
                url=_clip(item.get("url"), url_len),
                filename=_clip(item.get("filename"), filename_len),
                size=_as_int(item.get("size"), default=0, minimum=0, maximum=10**12),
                width=_as_int(item.get("width"), default=0, minimum=0, maximum=10**6),
                height=_as_int(item.get("height"), default=0, minimum=0, maximum=10**6),
                asr_text=_clip(item.get(collect_fields.ASR_REFER_TEXT), 1024),
                wav_url=_clip(item.get(collect_fields.VOICE_WAV_URL), url_len),
            )
        )
    return tuple(out)


def parse_card(
    raw: Any,
    *,
    max_fields: int = DEFAULT_MAX_CARD_FIELDS,
    key_len: int = 32,
    value_len: int = 1024,
) -> Card | None:
    """解析结构化卡片数据。

    第二层兜底就在这里：先用**文本承载键白名单**取值；
    一个都没命中时，按相同的字段上限提取可读文本，跳过资源链接。
    这样平台新增 ``ark_type`` 时，只要卡片上还有文字就仍然能被审到。
    """
    if not isinstance(raw, Mapping):
        return None

    prompt = _clip(raw.get("prompt"), value_len)
    fields_raw = raw.get("fields")
    pairs: list[tuple[str, str]] = []
    seen: set[str] = set()

    limit = max(0, int(max_fields))
    if limit and isinstance(fields_raw, Mapping):
        # 第一遍：白名单键
        for key, value in fields_raw.items():
            name = _clip(key, key_len).lower()
            if name not in _TEXT_BEARING_KEYS:
                continue
            text = _clip(value, value_len)
            if text and name not in seen:
                pairs.append((name, text))
                seen.add(name)
        # 第二遍：白名单没命中 → 从任意字符串值里兜底捞
        if not pairs:
            for key, value in fields_raw.items():
                if len(pairs) >= limit:
                    break
                name = _clip(key, key_len).lower()
                text = _clip(value, value_len)
                if text and name not in seen and not _looks_like_asset_url(text):
                    pairs.append((name, text))
                    seen.add(name)

    return Card(
        ark_type=_clip(raw.get(collect_fields.ARK_TYPE), key_len),
        ark_name=_clip(raw.get(collect_fields.ARK_NAME), key_len),
        prompt=prompt,
        fields=tuple(pairs[:limit]),
    )


def _looks_like_asset_url(text: str) -> bool:
    """粗判"这看起来是个资源地址" —— 用于避免把图标/预览图地址混进待审文本。"""
    lowered = text.strip().lower()
    return lowered.startswith(("http://", "https://")) and any(
        token in lowered for token in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico")
    )


# 递归摊平（parse_msg_elements / _walk_elements）已按「逻辑膨胀要拆文件」
# 搬到 core/collect_nested.py；parse_msg_elements 由上方再导出。


# ---------------------------------------------------------------------------
# 文本合成（已拆到 core/compose.py）
# ---------------------------------------------------------------------------

# 送审文本的合成（优先级拼装 + 原因码）按「逻辑膨胀要拆文件」搬到 core/compose.py；
# 这里**再导出**全部名字，既有调用方（features/ 与 core/ 各处）一行都不用改。
from .compose import (  # noqa: E402,F401
    QUOTED_NOTICE_REASONS,
    REASON_ATTACHMENTS_LIMIT,
    REASON_QUOTED_DROPPED,
    REASON_QUOTED_LIMITS,
    REASON_QUOTED_TEXT_LONG,
    REASON_TEXT_CLIPPED,
    REASON_TOO_LONG,
    compose_audit_text,
    compose_audit_text_ex,
)


def is_image_only(envelope: MessageEnvelope) -> bool:
    """只有图片和它们的文件名时，才可单独依据图片内容去重。"""
    attachments = envelope.attachments
    return bool(
        attachments
        and not (envelope.text.strip() or envelope.card or envelope.quoted)
        and not (envelope.text_truncated or envelope.quoted_truncated)
        and all(a.kind == AttachmentKind.IMAGE and not a.asr_text for a in attachments)
    )


def attachment_kinds(attachments: Iterable[Attachment]) -> tuple[AttachmentKind, ...]:
    """返回去重后的附件种类（供诊断与门控使用）。"""
    out: list[AttachmentKind] = []
    for attachment in attachments:
        if attachment.kind not in out:
            out.append(attachment.kind)
    return tuple(out)


def non_text_attachments(
    attachments: Sequence[Attachment],
) -> tuple[Attachment, ...]:
    """筛出**需要额外手段才能审**的附件（图片/视频本身，而非其转写文本）。

    语音不算：平台自带 ASR 文本，纯文本通道就能覆盖。
    """
    return tuple(
        a for a in attachments if a.kind in (AttachmentKind.IMAGE, AttachmentKind.VIDEO)
    )
