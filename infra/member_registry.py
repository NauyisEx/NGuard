"""群成员名录的**内存聚合**与**批量刷盘**。

为什么要有这一层（而不是每条消息直接写库）
------------------------------------------
群聊消息频率不低，而每条消息做一次 ``UPSERT + commit``（还要 ``to_thread``）
是纯浪费：**名录不需要秒级精确** —— 它的用途是"让我在面板上挑人设免审"，
面板查询前强制刷一次盘就足够新了。

所以：**内存里合并、按阈值或间隔批量落盘**。代价是"进程被强杀时最多丢最近
一小批" —— 对这个用途完全可接受（丢的是"某人最近说过话"这种可再生的信息）。

⚠️ 但**不能用它当"精确计数"的来源**：``messages`` 累加值在刷盘前只存在于内存。
面板要显示计数时先 ``flush()``（本模块的查询方法都会先刷）。

三条纪律
--------
1. **记账永不抛异常**（适配器与主干都会调它，抛一次就是"消息收不到"）；
2. **刷盘失败不丢数据**：失败的批次**留在待刷里**，下次重试 ——
   静默丢掉会让"我明明看到他在群里说话，名录里却没有"变成查不出来的问题；
3. **同一成员在待刷里只留一条**（合并增量），不是排一个队列 ——
   热群同一个人刷屏时，队列会膨胀，而合并只占一条。
"""

from __future__ import annotations

import asyncio
import time
import math
from typing import Any, Mapping, Sequence

from core.log import get_logger
from adapters.platform_ids import QQ_OFFICIAL_PLATFORMS
from core.models import (
    PROFILE_SOURCE_GROUP_MESSAGE,
    PROFILE_SOURCE_QQ_GROUP_MESSAGE,
    ROLE_SOURCE_GROUP_MESSAGE,
    ROLE_SOURCE_QQ_GROUP_MESSAGE,
)
from core.sanitize import (
    sanitize_avatar_url, sanitize_member_ref, sanitize_member_role_filter, sanitize_text,
)

_log = get_logger()

#: 待刷条数达到它就刷一次。取 50：热群里几十条消息就会触发，
#: 从而把"最坏情况下丢多少"限制在一次刷盘的量级。
DEFAULT_FLUSH_AFTER = 50

#: 距上次刷盘超过它就刷一次（秒）。防止"很久没消息、待刷一直挂着"。
DEFAULT_FLUSH_INTERVAL = 30.0

#: 待刷上限（**拒绝服务防线**）。刷盘连续失败时会一直堆，
#: 不限的话内存会涨上去 —— 到上限就丢掉最旧的待刷项并**记日志**。
MAX_PENDING = 5000


def _finite_parameter(value: Any, default: float) -> float:
    """Parse bounded primitive configuration values without object coercion."""
    if type(value) not in {int, float, str} or (type(value) is str and len(value) > 64):
        return default
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    return number if math.isfinite(number) else default


