"""群绑定的**实例归属**（``group_bindings.platform_id``）。

为什么要单独一支
----------------
``group_bindings`` 的主职责是"码 → 群"的绑定状态机（见
:mod:`infra.storage_pairings`）。"这条绑定属于哪一个机器人实例"是**另一件事**：
它来自 AstrBot 的 ``platform_id``，只在**消费绑定码**时写入，并在升级时做一次
"唯一实例就回填"的迁移。把它拆出来，是因为绑定状态机那支已贴着 400 行兜底预算，
而按项目纪律「逻辑膨胀要拆分，不抬预算」。

不变量
------
* ``platform_id=''`` 表示**未知实例**（历史记录，或消费时没拿到实例 id）。
  界面必须如实显示「未知（历史记录）」，**绝不许猜**。
* 回填只在"当前只有一个 qq_official 实例"时由上层调用 —— 见
  :meth:`GroupBindingPlatformMixin.backfill_binding_platform` 的说明。
"""

from __future__ import annotations

import asyncio
from typing import Any

from core.log import get_logger
from core.validator import sanitize_text

_log = get_logger()

#: 绑定表版本键（供上层缓存失效）。定义在本模块，由 ``storage_pairings`` 再导出。
KV_BINDING_VERSION = "binding_version"

#: ``platform_id`` 的最大长度。AstrBot 的实例标识是短字符串（平台类型名或 uuid），
#: 128 已经远超实际需要；超长一律截断并留痕（平台来的输入一律不可信）。
_PLATFORM_ID_MAX = 128


def normalize_platform_id(value: Any) -> str:
    """把**平台来的** ``platform_id`` 净化成可安全落库的短字符串。

    零信任：它可能是 ``None``、超长、夹带控制字符 / 零宽字符。复用入站校验器
    里那条既有的净化路径（剥离不可见字符 + 截断），不另造一套规则 —— 两套
    规则必然漂移。空值一律归一成空串（即"未知实例"）。
    """
    return sanitize_text(value, max_len=_PLATFORM_ID_MAX).strip()


class GroupBindingPlatformMixin:
    """``group_bindings.platform_id`` 的读写（宿主 ``SqliteStore`` 提供连接与锁）。"""

    #: 由 ``SqliteStore`` 提供。
    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    def _bump_kv(self, conn: Any, key: str) -> None:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    async def count_bindings_without_platform(self) -> int:
        """还没记下所属实例的绑定条数（``platform_id=''``）。取不到返回 0。"""
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(self._count_without_platform)
        except Exception as exc:
            _log.warning("[N-Guard] 统计未标注实例的绑定失败：%s", exc)
            return 0

    def _count_without_platform(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM group_bindings WHERE platform_id=''"
            ).fetchone()
        return int(row[0]) if row else 0

    async def backfill_binding_platform(self, platform_id: str) -> int:
        """把**所有**还没标注实例的绑定回填成 ``platform_id``。返回改动行数。

        ⚠️ **只在 AstrBot 当前只有一个 qq_official 实例时才允许调用。**
        多条实例时无法判断历史记录属于哪一个 —— 宁可让它继续显示
        「未知（历史记录）」，也**不许猜**：猜错会把 A 机器人的群标成 B 的，
        而两者在平台眼里其实是**完全不同的两个群**（官方：不同 bot 的群
        openid 不相同）。
        """
        if not self.ready:
            return 0
        token = normalize_platform_id(platform_id)
        if not token:
            return 0
        try:
            return await asyncio.to_thread(self._backfill_platform, token)
        except Exception as exc:
            _log.warning("[N-Guard] 回填绑定的实例标识失败：%s", exc)
            return 0

    def _backfill_platform(self, platform_id: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE group_bindings SET platform_id=? WHERE platform_id=''",
                (platform_id,),
            )
            changed = int(cursor.rowcount or 0)
            if changed:
                self._bump_kv(self._conn, KV_BINDING_VERSION)
            self._conn.commit()
        return changed


__all__ = [
    "KV_BINDING_VERSION",
    "GroupBindingPlatformMixin",
    "normalize_platform_id",
]
