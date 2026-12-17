"""平台能力清单 —— 「审核能从平台读到什么」与「平台给不到什么」。

为什么单独一个文件
------------------
面板要一次拿全这两张表；它们本质是**产品说明书**而不是逻辑，
必须与代码和一手文档对齐。放在独立文件里，既让 ``webui_views.py``
守住行数预算，也方便按代码与一手文档逐条核对。

两条诚实原则
------------
1. ``message_capabilities`` 每一项的 ``field`` 默认指向
   ``adapters/qq_content.py`` 里真实存在的提取分支（那是入站富内容的唯一提取点）。
   **唯一的例外是 ``content``**：它来自 AstrBot 归一化后的正文
   （``adapters/qq_official.py`` 的 ``event_to_raw`` 取 ``event.get_message_str()``），
   不在 ``FIELD_ALIASES`` 里 —— 这里如实注明来源，不假装它是富字段提取。
2. ``unavailable_capabilities`` 每一条都要写明依据（来源 docs/PLATFORM-CAPABILITY.md）；
   没有文档依据的不许写成平台事实，只能写"未实现 / 待核实"。
"""

from __future__ import annotations

from typing import Any

from core.collect import DEFAULT_MAX_NEST_DEPTH, DEFAULT_MAX_QUOTED

#: ``msg_elements`` 那条的说明。
#:
#: 数字取自 ``DEFAULT_MAX_*``（**默认上限**）；运行期真正的上限是设置里的
#: ``advanced.limits_max_quoted`` / ``advanced.limits_max_nest_depth`` ——
#: 用户改过就以设置为准。所以文案必须带这句限定，不能让"20 段"看起来像硬指标。
_MSG_ELEMENTS_NOTE = (
    "被引用内容与聊天记录的文本并入待审；"
    f"默认最多 {DEFAULT_MAX_QUOTED} 段、嵌套 {DEFAULT_MAX_NEST_DEPTH} 层"
    "（取自默认上限，设置里改过则以设置为准），"
    "超出时会明确告知模型内容不完整。"
)

#: 「审核能读到」的字段。
#:
#: 每一项的 ``field`` 指向的提取处（唯一的例外是 ``content``，见模块 docstring）：
#:
#: * ``content``      —— 消息正文（AstrBot 归一化后的文本，不在 FIELD_ALIASES；
#:                      QQ 对卡片也给文本化摘要），所有规则的输入；
#: * ``message_type`` —— FIELD_ALIASES["message_type"]：**消息结构类型**
#:                      （0 文本 / 3 卡片 / 101 并行 / 102 聊天记录 / 103 引用）；
#: * ``attachments``  —— FIELD_ALIASES["attachments"] + attachments_from_chain（第二条路径）；
#: * ``image/jpeg`` / ``voice`` / ``video/mp4`` / ``file`` —— 附件 content_type（_COMPONENT_KINDS）；
#: * ``ark_data``     —— FIELD_ALIASES["ark_data"]：结构化卡片；
#: * ``msg_elements`` —— FIELD_ALIASES["msg_elements"]：被引用内容/聊天记录/并行消息；
#: * ``url``          —— _COMPONENT_URL_ATTRS：文本链接与附件地址（随正文审，无单独链接规则）；
#: * ``Image``        —— _COMPONENT_KINDS 的键：表情包按图片组件处理。
_MESSAGE_CAPABILITIES: tuple[dict[str, str], ...] = (
    {
        "field": "content",
        "label": "文本正文",
        "note": "所有审核规则的输入；来自 AstrBot 归一化后的正文（QQ 对卡片消息也会附带文本化摘要）。",
    },
    {
        "field": "message_type",
        "label": "消息结构类型",
        "note": "顶层内容结构：0 文本 / 3 卡片(ARK) / 101 并行消息 / 102 聊天记录 / 103 引用；@机器人还是全量群消息由事件类型决定，不在这里。",
    },
    {
        "field": "attachments",
        "label": "附件数组",
        "note": "图片/语音/文件/视频都走这里，与 message_type 正交。",
    },
    {
        "field": "image/jpeg",
        "label": "图片",
        "note": "attachments[image/*] → 视觉模型 + 哈希黑名单。",
    },
    {
        "field": "voice",
        "label": "语音（含 ASR 转写）",
        "note": "attachments[voice]；平台附带 asr_refer_text 转写文本，可直接送审，无需自建 STT。",
    },
    {
        "field": "file",
        "label": "群文件",
        "note": "attachments[file] + filename；只按文件名审（不算哈希、不读文件内容）。",
    },
    {
        "field": "video/mp4",
        "label": "视频",
        "note": "attachments[video/mp4]；只按文件名审（不读视频内容、不算哈希）；未审部分会如实计入「未完整送审」。",
    },
    {
        "field": "url",
        "label": "链接与素材地址",
        "note": "文本里的链接 + 附件 url；随正文一起送审（v0.64 起没有单独的链接规则）。",
    },
    {
        "field": "ark_data",
        "label": "ARK 结构化卡片",
        "note": "content 摘要 + fields 白名单提取，不穷举 ark_type。",
    },
    {
        "field": "msg_elements",
        "label": "回复引用/聊天记录/并行消息",
        "note": _MSG_ELEMENTS_NOTE,
    },
    {
        "field": "Image",
        "label": "emoji / 表情包",
        "note": "归一化消息链里的图片组件；按图片规则处理：哈希黑名单，开启视觉模型时同样会随图片送审。",
    },
)

#: 「平台给不到」的东西，连同原因。依据 docs/PLATFORM-CAPABILITY.md 记录的能力边界。
_UNAVAILABLE_CAPABILITIES: tuple[dict[str, str], ...] = (
    {
        "name": "踢出群成员",
        "reason": "未实现：本插件没有接入移出成员的能力；QQ 开放平台是否提供公开的移出成员接口待核实（现有文档未记载，故不写成平台事实）。",
    },
    {
        "name": "群成员列表",
        "reason": "官方接口仍在「内邀接入中」，未对普通机器人开放，无法枚举成员（docs/PLATFORM-CAPABILITY.md §9.4）。",
    },
    {
        "name": "合并转发消息",
        "reason": "官方无公开接口；只能收到 msg_elements 里的文本片段，无法还原完整合并转发体（docs/PLATFORM-CAPABILITY.md）。",
    },
)


def message_capabilities() -> list[dict[str, Any]]:
    """审核能读到的字段清单（返回副本，避免调用方改到常量）。"""
    return [dict(item) for item in _MESSAGE_CAPABILITIES]


def unavailable_capabilities() -> list[dict[str, Any]]:
    """平台给不到的能力及原因（返回副本）。"""
    return [dict(item) for item in _UNAVAILABLE_CAPABILITIES]


__all__ = ["message_capabilities", "unavailable_capabilities"]
