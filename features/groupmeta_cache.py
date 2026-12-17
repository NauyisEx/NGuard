"""群资料刷新的**本插件自限流** —— 每群 TTL 缓存 + 全局滑动窗口节流。

为什么单独成模块
----------------
它是"别把平台惹毛"的一条独立策略，与"怎么把平台响应翻译成面板要的三样"
无关；而 ``groupmeta_feature.py`` 贴着 400 行预算，按项目纪律应当拆分
而不是抬预算。

为什么需要它
------------
平台限频 30 次/分钟，而一次 ``group_profile`` 内部发 2 个 HTTP
（``/info`` + ``/bot_state``）→ 每分钟最多 15 次 refresh 才安全。
面板上每行一个"取群信息"按钮，UI 只在单个按钮 await 期间禁用，
多行可以并发点 —— 光靠前端挡不住，必须在后端兜。

两个上界的推导
--------------
* ``REFRESH_PER_MINUTE = 30 // 2 = 15``：跨群也不会超过平台的 30 请求/分钟；
* ``CACHE_TTL_SECONDS = 60``：同一群 60 秒内只打一次平台 = 每群每分钟最多 1 次，
  是"无论多少群并发点都不会撞限频"的安全上界。

为什么**不**做成配置项
----------------------
它是安全上界，不是用户偏好。做成可调只会给"把它调爆、然后撞限频"留一个口子。
这是刻意的取舍，不是遗漏。
"""

from __future__ import annotations

from typing import Any

#: 平台限频（次/分钟）。
PLATFORM_QPM = 30
#: 一次 ``group_profile`` 内部发出的 HTTP 数（``/info`` + ``/bot_state``）。
PLATFORM_HTTP_PER_REFRESH = 2
#: 本插件允许的 refresh 频率上界（次/分钟）。
REFRESH_PER_MINUTE = PLATFORM_QPM // PLATFORM_HTTP_PER_REFRESH
#: 同一群的缓存存活时间（秒）。
CACHE_TTL_SECONDS = 60.0
#: 全局节流的滑动窗口（秒）。
THROTTLE_WINDOW_SECONDS = 60.0


class RefreshGuard:
    """把"缓存命中"与"是否超限"两件事收在一处，供服务在**真打平台前**询问。

    只用注入的 ``now`` 计时（不自己读时钟），因此测试可以喂假时钟推进时间，
    既不需要 ``sleep``，也不会因真实时间抖动而闪断。
    """

    def __init__(
        self,
        *,
        ttl: float = CACHE_TTL_SECONDS,
        per_minute: int = REFRESH_PER_MINUTE,
        window: float = THROTTLE_WINDOW_SECONDS,
    ) -> None:
        self._ttl = float(ttl)
        self._per_minute = int(per_minute)
        self._window = float(window)
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._call_times: list[float] = []

    def lookup(self, ref: str, now: float) -> dict[str, Any] | None:
        """命中未过期的缓存则返回**带 ``cached``/``age_seconds`` 的副本**；否则 ``None``。

        如实标注"这是 X 秒前的结果"，绝不偷偷假装刚查过。
        """
        hit = self._cache.get(ref)
        if hit is None or now - hit[0] >= self._ttl:
            return None
        return {
            **hit[1],
            "cached": True,
            "age_seconds": round(max(0.0, now - hit[0]), 1),
        }

    def allow(self, now: float) -> bool:
        """滑动窗口内是否还有额度。顺带丢弃窗口外的旧调用记录。"""
        cutoff = now - self._window
        self._call_times = [t for t in self._call_times if t > cutoff]
        return len(self._call_times) < self._per_minute

    def mark_call(self, now: float) -> None:
        """记一次**真实平台调用**（只有打平台的路径才该调它）。"""
        self._call_times.append(now)

    def store(self, ref: str, now: float, record: dict[str, Any]) -> None:
        """写入缓存。只缓存真正打过平台的结果。"""
        self._cache[ref] = (now, record)

    @property
    def cache_size(self) -> int:
        return len(self._cache)

    @property
    def calls_in_window(self) -> int:
        return len(self._call_times)


__all__ = [
    "CACHE_TTL_SECONDS",
    "PLATFORM_HTTP_PER_REFRESH",
    "PLATFORM_QPM",
    "REFRESH_PER_MINUTE",
    "THROTTLE_WINDOW_SECONDS",
    "RefreshGuard",
]
