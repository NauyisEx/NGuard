"""命令打错时的提示（2026-10-11 用户要求）。

## 用户原话

> 「如果一个人不小心打错了命令，导致无法识别的话，现在这种是不是就完全没有办法给出提示了？」
> → 确认后用户选了：「**给管理员提示，并列出可用命令**（普通成员保持沉默）」

## 为什么单独一个模块（而不是塞进 main.py）

项目纪律：``main.py`` 只做"落地"（把流水线产出的"要回复什么"发出去），
**任何"往 main.py 里加一个 if"的冲动都要先问：这是分发器还是阶段？**
这里的判断既不是分发（不改变消息去向，消息照常送审）
也不是审核阶段（与内容判定无关）⇒ 抽成纯函数 + 一个限流小对象，可离线单测。

## ★ 三条硬约束

1. **绝不能走命令通道**：若把它做成"未识别命令"返回一个命令对象，
   流水线就会 ``plan=COMMAND`` ⇒ **又跳过审查** ⇒ 等于把 v0.59.0 刚堵上的绕过通道
   重新打开（``群守卫 任意垃圾内容`` 又能不送审）。所以提示必须发生在**审查路径之后**。
2. **只给管理员 / 超级管理员**（用户要求普通成员保持沉默 —— 也别教人怎么试探）。
   普通成员那条路是"不响应 + 可选撤回"，由 ``core.dispatch.CommandGate`` 直接给出。
3. **必须节流**：管理员也会连打错几次，每次都回一屏清单 = 刷屏。
   按（群 + 人）TTL 限流，且表**有容量上界**（否则长跑会无界增长）。

“像不像命令”的判据在 :func:`core.commands.looks_like_command`（核心层），
本模块只负责"给谁提示、提示什么、多久提示一次"——**判据只有一份**。
"""

from __future__ import annotations

import time
from typing import Any

from core.commands import (  # noqa: F401 (再导出，便于调用方一处取)
    common_command_prefix,
    is_admin,
    looks_like_command,
)

#: 提示之间的最短间隔（秒）—— 同一个人在同一个群里这么久内最多被提示一次。
THROTTLE_SECONDS = 120.0

#: 节流表的容量上界。超了就清掉最旧的一批。
_MAX_TRACKED = 512

#: 哪些去向才给提示。
#:
#: * ``review`` / ``observe``：走审核通道（正常路径）⇒ 该提示；
#: * ``ignore``：免审成员 / 缓存命中 ⇒ 也提示（管理员开着免审时更需要这句，
#:   否则他永远不知道自己打错了）；
#: * ``disabled``（插件关了）与 ``unauthorized_command``（已按策略处理）⇒ **不提示**。
HINT_PLANS = frozenset({"review", "observe", "ignore"})


class HintThrottle:
    """按（群 + 人）限流的小表。**有容量上界**（避免长跑无界增长）。"""

    def __init__(self, seconds: float = THROTTLE_SECONDS, max_tracked: int = _MAX_TRACKED):
        self._seconds = float(seconds)
        self._max = int(max_tracked)
        self._seen: dict[tuple[str, str], float] = {}

    def allow(self, group_ref: str, sender_ref: str, now: float | None = None) -> bool:
        """是否允许**这一次**提示；允许则记账。"""
        moment = time.time() if now is None else float(now)
        key = (str(group_ref or ""), str(sender_ref or ""))
        last = self._seen.get(key)
        if last is not None and moment - last < self._seconds:
            return False
        self._seen[key] = moment
        if len(self._seen) > self._max:
            for old_key, _ in sorted(
                self._seen.items(), key=lambda kv: kv[1]
            )[: self._max // 4]:
                self._seen.pop(old_key, None)
        return True

    def reset(self) -> None:
        self._seen.clear()


def decide_hint(
    *,
    envelope: Any,
    plan: str,
    registry: Any,
    catalog: Any,
    settings: Any,
    throttle: "HintThrottle",
) -> str:
    """**决定要不要提示、提示什么** —— 纯函数，可离线单测。

    ★ 为什么把它从 ``main.py`` 抽出来：``main.py`` 依赖 AstrBot，**离线导入不了**
    （全树导入冒烟里它是被跳过的）⇒ 写在里面的逻辑**没法测**，只能靠人读。
    ⇒ 决策逻辑放这里（纯函数），``main.py`` 只留"取依赖 + 发出去"两行。

    返回空串 = 不提示；每一种"不提示"都有明确理由（逐条写在下面）。
    """
    if envelope is None or registry is None:
        return ""
    if str(plan or "") not in HINT_PLANS:
        # 插件关了 / 已按"无权限命令"处理 ⇒ 不提示。
        return ""
    text = str(getattr(envelope, "text", "") or "")
    if registry.match(text) is not None:
        return ""                       # 命中了命令 ⇒ 走命令通道，不在这里
    if not looks_like_command(text, registry):
        return ""                       # 不像在发命令 ⇒ 别打扰
    if not is_admin(envelope, settings):
        return ""                       # 普通成员沉默（用户明确要求）
    if not throttle.allow(
        getattr(envelope, "group_ref", ""), getattr(envelope, "sender_ref", "")
    ):
        return ""                       # 节流：同人同群 N 秒内只提示一次
    return build_hint(catalog, prefix=common_command_prefix(registry))


def build_hint(catalog: Any, *, prefix: str) -> str:
    """提示正文：说明没识别到命令，并列出可选命令。

    清单**从活注册表生成**（与面板「群内命令」页同源），不另抄一份 ——
    抄一份必然与命令清单漂移。
    """
    from features.command_catalog import render_command_list

    head = (
        f"没识别到命令（以「{prefix}」开头的命令里没有匹配的）。\n"
        "⚠️ 命令名后面要跟**参数**：@某人 或 数字；直接接一整句话不会被当成命令。"
    )
    if catalog is None:
        return head + "\n（暂时读不到命令清单，请检查插件日志）"
    try:
        rows = list(catalog.describe() or [])
    except Exception:
        rows = []
    if not rows:
        return head + "\n（暂时读不到命令清单，请检查插件日志）"
    return head + "\n\n" + render_command_list(catalog)
