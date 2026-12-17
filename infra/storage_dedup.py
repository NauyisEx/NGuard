"""复读 / 同图去重缓存的**持久化**（``dedup_cache`` 表）。

为什么要单独一个文件
--------------------
一张宿主 ``SqliteStore`` 的职责是"连接、锁、schema"，各域按 mixin 拆开
（图片哈希 / 分群策略 / 词表 / 原始消息……）。去重缓存是**又一个独立域**，
按项目纪律「逻辑膨胀要拆分，不抬预算」放在自己的文件里。

为什么要落盘（2026-10-09 用户指出）
-----------------------------------
图片缓存的 TTL 默认 **30 天**（``DEFAULT_IMAGE_TTL_MINUTES``，注释写着
"表情包长期重复出现"），复读窗口也是小时级 —— 但缓存原先**只在内存里**，
**一重启就归零**。于是那些早就判过、本来不必再审的表情包与复读，
被重新送进模型 ⇒ **白花钱**。用户原话：
「这样我一重启机器人缓存就没了，这显然会提高我的成本」。

隐私边界（与 ``features/recent_images.py`` 同一条线）
----------------------------------------------------
本表**只存不可逆指纹**：``bucket`` 与 ``entry_key`` 都是 ``sha256`` 派生值
（见 ``infra/dedup.py`` 的 ``_keys`` / ``_image_key``），
**不存消息文本、不存图片字节、不存附件 URL**。
它既不能还原任何内容，也不比已经落盘的 ``raw_messages`` 更敏感。

为什么是**同步**方法
--------------------
去重查询走的是分发链（``CacheGate.decide``），那是**同步**接口 ——
所以这里不能用 ``asyncio.to_thread``。单表主键上的增删改各一条语句，
在本机 SQLite 上是微秒级；实测 20×50 行的投影查询合计 0.004s。
"""

from __future__ import annotations

from typing import Any

from core.log import get_logger

_log = get_logger()

#: 去重的两种桶。与 ``infra/dedup.py`` 的内存结构一一对应。
KIND_TEXT = "text"
KIND_IMAGE = "image"


