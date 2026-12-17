"""提示词构造 —— 用随机 nonce 定界符包裹待审内容。

文案常量（用户要求默认值 / 字段说明 / 输出格式 / 安全段 / 上下文段 / 从严段）
集中在 :mod:`core.rules.llm_spec`：那里是**文案的唯一来源**，也是解释
「每一段为什么这么写、由谁说了算」的地方。本模块只做一件事 ——
`build_judge_prompt`，把待审内容与上下文用两组**每次随机**的标记括起来。

为什么拆出 llm_spec：本文件贴着 140 行预算，而「输入字段说明」要把每个标记
（正文 / 卡片 / 引用 / 语音转写 / 文件 / 上下文 …）讲清楚，本身就很长。
按项目纪律 —— **逻辑膨胀要拆分、不抬预算**。

**再导出**：调用方仍可 `from core.rules.llm_prompt import DEFAULT_SYSTEM_PROMPT`，
一行都不用改。
"""

from __future__ import annotations

from typing import Sequence

from .llm_spec import (  # noqa: F401  (再导出，保持既有引用点可用)
    CONTEXT_SUFFIX,
    DEFAULT_SYSTEM_PROMPT,
    ESCALATION_SUFFIX,
    FIELD_GUIDE,
    OUTPUT_FORMAT,
    SECURITY_REMINDER,
    SECURITY_SUFFIX,
)


DEFAULT_PREFIX = "以下 <待审内容> 是本次需要判定的全部材料。"
DEFAULT_SUFFIX = "待审内容已结束。请只依据上述内容输出 JSON。"


def build_judge_prompt(
    text: str,
    *,
    nonce: str,
    prefix: str = "",
    suffix: str = "",
    context: Sequence[str] = (),
    image_count: int = 0,
    image_note: str = "",
) -> str:
    """用随机 nonce 定界符包裹待审内容。

    nonce 每次调用都重新生成，因此攻击者无法预先猜出闭合标记来"越狱"。

    上下文（同一发送者的近期发言）用**另一组** ``<CTX_>`` 标记包裹 ——
    与待审内容严格分开。两者共用一组标记的话，模型就分不清
    "哪句是被判的、哪句只是背景"，而攻击者也能靠伪造标记来混淆。
    """
    open_tag = f"<MSG_{nonce}>"
    close_tag = f"</MSG_{nonce}>"
    head = prefix.strip() or DEFAULT_PREFIX
    tail = suffix.strip() or DEFAULT_SUFFIX

    parts: list[str] = [head]
    lines = [line for line in context if isinstance(line, str) and line.strip()]
    if lines:
        parts.append(f"<CTX_{nonce}>")
        # 用 ``#N`` 而不是 ``N.`` —— 编号要能被**回指**：模型在
        # ``context_violations`` 里填的就是这个 #N，下游据此挑出要连带撤回的历史。
        # 顺序编号与 ``lines`` 下标严格一一对应，绝不能过滤/重排。
        parts.append("（以下是同一发送者在此之前的发言，按时间先后排列，#1 为最早的一条）")
        for index, line in enumerate(lines, start=1):
            parts.append(f"#{index} {line}")
        parts.append(f"</CTX_{nonce}>")

    parts.append(open_tag)
    parts.append(text)
    parts.append(close_tag)

    # 图片说明放在**待审内容之外**（它讲的是"这条消息长什么样"，
    # 不是用户写的内容本身）—— 混进去会被注入防护当成用户输入。
    if image_count > 0:
        parts.append(f"（本条消息还附带 {image_count} 张图片，请结合图片内容一起判断。）")
    note = str(image_note or "").strip()
    if note:
        # 少送了图必须说出来：不说的话模型会把"看到的部分"当成"全部"，
        # 于是"这条没问题"这个结论本身就是错的。
        parts.append(note)

    parts.append(tail)
    return "\n".join(parts)
