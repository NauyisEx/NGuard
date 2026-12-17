"""从平台**结构化**的 ``mentions`` 数组取「被 @ 成员的标识」（**主路径**）。

为什么单独一个文件
------------------
``core/collect_mention.py`` 原本只做「从正文正则抠 ``<@openid>``」这一件事，
并贴着 140 行预算。本轮接入平台结构化的 ``mentions``（平台直接给的真相）
外加"主路径 / 回退路径"的取舍与留痕，按项目纪律「逻辑膨胀要拆分，不抬预算」，
把结构化一侧拆到本模块；文本抠取仍留在 ``collect_mention.py``。

★ 2026-11-07：QQ 官方「指令」发出的命令默认带 @机器人，平台结构化的
``mentions`` 里会包含**机器人自己**（``is_you=true``）。它不是命令目标；
必须先剔除，否则免审/禁言/取消禁言会把机器人 ID 当成员处理。

为什么优先结构化
----------------
QQ 开放平台的事件体里本来就有 ``mentions``（``[]User``），每个元素带
``member_openid`` / ``id``。这比从正文抠 ``<@openid>`` 可靠 ——
后者依赖 AstrBot「只删机器人自己的 @ 标记」这一**框架当前行为**，不是平台承诺
（见 ``docs/PLATFORM-CAPABILITY.md`` 第十一节）。因此主路径用结构化，
取不到再回退文本，并**如实留痕**走了哪条路。

零信任（这是本模块存在的理由）
------------------------------
``mentions`` 是**平台来的不可信输入**，且会被写进权限相关配置：

* 逐项校验标识的字符集与长度（复用 ``collect_mention.MENTION_ID_RE``，同一口径）；
* 数组本身有条数上限（防超长数组把逐项校验拖成拒绝服务面）；
* 非法项丢弃并**留痕**；任何异常都收敛成"取不到"并记日志，绝不外抛。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.log import get_logger
from . import collect_fields
from .collect_mention import (
    DEFAULT_MAX_MENTION_IDS,
    extract_mentioned_ids_ex,
    MENTION_ID_RE,
    clamp_limit,
    extract_mentioned_ids,
)

_log = get_logger()

#: 结构化 ``mentions`` 数组的**条数上限**（进入白名单校验前的第一道闸）。
#: 列表长度来自平台、不可信：无上限时一条超长数组会把逐项校验拖成拒绝服务面。
MAX_MENTION_ITEMS = 64

#: 结构化 mention 元素里成员标识的候选键（群聊用 member_openid，兜底用 id）。
_MENTION_ID_KEYS: tuple[str, ...] = (collect_fields.MEMBER_OPENID, "id")


def extract_mentioned_ids_from_struct(
    raw: Any, *, max_ids: int = DEFAULT_MAX_MENTION_IDS
) -> tuple[str, ...]:
    """从平台结构化 ``mentions`` 数组提取被 @ 成员标识（去重、保序、有上限）。

    取不到（非数组 / 超长 / 全部非法 / 内部异常）一律返回空元组，绝不假装拿到。
    非法项丢弃并**留痕**（本项目「跳过必须留痕」纪律）。
    """
    limit = clamp_limit(max_ids)
    if not isinstance(raw, (list, tuple)):
        return ()
    if len(raw) > MAX_MENTION_ITEMS:
        _log.warning(
            "[N-Guard] mentions 数组超长（%d > %d），整体按取不到处理",
            len(raw),
            MAX_MENTION_ITEMS,
        )
        return ()
    return _extract_struct_ex(raw, limit)[0]


def extract_mentioned_ids_from_struct_ex(
    raw: Any, *, max_ids: int = DEFAULT_MAX_MENTION_IDS
) -> tuple[tuple[str, ...], int]:
    """同 :func:`extract_mentioned_ids_from_struct`，但**额外返回被丢弃的数量**。

    与 :func:`core.collect_mention.extract_mentioned_ids_ex` 同一目的：
    需要知道"有几个被上限或白名单挡掉了"的调用方（授权类命令）必须用这个版本，
    否则超出的人会被**静默丢掉**，而调用方以为全都处理了。

    ``dropped`` = 超上限未采纳的 + 未过白名单的。
    """
    limit = clamp_limit(max_ids)
    if not isinstance(raw, (list, tuple)):
        return (), 0
    if len(raw) > MAX_MENTION_ITEMS:
        _log.warning(
            "[N-Guard] mentions 数组超长（%d > %d），整体按取不到处理",
            len(raw),
            MAX_MENTION_ITEMS,
        )
        return (), 0
    return _extract_struct_ex(raw, limit)


def _extract_struct_ex(
    raw: Any, limit: int
) -> tuple[tuple[str, ...], int]:
    """``(采纳的标识, 被丢弃数)``。**不 break** —— 要数清被丢掉多少个。"""
    out: list[str] = []
    dropped = 0
    skipped_self = 0
    try:
        for item in raw:
            #: 机器人自己的 @ 不是命令目标；平台 `is_you` 是权威标识。
            if _is_self_mention(item):
                skipped_self += 1
                continue
            if len(out) >= limit:
                # 继续遍历只为数清楚，不采纳
                dropped += 1
                continue
            value = _pick_mention_id(item)
            if isinstance(value, str) and MENTION_ID_RE.fullmatch(value):
                if value not in out:
                    out.append(value)
            else:
                dropped += 1
    except Exception as exc:
        _log.warning(
            "[N-Guard] 解析结构化 mentions 异常（按取不到处理）：%s", type(exc).__name__
        )
        return (), 0
    if skipped_self:
        #: 这是**正常现象**（QQ 指令默认带 @机器人），不需要 warning；
        #: 但留一条 debug 便于排查"为什么 @ 了却没被处理"。
        _log.debug("[N-Guard] mentions 里跳过 %d 个机器人自身 @", skipped_self)
    if dropped:
        # 看到了候选值却没过白名单 / 超上限 —— 必须留痕，否则就是一次静默丢弃
        _log.warning(
            "[N-Guard] mentions 里有 %d 项未采纳（超上限 %d 或未过白名单）",
            dropped, limit,
        )
    return tuple(out), dropped


def _is_self_mention(item: Any) -> bool:
    """平台结构化 mention 是否标记为**机器人自己**。

    QQ 官方原始 ``User`` 结构同时有 dict / 对象两种形态；``is_you`` 只在 botpy
    的 Mention 对象上，raw payload 里是 ``True``。只认严格的 ``True``，
    避免把普通用户的缺失/字符串值误判成自己。
    """
    if isinstance(item, Mapping):
        return item.get("is_you") is True
    return getattr(item, "is_you", None) is True


def _pick_mention_id(item: Any) -> Any:
    """取标识候选（只取值，校验交给调用方；兼容原始 User 结构与已校验的字符串）。"""
    if isinstance(item, str):  # 已校验的标识（MessageEnvelope.mentions 就是 str 元组）
        return item
    for key in _MENTION_ID_KEYS:
        value = item.get(key) if isinstance(item, Mapping) else getattr(item, key, None)
        if value is not None:
            return value
    return None


def resolve_mentioned_ids(
    mentions: Any, text: Any, *, max_ids: int = DEFAULT_MAX_MENTION_IDS
) -> tuple[tuple[str, ...], str]:
    """**优先结构化 mentions，回退文本抠取**，并如实回报走了哪条路。

    Args:
        mentions: 已由校验层结构化的 ``MessageEnvelope.mentions``（也可能是原始
            数组，这里会再过一次白名单，零信任不依赖上游）。
        text: 消息正文，回退路径用它抠 ``<@openid>``。

    Returns:
        ``(目标 id 元组, 走的哪条路)``，路为 ``"mentions"`` / ``"text"`` / ``"none"``。

    ⚠️ **本函数的二元签名不能改**：判定链路也用它。
    需要"有几个被上限丢掉了"的调用方（授权类命令）请用
    :func:`resolve_mentioned_ids_ex`。

    为什么回退要留痕：两条路的可靠性与依赖都不同 —— 结构化是平台直接给的真相，
    文本抠取依赖"AstrBot 只删机器人自己的 @ 标记"这一框架当前行为。
    不留痕就分不清某次授权成功靠的是哪条路，框架一改就静默退化。
    """
    ids, source, _dropped = _resolve_ex(mentions, text, max_ids=max_ids)
    return ids, source


def resolve_mentioned_ids_ex(
    mentions: Any, text: Any, *, max_ids: int = DEFAULT_MAX_MENTION_IDS
) -> tuple[tuple[str, ...], str, int]:
    """同 :func:`resolve_mentioned_ids`，但多返回**被丢弃的数量**。

    三个值：``(目标 id 元组, 走的路, 未采纳数)``。

    授权类命令（免审 / 免审移出）**必须**用这个版本：
    "一次 @ 一批人"时，超出上限的人会被丢掉，而只报"已添加"就是假成功
    —— 那是本项目最忌讳的"看起来成功、实际少做了一部分"。

    ⚠️ 保留 :func:`resolve_mentioned_ids` 的二元签名是**刻意的**：
    它还有别的调用方（判定链路读被 @ 成员），改签名会让它们静默出错。
    """
    return _resolve_ex(mentions, text, max_ids=max_ids)


def _resolve_ex(
    mentions: Any, text: Any, *, max_ids: int = DEFAULT_MAX_MENTION_IDS
) -> tuple[tuple[str, ...], str, int]:
    """``(标识, 走的路, 未采纳数)`` —— 两个公开函数共用的实现。"""
    structured, dropped_s = extract_mentioned_ids_from_struct_ex(mentions, max_ids=max_ids)
    if structured:
        _log.info(
            "[N-Guard] 被 @ 成员取自平台结构化 mentions（%d 项，未采纳 %d）",
            len(structured), dropped_s,
        )
        return structured, "mentions", dropped_s
    ids, dropped_t = extract_mentioned_ids_ex(text, max_ids=max_ids)
    if ids:
        _log.info(
            "[N-Guard] 平台 mentions 为空，回退到正文抠取 <@openid>（%d 项，未采纳 %d）",
            len(ids), dropped_s + dropped_t,
        )
        # ⚠️ 累加 ``dropped_s`` 而不是丢掉它：结构化那一侧若有"看到却没用上"的项
        # （没过白名单），它们**同样没被处理**。只报文本那一侧会让"未采纳数"偏小，
        # 而这个数是要写给用户看的 —— 少报一个就是又一次静默。
        return ids, "text", dropped_s + dropped_t
    return (), "none", dropped_s + dropped_t


__all__ = [
    "MAX_MENTION_ITEMS",
    "extract_mentioned_ids_from_struct",
    "extract_mentioned_ids_from_struct_ex",
    "resolve_mentioned_ids",
    "resolve_mentioned_ids_ex",
]