class DedupCacheMixin:
    """``dedup_cache`` 表的读写。所有方法都**不抛异常**（失败返回中性值）。"""

    # -- 读 -----------------------------------------------------------------

    def dedup_load(self) -> list[tuple[str, str, str, float, int]]:
        """读出全部缓存项：``[(kind, bucket, entry_key, stored_at, hits), …]``。

        一次全读（本表天然很小：上限 = 每群容量 × 群数）。读不到返回空列表，
        并**留痕** —— 静默返回空会让"重启后缓存没了"看起来像正常现象。
        """
        if not self.ready:
            return []
        try:
            with self._lock:
                rows = self._conn.execute(
                    "SELECT kind, bucket, entry_key, stored_at, hits FROM dedup_cache"
                ).fetchall()
        except Exception as exc:
            _log.warning("[N-Guard] 去重缓存读取失败（按空缓存继续）：%s", type(exc).__name__)
            return []
        return [
            (str(r[0] or ""), str(r[1] or ""), str(r[2] or ""), float(r[3] or 0.0), int(r[4] or 0))
            for r in rows
        ]

    # -- 写 -----------------------------------------------------------------

    def dedup_put(
        self, kind: str, bucket: str, entry_key: str, stored_at: float
    ) -> None:
        """写入（或覆盖）一条缓存项。命中次数从 0 开始 —— 与内存侧一致。"""
        self._dedup_exec(
            "INSERT INTO dedup_cache (kind, bucket, entry_key, stored_at, hits)"
            " VALUES (?, ?, ?, ?, 0)"
            " ON CONFLICT(kind, bucket, entry_key)"
            " DO UPDATE SET stored_at=excluded.stored_at, hits=0",
            (str(kind), str(bucket), str(entry_key), float(stored_at)),
        )

    def dedup_touch(self, kind: str, bucket: str, entry_key: str, hits: int) -> None:
        """更新命中次数（命中计数也要活过重启：它是"重审安全阀"的依据）。"""
        self._dedup_exec(
            "UPDATE dedup_cache SET hits=? WHERE kind=? AND bucket=? AND entry_key=?",
            (max(0, int(hits)), str(kind), str(bucket), str(entry_key)),
        )

    def dedup_delete(self, kind: str, bucket: str, entry_key: str) -> None:
        """删一条（判定违规时撤回、或容量淘汰、或已过期）。"""
        self._dedup_exec(
            "DELETE FROM dedup_cache WHERE kind=? AND bucket=? AND entry_key=?",
            (str(kind), str(bucket), str(entry_key)),
        )

    def dedup_delete_matching(self, suffix: str) -> int:
        """按**群键后缀**删除（``|群标识``），返回删除行数。

        与 ``RepeatDedup.clear(group_ref)`` 的后缀匹配口径**必须一致**：
        两处口径不同会出现"面板说清了这个群、实际只清了一半"。
        """
        if not self.ready:
            return 0
        try:
            with self._lock:
                cur = self._conn.execute(
                    "DELETE FROM dedup_cache WHERE bucket LIKE ?"
                    " AND bucket NOT LIKE ?",   # 兜底：后缀匹配必须真的在结尾
                    (f"%{suffix}", f"%{suffix}_%"),
                )
                self._conn.commit()
                return int(cur.rowcount or 0)
        except Exception as exc:
            _log.warning("[N-Guard] 去重缓存按群清理失败：%s", type(exc).__name__)
            return 0

    def dedup_clear(self) -> int:
        """清空整张表，返回删除行数。"""
        if not self.ready:
            return 0
        try:
            with self._lock:
                cur = self._conn.execute("DELETE FROM dedup_cache")
                self._conn.commit()
                return int(cur.rowcount or 0)
        except Exception as exc:
            _log.warning("[N-Guard] 去重缓存清空失败：%s", type(exc).__name__)
            return 0

    def dedup_prune(self, now: float, ttl_by_kind: dict[str, int]) -> int:
        """删掉过期项（``ttl<=0`` 表示该 kind 不过期 ⇒ 跳过），返回删除行数。

        内存侧是"用到才判过期"，磁盘侧若也只在用时删，未被再碰过的老条目
        会永远留着 —— 所以需要一个按时间的清理入口（安装时与载入时各跑一次）。
        """
        if not self.ready:
            return 0
        removed = 0
        for kind, ttl in ttl_by_kind.items():
            ttl = int(ttl or 0)
            if ttl <= 0:
                continue
            try:
                with self._lock:
                    cur = self._conn.execute(
                        "DELETE FROM dedup_cache WHERE kind=? AND stored_at < ?",
                        (str(kind), float(now) - float(ttl)),
                    )
                    self._conn.commit()
                    removed += int(cur.rowcount or 0)
            except Exception as exc:
                _log.warning("[N-Guard] 去重缓存过期清理失败：%s", type(exc).__name__)
        return removed

    def dedup_enforce_caps(self, caps: dict[str, tuple[int, int]]) -> int:
        """按 ``{kind: (每桶容量, 桶键前缀长度)}`` 淘汰多余的**最旧**项。

        内存侧靠 ``OrderedDict`` 做 LRU；磁盘侧没有顺序结构，用
        ``stored_at`` 升序当"最旧"—— 与内存侧的含义一致（存得早的先淘汰）。
        """
        if not self.ready:
            return 0
        removed = 0
        for kind, (cap, _) in caps.items():
            cap = int(cap or 0)
            if cap <= 0:
                continue
            try:
                with self._lock:
                    cur = self._conn.execute(
                        "DELETE FROM dedup_cache WHERE kind=? AND rowid IN ("
                        "  SELECT rowid FROM ("
                        "    SELECT rowid, ROW_NUMBER() OVER ("
                        "      PARTITION BY bucket ORDER BY stored_at DESC"
                        "    ) AS rn FROM dedup_cache WHERE kind=?"
                        "  ) WHERE rn > ?"
                        ")",
                        (str(kind), str(kind), cap),
                    )
                    self._conn.commit()
                    removed += int(cur.rowcount or 0)
            except Exception as exc:
                # 窗口函数不可用的老 SQLite 也要能跑：退化成"不淘汰"并留痕，
                # 由 dedup_prune 的 TTL 兜住增长。
                _log.warning(
                    "[N-Guard] 去重缓存容量淘汰失败（依赖 TTL 兜底）：%s",
                    type(exc).__name__,
                )
        return removed

    # -- 内部 ---------------------------------------------------------------

    def _dedup_exec(self, sql: str, params: tuple[Any, ...]) -> None:
        if not self.ready:
            return
        try:
            with self._lock:
                self._conn.execute(sql, params)
                self._conn.commit()
        except Exception as exc:
            _log.warning("[N-Guard] 去重缓存写入失败：%s", type(exc).__name__)


__all__ = ["KIND_IMAGE", "KIND_TEXT", "DedupCacheMixin"]
