"""群绑定的持久化（``group_bindings`` 表）。

为什么需要「群绑定」
--------------------
QQ 开放平台只给**不透明的 ``group_openid``**，而且**机器人没收到消息时拿不到任何群标识**。
于是出现一个死结：管理员想给某个群配置策略，却没法告诉插件"我要配的是哪个群"。

旧方案（NapCat）不存在这个问题 —— 那里群号就是真实群号。
本机制是为开放平台补上这一环：

1. 管理员在控制台「群与绑定」页创建一条绑定（填备注 + 自填群号），拿到一个**绑定码**；
2. 在目标群里用**任意账号**把码发出来；
3. 插件收到码 → 认出这是哪个群 → 绑定到那条记录。

⚠️ **必须讲清的一点（安全边界）**
---------------------------------
**用户填的"真实群号"不是平台给的，无法验证。** 它可能填错，也可能是故意填别人的。
因此：

* 它**只能当人类可读的标签**，用于让管理员认得出"这是哪个群"；
* 它**绝不能当身份标识** —— 所有身份判断一律用平台给的 ``group_ref``；
* 界面上要把它标注为「自填」，不要让管理员误以为它是权威值。

绑定码本身是**凭据**，因此：
* 只存 ``sha256``，不存明文（库泄露也不能被复用）；
* 有有效期，且**一次性**（绑定成功即消费）。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from core.log import get_logger
from infra.storage_binding_platform import (
    KV_BINDING_VERSION,
    GroupBindingPlatformMixin,
    normalize_platform_id,
)

_log = get_logger()

#: 绑定状态。
STATUS_PENDING = "pending"
STATUS_BOUND = "bound"
STATUS_REVOKED = "revoked"
STATUSES: tuple[str, ...] = (STATUS_PENDING, STATUS_BOUND, STATUS_REVOKED)

# 绑定表版本键 ``KV_BINDING_VERSION`` 定义在 infra.storage_binding_platform，
# 这里只 import + 再导出，保证既有 ``from infra.storage_pairings import ...`` 不变。


class GroupBindingMixin:
    """``group_bindings`` 表的读写。

    主键是 ``code_hash`` —— **码的明文从不落库**。
    """

    #: 由 ``SqliteStore`` 提供。
    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    def _bump_kv(self, conn: Any, key: str) -> None:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    async def create_binding(
        self,
        *,
        code_hash: str,
        label: str,
        declared_no: str,
        expires_at: float,
        created_by: str = "",
    ) -> bool:
        """写入一条待绑定记录。**返回是否真的写进去了**（禁止假成功）。"""
        if not self.ready:
            return False
        digest = str(code_hash or "").strip().lower()
        if not digest:
            return False
        try:
            await asyncio.to_thread(
                self._create_binding,
                digest,
                str(label)[:64],
                str(declared_no)[:32],
                float(expires_at),
                str(created_by)[:128],
            )
        except Exception as exc:
            _log.warning("[N-Guard] 写入群绑定失败：%s", exc)
            return False
        return True

    def _create_binding(
        self,
        code_hash: str,
        label: str,
        declared_no: str,
        expires_at: float,
        created_by: str,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO group_bindings"
                " (code_hash, label, declared_no, group_ref, status,"
                "  created_at, expires_at, bound_at, bound_by, created_by)"
                " VALUES (?,?,?,'',?,?,?,0,'',?)",
                (code_hash, label, declared_no, STATUS_PENDING, time.time(), expires_at, created_by),
            )
            self._bump_kv(self._conn, KV_BINDING_VERSION)
            self._conn.commit()

    async def find_binding(self, code_hash: str) -> dict[str, Any] | None:
        """按码哈希取记录（含状态与有效期）。取不到返回 ``None``。"""
        if not self.ready:
            return None
        digest = str(code_hash or "").strip().lower()
        if not digest:
            return None
        try:
            return await asyncio.to_thread(self._find_binding, digest)
        except Exception as exc:
            _log.warning("[N-Guard] 查询群绑定失败：%s", exc)
            return None

    def _find_binding(self, code_hash: str) -> dict[str, Any] | None:
        with self._lock:
            cursor = self._conn.execute(
                "SELECT code_hash, label, declared_no, group_ref, status,"
                " created_at, expires_at, bound_at, bound_by, created_by, platform_id"
                " FROM group_bindings WHERE code_hash=?",
                (code_hash,),
            )
            row = cursor.fetchone()
        return _row_to_dict(row) if row else None

    async def consume_binding(
        self,
        code_hash: str,
        *,
        group_ref: str,
        sender_ref: str,
        platform_id: str = "",
    ) -> bool:
        """把一条待绑定记录标记为已绑定。**返回是否真的写进去了**。

        两条约束都写在**同一条 SQL** 里（禁止"先查后写"）：

        1. ``WHERE status='pending'`` 保证码**一次性**——两个群同时发同一个码，
           只有一个能改到（rowcount=1），另一个拿到 0；
        2. ``AND NOT EXISTS (群已有 bound)`` 保证**一个群只允许一条生效中的绑定**。
           应用层先 ``find_bound_for_group`` 再写会有 TOCTOU 竞态：
           两条消息几乎同时被处理时，两次检查都可能读到"还没有"，于是都绑上。
           放进同一条 UPDATE 才是原子的。

        ⚠️ 第 2 条用相关子查询而不是唯一索引：**已有库里可能已经有重复的
        ``group_ref`` + ``bound`` 行**（历史缺陷留下的）。唯一索引会建不上、
        还会挡住正常绑定；子查询只约束"新的绑定"，历史数据仍可被逐条撤销。
        """
        if not self.ready:
            return False
        digest = str(code_hash or "").strip().lower()
        group = str(group_ref or "").strip()
        if not digest or not group:
            return False
        try:
            return await asyncio.to_thread(
                self._consume_binding,
                digest,
                group,
                str(sender_ref)[:128],
                normalize_platform_id(platform_id),
            )
        except Exception as exc:
            _log.warning("[N-Guard] 消费群绑定失败：%s", exc)
            return False

    def _consume_binding(
        self, code_hash: str, group_ref: str, sender_ref: str, platform_id: str
    ) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE group_bindings SET status=?, group_ref=?, bound_at=?, bound_by=?,"
                " platform_id=?"
                " WHERE code_hash=? AND status=?"
                "   AND NOT EXISTS ("
                "     SELECT 1 FROM group_bindings WHERE group_ref=? AND status=?"
                "   )",
                (
                    STATUS_BOUND,
                    group_ref,
                    time.time(),
                    sender_ref,
                    platform_id,
                    code_hash,
                    STATUS_PENDING,
                    group_ref,
                    STATUS_BOUND,
                ),
            )
            changed = int(cursor.rowcount or 0)
            if changed:
                self._bump_kv(self._conn, KV_BINDING_VERSION)
            self._conn.commit()
        return bool(changed)

    async def find_bound_for_group(self, group_ref: str) -> dict[str, Any] | None:
        """取某群**当前生效中**的绑定记录（最早绑定的那条）；没有则 ``None``。

        用途：绑定时若条件更新失败，需要把"是哪一条挡住了"说清楚 ——
        只回一句"这个群已经绑过了"会让人不知道去撤哪一条。
        """
        if not self.ready:
            return None
        group = str(group_ref or "").strip()
        if not group:
            return None
        try:
            return await asyncio.to_thread(self._find_bound_for_group, group)
        except Exception as exc:
            _log.warning("[N-Guard] 查询群的生效绑定失败：%s", exc)
            return None

    def _find_bound_for_group(self, group_ref: str) -> dict[str, Any] | None:
        with self._lock:
            cursor = self._conn.execute(
                "SELECT code_hash, label, declared_no, group_ref, status,"
                " created_at, expires_at, bound_at, bound_by, created_by, platform_id"
                " FROM group_bindings WHERE group_ref=? AND status=?"
                " ORDER BY bound_at ASC, created_at ASC LIMIT 1",
                (group_ref, STATUS_BOUND),
            )
            row = cursor.fetchone()
        return _row_to_dict(row) if row else None

    async def revoke_binding(self, *, code_hash: str = "", group_ref: str = "") -> int:
        """撤销绑定。按码或按群撤销，两者给其一。"""
        if not self.ready:
            return 0
        digest = str(code_hash or "").strip().lower()
        group = str(group_ref or "").strip()
        if not digest and not group:
            return 0
        try:
            return await asyncio.to_thread(self._revoke_binding, digest, group)
        except Exception as exc:
            _log.warning("[N-Guard] 撤销群绑定失败：%s", exc)
            return 0

    def _revoke_binding(self, code_hash: str, group_ref: str) -> int:
        with self._lock:
            if code_hash:
                cursor = self._conn.execute(
                    "UPDATE group_bindings SET status=? WHERE code_hash=? AND status!=?",
                    (STATUS_REVOKED, code_hash, STATUS_REVOKED),
                )
            else:
                cursor = self._conn.execute(
                    "UPDATE group_bindings SET status=? WHERE group_ref=? AND status!=?",
                    (STATUS_REVOKED, group_ref, STATUS_REVOKED),
                )
            removed = int(cursor.rowcount or 0)
            if removed:
                self._bump_kv(self._conn, KV_BINDING_VERSION)
            self._conn.commit()
        return removed

    async def list_bindings(self) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._list_bindings)
        except Exception as exc:
            _log.warning("[N-Guard] 列出群绑定失败：%s", exc)
            return []

    def _list_bindings(self) -> list[dict[str, Any]]:
        with self._lock:
            cursor = self._conn.execute(
                "SELECT code_hash, label, declared_no, group_ref, status,"
                " created_at, expires_at, bound_at, bound_by, created_by, platform_id"
                " FROM group_bindings ORDER BY created_at DESC LIMIT 500"
            )
            rows = cursor.fetchall()
        return [_row_to_dict(row) for row in rows]

    async def delete_binding(self, code_hash: str) -> int:
        """**删除**一条绑定记录（只用于清理已失效的记录）。返回删除行数。

        ⚠️ 条件里写死了 ``status != 'bound'`` —— **生效中的绑定永远删不掉**。
        删掉一条 bound 记录等于悄悄解绑：那个群会立刻变回"未配置 → 不审核"，
        而且没有任何痕迹。要解绑必须显式走 :meth:`revoke_binding`。

        为什么需要它：撤销是**终态**（保留审计痕迹），于是面板上会积累
        "已撤销"的死行，既点不动也删不掉。清理入口必须存在。
        """
        if not self.ready:
            return 0
        digest = str(code_hash or "").strip().lower()
        if not digest:
            return 0
        try:
            return await asyncio.to_thread(self._delete_binding, digest)
        except Exception as exc:
            _log.warning("[N-Guard] 删除群绑定失败：%s", exc)
            return 0

    def _delete_binding(self, code_hash: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM group_bindings WHERE code_hash=? AND status!=?",
                (code_hash, STATUS_BOUND),
            )
            removed = int(cursor.rowcount or 0)
            if removed:
                self._bump_kv(self._conn, KV_BINDING_VERSION)
            self._conn.commit()
        return removed

    async def binding_version(self) -> int:
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(self._read_kv_int, KV_BINDING_VERSION)
        except Exception:
            return 0

    def _read_kv_int(self, key: str) -> int:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError


def _row_to_dict(row: Any) -> dict[str, Any]:
    return {
        "code_hash": row[0],
        "label": row[1],
        "declared_no": row[2],
        "group_ref": row[3],
        "status": row[4],
        "created_at": row[5],
        "expires_at": row[6],
        "bound_at": row[7],
        "bound_by": row[8],
        "created_by": row[9],
        # 没有这一列的旧库由 _migrate 补上（默认空串 = 未知实例）
        "platform_id": row[10] if len(row) > 10 else "",
    }


__all__ = [
    "KV_BINDING_VERSION",
    "STATUSES",
    "STATUS_BOUND",
    "STATUS_PENDING",
    "STATUS_REVOKED",
    "GroupBindingMixin",
    "normalize_platform_id",
]
