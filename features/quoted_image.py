from __future__ import annotations

import json
from typing import Any, Mapping

from core.quoted_locator import quoted_locator_texts
from features.quoted_lookup import lookup_candidates_by_content


def _decode_json_mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, Mapping):
        return value
    if not isinstance(value, str) or not value.strip():
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, Mapping) else {}


def _stored_image_url(row: Mapping[str, Any]) -> str:
    """从已落盘消息的原始/补充附件中取第一张图片 URL。"""
    payload = _decode_json_mapping(row.get("payload"))
    extra = _decode_json_mapping(row.get("extra"))
    for items in (payload.get("attachments"), extra.get("attachments")):
        if not isinstance(items, (list, tuple)):
            continue
        for item in items[:16]:
            if not isinstance(item, Mapping):
                continue
            kind = str(item.get("content_type") or item.get("kind") or "").lower()
            url = str(item.get("url") or "").strip()
            if url and (kind.startswith("image/") or kind == "image"):
                return url
    return ""


async def resolve_quoted_image_url(ctx: Any, group_ref: str) -> tuple[str, str]:
    """引用事件缺直接附件地址时，在本地有界反查中恢复唯一图片 URL。

    返回 ``(url, reason)``。``reason`` 为 ``ambiguous`` 表示多条精确命中，
    为 ``exhausted`` 表示没有精确命中且窗口被截断；其余空串交回调用方给通用指引。
    """
    locators = quoted_locator_texts(ctx.envelope)
    store = (getattr(ctx, "services", None) or {}).get("store")
    if not locators or store is None:
        return "", ""
    candidates, truncated = await lookup_candidates_by_content(
        ctx, store, group_ref, locators[0], extra_texts=locators[1:],
        include_recalled=False, scope="群守卫拉黑图片",
    )
    unique: dict[str, Mapping[str, Any]] = {}
    for row in candidates:
        message_id = str(row.get("message_id") or "").strip()
        key = message_id or f"row:{row.get('row_id')}"
        unique.setdefault(key, row)
    if len(unique) > 1:
        return "", "ambiguous"
    if not unique:
        return "", "exhausted" if truncated else ""
    selected = next(iter(unique.values()))
    try:
        row_id = int(selected.get("row_id") or 0)
    except (TypeError, ValueError):
        row_id = 0
    reader = getattr(store, "get_raw_message", None)
    if row_id <= 0 or not callable(reader):
        return "", ""
    try:
        row = await reader(row_id)
    except Exception:
        row = None
    if not isinstance(row, Mapping):
        return "", ""
    return _stored_image_url(row), ""


__all__ = ["resolve_quoted_image_url"]
