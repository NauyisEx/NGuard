"""平台字段名的**单一出处**（QQ 开放平台事件体里的字面键）。

为什么需要这个模块
------------------
`core/` 里本来不该出现平台专有字段名 —— 那是 `adapters/` 的职责。
但有一处已知偏差：采集层要直接解析事件体的原始字段。为了不让这个偏差**扩散**，
本模块的清单是字段名的**唯一来源**（发版门禁 `_phash_lab/static_check.py` 会查未绑定名字）
盯着"平台字段名字面量只允许出现在白名单文件里"。

**它踩过一次**：`collect.py` 因为行数预算被拆成三块之后，
`msg_elements` 这个字面量跟着出现在 `collect_quote.py` 与 `collect_nested.py` 里，
于是有人把这两个文件**加进了白名单** —— 而那条契约自己写着"**这份清单只允许变短**"。
把白名单加长 = 让偏差合法化，正是那个测试要防的事。

正确做法是把字面量**收敛到一处**（就是本模块），让白名单**变短**：
现在只有本文件与 `adapters/qq_official.py` 需要白名单。

**这条纪律**：本模块只放"字面量 → 名字"的映射，不放任何逻辑。
新增平台字段时在这里加一行，其余模块一律从本模块导入那个常量。
"""

from __future__ import annotations

#: 消息元素（引用 / 聊天记录 / 并行消息）—— 递归结构。
MSG_ELEMENTS = "msg_elements"

#: 结构化卡片（分享、小程序、位置…）。
ARK_TYPE = "ark_type"
ARK_NAME = "ark_name"

#: 语音附件带来的 ASR 转写文本与 wav 直链。
ASR_REFER_TEXT = "asr_refer_text"
VOICE_WAV_URL = "voice_wav_url"

#: 消息元素 / mentions 里的用户结构（取被 @ 成员标识、元素作者昵称用）。
AUTHOR = "author"
USERNAME = "username"
#: 群成员 OpenID（群聊场景下 @ 与发送者都用它）—— 会参与权限判断，零信任必校验。
MEMBER_OPENID = "member_openid"

__all__ = [
    "ARK_NAME",
    "ARK_TYPE",
    "ASR_REFER_TEXT",
    "AUTHOR",
    "MEMBER_OPENID",
    "MSG_ELEMENTS",
    "USERNAME",
    "VOICE_WAV_URL",
]
