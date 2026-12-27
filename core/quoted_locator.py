from __future__ import annotations

from typing import Any, Mapping

from .collect import parse_attachments
from .collect_quote import _is_quote_element
from .models import Attachment, MessageEnvelope


def quoted_target_attachments(raw_elements: Any, *, max_items: int = 12) -> tuple[Attachment, ...]:
    """从顶层引用元素提取被引用消息自带的已校验附件。

    只读取 ``msg_elements`` 顶层中标记为引用（``message_type == 103`` 或等价
    类型标记）的元素，不递归进入它再引用的历史消息。每条附件都复用采集层
    ``parse_attachments`` 的类型、长度、数量校验，结果可直接用于 URL 获取或
    文件名回查。
    """
    limit = max(0, int(max_items))
    if limit <= 0 or not isinstance(raw_elements, (list, tuple)):
        return ()
    out: list[Attachment] = []
    seen: set[tuple[str, str, str]] = set()
    for item in raw_elements[:limit]:
        if not isinstance(item, Mapping) or not _is_quote_element(item):
            continue
        for attachment in parse_attachments(
            item.get("attachments"), max_items=limit - len(out)
        ):
            key = (attachment.kind.value, attachment.url, attachment.filename)
            if key in seen:
                continue
            seen.add(key)
            out.append(attachment)
            if len(out) >= limit:
                break
        if len(out) >= limit:
            break
    return tuple(out)


def quoted_locator_texts(envelope: Any) -> tuple[str, ...]:
    """返回本次引用目标可用的精确回查串（正文与直接附件文件名）。"""
    values: list[str] = []
    primary = str(getattr(envelope, "quoted_target_text", "") or "").strip()
    if primary:
        values.append(primary)
    for attachment in getattr(envelope, "quoted_target_attachments", ()) or ():
        filename = str(getattr(attachment, "filename", "") or "").strip()
        if filename and filename not in values:
            values.append(filename)
    return tuple(values)


__all__ = ["quoted_locator_texts", "quoted_target_attachments"]
