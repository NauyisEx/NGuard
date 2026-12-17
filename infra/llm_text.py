"""把框架的响应对象**取出文本** —— 从 :mod:`infra.llm` 拆出。

为什么单独成模块（2026-10-17）
------------------------------
``infra/llm.py`` 本轮要接入「断网重试预算 + 退避阶梯 + 网络闸门」，
已经贴到 400 行预算。而"响应对象长什么样、文本藏在哪里"与"怎么调、失败怎么办"
本来就是两件事：前者是**纯取值**，可以脱离网络、配置与框架单测。

**零行为改动**：本模块的两个函数原样搬过来，一个字都没改
（``_chain_text`` 只被 ``_extract_text`` 调用）。引用点仍是
``from infra.llm_text import _extract_text``（``infra.llm`` 里再导出，
私有名字，外部本来就不该依赖它）。
"""

from __future__ import annotations

from typing import Any


def _extract_text(response: Any) -> str | None:
    """从框架的响应对象里取出文本。取不到返回 ``None``。

    **已核对真实的 ``LLMResponse`` 结构**（``astrbot/core/provider/entities.py``）：:

        class LLMResponse:
            role: str
            result_chain: MessageChain | None    # 文本可能在这里
            _completion_text: str = ""           # 通常在这里（有 completion_text 属性）
            raw_completion: ... | None
            is_chunk: bool

    所以按 ``completion_text`` → ``result_chain`` → ``raw_completion`` 的顺序找。
    只认 ``completion_text`` 是不够的 —— 某些 provider 只填 ``result_chain``，
    那会让判定永远拿到空文本、**退化成"未判定"**（表现为审核静默失效）。
    """
    if response is None:
        return None
    if isinstance(response, str):
        return response or None

    for attr in ("completion_text", "text", "content"):
        value = getattr(response, attr, None)
        if isinstance(value, str) and value.strip():
            return value

    # result_chain 是一条消息链，把其中的纯文本拼起来
    chain = getattr(response, "result_chain", None)
    if chain is not None:
        text = _chain_text(chain)
        if text:
            return text

    raw = getattr(response, "raw_completion", None)
    if isinstance(raw, str) and raw.strip():
        return raw

    # 部分实现把文本放在 message 里
    message = getattr(response, "message", None)
    if isinstance(message, str) and message.strip():
        return message
    if isinstance(message, dict):
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content

    return None


def _chain_text(chain: Any) -> str:
    """把 AstrBot 的消息链（或其 ``.chain`` 列表）里的纯文本拼起来。"""
    components = getattr(chain, "chain", chain)
    if not isinstance(components, (list, tuple)):
        return ""
    parts: list[str] = []
    for component in components:
        text = getattr(component, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
    return "".join(parts).strip()
