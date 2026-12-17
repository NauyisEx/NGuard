"""Validation shared by the platform adapter and manual group-profile API."""

from __future__ import annotations

import re
from typing import Any, Mapping

from core.models import GroupAdminPermission
from core.sanitize import sanitize_text

ADMIN_PERMISSION_NAMES = ("remove_member", "recall_others_message", "at_all_members")
MAX_PROFILE_TAGS = 32
MAX_PROFILE_TAG_CHARS = 64
MAX_PROFILE_MEMBER_NUM = 2**31 - 1
_OWNER_REF = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")


def read_profile_field(value: Any, key: str, default: Any = None) -> Any:
    """Read adapter data without allowing a broken accessor to break the API."""
    try:
        if isinstance(value, Mapping):
            return value.get(key, default)
        return getattr(value, key, default)
    except Exception:
        return default


def clean_profile_text(value: Any, *, max_len: int) -> str:
    """Accept bounded plain text without coercing arbitrary adapter objects."""
    return sanitize_text(value, max_len=max_len) if type(value) is str else ""


def clean_profile_count(value: Any) -> int:
    """Normalize a member count using only built-in numeric/text primitives."""
    if type(value) not in (int, float, str):
        return 0
    if type(value) is str and len(value) > 64:
        return 0
    try:
        return max(0, min(MAX_PROFILE_MEMBER_NUM, int(value)))
    except (TypeError, ValueError, OverflowError):
        return 0


def clean_profile_tags(value: Any) -> tuple[str, ...]:
    """Bound both the amount of inspected tags and each displayed tag."""
    if type(value) is str:
        value = (value,)
    if type(value) not in (list, tuple):
        return ()
    tags = (
        clean_profile_text(item, max_len=MAX_PROFILE_TAG_CHARS)
        for item in value[:MAX_PROFILE_TAGS]
    )
    return tuple(tag for tag in tags if tag)


def clean_owner_ref(value: Any) -> str:
    """A group owner's platform identifier is an opaque token, never HTML."""
    if type(value) is not str or len(value) > 128:
        return ""
    return value if _OWNER_REF.fullmatch(value) else ""


def parse_admin_permissions(value: Any) -> tuple[GroupAdminPermission, ...]:
    """Return all known permission names with strict bool-or-unknown states.

    The official response is a three-item object array. Missing, malformed or
    duplicate entries remain unknown. Bounding the inspected array prevents
    an oversized response from occupying the message-processing loop.
    """
    states: dict[str, bool | None] = dict.fromkeys(ADMIN_PERMISSION_NAMES)
    if type(value) not in (list, tuple) or len(value) > 12:
        return tuple(GroupAdminPermission(name) for name in ADMIN_PERMISSION_NAMES)
    seen: set[str] = set()
    for item in value:
        if isinstance(item, GroupAdminPermission):
            name = read_profile_field(item, "permission")
            authorized = read_profile_field(item, "group_authorized")
        elif isinstance(item, Mapping):
            name = read_profile_field(item, "permission")
            authorized = read_profile_field(item, "group_authorized")
        else:
            continue
        if type(name) is not str or name not in states:
            continue
        states[name] = authorized if type(authorized) is bool and name not in seen else None
        seen.add(name)
    return tuple(GroupAdminPermission(name, states[name]) for name in ADMIN_PERMISSION_NAMES)
