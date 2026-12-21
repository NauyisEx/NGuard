"""出站消息登记 —— 把**机器人自己发的**消息落盘，使「引用撤回」对它也能用。

用户 2026-10-06 报：

> 「机器人没有落盘自己的消息，导致没法撤回自己的消息，这个也改。」

### 为什么必须落盘自己发的

「引用撤回」的链路是：**引用里的 ``REFIDX_…`` → 本地反查 → 那条的 ``message_id`` → 撤回**。
（``REFIDX_…`` 与 ``ROBOT1.0_…`` 是平台里两种不同的标识，不通用。）

而机器人**自己发的**消息**不会**作为事件回推（平台行为）——
它不进 ``raw_messages``，反查就查不到，用户想撤回自己机器人的一条警告/回复时
只会得到"我没有记录"。

⇒ **发出去的那一刻**就把 ``message_id`` 与 ``ref_idx`` 记下来
（两者都在发消息响应里，``_call_capture`` 已解析，见 ``trace``）。

### 为什么是"登记回调"而不是在各个发送点加代码

机器人发消息有**四处**（警告 / 命令回复 / 面板主动发送 / 面板被动发送）。
逐处加一行"记得落盘"，迟早漏一处 —— 而漏掉的表现是
"这条消息我撤不了"，用户完全看不出为什么。
所以挂在适配器的 ``_send``（**唯一收口**）上，宿主在这里决定怎么记。

### 为什么不能 await

``_send`` 在**消息处理的热路径**上（违规警告、命令回复）。落盘要几百微秒到毫秒，
``await`` 它等于给每次发送加一次磁盘往返。所以这里
``create_task`` 立刻返回，并保留强引用（否则可能被 GC，任务静默消失）——
与 ``infra.llm_chain._dispatch_notice`` 同一套做法。
"""

from __future__ import annotations

import asyncio
from typing import Any, Callable, Mapping

from core import keys
from core.log import get_logger
from infra.storage_raw import DEFAULT_MAX_ROWS

_log = get_logger()

#: 防止 fire-and-forget 任务被 GC 掉。
_pending: set[Any] = set()


def _configured_max_rows(settings: Any) -> int:
    """出站登记也必须用**用户配置的原始记录上限**。

    ⚠️ 2026-11-03 真机事故：出站路径曾直接使用 `add_outbound_message()` 的
    默认参数 20000，导致用户把「原始记录总条数上限」设为 2,000,000 后，
    机器人每发一条消息仍会按 20,000 裁剪一次；今天 14:41 一条出站消息
    触发了 16,386 条原始记录被删。默认值只能作为「拿不到配置」的兜底。
    """
    if settings is None:
        return DEFAULT_MAX_ROWS
    try:
        return int(
            settings.get_int(
                keys.ADV_RAW_MAX_ROWS, DEFAULT_MAX_ROWS, minimum=100
            )
        )
    except Exception:
        return DEFAULT_MAX_ROWS



def build_outbound_sink(services: Mapping[str, Any]) -> Callable[..., None] | None:
    """按装配好的服务造一个出站登记回调；缺存储时返回 ``None``。

    返回 ``None`` 是**刻意的**：拿不到存储时宁可"不记"，
    也不要在发送成功后抛异常（那会让一次成功的发送看起来失败）。
    """
    store = services.get("store")
    if store is None:
        return None
    settings = services.get("settings")
    lifecycle = services.get("lifecycle")
    begin_child = getattr(lifecycle, "begin_child_request", None)
    end_child = getattr(lifecycle, "end_external_request", None)
    adder = getattr(store, "add_outbound_message", None)
    if not callable(adder):
        # 老存储没有这个方法 —— 如实记一条，不静默（否则"为什么撤不了"无从查起）
        _log.warning(
            "[N-Guard] 当前存储不支持出站消息登记（add_outbound_message 缺失）——"
            "机器人自己发的消息将无法被「引用撤回」。"
        )
        return None

    def sink(
        group_ref: str,
        text: str,
        message_id: str,
        quote_ref: str,
        *,
        platform_id: str,
        platform: str,
    ) -> None:
        """将发送端口提供的适配器类型和实例 ID 一并交给后台归档。"""
        if not group_ref or not message_id:
            # 没有群或没有消息 ID ⇒ 记下来也没法撤回，不浪费一次写盘。
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 没有事件循环（同步调用场景）—— 只记日志，不抛。
            _log.warning("[N-Guard] 出站消息未登记（无事件循环）：%s", group_ref[:8])
            return
        tracked = callable(begin_child) and callable(end_child)
        if tracked and not begin_child():
            _log.debug("[N-Guard] 插件正在卸载，跳过一条迟到的出站归档写入。")
            return
        try:
            task = loop.create_task(
                _persist(
                    adder,
                    group_ref=group_ref,
                    text=text,
                    message_id=message_id,
                    quote_ref=quote_ref,
                    platform_id=platform_id,
                    platform=platform,
                    #: 每次发送时读当前配置（不在装配时缓存）—— 改上限后无需重启。
                    max_rows=_configured_max_rows(settings),
                )
            )
        except Exception:
            if tracked:
                end_child()
            raise
        _pending.add(task)
        task.add_done_callback(_pending.discard)
        if tracked:
            task.add_done_callback(lambda _task: end_child())

    return sink


async def _persist(
    adder: Callable[..., Any],
    *,
    group_ref: str,
    text: str,
    message_id: str,
    quote_ref: str,
    platform_id: str,
    platform: str,
    max_rows: int,
) -> None:
    """真正落盘。**任何失败只记日志**（登记失败不该影响已完成的发送）。"""
    try:
        result = await adder(
            group_ref=group_ref,
            text=text,
            message_id=message_id,
            quote_ref=quote_ref,
            platform=platform,
            platform_id=platform_id,
            max_rows=max_rows,
        )
    except Exception as exc:
        _log.warning("[N-Guard] 出站消息落盘失败：%s", type(exc).__name__)
        return
    if not bool((result or {}).get("stored")):
        # 落盘没成功（存储未就绪 / 上限为 0 / 序列化失败）—— 留痕，
        # 否则"引用撤回查不到"会被当成命令的问题来查。
        _log.warning(
            "[N-Guard] 出站消息未落盘（原因=%s）：群 %s —— 它之后无法被「引用撤回」",
            (result or {}).get("reason", "unknown"),
            group_ref[:8],
        )


__all__ = ["build_outbound_sink"]
