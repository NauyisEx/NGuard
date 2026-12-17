"""时间源实现。

抽成端口的唯一目的是让测试可以注入确定的时间 ——
"消息已存在多久"直接决定还能不能撤回，用真实时钟做测试必然不稳定。
"""

from __future__ import annotations

import time


class SystemClock:
    """系统时钟。"""

    __slots__ = ()

    def now(self) -> float:
        return time.time()


class FrozenClock:
    """固定时钟（测试用）。"""

    __slots__ = ("_now",)

    def __init__(self, now: float) -> None:
        self._now = float(now)

    def now(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += float(seconds)
