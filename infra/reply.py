"""把命令回复发回群里 —— **每一步都留痕**。

为什么单独一支
--------------
这段逻辑本来长在 ``main.py`` 的 ``_send_reply`` 里。两件事逼着它搬出来：

1. ``main.py`` 已贴着 360 行预算，只剩 2 行空间，而这里要补的正是
   **留痕**（见下）；按项目纪律「逻辑膨胀要拆分，不抬预算」，拆文件而不是抬预算；
2. 它是**平台写操作**的封装（与 ``infra/`` 其它模块同一性质），本来就该在这一层。

为什么每一处都要留痕（**这是真机踩出来的**）
------------------------------------------
命令回复有**三条路径会静默**，而它们的现象完全一样 —— 群里什么都没发生：

| 情况 | 以前的处理 | 用户看到 |
| :--- | :--- | :--- |
| 平台端口取不到（``port is None``） | 只累加一个计数，无日志 | 命令没反应 |
| 回复文本为空 | 与上面共用一条路径 | 命令没反应 |
| 发送成功 | **什么痕迹都没有** | 群里应该有回复 |

前两条让"命令为什么没回复"完全查不出来；第三条则让人无法确认
"到底发出去了没有"。所以这里改成：**成功也记一条 INFO**，
失败与降级各记一条 WARNING，并把结果码**返回给调用方**去计数。

返回值
------
一个**结果码字符串**（``ok`` / ``no_platform`` / ``empty`` / ``failed`` /
``rejected:<码>``），由调用方决定怎么计数 —— 这样本模块不依赖主干。
"""

from __future__ import annotations

from typing import Any, Callable

from core.log import get_logger

_log = get_logger()


async def send_command_reply(
    port: Any,
    raw: Any,
    text: str,
    *,
    on_note: Callable[[str], None] | None = None,
) -> str:
    """把命令回复发回群里，返回结果码。**永不抛异常**。

    刻意走**被动回复**（带 ``msg_id``）：QQ 开放平台对主动发送有限制，
    被动回复是唯一稳定的路径。

    Args:
        port: 平台端口（``QQOfficialPlatform``）。取不到时如实降级并留痕。
        raw: 原始入站消息（取 ``group_ref`` / ``message_id``）。
        text: 回复文本。为空时不发送 —— 但**要留痕**。
        on_note: 可选的结果码回调（调用方用来计数）。
    """
    def note(code: str) -> str:
        if callable(on_note):
            try:
                on_note(code)
            except Exception as exc:
                # 计数回调坏了不能影响发送；但**必须留痕** —— 静默吞掉会让
                # 「计数悄悄少了一条」，而"计数不对"本身是最难查的一类问题。
                _log.warning("[N-Guard] 回复结果计数回调失败：%s", type(exc).__name__)
        return code

    if port is None:
        # 这条以前是静默的：端口取不到（例如平台实例刚加载、或事件里没有 bot），
        # 于是"命令执行成功了但发不出去"完全看不出来。
        _log.warning(
            "[N-Guard] 命令回复发不出去：平台端口不可用（port=None）—— "
            "命令已执行，但群里不会有任何回复。"
        )
        return note("no_platform")
    if not text:
        _log.warning(
            "[N-Guard] 命令回复为空 —— 命令执行了却没有可发的内容，群里不会有反应。"
        )
        return note("empty")

    group_ref = getattr(raw, "group_ref", "") or ""
    message_id = getattr(raw, "message_id", "") or ""
    if not group_ref:
        _log.warning("[N-Guard] 命令回复发不出去：拿不到群标识（group_ref 为空）。")
        return note("no_group")

    try:
        result = await port.send_group_passive(group_ref, text, message_id)
    except Exception as exc:
        _log.warning("[N-Guard] 命令回复失败：%s", type(exc).__name__)
        return note("failed")

    if not getattr(result, "ok", False):
        # 回复未被平台接受必须报出来：群里看不到回复时，
        # 使用者只会说"机器人没反应"，而我们要能立刻指出这是平台拒绝。
        code = str(getattr(result, "code", "") or "failed")
        _log.warning("[N-Guard] 命令回复未被平台接受：%s", code)
        return note(f"rejected:{code}")

    # **成功也留痕**：否则"到底发出去了没有"只能靠猜。
    # 只记长度不记内容 —— 日志不沾用户聊天内容。
    _log.info("[N-Guard] 命令回复已发出（%d 字）。", len(text))
    return note("ok")


__all__ = ["send_command_reply"]
