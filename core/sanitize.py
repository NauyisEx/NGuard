"""字符净化 —— 把不可信文本变成"安全、长度受控"的字符串。

为什么单独一个文件
------------------
从 ``core/validator.py`` 拆出：那支已贴着 400 行预算，而"逐字符过滤 + 长度截断"
是一块**边界清晰的独立职责**（只依赖 ``unicodedata``），按项目纪律
「逻辑膨胀要拆文件，不抬预算」搬到这里。``core/validator.py`` 会**再导出**这些名字
（``strip_unsafe`` / ``sanitize_text`` / ``sanitize_text_ex``），既有调用方不用改。

为什么净化要"先截断再逐字符过滤"
--------------------------------
一条 10MB 的消息如果**先过滤再截断**，会白白消耗大量 CPU —— 这是一个很容易被
忽略的拒绝服务面。故 :func:`strip_unsafe` 用 ``hard_cap`` 先砍一刀。

为什么截断必须**可被调用方感知**
--------------------------------
:func:`sanitize_text_ex` 在返回文本的同时返回 ``clipped``。此前 ``sanitize_text``
结尾的 ``text[:max_len]`` 是**静默截断**：正文后半段从没进过模型、也从没被告警
（2026-10-07 真机实测 8 条超 2000 字，最长 15149 字）—— 正是本项目最忌讳的
"看起来审过了、实际只审了半截"。有了这个布尔，上层才能如实产出告警原因码。
"""

from __future__ import annotations

import unicodedata
from typing import Any
from urllib.parse import urlsplit, urlunsplit

__all__ = [
    "sanitize_avatar_url", "sanitize_member_ref", "sanitize_member_role_filter",
    "sanitize_text", "sanitize_text_ex", "strip_unsafe",
]

# Avatar images are displayed by a browser. Restrict their source to QQ image
# domains so persisted event data cannot turn into an arbitrary remote URL.
_AVATAR_HOST_SUFFIXES = (".qlogo.cn", ".qpic.cn")
_AVATAR_ROOT_HOSTS = frozenset({"qlogo.cn", "qpic.cn"})
_AVATAR_MAX_CHARS = 2048

#: 允许保留的控制字符（换行与制表符对可读性有意义）。
_KEEP_CONTROL = frozenset({"\n", "\t"})

#: 需要整体剔除的 Unicode 类别：
#:   Cc 控制字符 / Cf 格式字符（零宽、双向控制）/ Cs 代理项 / Co 私用区 / Cn 未分配
#:   Zl 行分隔符 / Zp 段分隔符
_DROP_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})

#: 会被替换成普通空格的"看起来像空格"的字符。
_SPACE_LIKE = frozenset({"\u00a0", "\u3000", "\u2007", "\u202f"})


def strip_unsafe(text: str, *, hard_cap: int) -> str:
    """剥离不安全字符。

    刻意**先截断再逐字符过滤**：一条 10MB 的消息如果先过滤再截断，
    会白白消耗大量 CPU —— 这是一个很容易被忽略的拒绝服务面。
    """
    if not isinstance(text, str) or not text:
        return ""
    if len(text) > hard_cap:
        text = text[:hard_cap]

    # 孤立代理项无法编码为 UTF-8，会让日志写入与网络请求直接抛异常。
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        text = text.encode("utf-8", "replace").decode("utf-8")

    out: list[str] = []
    for char in text:
        if char in _KEEP_CONTROL:
            out.append(char)
            continue
        if char in _SPACE_LIKE:
            out.append(" ")
            continue
        try:
            category = unicodedata.category(char)
        except (TypeError, ValueError):  # pragma: no cover - 极难触发
            continue
        if category in _DROP_CATEGORIES:
            continue
        out.append(char)
    return "".join(out)


def sanitize_text_ex(value: Any, *, max_len: int) -> tuple[str, bool]:
    """同 :func:`sanitize_text`，但额外返回 ``clipped``（是否**真的丢了内容**）。

    为什么需要这个布尔：``sanitize_text`` 结尾的 ``text[:max_len]`` 是**静默截断** ——
    调用方无从知道正文被砍了半截。发送者正文那条链路（2026-10-07）必须知道，
    好产出 ``REASON_TEXT_CLIPPED`` 如实告警。

    判据为什么是"净化后仍损失内容"而不是"原始更长"：``strip_unsafe`` 会先删掉
    零宽/控制字符、折叠空行，一段带大量空行的正文"原始更长"却可能净化后并不超限 ——
    拿原始长度判会**满屏误报**。这里直接比较"截断后的结果"与"完整净化文本"，
    等价于问"切片有没有真的丢掉内容"，不受空白噪声影响。
    """
    if not isinstance(value, str):
        return "", False
    hard_cap = max(max_len * 4, 256)
    text = strip_unsafe(value, hard_cap=hard_cap)
    # 折叠过量的连续空行，避免刷屏式消息把通知撑爆
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    clipped = text[:max_len].strip() != text.strip()
    return text[:max_len].strip(), clipped


def sanitize_text(value: Any, *, max_len: int) -> str:
    """把任意值净化成一个安全、长度受控的字符串。

    本函数是 :func:`sanitize_text_ex` 的**薄包装**（签名不变、行为逐字节等价），
    需要知道"有没有被截短"的调用方请直接用 ``_ex``。
    """
    return sanitize_text_ex(value, max_len=max_len)[0]


def sanitize_member_ref(value: Any) -> str:
    """Validate a member-record key without truncating it into another key."""
    if not isinstance(value, str) or not value or len(value) > 128:
        return ""
    cleaned = sanitize_text(value, max_len=128)
    return cleaned if cleaned == value and not any(char.isspace() for char in value) else ""


def sanitize_member_role_filter(value: Any) -> str | None:
    """Return a supported role filter, keeping invalid values distinguishable."""
    if type(value) is not str or len(value) > 16:
        return None
    role = value.strip().casefold()
    return role if role in {"", "owner", "admin", "member", "unknown"} else None


def sanitize_avatar_url(value: Any) -> str:
    """Return a browser-safe QQ avatar URL, or an empty string.

    QQ has historically returned both HTTP and HTTPS avatar URLs. An HTTP URL
    is upgraded to HTTPS only after its hostname passes the QQ image-domain
    allowlist. Credentials, explicit ports, fragments, control/markup
    characters, non-ASCII hostnames, and oversized values are rejected.
    """
    if not isinstance(value, str) or len(value) > _AVATAR_MAX_CHARS:
        return ""
    text = value.strip()
    if not text or len(text) > _AVATAR_MAX_CHARS:
        return ""
    if any(ord(char) < 0x21 or ord(char) > 0x7E for char in text):
        return ""
    if any(char in text for char in "\\\"'<>`"):
        return ""

    try:
        parsed = urlsplit(text)
        scheme = parsed.scheme.casefold()
        host = (parsed.hostname or "").casefold()
        # Accessing .port can raise ValueError for malformed port text.
        port = parsed.port
    except (TypeError, ValueError):
        return ""

    if scheme not in {"http", "https"} or not host or port is not None:
        return ""
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        return ""
    if not host.isascii() or host.endswith("."):
        return ""
    if host not in _AVATAR_ROOT_HOSTS and not any(
        host.endswith(suffix) for suffix in _AVATAR_HOST_SUFFIXES
    ):
        return ""
    return urlunsplit(("https", host, parsed.path, parsed.query, ""))
