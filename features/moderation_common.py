"""群内**管理动作**命令的共用件：取端口、解析、播报文案。

为什么单独一个模块
------------------
``features/moderation_commands.py`` 一次写下来有 448 行，**超了 features/ 的 400 行
预算**。按项目纪律「逻辑膨胀要拆分，不抬预算」，把"两个命令都要用"的部分
（取平台端口 / 解析秒数 / 解析 @ / 失败文案 / 时长人话）切到这里，
撤回与禁言各自只剩自己的业务。

### 这一批命令是**第一批要调平台端口**的群内命令

其余群内命令只改配置或读本地数据（``core.commands.CommandContext`` 的文档里
写着"命令不允许直接碰平台端口"）。但"撤回 / 禁言"本质就是平台动作，绕不开。
做法与面板一致：

* 端口从 ``services["platforms"]`` 借**最近一次事件里的 bot 对象**；
* 借不到就**如实说明**，不抛异常、也不假装成功。

⚠️ 取端口复用 :mod:`features.webui_ops_platform` 那套（**不在这里另写一份**）：
"取不到端口"的判据是一条真实的平台约束（平台客户端对象只来自消息事件），
两处各写一份必然漂移，而漂移的表现是"群内说能试、面板说不能"。
"""

from __future__ import annotations

import re
from typing import Any

from core.commands import CommandContext, argument_tokens
from core.log import get_logger
from core.models import (
    CODE_FAILED,
    CODE_NOT_ENABLED,
    CODE_NOT_SUPPORTED,
    CODE_PERMISSION_DENIED,
    CODE_RATE_LIMITED,
    CODE_TIMEOUT,
)
from features.webui_ops_platform import platform_state, port_of

_log = get_logger()

#: ⚠️ **已作废的常量 —— 保留只为兼容旧引用，不要再拿它拦撤回。**
#:
#: 官方《撤回群聊消息》文档确实写着「发送超过 2 分钟的消息不可撤回」，
#: 并给了专用错误码 ``40064004 已超出消息撤回时限``。本插件据此设了这个
#: 阈值，在**本地**就把超窗的撤回拦掉，连请求都不发。
#:
#: 2026-10-06 用户追问「你有没有实际测试过超出 120 秒究竟能不能撤回？」，
#: 于是到真机上把这件事测穿了 —— **文档与实测不一致**：
#:
#: | 消息 | 年龄 | 是不是"首次"撤回 | 平台回答 |
#: | :--- | ---: | :--- | :--- |
#: | 全新消息 | **150 秒** | 是 | ``ok``（**没有** ``40064004``） |
#: | 1 条旧消息 | 168 秒 | 是 | ``ok`` |
#: | 1 条旧消息 | 492 秒 | 否（已被撤过） | ``ok`` |
#: | 机器人自己发的 | **5702 秒（1.58 小时）** | 是 | ``ok`` |
#: | 记录里的真实 ID **改一个字符** | — | — | ``40061001 请求参数无效`` |
#: | ``ROBOT1.0_`` + 全 ``A`` 的虚构 ID | — | — | ``40061001 请求参数无效`` |
#:
#: 后两行是**对照组**：平台并不是"什么都回 ok"，它会把**形态不合法的 ID**
#: 明确拒掉。所以前四行的 ``ok`` 不是"平台对谁都说好"，而是"它**接受**了
#: 这次撤回"。
#:
#: ⇒ 结论：**群聊里这个"2 分钟"没有被平台强制**（至少对机器人自己发起的
#: 撤回是这样）。原先的本地预检**是拿文档当事实、没验证**的产物，
#: 它拦掉的恰恰是平台本来允许的撤回。
#:
#: ⇒ 现在的做法：**一律真的发一次请求，以平台的话为准**。
#: 平台若拒绝，会回 ``40064004``，适配器把它归成 ``expired``
#: （见 ``adapters/qq_official.py`` 的 ``_ERROR_CODE_MAP``），提示语见
#: :data:`RECALL_CODE_HINT`。
#:
#: ⚠️ **连那个配置开关也一起删掉了**（``advanced.recall_window_seconds``）。
#: 原因是真机上现学的一条：**改默认值对已部署实例不起作用** ——
#: 设置库里存着旧版本写进去的 120，``get_int(..., 0, ...)`` 读到的是**库里的**值，
#: 于是 v0.47.0 出厂后真机上**依旧被拦**（真机验证脚本当场抓到，
#: 见 ``_raw_archive_2026-10-05/verify_v0470_live.py``）。
#: 而那道预检**只可能**拦掉平台允许的撤回、没有任何一种情形能帮到用户，
#: 所以它不该以任何形式留存（哪怕默认关）。
#:
#: 下面这个常量**只是文档与测试的引用点**（实测表挂在这里），
#: **代码里没有任何一处拿它做判断**。
RECALL_WINDOW_SECONDS = 120

