"""事件级去重 —— 防平台**重复推送同一条消息**。

与「复读去重」是两件事，必须都有
--------------------------------

| | 复读去重（`RepeatDedup`） | 事件去重（本模块） |
| :--- | :--- | :--- |
| 依据 | **内容指纹** | **平台消息 ID**（`msg_id`） |
| 防的是 | 同一句话被刷 N 遍（省钱） | 同一条消息被平台推两次（正确性） |
| 位置 | 分发链 `CacheGate` | 分发链 `EventDedupGate` |

为什么必须有
------------
QQ 开放平台官方文档明确写着：

> 「为确保消息可达，**相同 `msg_id` 可能重复推送**，开发者需结合 `msg_seq`
> （或 `message_scene.ext` 中的 `msg_idx`）做去重。」

没有它会出现三个后果，而且**都不报错**：

1. 违规计数 +2 → **禁言提前升档，用户被冤枉**；
2. 管理员收到重复告警邮件；
3. 重复撤回（第二次必然失败，还会多记一条失败）。

第 1 条最严重：它会让"累计三次才禁言"变成"实际两次就禁言"，
而且没有任何日志能解释为什么。
"""

from __future__ import annotations

from collections import OrderedDict
from typing import Any, Mapping

from core.log import get_logger

#: ⚠️ 2026-10-13 补：本模块在"注入时钟读取失败 ⇒ 退回墙上时钟"的兜底分支里
#: 用了 ``_log.debug`` 留痕，**但从来没有定义过 ``_log``** ⇒ 那条兜底一执行就
#: ``NameError``，把"必须留痕"变成了"连兜底都炸"；而它外面还套着一层
#: ``except Exception``，所以这个错误**不会以异常形式暴露**，只会让留痕消失。
#: 由新增的静态检查 I（未绑定名）抓到。
_log = get_logger()

DEFAULT_TTL_SECONDS = 600
DEFAULT_MAX_ENTRIES = 5000


class EventDedup:
    """按 ``(平台实例, 消息 ID)`` 去重，带 TTL 与容量上限。

    刻意用**短 TTL + 容量上限**：这是"防重复推送"而不是"长期记忆"，
    无限增长会把内存吃光。
    """

    def __init__(
        self,
        *,
        enabled: bool = True,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        clock: Any = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.max_entries = max(1, int(max_entries))
        self._clock = clock
        self._seen: OrderedDict[str, float] = OrderedDict()
        self._duplicates = 0

    def seen(self, platform_id: str, message_id: str) -> bool:
        """判断该事件是否为**重复推送**。

        Returns:
            ``True`` = 之前见过（应跳过）；``False`` = 第一次见（应处理）。
        """
        if not self.enabled:
            return False
        key = self._key(platform_id, message_id)
        if key is None:
            # 没有消息 ID 就无法去重 —— 放行而不是误拦。
            # 平台理论上一定给 id；拿不到时宁可多审一次，也不能漏审。
            return False

        now = self._now()
        self._evict(now)

        previous = self._seen.get(key)
        if previous is not None and (now - previous) <= self.ttl_seconds:
            # 刷新位置，让热点消息不会被 LRU 提前淘汰
            self._seen.move_to_end(key)
            self._duplicates += 1
            return True

        self._seen[key] = now
        self._seen.move_to_end(key)
        while len(self._seen) > self.max_entries:
            self._seen.popitem(last=False)
        return False

    def stats(self) -> Mapping[str, Any]:
        return {
            "enabled": self.enabled,
            "entries": len(self._seen),
            "ttl_seconds": self.ttl_seconds,
            "max_entries": self.max_entries,
            "duplicates": self._duplicates,
        }

    def clear(self) -> int:
        removed = len(self._seen)
        self._seen.clear()
        return removed

    # -- 内部 ---------------------------------------------------------------

    @staticmethod
    def _key(platform_id: Any, message_id: Any) -> str | None:
        if not isinstance(message_id, str) or not message_id:
            return None
        if not isinstance(platform_id, str) or not platform_id:
            # 实例未知时退化为"全局同 ID 去重"，仍然好过不去重
            platform_id = "*"
        return f"{platform_id}|{message_id}"

    def _evict(self, now: float) -> None:
        while self._seen:
            key, ts = next(iter(self._seen.items()))
            if (now - ts) <= self.ttl_seconds:
                break
            self._seen.pop(key, None)

    def _now(self) -> float:
        if self._clock is not None:
            try:
                return float(self._clock.now())
            except Exception as exc:
                # 时钟坏了就退回墙上时钟 —— 但**必须留痕**。
                # 静默退回会让"时间轴不一致"重新变成一个查不出来的问题
                # （本项目已经因此踩过一次：历史记录刚写进去就被判过期）。
                _log.debug("[N-Guard] 注入时钟读取失败，退回墙上时钟：%s", type(exc).__name__)
        import time

        return time.time()
