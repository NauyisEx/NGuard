"""本地规则命中类型的共享常量与对外展示名称。"""

from __future__ import annotations

from typing import Any, Mapping

DETECTOR_KEYWORD = "keyword"
DETECTOR_ID_CARD_18 = "id_card_18"
DETECTOR_REGEX = "regex"
HIT_TYPE_WORDLIST = "wordlist"
HIT_TYPE_REGEX = "regex"
HIT_TYPE_BUILTIN = "builtin"
ID_CARD_TABLE_NAME = "18位身份证号防护"
PERSONAL_INFO_LABEL = "个人信息防护"
PUBLIC_PERSONAL_INFO_CATEGORY = f"命中系统内置规则「{PERSONAL_INFO_LABEL}」"


def detector_type_of(value: Any) -> str:
    raw = value.get("detector_type") if isinstance(value, Mapping) else value
    token = str(raw or "").strip().lower()
    return token or DETECTOR_KEYWORD


def is_id_card_detector(value: Any) -> bool:
    return detector_type_of(value) == DETECTOR_ID_CARD_18


def is_regex_detector(value: Any) -> bool:
    return detector_type_of(value) == DETECTOR_REGEX


def is_builtin_detector(value: Any) -> bool:
    if isinstance(value, Mapping) and str(value.get("hit_type") or "") == HIT_TYPE_BUILTIN:
        return True
    return is_id_card_detector(value)


def has_sensitive_wordlist_hit(materials: Any) -> bool:
    if not isinstance(materials, Mapping):
        return False
    raw = materials.get("wl_hits")
    if not isinstance(raw, (list, tuple)):
        return False
    return any(
        isinstance(item, Mapping)
        and (bool(item.get("sensitive")) or is_id_card_detector(item))
        for item in raw
    )


def public_wordlist_category(materials: Any) -> str:
    if not isinstance(materials, Mapping):
        return ""
    raw = materials.get("wl_hits")
    if not isinstance(raw, (list, tuple)):
        return ""
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        public = str(item.get("public_category") or "").strip()
        if public:
            return public
    return PUBLIC_PERSONAL_INFO_CATEGORY if has_sensitive_wordlist_hit(materials) else ""


__all__ = [
    "DETECTOR_ID_CARD_18",
    "DETECTOR_KEYWORD",
    "DETECTOR_REGEX",
    "HIT_TYPE_BUILTIN",
    "HIT_TYPE_REGEX",
    "HIT_TYPE_WORDLIST",
    "ID_CARD_TABLE_NAME",
    "PERSONAL_INFO_LABEL",
    "PUBLIC_PERSONAL_INFO_CATEGORY",
    "detector_type_of",
    "has_sensitive_wordlist_hit",
    "is_builtin_detector",
    "is_id_card_detector",
    "is_regex_detector",
    "public_wordlist_category",
]
