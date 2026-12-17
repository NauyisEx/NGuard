"""「这条消息内容上是什么」的判定 —— 纯函数，与面板无关。

为什么需要它（2026-10-09 用户报的 bug）
---------------------------------------
「原始记录」页的「类型」列原先直接用平台的 ``message_type``：

    0 = 文本 / 3 = 卡片 / 101 = 并行 / 102 = 聊天记录 / 103 = 引用

而**带图消息的平台类型同样是 0** —— 于是整页带图消息统统显示成"文本"。
用户原话：「目前对于带图消息在原始记录里，那页显示有bug，统统都显示的分类是文本。
要做好文本、文本加图片和图片的区分」。

判内容必须看**附件**与**平台正文**，而不是消息种类。

为什么单独一个文件
------------------
``features/webui_raw_view.py`` 已贴着 400 行预算。这里是一份**自包含的纯逻辑**
（输入几个字段、输出一个词），拆出来既能守住预算，也能独立单测 ——
不需要起面板、不需要数据库。

判据按**实测**取值，不靠印象
----------------------------
* 附件的 ``content_type`` 实测只有六种（全库 3096 个附件）：
  ``image/jpeg`` / ``image/png`` / ``image/gif`` / ``video/mp4`` / ``voice`` / ``file``；
* 文字表情在平台正文里是 ``<faceType=…>`` 标记，**不是**图片附件 ——
  它与"表情包图片（image/gif）"是两回事，混为一谈会让统计失真。
"""

from __future__ import annotations

import re
from typing import Any, Mapping

#: 平台消息种类 → 人话（``docs`` 里 ``msg_elements`` 的取值口径）。
#: ⚠️ 这是**平台种类**，不是内容类别；只能当副标签用（见 :func:`platform_tag`）。
TYPE_LABELS: Mapping[int, str] = {
    0: "文本",
    3: "卡片",
    101: "并行消息",
    102: "聊天记录",
    103: "引用消息",
}

#: QQ 表情（``<faceType=…>``）在平台正文里的形态。
_FACE_RE = re.compile(r"<faceType=\d+[^>]*>")

#: 附件 ``content_type`` 的**主类型** → 内容类别（按实测取值）。
_ATTACH_KINDS: Mapping[str, str] = {
    "image": "图片",
    "video": "视频",
    "voice": "语音",
    "file": "文件",
}


def _attach_kinds(attach_types: Any) -> list[str]:
    """把 ``image/jpeg|image/gif`` 这样的串折成类别列表（去重、顺序稳定）。"""
    out: list[str] = []
    for raw in str(attach_types or "").split("|"):
        token = raw.strip().lower()
        if not token:
            continue
        label = _ATTACH_KINDS.get(token.split("/", 1)[0])
        if label is None:
            # 认不出的类型也要**说出来**（"附件"），不能悄悄当没有 ——
            # 否则新出现一种附件时，这一页会把它显示成纯文本。
            label = _ATTACH_KINDS.get(token, "附件")
        if label not in out:
            out.append(label)
    return out


def content_kind(
    *,
    content: Any,
    attach_types: Any,
    rendered_head: Any,
    message_type: Any,
) -> str:
    """这条消息**内容上**是什么（文本 / 图片 / 文本+图片 / 表情 / …）。

    优先级（刻意如此）：

    1. **聊天记录 / 卡片**：它们的正文是摊平的转写文本，按正文判会一律变
       "文本"（那正是用户报的现象），所以平台种类优先；
    2. 附件类别（图片 / 视频 / 语音 / 文件）；
    3. 正文里有没有**真文字**（表情标记 ``<faceType=…>`` 不算）；
    4. 都没有但确有表情 → "表情"；再没有 → "其他"。

    组合顺序固定（"文本"在前），例如 ``文本+图片``。
    """
    try:
        mtype = int(message_type or 0)
    except Exception:
        mtype = 0
    if mtype == 102:
        return "聊天记录"
    if mtype == 3:
        return "卡片"

    kinds = _attach_kinds(attach_types)
    text_src = str(content or "")
    text = _FACE_RE.sub("", text_src).strip()
    has_face = bool(_FACE_RE.search(text_src))
    if not kinds and not text:
        # 出站记录的 payload 里**没有** content（只有 direction/message_id/ref_idx），
        # 这时退回到送审全文的前缀 —— 否则机器人自己发的文字消息会显示成"其他"。
        if not has_face:
            head = str(rendered_head or "")
            text = _FACE_RE.sub("", head).strip()
            has_face = bool(_FACE_RE.search(head))

    parts = ["文本"] if text else []
    parts.extend(kinds)
    if parts:
        return "+".join(parts)
    return "表情" if has_face else "其他"


def platform_tag(message_type: Any) -> str:
    """副标签：平台种类里**值得单独说**的那些。

    「引用消息」与内容类别是**两个正交的维度**（一条引用消息的内容可以是文本，
    也可以是图片），所以它不做主标签、只当补充。
    """
    try:
        mtype = int(message_type or 0)
    except Exception:
        mtype = 0
    return "引用" if mtype == 103 else ""


__all__ = ["TYPE_LABELS", "content_kind", "platform_tag"]
