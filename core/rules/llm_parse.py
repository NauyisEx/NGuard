"""模型输出解析 —— 从自由文本里取回结构化判定。

从 `core/rules/llm.py` 拆出。

**永远不要相信模型会老老实实只输出一个 JSON。** 实践中它会：
加前言、包代码围栏、输出多个对象、字段类型不对、severity 写成字符串。
因此这里做三层处理：花括号配平扫描 → JSON 解析 → 逐字段强制转换。

解析失败一律返回「未判定」而不是「合规」—— 让上层去计数与告警。
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

from .. import keys
from ..log import get_logger
from ..models import JudgeVerdict
from .llm_context import coerce_context_violations

_log = get_logger()

__all__ = [
    "coerce_context_violations",
    "extract_json_obj",
    "normalize_verdict",
    "scan_balanced_obj",
]


_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.+?)```", re.DOTALL | re.IGNORECASE)


def scan_balanced_obj(text: str) -> str | None:
    """扫描并返回**第一个括号配平**的 JSON 对象字面量。

    刻意不用贪婪正则 —— ``\\{.*\\}`` 会把模型输出的多个对象连成一坨，
    导致 ``json.loads`` 失败，进而把一次正常的判定误判成"输出非法"。

    正确处理字符串内部的 ``{`` ``}`` 与转义 ``\\"``。
    """
    if not isinstance(text, str) or not text:
        return None
    start = text.find("{")
    if start == -1:
        return None

    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return None


def extract_json_obj(text: str) -> Any:
    """从模型回复中提取 JSON 对象。

    依次尝试：代码块 → 括号配平对象 → 整段文本。

    **顶层是数组一律视为非法**：我们的提示词明确要求输出单个对象，
    返回数组说明模型没有遵守契约，此时宁可判"未判定"也不要去猜它的意图 ——
    猜错一次就是把一条真实违规当成合规放过去。
    """
    if not isinstance(text, str) or not text.strip():
        return None

    stripped = text.strip()
    if stripped.startswith("["):
        return None

    candidates: list[str] = []
    fenced = _CODE_FENCE_RE.search(text)
    if fenced:
        candidates.append(fenced.group(1).strip())
    balanced = scan_balanced_obj(text)
    if balanced:
        candidates.append(balanced)
    candidates.append(stripped)

    for candidate in candidates:
        if not candidate or candidate.lstrip().startswith("["):
            continue
        try:
            data = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(data, dict):
            return data
    return None


def normalize_verdict(
    data: Any,
    *,
    severity_min: int = 0,
    severity_max: int = 10,
    category_len: int = 64,
    reason_len: int = 256,
    context_count: int = 0,
) -> JudgeVerdict | None:
    """严格校验模型输出。

    最关键的一条：``violation`` **必须是真正的布尔值**。
    模型很爱输出字符串 ``"false"`` 或数字 ``0``，这些一律拒绝 ——
    因为把 ``"false"`` 当成 False 会让一次真实的违规判定被静默吞掉。

    ``context_count`` 是本次送审的历史条数（用于校验 ``context_violations``
    的编号范围）。调用方不传时为 0 —— 此时任何正编号都会被判越界丢弃，
    因此**判定规则必须传**；不传只会更保守，绝不会误撤。
    """
    if not isinstance(data, Mapping):
        return None

    violation = data.get("violation")
    if not isinstance(violation, bool):
        return None

    severity = _coerce_int(data.get("severity"), default=5)
    severity = max(int(severity_min), min(int(severity_max), severity))
    if not violation:
        severity = 0

    category = _clip(data.get("category"), category_len)
    reason = _clip(data.get("reason"), reason_len)
    violations, note = coerce_context_violations(
        data.get("context_violations"),
        context_count,
        # 判了违规**且确实带了上下文**时，模型不给编号 = "它忘了指认"，
        # 必须留痕 —— 否则连带撤回静默失效，日志只到 recall_context=skipped。
        require=bool(violation) and int(context_count) > 0,
    )
    if note:
        # ⚠️ **绝不写进 ``reason``**（2026-10-04 真机教训）：
        # ``reason`` 是**用户可见**字段 —— 群内提醒的 ``{reason}`` 占位符与告警邮件
        # 都会把它展示出去。把内部诊断塞进去，群成员会看到
        # 「（本条判了违规且附带了上下文，但模型没有指认任何历史编号）」
        # 这种只有运维看得懂的话 —— 而且它是**硬编码文案**，面板里根本找不到、改不了。
        # 诊断该去的地方是日志：这里直接留痕，既不静默，也不污染对外文案。
        _log.info("[N-Guard] 上下文编号留痕：%s", note)
    return JudgeVerdict(
        violation=violation,
        severity=severity,
        category=category,
        reason=reason,
        context_violations=violations,
    )


def _coerce_int(value: Any, *, default: int) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float) and float(value).is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except (TypeError, ValueError):
            return default
    return default


def _clip(value: Any, limit: int) -> str:
    if isinstance(value, str):
        return value.strip()[:limit]
    if isinstance(value, (int, float, bool)):
        return str(value)[:limit]
    return ""
