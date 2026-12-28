"""发言历史 —— 上下文审核的数据底座。

为什么需要它
------------
把一句违规话拆成几条发（「你」「是」「傻」「子」），每一条单独看都没问题，
任何"逐条判定"的方案都抓不到。唯一办法是**看这个人刚才说了什么**。

隐私边界（刻意收紧）
--------------------
历史缓存**不是聊天记录归档**。因此：

* 只存判定所需的四个字段：消息 ID / 昵称 / 文本 / 时间戳；
* 强制**条数上限**与 **TTL**，超出即淘汰；
* 按 ``(平台实例, 群, 发送者)`` 三元组隔离，绝不跨群串味；
* 文本按配置截断（复用 ``advanced.limits_max_text_chars``）。

任何一条放宽，都会让"为了判定"变成"为了留存" —— 那是另一个性质的东西。
"""

from __future__ import annotations

from collections import OrderedDict, deque
from typing import Any, Mapping

from core.log import get_logger
from core.models import HistoryEntry, MessageEnvelope

_log = get_logger()

DEFAULT_MAX_PER_SENDER = 20
DEFAULT_MAX_SENDERS = 2000
DEFAULT_TTL_SECONDS = 1800


class MessageHistory:
    """按发送者隔离的近期发言环形缓冲。实现 :class:`core.ports.HistoryPort`。"""

    def __init__(
        self,
        *,
        enabled: bool = True,
        max_per_sender: int = DEFAULT_MAX_PER_SENDER,
        max_senders: int = DEFAULT_MAX_SENDERS,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        text_len: int = 500,
        clock: Any = None,
    ) -> None:
        self.enabled = bool(enabled)
        self.max_senders = max(1, int(max_senders))
        self._clock = clock
        #: 发送者键 → 该发送者的发言队列（时间升序）
        self._by_sender: OrderedDict[str, deque[HistoryEntry]] = OrderedDict()
        self.configure(max_per_sender=max_per_sender, ttl_seconds=ttl_seconds, text_len=text_len)

    def configure(self, *, max_per_sender: int, ttl_seconds: int, text_len: int) -> None:
        """只在相关限制变化时调整已存在的队列，保留最近的完整记录。"""
        requested_count = max(1, int(max_per_sender))
        max_per_sender = max(getattr(self, "max_per_sender", 1), requested_count)
        text_len = max(0, int(text_len))
        requested_ttl = max(60, int(ttl_seconds))
        self.ttl_seconds = max(getattr(self, "ttl_seconds", 60), requested_ttl)
        if self._by_sender and (max_per_sender != getattr(self, "max_per_sender", 0) or text_len != getattr(self, "text_len", 0)):
            for key, entries in self._by_sender.items():
                self._by_sender[key] = deque(
                    (e for e in entries if not text_len or len(e.text) <= text_len),
                    maxlen=max_per_sender,
                )
        self.max_per_sender = max_per_sender
        self.text_len = text_len

    # -- 写入 ---------------------------------------------------------------

    def remember(
        self,
        envelope: MessageEnvelope,
        *,
        keep_count: int | None = None,
        keep_ttl: int | None = None,
    ) -> None:
        if not self.enabled:
            return
        text = envelope.text or ""
        if self.text_len:
            text = text[: self.text_len]
        if not text.strip():
            # 空文本（纯图片/表情包）没有判定价值，不占历史额度。
            # 将来接入图片审查时，图片另走哈希链，不靠这里。
            return

        entry = HistoryEntry(
            message_id=envelope.message_id,
            sender_name=envelope.sender_name,
            text=text,
            timestamp=float(envelope.timestamp),
        )
        key = self._sender_key(envelope)
        capacity = max(self.max_per_sender, int(keep_count or 0))
        self.max_per_sender = max(self.max_per_sender, capacity)
        bucket = self._by_sender.get(key)
        if bucket is None:
            bucket = deque(maxlen=capacity)
            self._by_sender[key] = bucket
        elif bucket.maxlen != capacity:
            bucket = deque(bucket, maxlen=capacity)
            self._by_sender[key] = bucket
        bucket.append(entry)
        self._by_sender.move_to_end(key)
        # 淘汰以**本条消息的时间戳**为参考，而不是墙上时钟。
        # 用墙上时钟会把"事件时间戳与本地时钟有偏差"变成"刚写进去就被判过期"。
        ttl = max(self.ttl_seconds, int(keep_ttl or 0))
        self.ttl_seconds = ttl
        self._evict_senders(entry.timestamp, ttl_seconds=ttl)

    # -- 读取 ---------------------------------------------------------------

    def recent(
        self,
        *,
        platform_id: str,
        group_ref: str,
        sender_ref: str,
        limit: int,
        window_seconds: int,
        before: float | None = None,
    ) -> tuple[HistoryEntry, ...]:
        if not self.enabled:
            return ()
        key = f"{platform_id}|{group_ref}|{sender_ref}"
        bucket = self._by_sender.get(key)
        if not bucket:
            return ()

        # 窗口的参考时间**必须**来自消息时间轴，而不是墙上时钟。
        # 优先用 `before`（当前消息的时间戳）；没给就用最新一条消息的时间。
        #
        # 用墙上时钟会把"事件时间戳与本地时钟有偏差"变成窗口失效 ——
        # 表现为"上下文审核时好时坏"，而且完全查不出来。
        if before is not None:
            reference = float(before)
        else:
            reference = float(bucket[-1].timestamp)
        cutoff = reference - max(1, int(window_seconds))
        limit = max(1, int(limit))

        selected = [
            entry
            for entry in bucket
            if entry.timestamp >= cutoff
            and (before is None or entry.timestamp < float(before))
        ]
        # 取**最近** limit 条，但保持时间升序（模型读起来才连贯）
        return tuple(selected[-limit:])

    # -- 维护 ---------------------------------------------------------------

    def clear(self, group_ref: str = "") -> int:
        if not group_ref:
            removed = sum(len(b) for b in self._by_sender.values())
            self._by_sender.clear()
            return removed
        suffix = f"|{group_ref}|"
        removed = 0
        for key in list(self._by_sender):
            if suffix in key:
                removed += len(self._by_sender.pop(key))
        return removed

    def stats(self) -> Mapping[str, Any]:
        return {
            "enabled": self.enabled,
            "senders": len(self._by_sender),
            "entries": sum(len(b) for b in self._by_sender.values()),
            "max_per_sender": self.max_per_sender,
            "max_senders": self.max_senders,
            "ttl_seconds": self.ttl_seconds,
        }

    # -- 内部 ---------------------------------------------------------------

    @staticmethod
    def _sender_key(envelope: MessageEnvelope) -> str:
        return f"{envelope.platform_id}|{envelope.group_ref}|{envelope.sender_ref}"

    def _evict_senders(self, reference: float, *, ttl_seconds: int | None = None) -> None:
        """按 TTL 淘汰过期发送者。``reference`` 是"现在"（以消息时间为准）。"""
        cutoff = float(reference) - (self.ttl_seconds if ttl_seconds is None else max(60, int(ttl_seconds)))
        for key in list(self._by_sender):
            bucket = self._by_sender[key]
            while bucket and bucket[0].timestamp < cutoff:
                bucket.popleft()
            if not bucket:
                self._by_sender.pop(key, None)
        while len(self._by_sender) > self.max_senders:
            self._by_sender.popitem(last=False)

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
