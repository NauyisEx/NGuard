"""把**消息正文**写进日志 —— 截断、压成单行。**没有隐私开关**（2026-10-18 起）。

为什么正文必须进日志（真机教训）
------------------------------
用户连着问了三次「为什么我发的违规消息没被处理」。加了留痕之后，
日志能回答"哪个群的哪条消息、被哪个环节放过、判定结果是什么" ——
**但答不出"那条消息到底是什么内容"**。

于是排查卡在同一个地方两次：我看到「判定=不违规 llm=pass」，
下一步只能问用户"你发的是什么"，而用户回"就是很明显的违规内容啊"。
**双方都无法推进。** 正文不进日志，这条链路就永远缺最后一环。

★ 2026-10-18 变更为**恒定写入**（用户明确要求）
--------------------------------------------
原先是 ``advanced.log_text_len`` 可配（默认 200，设 0 = 完全不写正文）。
用户要求「日志行允许出现正文，``advanced.log_text_len`` 隐私开关去掉」⇒

* 上限固定为 :data:`TEXT_KEEP`（= 200，**与旧默认值一致**，所以默认配置下行为没变）；
* 不再有"设 0 就一个字都不写"的路 —— 也就没有"配了 0、但某条新日志绕过开关"
  那一类静默击穿（2026-10-13 实际发生过一次，见 ``core.stages.exc_note`` 的注释）；
* 只写**单行**（换行压成空格），避免一条消息把日志撑成十几行；
* 超长时补 ``…(共N字)`` —— 让人能分清"就这些"和"被砍了"。

⚠️ 这条口径是**有意的取舍**：日志里会出现群聊原文。部署者需要知道这一点
（CHANGELOG 与用户手册都写明）；觉得不该写的时候，正确做法是**别把这台机器的日志
交出去**，而不是再把它做成一个"看起来能关、实际关不干净"的开关。
"""

from __future__ import annotations

from typing import Any, Mapping

#: 日志里写消息正文的上限（字符）。**固定值** —— 曾经是可配的 ``log_text_len``。
TEXT_KEEP = 200

#: 旧名字，保留只是为了不破坏既有 import（值恒等于 :data:`TEXT_KEEP`）。
DEFAULT_TEXT_KEEP = TEXT_KEEP


def clip_text(text: Any, limit: int = TEXT_KEEP) -> str:
    """压成**单行**并截断；超长时补上原长。"""
    raw = " ".join(str(text or "").split())
    if not raw or limit <= 0:
        return ""
    if len(raw) <= limit:
        return raw
    return f"{raw[:limit]}…(共{len(raw)}字)"


def text_suffix(text: Any) -> str:
    """`` 内容=…``；没有正文时返回空串（不占日志行）。"""
    clipped = clip_text(text)
    return f" 内容={clipped}" if clipped else ""


def review_text_of(context: Any) -> str:
    """**送出去审的那段文本** —— 优先用采集阶段合成的版本（正文 + 卡片 + 引用 + 附件）。

    刻意不直接取 ``envelope.text``：合成文本才是模型真正看到的东西，
    两者不一致时（例如卡片 / 引用 / 语音转写），日志必须站在模型那一侧。
    """
    materials = getattr(context, "materials", None)
    if isinstance(materials, Mapping):
        value = materials.get("audit_text")
        if isinstance(value, str) and value.strip():
            return value
    return str(getattr(getattr(context, "envelope", None), "text", "") or "")


__all__ = [
    "DEFAULT_TEXT_KEEP",
    "TEXT_KEEP",
    "clip_text",
    "review_text_of",
    "text_suffix",
]
