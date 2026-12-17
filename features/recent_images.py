"""最近「带图消息」的小缓存 —— 只存指纹与时间，供引用拉黑尽力反查。

为什么需要它
------------
QQ 开放平台**不提供**按 ``message_id`` 反查消息的接口（见
``docs/PLATFORM-CAPABILITY.md``）。于是"引用一张图、再发命令拉黑"这条路，
在不借助本地参照时无从下手：被引用内容只以 ``msg_elements`` 的**文本片段**
形式到达（``MessageEnvelope.quoted``），拿不到图片地址。

这里保留最近若干条带图消息的 ``(平台, 群, 消息 id) → (精确指纹, 感知指纹, 时间)``，
让引用路径**有机会**命中；命中就把两个指纹一起写进黑名单，
命中不了就如实说明。

隐私边界（硬约束，别越线）
--------------------------
* **只存指纹与时间戳**：``sha256`` 与感知指纹（pHash）都是**定长的派生指纹**，
  不是内容本身，也不可还原成图片；
* **不存图片字节、不存消息文本、不存附件 URL**。
  这张表唯一的用途是"把一条消息 id 映射到它的图片指纹"，
  多存任何一个字段都是越界 —— 它会在内存里留下一份可被反查的聊天痕迹。

  ⚠️ 2026-10-04 补充：这里**新增**了感知指纹，是刻意判断过的 ——
  它满足上面这条约束（定长指纹、不可还原），而**不**加它的后果是
  "引用拉黑"这条路只能精确匹配，于是"换账号发同一张图"依然漏 ——
  那正是用户报的这个 bug。加它不越线，不加会留一个功能缺口。

取舍
----
上限与 TTL 用**模块常量**而不是配置项：这是纯内存的尽力兜底，
把它做成可配只会把复杂度堆上来（而收益极小）。取值理由见常量注释。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any

#: 最多记多少条。一次引用拉黑只关心"刚刚那张图"，几百条足够覆盖最近的对话；
#: 每条约 200 字节（两个指纹），256 条约 50KB，内存占用可忽略。
DEFAULT_MAX_ENTRIES = 256

#: 存活时间（秒）。附件 URL 本身有时效，用户"引用后拉黑"通常在几分钟内完成；
#: 超过这个窗口的指纹既没意义、又会增大误命中的概率，故主动淘汰。
DEFAULT_TTL_SECONDS = 600.0

#: 一条记录 = ``(精确指纹, 感知指纹, 时间戳)``。感知指纹可以为空串
#: （关闭感知哈希、或该图指纹不稳 / 算不出时）。
_Item = tuple[str, str, float]


class RecentImageCache:
    """``(platform_id, group_ref, message_id) → (sha256, phash, ts)`` 的环形 + TTL 缓存。"""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        ttl_seconds: float = DEFAULT_TTL_SECONDS,
        clock: Any = None,
    ) -> None:
        self._max = max(1, int(max_entries))
        self._ttl = max(1.0, float(ttl_seconds))
        self._clock = clock
        #: 有序字典即环形缓冲：插入在尾部，淘汰从头部（最旧）开始。
        self._items: OrderedDict[tuple[str, str, str], _Item] = OrderedDict()

    @property
    def ttl_seconds(self) -> float:
        return self._ttl

    @property
    def max_entries(self) -> int:
        return self._max

    def _now(self) -> float:
        if self._clock is not None:
            try:
                return float(self._clock.now())
            except Exception:
                # 时钟故障回落到系统时间，绝不让计时问题阻断记录
                return time.time()
        return time.time()

    @staticmethod
    def _key(platform_id: Any, group_ref: Any, message_id: Any) -> tuple[str, str, str]:
        return (str(platform_id or ""), str(group_ref or ""), str(message_id or ""))

    def remember(
        self,
        *,
        platform_id: Any,
        group_ref: Any,
        message_id: Any,
        image_hash: Any,
        phash: Any = "",
        quote_ref: Any = "",
        now: float | None = None,
    ) -> None:
        """记一条。缺**消息标识**或缺**精确**指纹时不记（没有 key 或没主指纹就没意义）。

        ⚠️ **同时按「可引用 ID」建第二个键**（2026-10-05 修，见模块顶部的说明）。

        为什么必须这样：反查端的键来自"别人引用它时用的那个 ID"，
        即被引用消息的 ``msg_idx``（``REFIDX_…``）；而本方法的 ``message_id``
        是**事件 ``d.id``**（``ROBOT1.0_…``）。**两者不是同一个值**
        ⇒ 只按 ``message_id`` 建键的话，反查**永远命中不了**，
        表现为"引用一张图发命令拉黑 → 一直提示请直接发图"。

        ``quote_ref`` 缺省时只建一个键（兼容既有调用点与单测）。
        """
        digest = str(image_hash or "")
        if not str(message_id or "") or not digest:
            return
        ts = float(now) if now is not None else self._now()
        value = (digest, str(phash or ""), ts)
        keys = [self._key(platform_id, group_ref, message_id)]
        ref = str(quote_ref or "")
        if ref:
            second = self._key(platform_id, group_ref, ref)
            if second not in keys:
                keys.append(second)
        for key in keys:
            # 两个键指向**同一份**值；entries 计数会略多于"消息条数"，
            # 这是刻意的（面板 stats 里 already 有 max_entries 兜底，
            # 而容量淘汰是按 key 数的，多一个键就是多占一格，可接受）。
            self._items[key] = value
            self._items.move_to_end(key)
        self._evict(ts)

    def lookup(
        self,
        *,
        platform_id: Any,
        group_ref: Any,
        message_id: Any,
        now: float | None = None,
    ) -> str | None:
        """按 (群, message_id) 反查**精确**指纹；不存在或已过期返回 ``None``。"""
        item = self.lookup_pair(
            platform_id=platform_id, group_ref=group_ref, message_id=message_id, now=now
        )
        return item[0] if item else None

    def lookup_pair(
        self,
        *,
        platform_id: Any,
        group_ref: Any,
        message_id: Any,
        now: float | None = None,
    ) -> tuple[str, str] | None:
        """按 (群, message_id) 反查 ``(精确指纹, 感知指纹)``；无则 ``None``。

        ``lookup`` 只返回精确指纹、供"只要精确命中"的老调用点使用；
        需要感知指纹的调用点用本方法（感知指纹可能是空串）。
        """
        key = self._key(platform_id, group_ref, message_id)
        item = self._items.get(key)
        if item is None:
            return None
        digest, phash, ts = item
        now_ts = float(now) if now is not None else self._now()
        if now_ts - ts > self._ttl:
            # 过期即清：留着陈旧指纹只会带来误命中
            self._items.pop(key, None)
            return None
        return digest, phash

    def _evict(self, now_ts: float) -> None:
        """先按 TTL 清过期项，再按容量从头（最旧）淘汰。"""
        expired = [key for key, (_h, _p, ts) in self._items.items() if now_ts - ts > self._ttl]
        for key in expired:
            self._items.pop(key, None)
        while len(self._items) > self._max:
            self._items.popitem(last=False)

    def clear(self) -> int:
        """清空缓存，返回清除条数（供面板「数据清理」用）。

        这是**纯内存**的尽力缓存，清掉只影响"引用拉黑"能否反查到刚刚那张图，
        不影响任何已落盘的数据 —— 所以它是最安全的一档清除。
        """
        removed = len(self._items)
        self._items.clear()
        return removed

    def stats(self) -> dict[str, Any]:
        return {
            "entries": len(self._items),
            "max_entries": self._max,
            "ttl_seconds": self._ttl,
            "with_phash": sum(1 for _h, p, _t in self._items.values() if p),
        }


def remember_recent_image(context: Any, hashes: Any, phashes: Any = ()) -> None:
    """由图片哈希阶段调用：把本条消息的**首张图**指纹记进缓存。

    为什么只记首张：key 是 ``message_id``，一条消息只能对应一个值；
    而"引用拉黑"针对的通常是单张表情包 —— 记首张即可，
    不为多图引入"该以哪张为准"的歧义。
    """
    if not hashes:
        return
    extra = getattr(context, "extra", None)
    getter = getattr(extra, "get", None)
    cache = getter("recent_images") if callable(getter) else None
    if cache is None:
        return
    remember = getattr(cache, "remember", None)
    if not callable(remember):
        return
    envelope = getattr(context, "envelope", None)
    #: now 为 0/缺省时交给缓存自己取时间（0 不是合法时间戳）
    now = float(getattr(context, "now", 0.0) or 0.0) or None
    first = tuple(hashes)[0]
    pairs = tuple(phashes or ())
    remember(
        platform_id=getattr(envelope, "platform_id", ""),
        group_ref=getattr(envelope, "group_ref", ""),
        message_id=getattr(envelope, "message_id", ""),
        image_hash=first,
        phash=pairs[0] if pairs else "",
        #: 同时按本条消息的「可引用 ID」建键 —— 引用反查用的正是那个值
        #: （见 ``RecentImageCache.remember`` 的说明）。不传这一步，
        #: "引用一张图 → 发命令拉黑"永远命中不了。
        quote_ref=getattr(envelope, "quote_ref", ""),
        now=now,
    )


__all__ = [
    "DEFAULT_MAX_ENTRIES",
    "DEFAULT_TTL_SECONDS",
    "RecentImageCache",
    "remember_recent_image",
]