#: 秒数解析：允许 ``3600`` / ``3600秒`` / ``3600 秒``，以及
#: **秒数后面紧贴着 @ 提及**（``60@某人`` / ``60<@openid>``）。
#:
#: ⚠️ 为什么必须容忍"紧贴"（2026-10-06 用户报「群守卫禁言60@xxx 无效」）
#: ------------------------------------------------------------------
#: 用户很自然地把整句一气写下来：``群守卫禁言60@某人``（**中间不空格**）。
#: 这时 ``60@某人`` 是**一个 token**，而原先用 ``fullmatch`` 判定"必须是纯数字"
#: ⇒ 整个 token 不匹配 ⇒ 判成"没找到禁言秒数" ⇒ 命令明明写对了却不生效。
#:
#: ⇒ 改成匹配**开头**的数字，并要求它后面紧跟一个"边界"
#: （结尾 / 空白 / @ / < / 标点）。这样既收下 ``60@某人``，
#: 又**仍然拒绝**下面这些"看起来像数字但不是秒数"的 token：
#:
#: * ``@1234``     —— @ 的 openid（以 @ 开头，不是以数字开头）
#: * ``<@1234>``   —— 平台渲染后的提及
#: * ``m12345``    —— 消息 id 之类的杂串（以字母开头）
#: * ``12345abc``  —— 数字后跟字母（边界里没有字母）
#:
#: 最后一条尤其重要：若放宽成"从 token 里找数字"，``@1234`` 会被当成 1234 秒
#: ⇒ **禁错时长、还显示成功**。
_SECONDS_RE = re.compile(r"(\d{1,8})\s*秒?(?=$|[\s@<，,、。；;])")

#: 撤回失败的结果码 → 人话。**每条都要说清"下一步 / 为什么"**。
RECALL_CODE_HINT: dict[str, str] = {
    CODE_PERMISSION_DENIED: (
        "平台拒绝了：**要么机器人不是群管理员**（那就只能撤回它自己发的消息），"
        "要么这条不是它能撤的。把机器人设为群管理员后重试。"
    ),
    "expired": (
        "平台说**已超出撤回时限**（错误码 ``40064004``）。"
        "⚠️ 这个时限不是我们设的、也不再由我们预判 —— 这条是平台自己拒的。"
    ),
    CODE_NOT_SUPPORTED: "当前平台不支持撤回。",
    CODE_NOT_ENABLED: "这个功能没有开通（平台侧未授权）。",
    CODE_RATE_LIMITED: "触发平台频率限制（撤回接口 10 次/秒），稍后重试。",
    CODE_TIMEOUT: "调平台超时了 —— 可能已经撤回、也可能没撤。**请到群里看一眼再决定**。",
}

#: 禁言失败的结果码 → 人话（与撤回共用一部分口径）。
#:
#: ⚠️ ``CODE_FAILED`` 那条是**实测补上的**（2026-10-06 在测试群禁言群主）：
#: 平台对"目标不可禁言"返回的码是 ``failed``（**不是** ``permission_denied``），
#: 详情里带中文原话「目标成员为机器人/群主/管理员，不允许被禁言」。
#: 只看 ``permission_denied`` 会**漏掉最常见的那类失败**（禁错了人）——
#: 用户只看到一句平台原话，不知道该改什么。
MUTE_CODE_HINT: dict[str, str] = {
    CODE_PERMISSION_DENIED: (
        "平台拒绝：**机器人需要是群管理员**，且**只能操作普通成员**"
        "（群主、管理员与机器人自己都禁不了）。"
    ),
    CODE_FAILED: (
        "平台没有进一步说明。常见原因：**目标不是普通成员**"
        "（群主 / 管理员 / 机器人本身禁不了），或机器人没有群管理员权限。"
    ),
    CODE_NOT_SUPPORTED: "当前平台不支持禁言。",
    CODE_NOT_ENABLED: "这个功能没有开通（平台侧未授权）。",
    CODE_RATE_LIMITED: "触发平台频率限制，稍后重试。",
    CODE_TIMEOUT: "调平台超时，**结果未知**（可能已生效）—— 请到客户端确认。",
}


def text_of(ctx: CommandContext) -> str:
    return str(getattr(ctx.envelope, "text", "") or "")


def group_of(ctx: CommandContext) -> str:
    return str(getattr(ctx.envelope, "group_ref", "") or "")


def port_or_reply(ctx: CommandContext) -> tuple[Any, str]:
    """取平台端口；取不到就返回 ``(None, 给用户看的说明)``。

    复用面板那套判据（:func:`features.webui_ops_platform.platform_state`），
    于是"为什么用不了"在**群内与面板上是同一句话**。
    """
    services = getattr(ctx, "services", None) or {}
    state = platform_state(services)
    if not state.get("ready"):
        return None, (
            "⚠️ 现在还用不了："
            + str(state.get("reason") or "平台连接未就绪")
            + "\n"
            + str(state.get("hint") or "")
        ).strip()
    return port_of(services), ""


