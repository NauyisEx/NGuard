"""18 位居民身份证号的本地校验。仅做归一化、日期与 GB 11643 校验。"""

from __future__ import annotations

import re
import unicodedata
from datetime import date
from typing import Any

MIN_BIRTH_DATE = date(1800, 1, 1)
_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK = "10X98765432"
_ID18_RE = re.compile(
    r"(?<![0-9])"
    r"[1-9][0-9]{5}(?:18|19|20)[0-9]{2}"
    r"(?:0[1-9]|1[0-2])(?:0[1-9]|[12][0-9]|3[01])"
    r"[0-9]{3}[0-9Xx]"
    r"(?![0-9])"
)


def normalize_for_id_card(value: Any) -> str:
    """NFKC 归一化并移除不可见格式/控制字符，保留空白和换行。"""
    if not isinstance(value, str) or not value:
        return ""
    normalized = unicodedata.normalize("NFKC", value)
    kept: list[str] = []
    for ch in normalized:
        category = unicodedata.category(ch)
        if category == "Cf":
            continue
        if category == "Cc" and ch not in "\r\n\t":
            continue
        kept.append(ch)
    return "".join(kept)


def validate_id_card18(candidate: Any, *, today: date | None = None) -> bool:
    """校验一个 18 位身份证候选串。返回 True 仅表示结构、日期和校验位有效。"""
    text = str(candidate or "").strip()
    if len(text) != 18:
        return False
    upper = text.upper()
    if any(not ("0" <= ch <= "9") for ch in upper[:17]):
        return False
    if upper[17] not in "0123456789X":
        return False
    if upper[0] == "0":
        return False
    try:
        birth = date(int(upper[6:10]), int(upper[10:12]), int(upper[12:14]))
    except ValueError:
        return False
    current = today or date.today()
    if birth < MIN_BIRTH_DATE or birth > current:
        return False
    total = sum(int(digit) * weight for digit, weight in zip(upper[:17], _ID_WEIGHTS))
    return _ID_CHECK[total % 11] == upper[17]


def count_valid_id_cards(value: Any, *, today: date | None = None) -> int:
    """返回归一化文本中通过日期与 GB 11643 校验的 18 位身份证号数量。"""
    normalized = normalize_for_id_card(value)
    if not normalized:
        return 0
    current = today or date.today()
    return sum(
        1 for match in _ID18_RE.finditer(normalized)
        if validate_id_card18(match.group(0), today=current)
    )


__all__ = [
    "MIN_BIRTH_DATE",
    "count_valid_id_cards",
    "normalize_for_id_card",
    "validate_id_card18",
]
