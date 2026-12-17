"""**入群申请**的存储 —— 独立 mixin（宿主只登记一行）。

为什么不复用别的表
------------------
入群申请是"平台给的、需要人做决定、且**非幂等**"的东西：同意一次就是一次。
它既不是消息（``raw_messages``），也不是处置动作的证据（``action_evidence``，
那张表是"今天处置了几条"的统计口径，混进去会让数字失真）。

幂等怎么保证（v0.67.1 重做）
----------------------------
平台接口没有幂等键，前端按钮也挡不住重复提交（本项目**全仓没有 nonce**）。
所以"只能批一次"必须落在库里：``status`` 的条件更新就是那张票 ——

    pending → processing   （``claim_join_request``：只有 pending 能抢到）
    processing → approved / declined / failed
    超时没人收尾 → 回到 pending（``reclaim_stale_join_requests``）

★★ 而"重复拉取不堆行"这一半，v0.67.0 用错了键：**平台返回的 ``join_request_id``
每次拉取都会变**（实测同一条申请连续拉 5 次 → 5 个互不相同的 160 字符值），
于是 ``UNIQUE(group_ref, join_request_id)`` 形同虚设 ⇒ 用户每点一次「从平台刷新」
就多一行（真机现场：9 行里 2 组重复，各 4/5 行）。

现在改成 ``UNIQUE(group_ref, dedup_key)``，``dedup_key = 成员|申请时刻``
（见 :func:`core.join_request_key.dedup_key_of`）。``join_request_id`` 降级为
**"最近一次见到的平台令牌"**：批/拒时仍要带给平台，但它**不再用来定位行**。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Iterable, Mapping

from core.join_request_key import dedup_key_of, pick_representative
from core.log import get_logger

_log = get_logger()

#: 终态：这些状态**不会被重复拉取覆盖**，也不会再被抢。
TERMINAL_STATUSES: tuple[str, ...] = ("approved", "declined")
#: 会把行"锁住"的状态：重复拉取时不许改回 pending（否则正在处理的那条会被重置）。
LOCKED_STATUSES: tuple[str, ...] = ("processing",) + TERMINAL_STATUSES
#: 清理时"已处理"包含的状态（``failed`` 也算已处理：它已经试过一次、结论留在库里）。
HANDLED_STATUSES: tuple[str, ...] = ("approved", "declined", "failed")

#: 一次性迁移的幂等标记（写进 ``kv``）。
KV_JOIN_REQUESTS_V2_MIGRATED = "join_requests_v2_migrated"


class JoinRequestMixin:
    """``join_requests`` 表的读写与状态流转。"""

    # -- 写：拉取入库 -------------------------------------------------------

    async def upsert_join_requests(
        self, group_ref: str, items: Iterable[Mapping[str, Any]]
    ) -> int:
        """把平台拉到的一批申请写进库（幂等）。返回**影响的行数**。

        * 新申请 ⇒ 插一行 ``pending``；
        * 已有且仍是 ``pending`` / ``failed`` ⇒ 更新展示字段（理由可能变），状态回到 ``pending``；
        * 已有且是 ``processing`` / ``approved`` / ``declined`` ⇒ **只更新展示字段**，
          状态**保持原样**（不能让一次刷新把"正在处理"重置成"待处理"）。

        ★ 幂等键是 ``dedup_key``（成员 + 申请时刻），不是平台的 ``join_request_id``
        —— 后者每次拉取都会变（见模块 docstring）。算不出 ``dedup_key`` 的行**跳过**
        并由调用方计数（``refresh_join`` 会把条数如实报出去，不静默丢）。
        """
        group = str(group_ref or "").strip()
        if not group or not getattr(self, "ready", False):
            return 0
        rows = [dict(item) for item in (items or ()) if isinstance(item, Mapping)]
        rows = [r for r in rows if str(r.get("dedup_key") or "").strip()]
        if not rows:
            return 0
        try:
            return await asyncio.to_thread(self._upsert_join_requests, group, rows)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 入群申请入库失败：%s", type(exc).__name__)
            return 0

    def _upsert_join_requests(
        self, group_ref: str, rows: list[dict[str, Any]]
    ) -> int:
        now = time.time()
        affected = 0
        with self._lock:
            for row in rows:
                join_request_id = str(row.get("join_request_id") or "").strip()
                raw = row.get("raw")
                raw_text = ""
                if raw is not None:
                    try:
                        raw_text = json.dumps(raw, ensure_ascii=False)[:8000]
                    except (TypeError, ValueError):
                        raw_text = ""
                self._conn.execute(
                    "INSERT INTO join_requests ("
                    " group_ref, dedup_key, join_request_id, member_ref, username, apply_at,"
                    " apply_source, invited_by, risk_tips, verify_text, status,"
                    " seen_at, raw) VALUES (?,?,?,?,?,?,?,?,?,?, 'pending', ?,?)"
                    " ON CONFLICT(group_ref, dedup_key) DO UPDATE SET"
                    #: ★ 平台令牌**每次都变** ⇒ 每次刷新都把它更新成最新的那个，
                    #: 批/拒时用它是新鲜的（旧值可能已被平台判无效）。
                    "  join_request_id=excluded.join_request_id,"
                    "  member_ref=excluded.member_ref, username=excluded.username,"
                    "  apply_at=excluded.apply_at, apply_source=excluded.apply_source,"
                    "  invited_by=excluded.invited_by, risk_tips=excluded.risk_tips,"
                    "  verify_text=excluded.verify_text, seen_at=excluded.seen_at,"
                    "  raw=excluded.raw,"
                    #: 只把"待处理 / 上次失败"的拉回 pending；处理中与终态保持原样。
                    "  status=CASE WHEN join_requests.status IN"
                    "    ('processing','approved','declined')"
                    "    THEN join_requests.status ELSE 'pending' END",
                    (
                        group_ref,
                        str(row.get("dedup_key") or ""),
                        join_request_id,
                        str(row.get("member_ref") or ""),
                        str(row.get("username") or ""),
                        float(row.get("apply_at") or 0.0),
                        str(row.get("apply_source") or ""),
                        str(row.get("invited_by") or ""),
                        str(row.get("risk_tips") or ""),
                        str(row.get("verify_text") or ""),
                        now,
                        raw_text,
                    ),
                )
                affected += 1
            self._conn.commit()
        return affected

    # -- 读 -----------------------------------------------------------------

    async def list_join_requests(
        self,
        *,
        group_ref: str = "",
        statuses: Iterable[str] | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """列出申请（默认全部状态，按申请时间倒序）。读失败返回空并留 warning。"""
        group = str(group_ref or "").strip()
        if not group or not getattr(self, "ready", False):
            return []
        wanted = tuple(str(s) for s in (statuses or ()) if str(s))
        try:
            return await asyncio.to_thread(
                self._list_join_requests, group, wanted, max(1, min(200, int(limit)))
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取入群申请失败：%s", type(exc).__name__)
            return []

    def _list_join_requests(
        self, group_ref: str, statuses: tuple[str, ...], limit: int
    ) -> list[dict[str, Any]]:
        sql = (
            "SELECT id, join_request_id, member_ref, username, apply_at, apply_source,"
            " invited_by, risk_tips, verify_text, status, result_code, result_detail,"
            " decided_at, decided_from, seen_at"
            " FROM join_requests WHERE group_ref = ?"
        )
        params: list[Any] = [group_ref]
        if statuses:
            sql += " AND status IN (%s)" % ",".join("?" * len(statuses))
            params.extend(statuses)
        sql += " ORDER BY apply_at DESC, id DESC LIMIT ?"
        params.append(int(limit))
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            out.append(
                {
                    #: ★ v0.67.1：**行标识就是这个自增 id**（前端拿它调 decide）。
                    #: 不能再用 `join_request_id` —— 它每次拉取都变（见模块 docstring）。
                    "id": int(r[0] or 0),
                    "join_request_id": str(r[1] or ""),
                    "member_ref": str(r[2] or ""),
                    "username": str(r[3] or ""),
                    "apply_at": float(r[4] or 0.0),
                    "apply_source": str(r[5] or ""),
                    "invited_by": str(r[6] or ""),
                    "risk_tips": str(r[7] or ""),
                    "verify_text": str(r[8] or ""),
                    "status": str(r[9] or ""),
                    "result_code": str(r[10] or ""),
                    "result_detail": str(r[11] or ""),
                    "decided_at": float(r[12] or 0.0),
                    "decided_from": str(r[13] or ""),
                    "seen_at": float(r[14] or 0.0),
                }
            )
        return out

    async def get_join_request(self, group_ref: str, row_id: int) -> dict[str, Any] | None:
        """按**行 id** 取一条（``decide`` 用：平台令牌与成员标识都从行里取，不信前端）。"""
        group = str(group_ref or "").strip()
        try:
            ident = int(row_id or 0)
        except (TypeError, ValueError):
            return None
        if not group or ident <= 0 or not getattr(self, "ready", False):
            return None
        try:
            return await asyncio.to_thread(self._get_join_request, group, ident)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取单条入群申请失败：%s", type(exc).__name__)
            return None

    def _get_join_request(self, group_ref: str, row_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, join_request_id, member_ref, username, status"
                " FROM join_requests WHERE group_ref = ? AND id = ?",
                (group_ref, row_id),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": int(row[0] or 0),
            "join_request_id": str(row[1] or ""),
            "member_ref": str(row[2] or ""),
            "username": str(row[3] or ""),
            "status": str(row[4] or ""),
        }

    async def count_join_requests(self, group_ref: str, status: str = "pending") -> int:
        group = str(group_ref or "").strip()
        if not group or not getattr(self, "ready", False):
            return 0
        try:
            return await asyncio.to_thread(self._count_join_requests, group, status)
        except Exception:  # noqa: BLE001
            return 0

    def _count_join_requests(self, group_ref: str, status: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM join_requests WHERE group_ref = ? AND status = ?",
                (group_ref, status),
            ).fetchone()
        return int((row or (0,))[0] or 0)

    # -- 状态流转（幂等的唯一保证） -----------------------------------------

    async def claim_join_request(self, group_ref: str, row_id: int, *, by: str = "") -> bool:
        """**抢占**一条申请：``pending → processing``。返回是否抢到。

        ★ 这是"只批一次"的唯一保证：抢不到（``rowcount == 0``）说明它
        已经在处理 / 已经被处理 —— 调用方必须**直接拒绝**，不许再调平台。
        ⚠️ 定位用**行 id**（v0.67.1）。platform ``join_request_id`` 每次都变，
        拿它当条件会在"刷新之后"抢不到一条其实还待处理的行。
        """
        group = str(group_ref or "").strip()
        try:
            ident = int(row_id or 0)
        except (TypeError, ValueError):
            return False
        if not group or ident <= 0 or not getattr(self, "ready", False):
            return False
        try:
            return await asyncio.to_thread(self._claim_join_request, group, ident, by)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 抢占入群申请失败：%s", type(exc).__name__)
            return False

    def _claim_join_request(self, group_ref: str, row_id: int, by: str) -> bool:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE join_requests SET status='processing', decided_at=?, decided_from=?"
                " WHERE group_ref = ? AND id = ? AND status = 'pending'",
                (now, str(by or ""), group_ref, row_id),
            )
            self._conn.commit()
            return int(cur.rowcount or 0) > 0

    async def finish_join_request(
        self,
        group_ref: str,
        row_id: int,
        *,
        status: str,
        code: str = "",
        detail: str = "",
        by: str = "",
    ) -> bool:
        """收尾：``processing → approved / declined / failed``。返回是否真的改到了。"""
        group = str(group_ref or "").strip()
        try:
            ident = int(row_id or 0)
        except (TypeError, ValueError):
            return False
        target = str(status or "").strip()
        if not group or ident <= 0 or not target or not getattr(self, "ready", False):
            return False
        try:
            return await asyncio.to_thread(
                self._finish_join_request, group, ident, target, code, detail, by
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 入群申请收尾失败：%s", type(exc).__name__)
            return False

    def _finish_join_request(
        self, group_ref: str, row_id: int, status: str, code: str, detail: str, by: str
    ) -> bool:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "UPDATE join_requests SET status=?, result_code=?, result_detail=?,"
                " decided_at=?, decided_from=?"
                " WHERE group_ref = ? AND id = ? AND status = 'processing'",
                (
                    status,
                    str(code or ""),
                    str(detail or "")[:500],
                    now,
                    str(by or ""),
                    group_ref,
                    row_id,
                ),
            )
            self._conn.commit()
            return int(cur.rowcount or 0) > 0

    async def reclaim_stale_join_requests(self, *, older_than_seconds: float = 120.0) -> int:
        """把"卡在处理中"的行放回 pending（进程被杀 / 平台无响应时用）。返回条数。"""
        if not getattr(self, "ready", False):
            return 0
        try:
            return await asyncio.to_thread(
                self._reclaim_stale_join_requests, max(1.0, float(older_than_seconds))
            )
        except Exception:  # noqa: BLE001
            return 0

    def _reclaim_stale_join_requests(self, older_than_seconds: float) -> int:
        cutoff = time.time() - older_than_seconds
        with self._lock:
            cur = self._conn.execute(
                "UPDATE join_requests SET status='pending', result_code='reclaimed'"
                " WHERE status='processing' AND decided_at < ?",
                (cutoff,),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    async def purge_join_requests(self, *, keep_days: int) -> int:
        """按保留期清理**终态**的行（待处理的永远不删）。返回删除行数。"""
        if not getattr(self, "ready", False):
            return 0
        days = max(0, int(keep_days or 0))
        if days <= 0:
            return 0
        try:
            return await asyncio.to_thread(self._purge_join_requests, days)
        except Exception:  # noqa: BLE001
            return 0

    def _purge_join_requests(self, keep_days: int) -> int:
        cutoff = time.time() - keep_days * 86400.0
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM join_requests WHERE status IN ('approved','declined','failed')"
                " AND decided_at > 0 AND decided_at < ?",
                (cutoff,),
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    # -- 用户主动清理（v0.67.1 新增：用户问"我怎么清掉历史审批数据"） -----------

    async def purge_join_history(self, group_ref: str, *, scope: str) -> dict[str, int]:
        """清理**本群**的审批记录。返回 ``{deleted, kept_pending, kept_processing}``。

        两个范围（都是**用户显式点的**，不自动发生）：

        * ``handled``：只删**已处理**的（``approved`` / ``declined`` / ``failed``）；
          待处理与处理中的**一条都不动**（保护住"还没决定的事"）。
        * ``all``：本群的申请**全删**（含待处理 / 处理中）—— 这是"清空"，
          界面上必须二次确认；删掉之后平台下次拉取会**重新写回来**（这是事实，
          界面要说清楚，否则用户以为"清掉了就不会再来"）。

        失败返回全 0 并把异常类型交给调用方（页面会显示"清理失败"而不是"删了 0 条"）。
        """
        group = str(group_ref or "").strip()
        mode = str(scope or "").strip().lower()
        if not group or mode not in ("handled", "all") or not getattr(self, "ready", False):
            return {"deleted": 0, "kept_pending": 0, "kept_processing": 0}
        return await asyncio.to_thread(self._purge_join_history, group, mode)

    def _purge_join_history(self, group_ref: str, scope: str) -> dict[str, int]:
        with self._lock:
            if scope == "all":
                cur = self._conn.execute(
                    "DELETE FROM join_requests WHERE group_ref = ?", (group_ref,)
                )
            else:
                cur = self._conn.execute(
                    "DELETE FROM join_requests WHERE group_ref = ?"
                    " AND status IN ('approved','declined','failed')",
                    (group_ref,),
                )
            deleted = int(cur.rowcount or 0)
            self._conn.commit()
            kept = {"pending": 0, "processing": 0}
            for status in kept:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM join_requests WHERE group_ref = ? AND status = ?",
                    (group_ref, status),
                ).fetchone()
                kept[status] = int((row or (0,))[0] or 0)
        return {
            "deleted": deleted,
            "kept_pending": kept["pending"],
            "kept_processing": kept["processing"],
        }


# ---------------------------------------------------------------------------
# 一次性迁移（v0.67.1）：补 dedup_key、合并历史重复行、换掉唯一索引
# ---------------------------------------------------------------------------


def _add_col(conn: Any, table: str, column: str, ddl: str) -> bool:
    """缺列就加。返回是否**真的加了**（调用方据此决定要不要做一次性数据迁移）。"""
    try:
        cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    except Exception:  # noqa: BLE001
        return False
    if column in cols:
        return False
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    return True


def migrate_join_requests_v2(conn: Any) -> dict[str, int]:
    """把 ``join_requests`` 从"按平台令牌去重"搬到"按 (成员, 申请时刻) 去重"。

    为什么必须做（真机缺陷 2026-10-20）：平台令牌每次都变 ⇒ 老库里**已经堆了重复行**
    （现场 9 行、2 组重复）。只改建表语句不够 —— 库里那些重复行会一直挂在列表里，
    用户点「同意」只改一行，其余几行还是「待处理」，看起来像"批了还在、越批越多"。

    四步（**幂等**，失败不动数据的前提是全程一个事务）：
    1. 补 ``dedup_key`` 列并**回填**（与 :func:`core.join_request_key.dedup_key_of` 同一口径，
       时刻统一 ``%.3f``；平台没给时间的退回 ``|id:<令牌>``，再没有就给行级唯一键，
       免得空串在唯一索引里互相冲突）；
    2. 按 ``(group_ref, dedup_key)`` 分组，每组选一条**代表**（终态 > 处理中 > 失败 > 待处理），
       把"最近一次见到的平台令牌"与最新展示字段搬到代表行，**删掉其余行**；
    3. 删掉旧索引 ``idx_join_requests_uniq``（它建在不稳定的键上，留着会误导）；
    4. 建新唯一索引 ``idx_join_requests_dedup``；写 ``kv`` 标记，下次启动直接跳过。

    Returns:
        ``{"before": 行数, "after": 行数, "merged": 删除的行数, "column_added": 0/1}``。
    """
    report = {"before": 0, "after": 0, "merged": 0, "column_added": 0}
    try:
        marker = conn.execute(
            "SELECT 1 FROM kv WHERE key = ?", (KV_JOIN_REQUESTS_V2_MIGRATED,)
        ).fetchone()
        if marker is not None:
            return report
    except Exception:  # noqa: BLE001
        return report

    added = _add_col(conn, "join_requests", "dedup_key", "TEXT NOT NULL DEFAULT ''")
    report["column_added"] = 1 if added else 0

    # 1) 回填（只补空键）。口径必须与 dedup_key_of **逐字一致**：
    #    - 有申请时刻 ⇒ `成员|<三位小数>`
    #    - 否则有令牌 ⇒ `成员|id:<令牌>`
    #    - 都没有 ⇒ `成员|row:<行号>`（唯一，避免空串互相冲突）
    conn.execute(
        "UPDATE join_requests SET dedup_key = CASE"
        " WHEN apply_at > 0 THEN member_ref || '|' || printf('%.3f', apply_at)"
        " WHEN join_request_id <> '' THEN member_ref || '|id:' || join_request_id"
        " ELSE member_ref || '|row:' || id END"
        " WHERE dedup_key = ''"
    )

    # 2) 合并重复行
    #: 用 ``sqlite3.Row`` 取值（而不是依赖宿主连接当前的 row_factory）——
    #: 迁移动的是别人的连接，**不许**顺手改它的全局行为；用完恢复原样。
    import sqlite3

    prev_factory = conn.row_factory
    conn.row_factory = sqlite3.Row
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT id, group_ref, dedup_key, join_request_id, member_ref, username,"
                " apply_at, apply_source, invited_by, risk_tips, verify_text, status,"
                " result_code, result_detail, decided_at, decided_from, seen_at, raw"
                " FROM join_requests ORDER BY id"
            )
        ]
    finally:
        conn.row_factory = prev_factory
    report["before"] = len(rows)
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault((row["group_ref"], row["dedup_key"]), []).append(row)

    merged = 0
    for (_group, _key), items in groups.items():
        if len(items) < 2:
            continue
        rep = pick_representative(items)
        latest = max(items, key=lambda r: float(r.get("seen_at") or 0.0))
        drop = [int(r["id"]) for r in items if int(r["id"]) != int(rep.get("id") or 0)]
        #: ⚠️ **先删后改**：老库里 `UNIQUE(group_ref, join_request_id)` 还在，
        #: 若先把代表行的令牌改成"最新那个"，而握着那个令牌的行还没删 ⇒
        #: `UNIQUE constraint failed` ⇒ 整个 initialize() 失败、store 变 not ready
        #: （实测：老库升级后列表直接空了）。顺序反过来就没有这个问题。
        if drop:
            conn.execute(
                "DELETE FROM join_requests WHERE id IN (%s)" % ",".join("?" * len(drop)),
                tuple(drop),
            )
            merged += len(drop)
        conn.execute(
            "UPDATE join_requests SET join_request_id=?, username=?, apply_at=?,"
            " apply_source=?, invited_by=?, risk_tips=?, verify_text=?, raw=?,"
            " status=?, result_code=?, result_detail=?, decided_at=?, decided_from=?,"
            " seen_at=? WHERE id=?",
            (
                str(latest.get("join_request_id") or ""),
                str(latest.get("username") or ""),
                float(latest.get("apply_at") or 0.0),
                str(latest.get("apply_source") or ""),
                str(latest.get("invited_by") or ""),
                str(latest.get("risk_tips") or ""),
                str(latest.get("verify_text") or ""),
                str(latest.get("raw") or ""),
                str(rep.get("status") or "pending"),
                str(rep.get("result_code") or ""),
                str(rep.get("result_detail") or ""),
                float(rep.get("decided_at") or 0.0),
                str(rep.get("decided_from") or ""),
                float(latest.get("seen_at") or 0.0),
                int(rep.get("id") or 0),
            ),
        )
    report["merged"] = merged

    # 3) 换索引
    conn.execute("DROP INDEX IF EXISTS idx_join_requests_uniq")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_join_requests_dedup"
        " ON join_requests (group_ref, dedup_key)"
    )
    report["after"] = int(
        (conn.execute("SELECT COUNT(*) FROM join_requests").fetchone() or (0,))[0] or 0
    )
    conn.execute(
        "INSERT INTO kv (key, value) VALUES (?, '1')"
        " ON CONFLICT(key) DO UPDATE SET value='1'",
        (KV_JOIN_REQUESTS_V2_MIGRATED,),
    )
    conn.commit()
    if report["merged"]:
        _log.info(
            "[N-Guard] 入群申请去重键迁移：%d 行 → %d 行（合并重复 %d 行）",
            report["before"], report["after"], report["merged"],
        )
    return report


__all__ = [
    "HANDLED_STATUSES",
    "JoinRequestMixin",
    "KV_JOIN_REQUESTS_V2_MIGRATED",
    "LOCKED_STATUSES",
    "TERMINAL_STATUSES",
    "migrate_join_requests_v2",
]
