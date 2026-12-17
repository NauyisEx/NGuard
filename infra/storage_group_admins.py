"""**每群管理员名单**的存储 —— 独立 mixin（宿主只登记一行）。

为什么单独一张表，而不是塞进 ``group_policies``（v0.67.0 定案，用户 2026-10-20 要求）
----------------------------------------------------------------------------------------
``group_policies`` 里**有没有这个群的任何一行**，就是"这个群归不归机器人管"的判据
（``infra/grouppolicy.py`` 的 ``is_configured`` → 分发门的 ``group_not_configured``）。
如果为了"给这个群加个管理员"而往那张表写一行，**会顺带把审核打开** ——
用户只想加个人，结果这个群开始被审。这条副作用是硬伤，所以名单单独存。

语义
----
* 名单**按群隔离**：A 群的管理员在 B 群**不生效**；
* 平台下发的群主 / 群管理员角色仍然按群生效（那条本来就没问题）；
* 全局 ``admin_ids`` 保留为"**全局管理员（所有群都认）**"（拍板 G1），
  群内命令**只写本群**，不再写全局。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Iterable

from core.log import get_logger

_log = get_logger()


class GroupAdminMixin:
    """``group_admins`` 表的读写。"""

    async def add_group_admin(
        self, group_ref: str, sender_ref: str, *, added_by: str = ""
    ) -> bool:
        """把某人加进**这个群**的管理员名单。已存在则刷新 ``added_at``。

        Returns:
            ``True`` 表示这次**确实新增了**（幂等：重复添加返回 False）。
            调用方据此决定要不要提示"本来就在名单里"。
        """
        group = str(group_ref or "").strip()
        sender = str(sender_ref or "").strip()
        if not group or not sender:
            return False
        if not getattr(self, "ready", False):
            return False
        try:
            return await asyncio.to_thread(
                self._add_group_admin, group, sender, str(added_by or "")
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 写入群管理员失败：%s", type(exc).__name__)
            return False

    def _add_group_admin(self, group_ref: str, sender_ref: str, added_by: str) -> bool:
        now = time.time()
        with self._lock:
            exists = self._conn.execute(
                "SELECT 1 FROM group_admins WHERE group_ref = ? AND sender_ref = ?",
                (group_ref, sender_ref),
            ).fetchone()
            if exists is not None:
                return False
            self._conn.execute(
                "INSERT INTO group_admins (group_ref, sender_ref, added_at, added_by)"
                " VALUES (?,?,?,?)",
                (group_ref, sender_ref, now, added_by),
            )
            self._conn.commit()
        return True

    async def remove_group_admin(self, group_ref: str, sender_ref: str) -> bool:
        """从**这个群**的名单里移除。返回是否真的删掉了一行。"""
        group = str(group_ref or "").strip()
        sender = str(sender_ref or "").strip()
        if not group or not sender or not getattr(self, "ready", False):
            return False
        try:
            return await asyncio.to_thread(self._remove_group_admin, group, sender)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 移除群管理员失败：%s", type(exc).__name__)
            return False

    def _remove_group_admin(self, group_ref: str, sender_ref: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM group_admins WHERE group_ref = ? AND sender_ref = ?",
                (group_ref, sender_ref),
            )
            self._conn.commit()
            return int(cur.rowcount or 0) > 0

    async def replace_group_admins(
        self, group_ref: str, senders: Iterable[str], *, added_by: str = ""
    ) -> int:
        """**整份替换**这个群的名单（面板"保存"用）。返回最终条数。

        整份替换而不是逐条增删，是因为面板上用户提交的是"我看到的那一整份"——
        按差集算容易在并发下算错，按最终态写更好解释。
        """
        group = str(group_ref or "").strip()
        if not group or not getattr(self, "ready", False):
            return 0
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in senders or ():
            ref = str(item or "").strip()
            if ref and ref not in seen:
                seen.add(ref)
                cleaned.append(ref)
        try:
            return await asyncio.to_thread(
                self._replace_group_admins, group, cleaned, str(added_by or "")
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 保存群管理员名单失败：%s", type(exc).__name__)
            return 0

    def _replace_group_admins(
        self, group_ref: str, senders: list[str], added_by: str
    ) -> int:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "DELETE FROM group_admins WHERE group_ref = ?", (group_ref,)
            )
            self._conn.executemany(
                "INSERT INTO group_admins (group_ref, sender_ref, added_at, added_by)"
                " VALUES (?,?,?,?)",
                [(group_ref, ref, now, added_by) for ref in senders],
            )
            self._conn.commit()
        return len(senders)

    async def list_group_admins(self, group_ref: str) -> list[dict[str, Any]]:
        """某个群的名单（按加入时间升序）。读失败返回空并留 warning，**不抛**。"""
        group = str(group_ref or "").strip()
        if not group or not getattr(self, "ready", False):
            return []
        try:
            return await asyncio.to_thread(self._list_group_admins, group)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取群管理员失败：%s", type(exc).__name__)
            return []

    def _list_group_admins(self, group_ref: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT sender_ref, added_at, added_by FROM group_admins"
                " WHERE group_ref = ? ORDER BY added_at",
                (group_ref,),
            ).fetchall()
        return [
            {
                "sender_ref": str(r[0] or ""),
                "added_at": float(r[1] or 0.0),
                "added_by": str(r[2] or ""),
            }
            for r in rows
        ]

    async def list_all_group_admins(self) -> dict[str, list[str]] | None:
        """全量快照（策略层启动/写入后重载用）。

        Returns:
            ``{群: [成员标识, …]}``；**读失败返回 ``None``**。

        ⚠️ 为什么失败不返回 ``{}``：``{}`` 的语义是"一个管理员都没配"，
        调用方据此**清空快照** —— 那么一次数据库抖动就会让所有群的管理员
        **当场失效**，而且没人知道为什么。``None`` 表示"这次没读到"，
        调用方必须**保留上一份快照**并留 warning。
        """
        if not getattr(self, "ready", False):
            return None
        try:
            return await asyncio.to_thread(self._list_all_group_admins)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取全部群管理员失败：%s", type(exc).__name__)
            return None

    def _list_all_group_admins(self) -> dict[str, list[str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT group_ref, sender_ref FROM group_admins ORDER BY added_at"
            ).fetchall()
        out: dict[str, list[str]] = {}
        for group_ref, sender_ref in rows:
            key = str(group_ref or "")
            ref = str(sender_ref or "")
            if not key or not ref:
                continue
            out.setdefault(key, []).append(ref)
        return out


__all__ = ["GroupAdminMixin"]
