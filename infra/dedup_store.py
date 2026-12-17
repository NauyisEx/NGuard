"""去重缓存的**落盘镜像** —— 把内存里的两张桶写穿到 ``dedup_cache`` 表。

为什么单独一个模块
------------------
``infra/dedup.py`` 已经装了缓存的全部语义（TTL / LRU / 命中上限 / 文本与图片
两套参数），**早就超过 400 行预算**。落盘镜像是一份**独立职责**：
"内存怎么算"和"怎么把它存下来"应该能分别读、分别测。
按项目纪律「逻辑膨胀要拆分，不抬预算」，放这里而不是继续往 dedup.py 里塞。

为什么是"镜像"而不是"以库为准"
------------------------------
去重查询走的是分发链（``CacheGate.decide``），那是**同步**接口 —— 不能在那里
``await`` 数据库。所以内存仍是快路径，本模块只负责**写穿**：

* 内存变了（写入 / 淘汰 / 撤回 / 命中计数）→ 同步镜像到库；
* 第一次用到时 → 把上次运行留下的读回内存（**懒加载**：本服务在装配期就被
  构造，那时 ``store`` 往往还没 ``initialize()``，构造期读必定读到空）。

**不抛异常**：落盘失败只记账并留痕（第一次记 WARNING，之后累加计数）——
绝不因为它而让去重本身失效。但"失败"必须可见：不写日志的话，
"重启后缓存又没了"会被当成正常现象（那正是这一轮要修的问题）。
"""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Mapping

from core.log import get_logger
from infra.storage_dedup import KIND_IMAGE, KIND_TEXT

_log = get_logger()


def _wall_now() -> float:
    """墙上时钟。清理是运维动作，**不跟着注入的测试时钟走** ——
    否则"测试时钟停在过去"时，清理会把一大片正常条目当成过期删掉。"""
    return time.time()


class DedupMirror:
    """``dedup_cache`` 表的读写封装。store 为 ``None`` 时全部操作退化为空操作。"""

    def __init__(self, store: Any = None) -> None:
        self._store = store
        self._loaded = False
        self._errors = 0

    # -- 状态 ---------------------------------------------------------------

    @property
    def wired(self) -> bool:
        """是否接了库（没接 = 纯内存，嵌入式调用与单测就是这种）。"""
        return self._store is not None

    @property
    def loaded(self) -> bool:
        return self._loaded

    @property
    def errors(self) -> int:
        return self._errors

    def stats(self) -> Mapping[str, Any]:
        return {"wired": self.wired, "loaded": self._loaded, "errors": self._errors}

    def note(self, what: str, exc: BaseException) -> None:
        """记一次失败。**只第一次**打 WARNING —— 否则每条消息一行会刷爆日志。"""
        self._errors += 1
        if self._errors == 1:
            _log.warning(
                "[N-Guard] 去重缓存%s失败（内存侧照常工作，但重启后会丢）：%s",
                what, type(exc).__name__,
            )

    # -- 载入 ---------------------------------------------------------------

    def load(
        self,
        text_groups: dict[str, OrderedDict[str, list[Any]]],
        image_groups: dict[str, OrderedDict[str, list[Any]]],
        *,
        ttl_text: int,
        ttl_image: int,
        now: float,
    ) -> None:
        """把库里的缓存装进两个桶（只做一次）。过期项不装，并顺手清理磁盘。"""
        if self._loaded or not self._ready():
            return
        try:
            rows = self._store.dedup_load()
        except Exception as exc:
            self.note("读取", exc)
            return
        text_n = image_n = skipped = 0
        for kind, bucket, entry, stored_at, hits in rows:
            image = str(kind) == KIND_IMAGE
            ttl = ttl_image if image else ttl_text
            if ttl > 0 and (float(now) - float(stored_at)) > ttl:
                skipped += 1
                continue
            target = image_groups if image else text_groups
            target.setdefault(str(bucket), OrderedDict())[str(entry)] = [
                float(stored_at), int(hits)
            ]
            if image:
                image_n += 1
            else:
                text_n += 1
        self._loaded = True
        # 如实播报载入结果：不写这一行，"重启后到底剩了多少"根本查不出来。
        _log.info(
            "[N-Guard] 去重缓存已从本地载入：文本 %d 条 / 图片 %d 条（跳过过期 %d 条）",
            text_n, image_n, skipped,
        )
        # 顺手把盘上的过期项与超容项清掉，免得它随运行时间只增不减
        try:
            self._store.dedup_prune(now, {KIND_TEXT: ttl_text, KIND_IMAGE: ttl_image})
        except Exception as exc:
            self.note("过期清理", exc)

    def enforce_caps(self, cap_text: int, cap_image: int) -> None:
        """按每桶容量淘汰**最旧**的项（内存侧靠 LRU，盘侧靠 ``stored_at``）。"""
        if not self._ready():
            return
        try:
            self._store.dedup_enforce_caps(
                {KIND_TEXT: (cap_text, 0), KIND_IMAGE: (cap_image, 0)}
            )
        except Exception as exc:
            self.note("容量淘汰", exc)

    def prune_now(self, ttl_by_kind: Mapping[str, int]) -> int:
        """清掉盘上**已过期**的条目，返回删除行数。

        为什么需要它：内存侧是"用到才判过期"，盘上若也只在被再次查到时删，
        那些**再也没被碰过**的老条目就会一直躺着 —— 它们受容量上限约束
        （不会无限涨），但"过期就该走"这件事对它们不成立。
        由后台维护定期调用，让"保留期"对这张表也成立。
        """
        if not self._ready():
            return 0
        try:
            return int(self._store.dedup_prune(float(_wall_now()), dict(ttl_by_kind)))
        except Exception as exc:
            self.note("过期清理", exc)
            return 0

    # -- 写穿 ---------------------------------------------------------------

    def put(self, kind: str, bucket: str, entry: str, stored_at: float) -> None:
        if not self._ready():
            return
        try:
            self._store.dedup_put(kind, bucket, entry, stored_at)
        except Exception as exc:
            self.note("写入", exc)

    def touch(self, kind: str, bucket: str, entry: str, hits: int) -> None:
        """命中计数也要落盘：它是"达到上限就重审"这个**安全阀**的依据。"""
        if not self._ready():
            return
        try:
            self._store.dedup_touch(kind, bucket, entry, hits)
        except Exception as exc:
            self.note("更新命中数", exc)

    def delete(self, kind: str, bucket: str, entry: str) -> None:
        if not self._ready():
            return
        try:
            self._store.dedup_delete(kind, bucket, entry)
        except Exception as exc:
            self.note("删除", exc)

    def clear(self, suffix: str = "") -> None:
        """清空（``suffix`` 为空 = 全部；否则按群键后缀 ``|群标识`` 清）。"""
        if not self._ready():
            return
        try:
            if suffix:
                self._store.dedup_delete_matching(suffix)
            else:
                self._store.dedup_clear()
        except Exception as exc:
            self.note("清理", exc)

    # -- 内部 ---------------------------------------------------------------

    def _ready(self) -> bool:
        store = self._store
        return store is not None and bool(getattr(store, "ready", False))


__all__ = ["DedupMirror"]
