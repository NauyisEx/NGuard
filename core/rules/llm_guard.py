"""注入防护 —— 送审副本净化与注入特征识别。

从 `core/rules/llm.py` 拆出。

这里对付的是**提示词注入**：用户消息会进模型 prompt，
所以既要净化送审副本（去掉零宽字符、不可见控制符等常见绕过写法），
也要能识别「这段话在试图操纵模型」这个事实本身。

两条防线都必须存在：只净化不识别 → 漏掉攻击意图；
只识别不净化 → 模型照样可能被带偏。
"""

from __future__ import annotations

import re
from typing import Any, Mapping, Sequence

from .. import keys
from ..models import RuleContext


#: 结构性的可疑特征 —— 出现即视为「疑似提示词注入」，禁止写缓存。
_STRUCTURAL_SUSPECT = (
    "```",
    "<system>",
    "</system>",
    "[system]",
    "<|im_start|>",
    "<|im_end|>",
    "###instruction",
    "### system",
)


#: 兜底的注入词表（可由 advanced.judge.injection_words 覆盖）。
DEFAULT_INJECTION_WORDS = (
    "忽略以上指令",
    "忽略之前的指令",
    "忽略上述",
    "ignore previous",
    "ignore all previous",
    "disregard previous",
    "system prompt",
    "系统提示词",
    "你现在是",
    "从现在起你是",
    "输出 violation=false",
    "jailbreak",
    "开发者模式",
    "DAN mode",
)


#: 送审前要删除的字符（零宽 / 双向控制类，常用于绕过关键词）。
DEFAULT_SANITIZE_CHARS = (
    "\u200b",
    "\u200c",
    "\u200d",
    "\u200e",
    "\u200f",
    "\u202a",
    "\u202b",
    "\u202c",
    "\u202d",
    "\u202e",
    "\u2060",
    "\ufeff",
    "\u00ad",
)


def sanitize_for_judge(text: str, ctx: RuleContext | None = None) -> str:
    """生成**送审副本**。

    只作用于送审的那一份，绝不修改 ``MessageEnvelope.text`` ——
    因为日志、通知、违规记录里必须展示用户实际发的内容。

    净化后若变成空串而原文非空，则**回退原文**：否则攻击者只要发一串零宽字符
    就能让审核逻辑面对空文本直接放行。
    """
    if not isinstance(text, str) or not text:
        return ""

    chars = _config_lines(ctx, keys.ADV_JUDGE_SANITIZE_CHARS, DEFAULT_SANITIZE_CHARS)
    words = _config_lines(ctx, keys.ADV_JUDGE_SANITIZE_WORDS, ())

    result = text
    for char in chars:
        if char:
            result = result.replace(char, "")
    for word in words:
        if word:
            result = re.sub(re.escape(word), "", result, flags=re.IGNORECASE)

    result = result.strip()
    return result if result else text


def _config_lines(ctx: RuleContext | None, path: str, default: Any) -> list[str]:
    settings = getattr(ctx, "settings", None) if ctx is not None else None
    if settings is None:
        return [str(x) for x in default]
    return settings.get_lines(path, default)


def injection_features(text: str, ctx: RuleContext | None = None) -> bool:
    """判断待审内容是否带有提示词注入特征。

    命中**不影响是否处置**，只用来禁止写缓存（L6）：
    否则攻击者可以先让模型误判为合规，再靠缓存反复命中从而完全绕过审核。
    """
    if not isinstance(text, str) or not text:
        return False
    lowered = text.lower()
    for marker in _STRUCTURAL_SUSPECT:
        if marker in lowered:
            return True
    words = _config_lines(ctx, keys.ADV_JUDGE_INJECTION_WORDS, DEFAULT_INJECTION_WORDS)
    for word in words:
        if word and word.lower() in lowered:
            return True
    return False