class MemberRegistry:
    """包一层存储，提供"记账进内存、批量落盘"。

    存储不可用时**静默降级为纯内存**（记账照常，不报错）——
    名录是**附加价值**，让它挡住消息处理是不可接受的。
    但不写库这件事会在 ``stats()`` 里如实反映（``degraded=True``），
    启动自检也会说 —— 不允许"以为在记，其实没记"。
    """

    def __init__(
        self,
        store: Any = None,
        *,
        flush_after: int = DEFAULT_FLUSH_AFTER,
        flush_interval: float = DEFAULT_FLUSH_INTERVAL,
        enabled: bool = True,
        clock: Any = None,
    ) -> None:
        self._store = store
        threshold = int(_finite_parameter(flush_after, DEFAULT_FLUSH_AFTER))
        self._flush_after = max(1, min(MAX_PENDING, threshold))
        self._flush_interval = max(1.0, _finite_parameter(flush_interval, DEFAULT_FLUSH_INTERVAL))
        self._enabled = bool(enabled)
        self._clock = clock
        #: ``(platform_id, group_ref, sender_ref) → 待刷记录``
        self._pending: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._last_flush = self._now()
        self._last_flush_tick = time.monotonic()
        self._written = 0
        self._dropped = 0
        self._flush_lock = asyncio.Lock()

    def _now(self) -> float:
        previous = getattr(self, "_last_now", 0.0)
        wall = time.time()
        wall = wall if math.isfinite(wall) and wall > 0 else previous
        value = wall
        if self._clock is not None:
            try:
                candidate = self._clock.now()
                if (
                    type(candidate) in {int, float}
                    and math.isfinite(candidate)
                    and 0 < candidate <= wall + 300
                ):
                    value = float(candidate)
            except Exception:
                pass
        # A backward wall-clock adjustment must not attach older timestamps to
        # newly observed values. A previous far-future clock is discarded.
        if previous <= wall + 300:
            value = max(previous, value)
        self._last_now = value
        return value

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def degraded(self) -> bool:
        """存储不可用（记账只在内存里，重启即丢）。"""
        return not bool(self._store is not None and getattr(self._store, "ready", False))

    def set_enabled(self, value: bool) -> None:
        self._enabled = bool(value)

    # ------------------------------------------------------------------
    # 记账
    # ------------------------------------------------------------------

    def note(self, envelope: Any) -> bool:
        """记下"这个人在这个群出现过"。**永不抛异常**。返回是否记了。

        取 ``sender_ref`` 为空时**不记**：那构不成"某个人"，
        记下来会污染名录（一条没有标识的空记录）。
        """
        if not self._enabled:
            return False
        try:
            platform = sanitize_member_ref(getattr(envelope, "platform", None))
            platform_id = sanitize_member_ref(getattr(envelope, "platform_id", None))
            group_ref = sanitize_member_ref(getattr(envelope, "group_ref", None))
            sender_ref = sanitize_member_ref(getattr(envelope, "sender_ref", None))
            if not platform or not platform_id or not group_ref or not sender_ref:
                # 私聊 / 没有标识的事件：不是"群成员"，不记（不是失败）
                return False
            observed_at = self._now()
            try:
                timestamp = getattr(envelope, "timestamp", 0.0)
                if type(timestamp) not in {int, float} and not (
                    isinstance(timestamp, str) and len(timestamp) <= 64
                ):
                    timestamp = 0.0
                ts = float(timestamp or 0.0)
            except (TypeError, ValueError, OverflowError):
                ts = 0.0
            if not math.isfinite(ts) or ts <= 0 or ts > observed_at + 300:
                ts = observed_at
            key = (platform_id, group_ref, sender_ref)
            item = self._pending.get(key)
            if item is None:
                if len(self._pending) >= MAX_PENDING:
                    # 到上限：丢掉**最旧**的一条并留痕。
                    # 为什么不拒绝新的：新的更可能是"正在活跃的人"，
                    # 而最旧的往往已经快刷出去了 —— 丢新的会让名录看起来"卡住"。
                    oldest = next(iter(self._pending))
                    self._pending.pop(oldest, None)
                    self._dropped += 1
                    if self._dropped == 1 or self._dropped % 500 == 0:
                        _log.warning(
                            "[N-Guard] 群成员名录待刷已到上限，已丢弃 %d 条最旧记录"
                            "（刷盘可能持续失败，请检查日志）",
                            self._dropped,
                        )
                item = {
                    "platform_id": platform_id,
                    "group_ref": group_ref,
                    "sender_ref": sender_ref,
                    "sender_name": "",
                    "member_nickname": "",
                    "sender_avatar": "",
                    "profile_observed_at": 0.0,
                    "profile_source": "",
                    "profile_message_at": 0.0,
                    "last_role": "",
                    "role_observed_at": 0.0,
                    "role_source": "",
                    "role_message_at": 0.0,
                    "first_seen": ts,
                    "last_seen": ts,
                    "messages": 0,
                }
                self._pending[key] = item
            else:
                # 合并：时间取 MIN/MAX（乱序消息不能让时间轴倒退），计数累加
                if ts:
                    item["first_seen"] = min(item["first_seen"] or ts, ts)
                    item["last_seen"] = max(item["last_seen"] or ts, ts)
            item["messages"] = int(item["messages"]) + 1
            fallback_name = sanitize_text(
                getattr(envelope, "sender_name", None), max_len=64
            )
            member_nickname = sanitize_text(
                getattr(envelope, "member_nickname", None), max_len=64
            )
            display_name = member_nickname or fallback_name
            avatar = sanitize_avatar_url(getattr(envelope, "sender_avatar", None))
            if (display_name or avatar) and ts >= item["profile_message_at"]:
                if display_name:
                    item["sender_name"] = display_name
                if member_nickname:
                    item["member_nickname"] = member_nickname
                if avatar:
                    item["sender_avatar"] = avatar
                item["profile_observed_at"] = observed_at
                item["profile_message_at"] = ts
                if platform in QQ_OFFICIAL_PLATFORMS and (member_nickname or avatar):
                    item["profile_source"] = PROFILE_SOURCE_QQ_GROUP_MESSAGE
                else:
                    item["profile_source"] = PROFILE_SOURCE_GROUP_MESSAGE
            raw_role = getattr(envelope, "role", None)
            role_value = getattr(raw_role, "value", raw_role)
            role = role_value if isinstance(role_value, str) else ""
            role = role.casefold() if len(role) <= 16 else ""
            source = getattr(envelope, "role_source", "")
            source = source if isinstance(source, str) else ""
            has_observed_role = (
                platform not in QQ_OFFICIAL_PLATFORMS
                or source == ROLE_SOURCE_QQ_GROUP_MESSAGE
            )
            if (
                role in {"member", "admin", "owner"}
                and has_observed_role
                and ts >= item["role_message_at"]
            ):
                item["last_role"] = role
                item["role_observed_at"] = observed_at
                item["role_message_at"] = ts
                item["role_source"] = (
                    source
                    if isinstance(source, str) and source in {
                        ROLE_SOURCE_QQ_GROUP_MESSAGE,
                        ROLE_SOURCE_GROUP_MESSAGE,
                    }
                    else ROLE_SOURCE_GROUP_MESSAGE
                )
            return True
        except Exception as exc:
            # 记账失败不能影响消息处理 —— 但必须留痕（禁止静默）
            _log.warning("[N-Guard] 群成员记账失败：%s", type(exc).__name__)
            return False

    # ------------------------------------------------------------------
    # 刷盘
    # ------------------------------------------------------------------

    def should_flush(self) -> bool:
        if not self._pending:
            return False
        if len(self._pending) >= self._flush_after:
            return True
        return (time.monotonic() - self._last_flush_tick) >= self._flush_interval

    async def flush(self, *, force: bool = False) -> int:
        """把待刷记录写库。返回**实际写入条数**。

        ``force=True`` 时忽略阈值与间隔（面板查询前、关闭时用）。

        失败时**保留待刷**（下次重试）—— 静默丢弃会让名录出现"查不出来的空洞"。
        """
        async with self._flush_lock:
            operation = asyncio.create_task(self._flush_batch(force=force))
            try:
                return await asyncio.shield(operation)
            except asyncio.CancelledError:
                # SQLite's worker can still commit after its caller is
                # cancelled. Finish acknowledgement before releasing the lock.
                while not operation.done():
                    try:
                        await asyncio.shield(operation)
                    except asyncio.CancelledError:
                        continue
                raise

    async def _flush_batch(self, *, force: bool) -> int:
        if self.degraded or not self._pending:
            # 存储不可用时**不清空**待刷：它还有机会在存储恢复后写出去。
            # （内存有限，到 MAX_PENDING 时 note() 会自己丢最旧的并留痕。）
            return 0
        if not force and not self.should_flush():
            return 0
        entries = [(key, item, dict(item)) for key, item in self._pending.items()]
        batch = [snapshot for _key, _item, snapshot in entries]
        try:
            written = await self._store.upsert_group_members(batch)
        except Exception as exc:
            _log.warning("[N-Guard] 群成员名录刷盘异常（保留待刷）：%s", type(exc).__name__)
            return 0
        if written != len(batch):
            # 存储说自己没写进去（不是异常）—— 同样保留待刷，不假装成功
            return 0
        # note() can run while SQLite writes in its worker thread. Only remove
        # the submitted message increments, keeping arrivals during the await.
        for key, original, snapshot in entries:
            current = self._pending.get(key)
            if current is not original:
                continue
            remaining = int(current["messages"]) - int(snapshot["messages"])
            if remaining > 0:
                current["messages"] = remaining
            else:
                self._pending.pop(key, None)
        self._last_flush = self._now()
        self._last_flush_tick = time.monotonic()
        self._written += written
        return written

    async def note_and_flush(self, envelope: Any) -> bool:
        """记账 + （必要时）刷盘。主干只调这一个。

        返回记账是否成功；刷盘失败**不影响**返回值 ——
        它们对调用方是两件事："我记下了"与"我落盘了"。
        """
        noted = self.note(envelope)
        if noted and self.should_flush():
            try:
                await self.flush()
            except Exception as exc:
                _log.warning("[N-Guard] 群成员名录刷盘失败（保留待刷）：%s",
                             type(exc).__name__)
        return noted

    # ------------------------------------------------------------------
    # 查询（先刷盘，保证面板看到的是最新的）
    # ------------------------------------------------------------------

    async def members(
        self, *, group_ref: str = "", limit: int = 100, offset: int = 0,
        query: str = "", role: str = "",
        refs: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        wanted = sanitize_member_role_filter(role)
        if wanted is None:
            return []
        await self.flush(force=True)
        if self._store is None:
            return []
        return await self._store.list_group_members(
            group_ref=group_ref, limit=limit, offset=offset, query=query,
            **({"role": wanted} if wanted else {}),
            **({"refs": refs} if refs is not None else {}),
        )

    async def count(
        self, *, group_ref: str = "", query: str = "", role: str = "",
        refs: Sequence[str] | None = None,
    ) -> int:
        wanted = sanitize_member_role_filter(role)
        if wanted is None:
            return 0
        await self.flush(force=True)
        if self._store is None:
            return 0
        return await self._store.count_group_members(
            group_ref=group_ref, query=query, **({"role": wanted} if wanted else {}),
            **({"refs": refs} if refs is not None else {}),
        )

    async def groups(self) -> list[dict[str, Any]]:
        await self.flush(force=True)
        if self._store is None:
            return []
        return await self._store.member_groups()

    def stats(self) -> dict[str, Any]:
        return {
            "enabled": self._enabled,
            "degraded": self.degraded,
            "pending": len(self._pending),
            "written": self._written,
            "dropped": self._dropped,
            "flush_after": self._flush_after,
            "flush_interval_seconds": self._flush_interval,
        }

    def clear(self, group_ref: str = "") -> int:
        """清空**待刷**（纯内存部分）。返回清除条数。

        ⚠️ 只清内存里的待刷，**不碰**已落盘的记录 ——
        已落盘的由存储层的 ``purge_group_members`` 负责。
        两者分开是刻意的：一个数据类别的"清除"应该只有一个入口，
        而这个入口必须是那个**真正删数据**的地方（否则面板会显示"已清除"
        却仍有记录，用户会以为清除坏了）。
        """
        if group_ref:
            suffix = f"|{group_ref}|"
            removed = 0
            for key in list(self._pending):
                if suffix in f"|{key[1]}|":
                    removed += self._pending.pop(key, {}).get("messages", 0)
            return removed
        removed = sum(int(v.get("messages") or 0) for v in self._pending.values())
        self._pending.clear()
        return removed


__all__ = [
    "DEFAULT_FLUSH_AFTER",
    "DEFAULT_FLUSH_INTERVAL",
    "MAX_PENDING",
    "MemberRegistry",
]
