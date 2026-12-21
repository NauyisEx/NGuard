"""分群策略的持久化（``group_policies`` 表）。

为什么拆出来
------------
``infra/storage.py`` 涨到 724 行，超出它登记的 620 行预算。
按项目规矩：**逻辑膨胀要拆分，不是抬预算**。

拆分边界按"**数据域**"划 —— 违规记录 / 图片哈希 / 词表 / 分群策略
四块各管一张表，彼此没有交叉查询。这里先拆出最新、也最独立的一块
（分群策略），把 ``storage.py`` 拉回预算内；后续新增数据域照此办理。

实现方式是 **mixin**：它直接使用 ``SqliteStore`` 的连接与锁
（``self._conn`` / ``self._lock`` / ``self.ready``）/ ``self._bump_kv``，
因此不需要把连接在各个类之间传来传去 —— 那样会让事务边界变模糊。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Mapping

from core.log import get_logger

_log = get_logger()

# 建表语句留在 ``infra/storage.py`` 的 ``_SCHEMA`` 里 ——
# **schema 由 storage.py 单点拥有**，本文件只负责查询。
# 两处各写一份会漂移，而 schema 漂移的后果是"表结构对不上但没人知道"。

#: 分群策略版本键。任何一次写入都会 +1（供上层缓存失效）。
KV_GROUP_POLICY_VERSION = "group_policy_version"


class GroupPolicyMixin:
    """``group_policies`` 表的读写。

    值统一存**字符串**，由上层（``infra/grouppolicy.py``）按字段类型解析 ——
    这样表结构不用随字段类型变化，而"哪些字段允许覆盖"这个白名单
    由上层单点控制（那是安全边界，不是便利设施）。
    """

    #: 由 ``SqliteStore`` 提供。
    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    def _bump_kv(self, conn: Any, key: str) -> None:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    async def is_group_bound(self, group_ref: str) -> bool | None:
        """这个群标识有没有一条**生效中**的绑定？``None`` = 判不了。

        三态的理由见 :mod:`infra.groupref`：把"不知道"说成"没有"，
        会让存储层没提供 ``group_bindings`` 时**所有写入都被拒**。
        """
        if not self.ready:
            return None
        group = str(group_ref or "").strip()
        if not group:
            return False
        try:
            return await asyncio.to_thread(self._has_binding, group)
        except Exception as exc:
            _log.warning("[N-Guard] 核对群绑定失败（不拦）：%s", type(exc).__name__)
            return None

    def _has_binding(self, group_ref: str) -> bool | None:
        with self._lock:
            return self._has_binding_locked(group_ref)

    def _has_binding_locked(self, group_ref: str) -> bool | None:
        try:
            row = self._conn.execute(
                "SELECT 1 FROM group_bindings WHERE group_ref=? AND status='bound' LIMIT 1",
                (group_ref,),
            ).fetchone()
        except Exception as exc:
            _log.warning("[N-Guard] 无法查询群绑定（不拦）：%s", type(exc).__name__)
            return None
        return row is not None

    async def set_group_policy(self, group_ref: str, field: str, value: str) -> bool:
        """写入一条分群覆盖。**返回是否真的写进去了**（禁止假成功）。

        ⚠️ **只接受"有绑定记录"的群标识**（2026-10-03 真机事故后的加固）。

        为什么必须在这里拦：群配置的**身份**是绑定记录里的 ``group_ref`` ——
        平台给的 openid 是唯一真身，除此之外任何字符串都只是猜测。真机上曾
        出现一份 24 位的组标识（比真身短 8 位）写进了 29 项配置，结果
        ``is_configured`` 判 false、消息全被拦，而**全程没有一条日志**。
        与其写一份永不生效的数据，不如当场拒绝并由调用方给出可读原因。

        判不了（``None``）时**放行**：那是"缺少判据"，不是"没有绑定"。
        """
        return await self.set_group_policies(group_ref, {field: value})

    async def set_group_policies(self, group_ref: str, fields: Mapping[str, str]) -> bool:
        """一次保存同一群的所有合法字段，开关、时段和执行动作一起生效。"""
        group = str(group_ref or "").strip()
        if not self.ready or not group or not fields:
            return False
        values = {str(k or "").strip(): str(v) for k, v in fields.items()}
        if "" in values:
            return False
        try:
            return await asyncio.to_thread(self._set_group_policies, group, values)
        except Exception as exc:
            _log.warning("[N-Guard] 写入分群策略失败，整批已回滚：%s", exc)
            return False

    def _set_group_policies(self, group_ref: str, fields: Mapping[str, str]) -> bool:
        with self._lock, self._conn:
            if self._has_binding_locked(group_ref) is False:
                _log.warning("[N-Guard] 群 %s… 未绑定，无法写入分群配置。", group_ref[:12])
                return False
            stamp = time.time()
            self._conn.executemany(
                "INSERT OR REPLACE INTO group_policies (group_ref, field, value, updated_at)"
                " VALUES (?,?,?,?)",
                [(group_ref, name, value, stamp) for name, value in fields.items()],
            )
            self._bump_kv(self._conn, KV_GROUP_POLICY_VERSION)
            return True

    async def unset_group_policy(self, group_ref: str, field: str = "") -> int:
        """删除某群的某条覆盖；``field`` 为空则删除该群的全部覆盖。"""
        if not self.ready:
            return 0
        group = str(group_ref or "").strip()
        if not group:
            return 0
        try:
            return await asyncio.to_thread(
                self._unset_group_policy, group, str(field or "").strip()
            )
        except Exception as exc:
            _log.warning("[N-Guard] 删除分群策略失败：%s", exc)
            return 0

    def _unset_group_policy(self, group_ref: str, field: str) -> int:
        with self._lock:
            if field:
                cursor = self._conn.execute(
                    "DELETE FROM group_policies WHERE group_ref=? AND field=?",
                    (group_ref, field),
                )
            else:
                cursor = self._conn.execute(
                    "DELETE FROM group_policies WHERE group_ref=?", (group_ref,)
                )
            removed = int(cursor.rowcount or 0)
            if removed:
                self._bump_kv(self._conn, KV_GROUP_POLICY_VERSION)
            self._conn.commit()
        return removed

    async def list_group_policies(self, group_ref: str = "") -> list[dict[str, Any]]:
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(
                self._list_group_policies, str(group_ref or "").strip()
            )
        except Exception as exc:
            _log.warning("[N-Guard] 读取分群策略失败：%s", exc)
            return []

    def _list_group_policies(self, group_ref: str) -> list[dict[str, Any]]:
        sql = "SELECT group_ref, field, value, updated_at FROM group_policies"
        params: tuple = ()
        if group_ref:
            sql += " WHERE group_ref=?"
            params = (group_ref,)
        sql += " ORDER BY group_ref, field"
        with self._lock:
            cursor = self._conn.execute(sql, params)
            rows = cursor.fetchall()
        return [
            {"group_ref": row[0], "field": row[1], "value": row[2], "updated_at": row[3]}
            for row in rows
        ]

    async def group_policy_version(self) -> int:
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(self._read_kv_int, KV_GROUP_POLICY_VERSION)
        except Exception:
            return 0

    def _read_kv_int(self, key: str) -> int:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError


__all__ = ["KV_GROUP_POLICY_VERSION", "GroupPolicyMixin"]
