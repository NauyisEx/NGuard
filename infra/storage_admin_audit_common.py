"""Validation and size limits shared by the admin audit storage mixins."""

from __future__ import annotations

import json
import math
from typing import Any, Mapping

MAX_ADMIN_AUDIT_PAGE = 100
MAX_ADMIN_AUDIT_RANGE_SECONDS = 366 * 86400.0
MAX_ADMIN_AUDIT_DETAILS_BYTES = 4096
_STATUSES = frozenset(
    {"started", "completed", "failed", "denied", "timeout", "skipped", "interrupted"}
)


def _bounded_text(value: Any, label: str, maximum: int, *, required: bool = False) -> str:
    if value is None:
        token = ""
    elif isinstance(value, str):
        token = value.strip()
    else:
        raise ValueError(f"{label} must be a string")
    if required and not token:
        raise ValueError(f"{label} is required")
    if len(token) > maximum:
        raise ValueError(f"{label} is too long")
    if any(ord(char) < 32 for char in token):
        raise ValueError(f"{label} contains control characters")
    return token


def _details_json(value: Any) -> str:
    if value is None:
        value = {}
    if not isinstance(value, Mapping):
        raise ValueError("audit details must be an object")
    encoded = json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    if len(encoded.encode("utf-8")) > MAX_ADMIN_AUDIT_DETAILS_BYTES:
        raise ValueError("audit details are too large")
    return encoded


def _finite_timestamp(value: Any, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a timestamp")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be a timestamp") from exc
    if not math.isfinite(result) or result < 0:
        raise ValueError(f"{label} must be a finite, non-negative timestamp")
    return result


def _checked_id(
    value: Any,
    label: str,
    *,
    optional: bool = False,
    allow_zero: bool = False,
) -> int | None:
    if value in (None, "") and optional:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"{label} must be an integer") from exc
    minimum = 0 if allow_zero else 1
    if parsed < minimum or str(parsed) != str(value).strip():
        qualifier = "non-negative" if allow_zero else "positive"
        raise ValueError(f"{label} must be a {qualifier} integer")
    return parsed


__all__ = [
    "MAX_ADMIN_AUDIT_DETAILS_BYTES",
    "MAX_ADMIN_AUDIT_PAGE",
    "MAX_ADMIN_AUDIT_RANGE_SECONDS",
]
