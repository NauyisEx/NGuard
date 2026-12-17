"""**群成员名录**的持久化（``group_members`` 表）。

用户 2026-10-05 的诉求
----------------------
> 「QQ机器人能直接获取群内所有群成员的信息吗。我现在想批量设置群成员免审，
>   挨个艾特人太麻烦。能不能给一个页面，给我单个群的批量群成员信息？
>   然后你直接从中点击选择，就可以设置这个人在该群的免审。」

当前名录按收到的群消息积累。完整成员名单与单人成员资料接口受平台内邀权限限制，
本模块不自动调用这些接口。成员资料与角色保存最新消息证据及本地观测时间，
界面可据此解释资料的来源和时效。

为什么每条消息**不直接写库**
----------------------------
群聊消息频率不低，而每条消息一次 ``UPSERT + commit``（还要 ``to_thread``）
是纯浪费：成员名录**不需要秒级精确**（面板查询前会强制刷盘）。
所以 :mod:`infra.member_registry` 做内存聚合、按阈值/间隔批量刷盘，
本模块只负责**纯 SQL**（可单独测，不掺聚合逻辑）。
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import time
from typing import Any, Mapping, Sequence

from core.log import get_logger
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

#: 表内最多保留多少条成员记录。
#:
#: 为什么要有：当前入口只处理群消息，成员记录随着发言持续积累，
#: 长期运行会一直涨。10 万条约几十 MB，对插件是可接受的上限。
DEFAULT_MAX_ROWS = 100_000

#: 单条成员记录的字段顺序 —— 读取时按它 zip 成 dict，**只有这一处定义**。
_COLS = (
    "platform_id", "group_ref", "sender_ref", "sender_name",
    "last_role", "first_seen", "last_seen", "messages",
    "member_nickname", "sender_avatar", "profile_observed_at", "profile_source",
    "role_observed_at", "role_source",
    "profile_message_at", "role_message_at",
)


def _observation_time(value: Any) -> float:
    """未知、无穷大与未来观测时间不进入成员记录。"""
    if type(value) not in {int, float} and not (isinstance(value, str) and len(value) <= 64):
        return 0.0
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return result if math.isfinite(result) and 0 < result <= time.time() + 300 else 0.0


def _source(value: Any, allowed: set[str]) -> str:
    return value if isinstance(value, str) and value in allowed else ""


class GroupMemberMixin:
    """``group_members`` 表的读写。"""

    #: 由 ``SqliteStore`` 提供。
    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    # ------------------------------------------------------------------
    # 写入（批量）
    # ------------------------------------------------------------------

    async def upsert_group_members(
        self, records: Sequence[Mapping[str, Any]]
    ) -> int:
        """批量写入/更新成员记录，返回**实际处理的条数**。

        每条 ``record`` 需要：``platform_id / group_ref / sender_ref / sender_name /
        last_role / first_seen / last_seen / messages``（``messages`` 是**增量**）。

        合并语义（都是"取更可靠的那个"，不是简单覆盖）：

        * ``sender_name`` / ``last_role``：新值**非空才覆盖** ——
          平台有时不给名字，用空串盖掉已有的名字会让名录变成一片空白；
        * ``last_seen``：取 ``MAX`` —— 消息可能乱序到达，
          直接覆盖会让"最近出现时间"倒退；
        * ``first_seen``：取 ``MIN``（同理）；
        * ``messages``：**累加**。

        失败返回 0（不改任何记录），并记日志 —— 与其它存储方法的纪律一致：
        绝不假成功，也绝不把异常抛给领域层。
        """
        if not self.ready or not isinstance(records, (list, tuple)) or not records:
            return 0
        if len(records) > 5000:
            return 0
        rows: list[tuple] = []
        for item in records:
            if not isinstance(item, Mapping):
                return 0
            try:
                platform_id = sanitize_member_ref(item.get("platform_id"))
                group_ref = sanitize_member_ref(item.get("group_ref"))
                sender_ref = sanitize_member_ref(item.get("sender_ref"))
                if not platform_id or not group_ref or not sender_ref:
                    return 0
                name = sanitize_text(item.get("sender_name"), max_len=64)
                nickname = sanitize_text(item.get("member_nickname"), max_len=64)
                avatar = sanitize_avatar_url(item.get("sender_avatar"))
                role = item.get("last_role")
                role = role if isinstance(role, str) and role in {"member", "admin", "owner"} else ""
                profile_time = _observation_time(item.get("profile_observed_at"))
                role_time = _observation_time(item.get("role_observed_at"))
                profile_message_at = _observation_time(item.get("profile_message_at"))
                role_message_at = _observation_time(item.get("role_message_at"))
                profile_source = _source(item.get("profile_source"), {
                    PROFILE_SOURCE_GROUP_MESSAGE, PROFILE_SOURCE_QQ_GROUP_MESSAGE,
                })
                role_source = _source(item.get("role_source"), {
                    ROLE_SOURCE_GROUP_MESSAGE, ROLE_SOURCE_QQ_GROUP_MESSAGE,
                })
                if not (name or nickname or avatar) or not profile_source or not profile_time or not profile_message_at:
                    name, nickname, avatar = "", "", ""
                    profile_time, profile_message_at, profile_source = 0.0, 0.0, ""
                if not role or not role_source or not role_time or not role_message_at:
                    role = ""
                    role_time, role_message_at, role_source = 0.0, 0.0, ""
                if any(
                    type(item.get(field)) not in {int, float}
                    and not (isinstance(item.get(field), str) and len(item.get(field)) <= 64)
                    for field in ("first_seen", "last_seen")
                ):
                    return 0
                first_seen = float(item.get("first_seen") or 0.0)
                last_seen = float(item.get("last_seen") or 0.0)
                if not math.isfinite(first_seen) or not math.isfinite(last_seen):
                    return 0
                if first_seen < 0 or last_seen < first_seen or last_seen > time.time() + 300:
                    return 0
                messages = item.get("messages")
                if type(messages) is not int or not 0 <= messages <= 2**31 - 1:
                    return 0
                rows.append(
                    (
                        platform_id, group_ref, sender_ref,
                        nickname or name,
                        role,
                        first_seen, last_seen,
                        messages,
                        nickname, avatar, profile_time, profile_source,
                        role_time, role_source,
                        profile_message_at, role_message_at,
                    )
                )
            except Exception as exc:
                _log.warning("[N-Guard] 群成员名录批次校验失败：%s", type(exc).__name__)
                return 0
        if not rows:
            return 0
        try:
            return await asyncio.to_thread(self._upsert_members, rows)
        except Exception as exc:
            _log.warning("[N-Guard] 写入群成员名录失败：%s", type(exc).__name__)
            return 0

    def _upsert_members(self, rows: Sequence[tuple]) -> int:
        # Compare the platform message timestamp first. Replayed old messages
        # can arrive later and therefore have a newer local observation time.
        profile_newer = (
            "excluded.profile_source <> '' AND ("
            "excluded.profile_message_at > group_members.profile_message_at OR ("
            "excluded.profile_message_at = group_members.profile_message_at AND "
            "excluded.profile_observed_at >= group_members.profile_observed_at))"
        )
        role_newer = (
            "excluded.role_source <> '' AND ("
            "excluded.role_message_at > group_members.role_message_at OR ("
            "excluded.role_message_at = group_members.role_message_at AND "
            "excluded.role_observed_at >= group_members.role_observed_at))"
        )
        sql = (
            "INSERT INTO group_members ("
            " platform_id, group_ref, sender_ref, sender_name,"
            " last_role, first_seen, last_seen, messages,"
            " member_nickname, sender_avatar, profile_observed_at, profile_source,"
            " role_observed_at, role_source, profile_message_at, role_message_at"
            ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
            " ON CONFLICT(platform_id, group_ref, sender_ref) DO UPDATE SET"
            # 名字与角色：**非空才覆盖**（平台偶发不给名字）
            "   sender_name = CASE WHEN excluded.sender_name <> ''"
            f"                     AND ({profile_newer})"
            "                THEN excluded.sender_name ELSE group_members.sender_name END,"
            "   last_role = CASE WHEN excluded.last_role <> ''"
            f"                     AND ({role_newer})"
            "                THEN excluded.last_role ELSE group_members.last_role END,"
            "   member_nickname = CASE WHEN excluded.member_nickname <> ''"
            f"                     AND ({profile_newer})"
            "                THEN excluded.member_nickname ELSE group_members.member_nickname END,"
            "   sender_avatar = CASE WHEN excluded.sender_avatar <> ''"
            f"                     AND ({profile_newer})"
            "                THEN excluded.sender_avatar ELSE group_members.sender_avatar END,"
            f"   profile_source = CASE WHEN {profile_newer}"
            "                THEN excluded.profile_source ELSE group_members.profile_source END,"
            f"   role_source = CASE WHEN {role_newer}"
            "                THEN excluded.role_source ELSE group_members.role_source END,"
            f"   profile_observed_at = CASE WHEN {profile_newer}"
            " THEN excluded.profile_observed_at ELSE group_members.profile_observed_at END,"
            f"   role_observed_at = CASE WHEN {role_newer}"
            " THEN excluded.role_observed_at ELSE group_members.role_observed_at END,"
            f"   profile_message_at = CASE WHEN {profile_newer}"
            " THEN excluded.profile_message_at ELSE group_members.profile_message_at END,"
            f"   role_message_at = CASE WHEN {role_newer}"
            " THEN excluded.role_message_at ELSE group_members.role_message_at END,"
            # 时间取 MIN/MAX：消息可能乱序到达，覆盖会让时间轴倒退
            "   first_seen = MIN(group_members.first_seen, excluded.first_seen),"
            "   last_seen = MAX(group_members.last_seen, excluded.last_seen),"
            "   messages = group_members.messages + excluded.messages"
        )
        with self._lock:
            with self._conn:
                self._conn.executemany(sql, rows)
        return len(rows)

    async def trim_group_members(self, max_rows: int = DEFAULT_MAX_ROWS) -> int:
        """把表裁到 ``max_rows``，多余的从**最久没出现**的开始删。返回删除条数。

        为什么按 ``last_seen`` 而不是插入顺序：名录的价值在于"最近谁在说话"，
        一个两年没出现过的成员记录留着没有意义，而它对用户来说还占着列表。
        """
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(self._trim_members, max(1, int(max_rows)))
        except Exception as exc:
            _log.warning("[N-Guard] 裁剪群成员名录失败：%s", type(exc).__name__)
            return 0

    def _trim_members(self, max_rows: int) -> int:
        with self._lock:
            total = int(
                self._conn.execute("SELECT COUNT(*) FROM group_members").fetchone()[0]
            )
            if total <= max_rows:
                return 0
            cut = total - max_rows
            cursor = self._conn.execute(
                "DELETE FROM group_members WHERE rowid IN ("
                " SELECT rowid FROM group_members ORDER BY last_seen ASC LIMIT ?"
                ")",
                (cut,),
            )
            removed = int(cursor.rowcount or 0)
            self._conn.commit()
        return removed

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    @staticmethod
    def _member_source(group_ref: str, refs: Sequence[str] | None) -> tuple[str, tuple]:
        """免审名单作只读查询来源，未观测者保留空资料，避免名单项丢失。"""
        if refs is None:
            return "group_members", ()
        if (not sanitize_member_ref(group_ref) or not isinstance(refs, (list, tuple))
                or len(refs) > 50_000 or any(
                    not isinstance(ref, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,64}", ref) is None
                    for ref in refs
                )):
            return "(SELECT * FROM group_members WHERE 0) AS group_members", ()
        columns = []
        numeric = {"first_seen", "last_seen", "messages", "profile_observed_at",
                   "role_observed_at", "profile_message_at", "role_message_at"}
        for column in _COLS:
            if column == "sender_ref":
                columns.append("requested.value AS sender_ref")
            elif column == "group_ref":
                columns.append("? AS group_ref")
            else:
                fallback = "0" if column in numeric else "''"
                columns.append(f"COALESCE(observed.{column}, {fallback}) AS {column}")
        # json_each is already used by raw-message queries. One bound JSON
        # parameter also supports old SQLite builds with a 999-variable limit.
        source = (
            f"(SELECT {', '.join(columns)} FROM json_each(?) AS requested"
            " LEFT JOIN group_members AS observed ON observed.rowid = ("
            " SELECT candidate.rowid FROM group_members AS candidate"
            " WHERE candidate.group_ref = ? AND candidate.sender_ref = requested.value"
            " ORDER BY candidate.last_seen DESC, candidate.messages DESC, candidate.platform_id ASC LIMIT 1"
            ")"
            ") AS group_members"
        )
        return source, (group_ref, json.dumps(list(dict.fromkeys(refs))), group_ref)

    @staticmethod
    def _member_where(group_ref: str, query: str, role: str = "") -> tuple[str, tuple]:
        """拼 WHERE。**全参数绑定**。"""
        clauses: list[str] = []
        params: list[Any] = []
        if group_ref:
            clauses.append("group_ref = ?")
            params.append(group_ref)
        wanted = sanitize_member_role_filter(role)
        if wanted is None:
            clauses.append("0 = 1")
        elif wanted == "unknown":
            clauses.append("(last_role IS NULL OR last_role NOT IN ('owner','admin','member'))")
        elif wanted:
            clauses.append("last_role = ?")
            params.append(wanted)
        token = str(query or "").strip()
        if token:
            # 昵称与标识都能搜 —— 用户手上可能只有其中一个
            clauses.append("(sender_name LIKE ? OR sender_ref LIKE ?)")
            like = f"%{token}%"
            params.extend([like, like])
        sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return sql, tuple(params)

    async def list_group_members(
        self,
        *,
        group_ref: str = "",
        limit: int = 100,
        offset: int = 0,
        query: str = "",
        role: str = "",
        refs: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        """按群列出成员，**默认按最近出现时间倒序**（最活跃/最新的人在最上面）。"""
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(
                self._list_members, str(group_ref or ""), max(1, min(1000, int(limit))),
                max(0, int(offset)), str(query or ""), role, refs,
            )
        except Exception as exc:
            _log.warning("[N-Guard] 读取群成员名录失败：%s", type(exc).__name__)
            return []

    def _list_members(
        self, group_ref: str, limit: int, offset: int, query: str, role: str = "",
        refs: Sequence[str] | None = None,
    ) -> list[dict[str, Any]]:
        source, source_params = self._member_source(group_ref, refs)
        where, params = self._member_where(group_ref, query, role)
        sql = (
            f"SELECT {', '.join(_COLS)} FROM {source}{where}"
            " ORDER BY last_seen DESC, messages DESC, platform_id ASC, sender_ref ASC LIMIT ? OFFSET ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, source_params + params + (limit, offset)).fetchall()
        return [dict(zip(_COLS, row)) for row in rows]

    async def count_group_members(
        self, *, group_ref: str = "", query: str = "", until: float | None = None,
        role: str = "",
        refs: Sequence[str] | None = None,
    ) -> int:
        """统计成员数。

        ``until`` 给"保留期外有多少人"用（``last_seen < until``）——
        与 :meth:`purge_group_members` 的 ``before`` 是**同一个判据**
        （都用"最近一次出现"判新旧）。两处口径必须一致，
        否则面板说"保留期外 30 条"、实际清了 25 条，用户会以为清除漏了。
        """
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(
                self._count_members, str(group_ref or ""), str(query or ""), until, role, refs
            )
        except Exception as exc:
            _log.warning("[N-Guard] 统计群成员失败：%s", type(exc).__name__)
            return 0

    def _count_members(
        self, group_ref: str, query: str, until: float | None = None, role: str = "",
        refs: Sequence[str] | None = None,
    ) -> int:
        source, source_params = self._member_source(group_ref, refs)
        where, params = self._member_where(group_ref, query, role)
        if until is not None:
            joiner = " AND " if where else " WHERE "
            where = where + joiner + "last_seen < ?"
            params = params + (float(until),)
        with self._lock:
            return int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM {source}{where}", source_params + params
                ).fetchone()[0]
            )

    async def member_groups(self) -> list[dict[str, Any]]:
        """哪些群有成员记录（面板选群用），附人数与最近活跃时间。"""
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._member_groups)
        except Exception as exc:
            _log.warning("[N-Guard] 列出有成员记录的群失败：%s", type(exc).__name__)
            return []

    def _member_groups(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT group_ref, COUNT(*), MAX(last_seen) FROM group_members"
                " GROUP BY group_ref ORDER BY MAX(last_seen) DESC LIMIT 500"
            ).fetchall()
        return [
            {"group_ref": r[0], "count": int(r[1]), "last_ts": r[2]} for r in rows
        ]

    async def get_group_members(
        self, refs: Sequence[str], *, group_ref: str
    ) -> list[dict[str, Any]]:
        """按标识**批量**取成员（面板"已选中的这些人现在是什么状态"用）。

        为什么要批量：勾选 20 个人再逐个查会发 20 次查询。
        一次 ``IN (?,?,…)`` 就够 —— 参数个数有上限（SQLite 默认 999），
        所以调用方给的列表要先截断。
        """
        clean = [str(r or "").strip() for r in (refs or ()) if str(r or "").strip()]
        clean = clean[:900]
        if not self.ready or not clean:
            return []
        try:
            return await asyncio.to_thread(self._get_members, clean, str(group_ref or ""))
        except Exception as exc:
            _log.warning("[N-Guard] 批量读取群成员失败：%s", type(exc).__name__)
            return []

    def _get_members(self, refs: Sequence[str], group_ref: str) -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in refs)
        sql = (
            f"SELECT {', '.join(_COLS)} FROM group_members"
            f" WHERE group_ref = ? AND sender_ref IN ({marks})"
        )
        with self._lock:
            rows = self._conn.execute(sql, (group_ref, *refs)).fetchall()
        return [dict(zip(_COLS, row)) for row in rows]

    # ------------------------------------------------------------------
    # 清理
    # ------------------------------------------------------------------

    async def purge_group_members(
        self, *, all: bool = False, before: float | None = None, group_ref: str = ""
    ) -> int:
        """删除成员记录。**默认什么都不删**（与违规记录/原始消息同一条纪律）。

        范围必须显式指定其一：``all=True`` / ``before=<时间戳>`` / ``group_ref=<群>``。
        """
        if not self.ready:
            return 0
        if not all and before is None and not group_ref:
            _log.warning(
                "[N-Guard] 拒绝清理群成员名录：未指定范围"
                "（需要 all=True / before=时间戳 / group_ref=群标识 之一）"
            )
            return 0
        try:
            return await asyncio.to_thread(
                self._purge_members, bool(all), before, str(group_ref or "")
            )
        except Exception as exc:
            _log.warning("[N-Guard] 清理群成员名录失败：%s", type(exc).__name__)
            return 0

    def _purge_members(self, all_records: bool, before: float | None, group_ref: str) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if before is not None:
            # 与其它表一致：用"最近一次出现"判断新旧
            clauses.append("last_seen < ?")
            params.append(float(before))
        if group_ref:
            clauses.append("group_ref = ?")
            params.append(group_ref)
        if all_records and not clauses:
            sql = "DELETE FROM group_members"
        else:
            sql = "DELETE FROM group_members WHERE " + " AND ".join(clauses)
        with self._lock:
            cursor = self._conn.execute(sql, tuple(params))
            removed = int(cursor.rowcount or 0)
            self._conn.commit()
        return removed


__all__ = ["DEFAULT_MAX_ROWS", "GroupMemberMixin"]
