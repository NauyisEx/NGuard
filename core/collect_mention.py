"""从群消息文本里提取「被 @ 成员的标识」（**回退路径**）。

为什么需要它
------------
面板上的 ``exempt_users`` / ``admin_ids`` 都是"一行一个成员标识"，
而成员标识是 QQ 开放平台给的 **openid** —— 用户根本拿不到
（见 ``docs/PLATFORM-CAPABILITY.md``）。那两个列表在面板上因此形同虚设。
解决办法是在群里**由管理员 @ 成员**、用命令操作；本模块负责从消息文本里
把被 @ 成员的 openid 抠出来。

**这是回退路径**：平台事件体里其实**结构化地给了**被 @ 用户列表
（``mentions: []User``，见 :mod:`core.collect_mention_struct`），**优先用它**。
本模块只在平台没给结构化 ``mentions`` 时才顶上。

被 @ 成员的标识从哪来（**依赖框架行为，不是平台承诺**）
--------------------------------------------------------
AstrBot 的 QQ 官方适配器（``qqofficial_platform_adapter.py`` 的
``GroupMessage`` 分支）只把"@ 机器人自己"的 mention 取进消息链，并且**只把
机器人自己的** ``<@id>`` / ``<@!id>`` 从正文里删掉；其余被 @ 成员的标记
不会被删除，于是它们的 ``<@openid>`` / ``<@!openid>`` 会**原样留在**
``abm.message_str``（也就是本插件的 ``envelope.text``）里。我们据此提取。

⚠️ 这是**依赖框架当前行为**的（框架若改了那段，本模块与
``docs/PLATFORM-CAPABILITY.md`` 的对应小节要一起改）。

安全前提（这是白名单存在的唯一理由）
------------------------------------
这个值来自平台事件，是**不可信输入**，而且会被写进配置、并参与身份判断
（``sender_ref in exempt_users``、``is_admin`` 读 ``admin_ids``）。
不校验就等于允许把任意字符串写进与权限相关的配置。因此只接受
``[A-Za-z0-9_\\-]{1,64}``；其余（含空格、``../``、``<script>``、中文、
超长填充、非字符串）一律当"取不到"，并**留痕**（不许静默丢弃）。
"""

from __future__ import annotations

import re

from core.log import get_logger

_log = get_logger()

#: 单条消息最多采纳多少个被 @ 成员。防止一条消息 @ 出一大片导致写入风暴。
DEFAULT_MAX_MENTION_IDS = 10

#: ⚠️ v0.67.3 起**没有硬顶**。原先这里是 `_MAX_IDS_CEILING = 100`，`clamp_limit`
#: 用 `min(value, 100)` 静默收敛 —— 用户把「单条消息最多采纳的 @ 成员数」配到 200，
#: 面板显示 200、存进去了，运行期按 100 干活，**一句提示都没有**。
#: 这正是本项目最忌讳那类缺陷（存进去看着成功、实际少做了一部分），
#: 而且违反「任何参数都要能改、不许写死」的纪律。
#: 现在的口径：**上限由使用者在配置里决定**（schema 的 recommend_max 只是建议值），
#: 这里只挡"0 / 负数 / 非数字"这类无意义值。

#: ``<@id>`` / ``<@!id>``。``<@!`` 是 QQ 的另一种写法。
#: 内部用 ``[^<>]*`` 再交给白名单 ``fullmatch`` 校验，而不是把字符集写进正则 ——
#: 这样"没匹配到"与"匹配到但非法"能区分开，后者要留痕。
_MENTION_TAG_RE = re.compile(r"<@!?([^<>]*)>")

#: 成员标识白名单：1–64 位 ASCII 字母 / 数字 / 下划线 / 连字符。
#: 依据见模块文档 —— 这个值会写进权限相关配置，是平台来的不可信输入。
#: 公开导出，供结构化路径（core/collect_mention_struct.py）复用**同一套口径**。
MENTION_ID_RE = re.compile(r"[A-Za-z0-9_\-]{1,64}")


