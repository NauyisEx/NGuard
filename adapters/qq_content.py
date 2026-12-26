"""QQ 平台富内容提取 —— 从 AstrBot 事件里取出卡片 / 附件 / 引用字段。

**已对照 AstrBot 源码核实（2026-10-02，commit 9d4f523）**
--------------------------------------------------------

`astrbot/core/platform/sources/qqofficial/qqofficial_platform_adapter.py`
给 qq-botpy 的消息类**打了补丁**，把 QQ v2 事件里 botpy 不暴露的字段挂上去：

```python
class PatchedGroupMessage(botpy.message.GroupMessage):
    __slots__ = ("raw_data", "message_type", "msg_elements")

    def __init__(self, api, event_id, data):
        super().__init__(api, event_id, data)
        message.raw_data = data                          # ★ 完整原始 payload
        message.message_type = data.get("message_type")
        message.msg_elements = data.get("msg_elements") or []
```

并且 `abm.raw_message = message`，所以事件上的实际结构是：

```
event.message_obj.raw_message          → PatchedGroupMessage
    ├─ .raw_data                       → 完整 dict（attachments / ark_data 都在这里）
    ├─ .message_type                   → 补丁槽位
    └─ .msg_elements                   → 补丁槽位
event.message_obj.message              → AstrBot 归一化后的 MessageChain
    └─ [Image / Record / Video / File] → 附件已被转成组件，url 在组件上
```

**教训（这是实机核对才发现的）**：`attachments` 与 `ark_data` **不在**
`raw_message` 自身，而在它的 `.raw_data` 里。只读一层会拿不到 ——
表现为卡片审查、图片哈希黑名单、语音转写**三条链全部静默空转**，
而运营以为它们开着。

因此这里的提取按**点分路径逐层下钻**，而不是只看事件对象的直接属性。

为什么单独一个文件
------------------
适配器本体（``adapters/qq_official.py``）超出登记预算。
按项目规矩 —— 逻辑膨胀要拆分，而不是抬预算。拆分边界按「入站翻译」与
「平台调用」划：本文件只做前者，后者留在适配器里。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.log import get_logger

_log = get_logger()

#: 富内容来源路径（从事件对象出发的点分路径，按信息量从多到少排序）。
#: 每一层缺失都会安全跳过 —— 平台或框架改版时不会直接崩。
RICH_SOURCE_PATHS: tuple[str, ...] = (
    "message_obj.raw_message.raw_data",   # ★ 完整原始 payload（首选）
    "message_obj.raw_message",            # 补丁对象（message_type / msg_elements）
    "raw_message.raw_data",
    "raw_message",
    "message_obj.raw_data",
    "raw_data",
)

#: AstrBot 归一化消息链的位置 —— 附件已被转成组件，取其 url 类字段。
NORMALIZED_CHAIN_PATHS: tuple[str, ...] = (
    "message_obj.message",
    "message",
)

#: 富字段的平台字段名（含别名）。
FIELD_ALIASES: dict[str, tuple[str, ...]] = {
    "message_type": ("message_type", "msg_type"),
    "attachments": ("attachments",),
    "ark_data": ("ark_data",),
    "msg_elements": ("msg_elements",),
    # 平台结构化给出的「被 @ 用户列表」（不含 @ 机器人自身）—— 优先于正文抠取。
    "mentions": ("mentions",),
}

#: 归一化组件里承载地址/文件名的属性名。
_COMPONENT_URL_ATTRS: tuple[str, ...] = ("url", "file", "file_", "path")
_COMPONENT_NAME_ATTRS: tuple[str, ...] = ("name", "filename", "file_name")

#: 归一化组件类名 → 内容类型。AstrBot 转组件时丢掉了原始 MIME，
#: 按类名回推即可 —— 我们只需要知道"是图片还是别的"。
_COMPONENT_KINDS: dict[str, str] = {
    "Image": "image/jpeg",
    "Record": "voice",
    "Video": "video/mp4",
    "File": "file",
}

#: 提取统计。用于暴露「富内容提取完全没生效」这一静默失效。
_RICH_STATS: dict[str, int] = {"attempts": 0, "found": 0, "warned": 0}

#: 尝试多少条消息后仍无任何富字段，就打一次告警。
_RICH_WARN_AFTER = 50


def rich_extraction_stats() -> dict[str, int]:
    """富内容提取的成功/尝试计数（供自检台与诊断使用）。"""
    return dict(_RICH_STATS)


def walk_path(source: Any, path: str) -> Any:
    """按点分路径取值。任意一层缺失就返回 ``None``。"""
    current = source
    for part in path.split("."):
        if current is None:
            return None
        if isinstance(current, Mapping):
            current = current.get(part)
        else:
            current = getattr(current, part, None)
    return current


def pick(source: Any, names: tuple[str, ...]) -> Any:
    """从 Mapping 或对象上按候选名取值。"""
    for name in names:
        if isinstance(source, Mapping):
            value = source.get(name)
        else:
            value = getattr(source, name, None)
        if value is not None:
            return value
    return None


def attachments_from_chain(event: Any) -> list[dict[str, Any]]:
    """从 AstrBot 归一化消息链里取附件。

    这是**第二条可用路径**：AstrBot 会把平台附件转成 ``Image`` / ``Record`` /
    ``Video`` / ``File`` 组件 —— 即使原始 payload 拿不到，附件往往还在。
    """
    chain: Any = None
    for path in NORMALIZED_CHAIN_PATHS:
        chain = walk_path(event, path)
        if chain:
            break
    if not isinstance(chain, (list, tuple)):
        return []

    out: list[dict[str, Any]] = []
    for component in chain:
        content_type = _COMPONENT_KINDS.get(type(component).__name__)
        if content_type is None:
            continue
        url = ""
        for attr in _COMPONENT_URL_ATTRS:
            value = getattr(component, attr, None)
            if isinstance(value, str) and value:
                url = value
                break
        filename = ""
        for attr in _COMPONENT_NAME_ATTRS:
            value = getattr(component, attr, None)
            if isinstance(value, str) and value:
                filename = value
                break
        if not url and not filename:
            continue
        out.append({"content_type": content_type, "url": url, "filename": filename})
    return out


def extract_raw_payload(event: Any) -> Any:
    """取出**平台原始 payload 本体**（不是子字段，是整个结构）。取不到返回 ``None``。

    与 :func:`extract_rich_fields` 的分工
    ------------------------------------
    ``extract_rich_fields`` 是**为判定服务**的：只挑审查用得上的几个字段，
    并且做了类型检查与条数限制。本函数是**为留痕服务**的：原样交出整个结构。

    为什么要单独一个函数，而不是在 ``extract_rich_fields`` 里顺手带出来：
    那个函数的返回值会被 ``core.validator`` 按字段名逐项消费，
    往里塞一个"整个原始结构"会让"哪些字段是审查用的"变得含糊；
    而统计口径（``_RICH_STATS``）也会被它带偏 —— 抓到一个空 payload
    不该被算成"提取到了富内容"。

    **不抛异常、不做任何变换**：适配器里的异常代价是"消息收不到"。
    取不到（平台改版、字段改名）返回 ``None``，由调用方如实记一笔。
    """
    if event is None:
        return None
    for path in RICH_SOURCE_PATHS:
        try:
            source = walk_path(event, path)
        except Exception:
            continue
        if source is None:
            continue
        # 只接受 Mapping：平台原始 payload 必然是键值结构。
        # 若是对象（补丁类）说明命中了下游路径，**不猜**它的内部布局。
        if isinstance(source, Mapping):
            return source
    return None


#: 平台把「这条消息自己的**可引用 ID**」放在 ``message_scene.ext`` 数组里，
#: 写作一个字符串 ``msg_idx=<值>``（**不是**独立的键，所以要按前缀抠）。
#:
#: 官方文档（2026-10-05 查证 `bot.qq.com` 发送群聊消息接口，
#: ``MessageReference.message_id`` 字段说明）原文：
#
#   > 被引用消息 ID，例如 REFIDX_xxxxxx
#   > - 非机器人发的消息，从消息事件的 `MessageScene` 的 `ext` 数组，`msg_idx` 字段中获取
#   > - 机器人自己发的消息，从发消息请求响应 `ext_info.ref_idx` 获取
#
# 已用运行库 1553 条真实原始记录自证：**400/400 条都带它**。
# 2026-12-26 实测更正：A 引用 B 时，事件里的 ``ref_msg_idx`` 与原消息自己的
# ``msg_idx`` 可能只有后段相同、前段不同，不能再假设两者逐字相等；反查未命中时
# 需要按被引用正文或图片文件名在本地做有界精确匹配。
_MSG_IDX_PREFIX = "msg_idx="


def extract_quote_ref(raw_payload: Any) -> str:
    """从平台原始 payload 里取出**这条消息自己的「可引用 ID」**（形如 ``REFIDX_…``）。

    取不到返回空串 —— **绝不猜、绝不伪造**（由上层如实降级，同上一条纪律）。

    ⚠️ 三个容易混淆的值，**互不通用**（这是本次要修的那个 bug 的根因）：

    | 值 | 从哪里来 | 用来做什么 |
    | :--- | :--- | :--- |
    | ``ROBOT1.0_…``（``message_id``） | 事件 ``d.id`` | **被动回复**的 ``msg_id``；也能用于撤回 |
    | ``REFIDX_…``（``msg_idx``，本函数） | 本条 payload 的 ``message_scene.ext`` | **引用展示**的 ``message_reference.message_id`` |
    | 收件箱里的"平台下发的 message_id" | 发消息响应的 ``id`` | 撤回**机器人自己发的**那些消息 |

    拿 ``ROBOT1.0_…`` 去填 ``message_reference`` 不会报错，但**不会有引用效果** ——
    正是"粘贴了 ID 却没引用"这次的现象。
    """
    if not isinstance(raw_payload, Mapping):
        return ""
    scene = raw_payload.get("message_scene")
    if not isinstance(scene, Mapping):
        return ""
    ext = scene.get("ext")
    if isinstance(ext, str):          # 平台偶尔把单元素数组压成字符串
        ext = [ext]
    if not isinstance(ext, (list, tuple)):
        return ""
    for item in ext:
        if not isinstance(item, str):
            continue
        if item.startswith(_MSG_IDX_PREFIX):
            value = item[len(_MSG_IDX_PREFIX):].strip()
            if value:
                return value
    return ""


def extract_rich_fields(event: Any) -> dict[str, Any]:
    """取出 QQ 平台的富内容字段。取不到返回空字典。

    **不抛异常**：适配器里的异常会变成「消息收不到」，代价远大于「少审一种内容」。
    """
    _RICH_STATS["attempts"] += 1
    if event is None:
        return {}

    found: dict[str, Any] = {}
    try:
        for path in RICH_SOURCE_PATHS:
            source = walk_path(event, path)
            if source is None:
                continue
            for field, aliases in FIELD_ALIASES.items():
                if field in found:
                    continue
                value = pick(source, aliases)
                if value is not None:
                    found[field] = value
            if all(field in found for field in FIELD_ALIASES):
                break

        # 第二条路径：归一化消息链里的附件
        if not found.get("attachments"):
            fallback = attachments_from_chain(event)
            if fallback:
                found["attachments"] = fallback
    except Exception as exc:
        # 退化成"部分提取"，但必须留痕 —— 静默退化会让"某种内容审不到"查不出来
        _log.warning("[N-Guard] 富内容提取部分失败（已用已取到的部分）：%s", type(exc).__name__)

    if found:
        _RICH_STATS["found"] += 1
    elif _RICH_STATS["warned"] == 0 and _RICH_STATS["attempts"] >= _RICH_WARN_AFTER:
        _RICH_STATS["warned"] = 1
        _log.warning(
            "[N-Guard] ⚠️ 已处理 %d 条消息，但从未提取到任何富内容字段"
            "（attachments / ark_data / msg_elements）。\n"
            "  如果群里确实出现过图片、卡片或语音消息，说明 AstrBot 的事件结构"
            "又变了（已核实的路径见 adapters/qq_content.py 顶部注释）——\n"
            "  目前卡片审查、图片哈希黑名单、语音转写三条链都在空转。\n"
            "  如果群里一直只有纯文本，这条提示可以忽略。",
            _RICH_STATS["attempts"],
        )
    return found


__all__ = [
    "FIELD_ALIASES",
    "NORMALIZED_CHAIN_PATHS",
    "RICH_SOURCE_PATHS",
    "attachments_from_chain",
    "extract_quote_ref",
    "extract_raw_payload",
    "extract_rich_fields",
    "pick",
    "rich_extraction_stats",
    "walk_path",
]