def parse_seconds(text: str, *command_names: str) -> int | None:
    """从**命令名之后**取第一个"纯秒数"参数。

    ⚠️ 必须走 :func:`core.commands.argument_tokens`（2026-10-06 真机 bug）：
    用户实际发的是 ``<@某人> 群守卫禁言60`` —— **@ 在开头、秒数还和命令名粘在一起**。
    按位置取参数（``text.split()[1:]``）在这两个坑里都会取不到，
    于是命令明明写对了却回"没找到禁言秒数"。

    只认**以数字开头**且后面紧跟边界的 token（见 :data:`_SECONDS_RE` 的说明）：
    @ 的形态（``@1234`` / ``<@1234>``）以 @ 或 < 开头，因此不会被误当成秒数
    （那会禁错时长，且看起来还成功了）。
    """
    for token in argument_tokens(text, *command_names):
        match = _SECONDS_RE.match(token.strip())
        if match:
            return int(match.group(1))
    return None


def human_seconds(seconds: int) -> str:
    """"3661 秒"对人不友好 —— 顺带给一份可读的说法。"""
    if seconds <= 0:
        return "解除禁言"
    if seconds % 86400 == 0:
        return f"{seconds // 86400} 天"
    if seconds % 3600 == 0:
        return f"{seconds // 3600} 小时"
    if seconds % 60 == 0:
        return f"{seconds // 60} 分钟"
    return f"{seconds} 秒"


def targets_or_reply(ctx: CommandContext) -> tuple[tuple[str, ...], str]:
    """解析 @ 的目标成员。没有可操作对象时返回 ``((), 说明)``。

    ⚠️ 复用 ``mention_commands`` 里那份（同 ``mention_exempt`` 的既有做法）：
    「一次 @ 多人 + 上限 + **超出的人要如实播报**」这套逻辑**只该有一份**。
    在这里重写一遍，迟早与那边漂移 —— 而漂移的表现是"静默少处理了几个人"。
    """
    from features.mention_commands import (
        _extract_targets,
        _mention_limit,
        _no_target_hint,
    )

    targets, hint, dropped = _extract_targets(ctx)
    if not targets:
        return (), _no_target_hint(hint, dropped, _mention_limit(ctx))
    return targets, ""


def failure_text(action: Any, hints: dict[str, str]) -> tuple[str, str]:
    """把一次失败动作拆成 ``(一句原始原因, 一段给人看的下一步)``。"""
    code = str(getattr(action, "code", CODE_FAILED))
    detail = str(getattr(action, "detail", "") or code)
    return detail, hints.get(code, "")


async def mark_recalled(
    services: Any, group_ref: str, message_id: str
) -> int:
    """撤回**被平台接受**之后的本地留痕 —— 两条入口共用的**唯一**实现。

    ★ 为什么要共用（本项目已经栽过一次"同一个值两条路径"）：撤回有两处入口 ——
    群命令（``features/recall_commands.py``）与操作台按钮（``features/webui_ops_actions.py``）。
    留痕逻辑若各写一份，迟早漂移，而漂移的表现是**最难查的那种**：
    "从面板撤过的消息，命令那条路还会把它当成候选"（反之亦然）。

    ⚠️ 三处刻意如此：
    * **返回值不参与回执口径** —— 撤回已经成功了，写留痕失败**不该**让用户看到
      "撤回失败"（那是谎报）。失败只进日志（可见，但不误导）。
    * **不许静默吞异常** —— 存储不可用/缺列都在 `store` 里记 warning，这里只降级成 0。
    * **找不到 store 也返回 0**，不抛 —— 命令的回执不该因为留痕而变成报错。
    """
    store = (services or {}).get("store") if hasattr(services, "get") else None
    marker = getattr(store, "mark_recalled", None) if store is not None else None
    if not callable(marker):
        #: 老版本存储 / 端口替身没有这个方法：**如实记一条 warning**，别假装标上了。
        _log.warning(
            "[N-Guard] 撤回留痕不可用（存储未提供 mark_recalled）—— "
            "「按正文反查」可能仍会匹配到已撤回的消息"
        )
        return 0
    try:
        return int(await marker(group_ref=group_ref, message_id=message_id) or 0)
    except Exception as exc:  # noqa: BLE001
        _log.warning("[N-Guard] 撤回留痕异常：%s", type(exc).__name__)
        return 0


__all__ = [
    "MUTE_CODE_HINT",
    "RECALL_CODE_HINT",
    "RECALL_WINDOW_SECONDS",
    "failure_text",
    "group_of",
    "human_seconds",
    "mark_recalled",
    "parse_seconds",
    "port_or_reply",
    "targets_or_reply",
    "text_of",
]