def extract_mentioned_ids(
    text: str, *, max_ids: int = DEFAULT_MAX_MENTION_IDS
) -> tuple[str, ...]:
    """从消息文本里取出被 @ 成员的标识（去重、保序、有上限）。

    取不到（不是字符串 / 没有 @ / 全部没过白名单 / 内部异常）一律返回空元组，
    由调用方如实提示"没检测到被 @ 的成员"，绝不假装拿到。

    任何异常都被吞掉并**记一条日志**后按"取不到"处理 —— 绝不外抛，
    也绝不静默丢弃（本项目「跳过必须留痕」纪律）。

    ⚠️ 本函数**不告诉调用方"有几个被上限挡掉了"**。需要这个信息的调用方
    （例如"一次 @ 一批人设免审"的命令）请用 :func:`extract_mentioned_ids_ex` ——
    否则超出上限的人会被**静默丢掉**，而调用方会以为全都处理了。
    """
    return extract_mentioned_ids_ex(text, max_ids=max_ids)[0]


def extract_mentioned_ids_ex(
    text: str, *, max_ids: int = DEFAULT_MAX_MENTION_IDS
) -> tuple[tuple[str, ...], int]:
    """同 :func:`extract_mentioned_ids`，但**额外返回被上限挡掉的人数**。

    为什么要把这个数交出来（2026-10-05 用户提"同时 @ 多个人"时发现）
    -----------------------------------------------------------------
    原实现在达到上限时直接 ``break`` —— 只写一条日志，**不回传给调用方**。
    于是管理员一次 ``@`` 15 个人发「群守卫免审」，只有前 10 个进了名单，
    后 5 个**被静默丢掉**，而命令回复说的是"已设为本群免审"。

    这正是本项目最忌讳的那类缺陷：**看起来成功，实际少做了一部分**。
    它只在"一次 @ 很多人"时才暴露 —— 也就是用户这次要的场景。

    返回值 ``(ids, dropped)``；``dropped`` 是"看到了但没采纳"的数量
    （超上限的部分 + 没过白名单的项）。
    """
    limit = clamp_limit(max_ids)
    if not isinstance(text, str) or not text:
        return (), 0

    out: list[str] = []
    rejected: list[str] = []
    overflow = 0
    try:
        for match in _MENTION_TAG_RE.finditer(text):
            raw = match.group(1)
            if len(out) >= limit:
                # ⚠️ 不能 break —— 要继续数清楚"还有几个"，否则报不出被丢掉的人数
                overflow += 1
                continue
            if MENTION_ID_RE.fullmatch(raw):
                if raw not in out:
                    out.append(raw)
            else:
                rejected.append(raw[:32])
    except Exception as exc:
        _log.warning(
            "[N-Guard] 提取被 @ 成员标识异常（按取不到处理）：%s", type(exc).__name__
        )
        return (), 0

    if rejected:
        # 看到了候选值却没过白名单 —— 必须留痕，否则就是一次静默丢弃
        _log.warning("[N-Guard] 被 @ 成员标识未通过白名单校验，已丢弃：%r", rejected[0])
    if overflow:
        _log.warning(
            "[N-Guard] 正文里的被 @ 成员超过上限（%d），有 %d 个未采纳",
            limit, overflow,
        )
    return tuple(out), len(rejected) + overflow


def clamp_limit(max_ids: int) -> int:
    """把 ``max_ids`` 收敛到 **≥1**；非法值回退默认。

    只挡无意义的值（0 / 负数 / 非数字），**不设硬顶** —— 见模块顶部
    ``DEFAULT_MAX_MENTION_IDS`` 上方那段说明。上限归使用者。
    """
    try:
        value = int(max_ids)
    except (TypeError, ValueError):
        return DEFAULT_MAX_MENTION_IDS
    if value <= 0:
        return DEFAULT_MAX_MENTION_IDS
    return value


__all__ = [
    "DEFAULT_MAX_MENTION_IDS",
    "MENTION_ID_RE",
    "clamp_limit",
    "extract_mentioned_ids",
    "extract_mentioned_ids_ex",
]
