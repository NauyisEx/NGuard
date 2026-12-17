"""**动作执行证据**的持久化（``action_evidence`` 表）。

为什么必须单独一张表（2026-10-13 安全审计结论）
------------------------------------------------
改造前，处置动作的执行结果 ``ActionResult(ok / code / detail)`` 只流进三处：
trace 诊断、告警邮件正文、自检台页面 —— **一个字都不落库**。
后果是事后**无法回答**最该回答的三个问题：

* 谁被禁言了、禁了多久？（``mute_seconds`` 根本没存）
* 某个动作到底做没做成功？（``ok / code`` 只在当时的邮件里）
* 这次是演练还是真处置？（``dry_run`` 只存在于内存）

这些都是审计与申诉的**原始事实**，必须可查。本表就是唯一的落点。

⚠️ 与 ``violations`` 的取向**刻意不同**
--------------------------------------
``violations`` 只在"判定为违规"时写一条（回答"发生了什么违规"）；
本表在**每一次动作执行后**都写一条（回答"我们对它做了什么、成没成"）。
两者是「判定」与「执行」的两本账，混在一起会让"判了但没执行"查不出来。

★ 成功与失败**都要写**
------------------------
审计的全部意义就在这里：只记成功等于把失败藏起来。
``ok`` 列如实存 0/1，失败行的 ``code / detail`` 同样落盘 —— 复盘时"当时为什么没撤掉"
不需要去翻当天的邮件。

线程模型
--------
写入仍使用宿主共享连接与锁。面板读取在 ``asyncio.to_thread`` 的工作线程中，
使用短生命周期只读连接和查询预算，避免长查询占住消息处理共用锁。内存库测试
回退到宿主连接与锁，不能中断正在执行的 SQLite 查询。
``record_action_evidence`` **永不抛异常** —— 写证据失败绝不能让处置动作看起来失败，
但必须记 warning（可见）。
"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from typing import Any

from core.log import get_logger
from infra.sqlite_page import page_id_query
from infra.sqlite_pagination_count import exact_page_count
from infra.sqlite_read import ReadBudgetExceeded, ReadCancelled, read_connection, read_snapshot

_log = get_logger()

#: ``list_action_evidence`` 的单页条数上限。
#:
#: 为什么钳到 500：面板一拍最多显示这么多行，给更大的值只会让响应变大、
#: 没有实际用处。下限钳到 1 —— ``LIMIT 0`` 会让面板"空白页面"看起来像没数据。
MAX_EVIDENCE_LIMIT = 500
MAX_EVIDENCE_OFFSET = 9_007_199_254_740_991
MAX_EVIDENCE_GROUP_REF = 512


def _evidence_group(value: Any) -> str:
    """Validate the opaque group key before using it in a panel query."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("group_ref must be a string")
    group = value.strip()
    if len(group) > MAX_EVIDENCE_GROUP_REF:
        raise ValueError("group_ref is too long")
    return group


def _evidence_integer(value: Any, name: str) -> int:
    """Parse an integer without silently truncating floats or accepting bools."""
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be an integer")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    return parsed


def _evidence_limit(value: Any) -> int:
    parsed = _evidence_integer(value, "limit")
    return max(1, min(MAX_EVIDENCE_LIMIT, parsed))


def _evidence_offset(value: Any) -> int:
    parsed = _evidence_integer(value, "offset")
    if parsed < 0:
        return 0
    return min(MAX_EVIDENCE_OFFSET, parsed)


def _evidence_snapshot(value: Any) -> int | None:
    if value is None or value == "":
        return None
    parsed = _evidence_integer(value, "snapshot_id")
    if parsed < 0 or parsed > 9_223_372_036_854_775_807:
        raise ValueError("snapshot_id outside SQLite integer range")
    return parsed


def _evidence_cursor(value: Any, name: str) -> int | None:
    if value is None or value == "":
        return None
    parsed = _evidence_integer(value, name)
    if parsed < 1 or parsed > 9_223_372_036_854_775_807:
        raise ValueError(f"{name} outside SQLite integer range")
    return parsed


def _action_evidence_exists(
    conn: Any, group_ref: str, snapshot_id: int, operator: str, cursor_id: int
) -> bool:
    """Check one neighboring row using only private SQL operators."""
    if operator not in ("id <", "id >="):
        raise ValueError("unsupported evidence cursor operator")
    clauses = ["id <= ?", f"{operator} ?"]
    params: list[Any] = [snapshot_id, cursor_id]
    if group_ref:
        clauses.insert(1, "group_ref = ?")
        params.insert(1, group_ref)
    return conn.execute(
        "SELECT 1 FROM action_evidence WHERE " + " AND ".join(clauses) + " LIMIT 1",
        tuple(params),
    ).fetchone() is not None


class ActionEvidenceMixin:
    """``action_evidence`` 表的读写。"""

    #: 由 ``SqliteStore`` 提供。
    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    async def record_action_evidence(
        self,
        *,
        group_ref: str = "",
        sender_ref: str = "",
        message_id: str = "",
        action: str = "",
        ok: bool = False,
        code: str = "",
        detail: str = "",
        mute_seconds: int = 0,
        dry_run: bool = False,
        status: str = "",
    ) -> bool:
        """写一条「动作执行证据」。返回是否**真的写入**。

        Args:
            group_ref: 群标识。
            sender_ref: 发送者标识。
            message_id: 触发消息 ID（证据页与实际记录关联的唯一键）。
            action: 动作名（recall / mute / warn / notify / recall_context）。
            ok: 是否成功。
            code: 结果码。
            detail: 人话说明。
            mute_seconds: 计划禁言秒数。
            dry_run: 是否演练。
            status: ``ok`` / ``skipped`` / ``failed``；空值时按 ok+code 推导。

        ★ 成功、失败、跳过**都要写**（这是审计的全部意义）；跳过不是失败。
        ★ 本方法**永不抛异常**：写证据失败不许让处置动作看起来失败 ——
          但必须记 warning（可见）。

        Returns:
            ``True`` = 确实落盘了；``False`` = 没写成
            （存储未就绪 / 写入失败）—— 调用方据此如实留痕，不许当成成功。
        """
        if not self.ready:
            # 与 add_violation 同一条纪律：未就绪时如实返回 False（禁止假成功），
            # 并留一条 warning —— 否则"证据层悄悄没工作"没人看得见。
            _log.warning(
                "[N-Guard] 动作证据未写入：存储未就绪（action=%s group=%s）",
                action,
                group_ref,
            )
            return False

        status_text = str(status or "").strip().lower()
        if not status_text:
            status_text = "ok" if ok else (
                "skipped"
                if str(code or "") in ("skipped", "suppressed_recent", "dry_run", "disabled", "not_enabled")
                else "failed"
            )
        try:
            await asyncio.to_thread(
                self._insert_action_evidence,
                float(time.time()),
                str(group_ref or ""),
                str(sender_ref or ""),
                str(message_id or ""),
                str(action or ""),
                1 if ok else 0,
                status_text,
                str(code or ""),
                str(detail or ""),
                int(mute_seconds or 0),
                1 if dry_run else 0,
            )
        except Exception as exc:
            # 写证据失败 **不改** 处置动作本身的结论，但必须可见。
            _log.warning("[N-Guard] 动作证据写入失败：%s", type(exc).__name__)
            return False
        return True

    def _insert_action_evidence(
        self,
        ts: float,
        group_ref: str,
        sender_ref: str,
        message_id: str,
        action: str,
        ok: int,
        status: str,
        code: str,
        detail: str,
        mute_seconds: int,
        dry_run: int,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO action_evidence ("
                " ts, group_ref, sender_ref, message_id, action, ok, status, code, detail,"
                " mute_seconds, dry_run"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ts, group_ref, sender_ref, message_id, action, ok, status, code, detail,
                    mute_seconds, dry_run,
                ),
            )
            self._conn.commit()

    async def list_action_evidence(
        self,
        *,
        group_ref: str = "",
        limit: int = 100,
        offset: int = 0,
        cancel_event: Any = None,
    ) -> tuple[list[dict[str, Any]] | None, bool]:
        """Backward-compatible page reader without exposing the snapshot token."""
        rows, has_more, _snapshot_id, _has_newer = await self.list_action_evidence_snapshot(
            group_ref=group_ref, limit=limit, offset=offset,
            snapshot_id=None, cancel_event=cancel_event,
        )
        return rows, has_more

    async def list_action_evidence_snapshot(
        self,
        *,
        group_ref: str = "",
        limit: int = 100,
        offset: int = 0,
        snapshot_id: Any = None,
        before_id: Any = None,
        after_id: Any = None,
        known_count: Any = None,
        cancel_event: Any = None,
    ) -> tuple[list[dict[str, Any]] | None, bool, int | None, bool]:
        """分页读证据（面板用）。返回行、较早页标志、快照 id 与较新页标志。

        ``limit`` 会被钳到 1..500。``group_ref`` 为空时读**全部群**。

        不在这条首屏列表调用里统计全表总数。总量由
        :meth:`count_action_evidence` 单独查询，这样当前页可以先返回。
        每页关联数据通过批量查询补齐，不做逐行相关子查询。

        ``None`` 表示读取失败，空列表表示筛选条件下确实无记录。取消和执行
        超时异常会传回上层，供请求管理器分别报告。
        """
        if not self.ready:
            return None, False, None, False
        try:
            group = _evidence_group(group_ref)
            page_limit = _evidence_limit(limit)
            page_offset = _evidence_offset(offset)
            frozen_id = _evidence_snapshot(snapshot_id)
            older_cursor = _evidence_cursor(before_id, "before_id")
            newer_cursor = _evidence_cursor(after_id, "after_id")
            if older_cursor is not None and newer_cursor is not None:
                raise ValueError("before_id and after_id are mutually exclusive")
            return await asyncio.to_thread(
                self._list_action_evidence,
                group,
                page_limit,
                page_offset,
                frozen_id,
                older_cursor,
                newer_cursor,
                cancel_event,
                known_count,
            )
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 读取动作证据失败：%s", type(exc).__name__)
            return None, False, None, False

    def _list_action_evidence(
        self, group_ref: str, limit: int, offset: int,
        snapshot_id: int | None, before_id: int | None, after_id: int | None,
        cancel_event: Any = None, known_count: Any = None
    ) -> tuple[list[dict[str, Any]] | None, bool, int, bool]:
        with read_snapshot(self, cancel_event=cancel_event) as conn:
            # Pin a consistent read snapshot before both the row id and page
            # query. New inserts after this point cannot push older rows off a
            # later page or inflate this browsing session's total.
            if snapshot_id is None:
                boundary = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) FROM action_evidence"
                ).fetchone()
                if boundary is None:
                    raise RuntimeError("snapshot query returned no row")
                snapshot_id = int(boundary[0] or 0)
            if snapshot_id < 0:
                raise ValueError("snapshot_id must be non-negative")
            where_parts = ["e.id <= ?"]
            params: list[Any] = [snapshot_id]
            if group_ref:
                where_parts.append("e.group_ref = ?")
                params.append(group_ref)
            if before_id is not None:
                where_parts.append("e.id < ?")
                params.append(before_id)
                order = "DESC"
            elif after_id is not None:
                where_parts.append("e.id > ?")
                params.append(after_id)
                order = "ASC"
            else:
                order = "DESC"
            # Locate ids through a narrow index before fetching wide details.
            plain_where = " WHERE " + " AND ".join(where_parts).replace("e.", "")
            def accurate_count():
                return exact_page_count(
                    self, conn, table="action_evidence", where=plain_where, params=tuple(params),
                    group_ref=group_ref, snapshot_id=snapshot_id, unfiltered=True,
                    cancel_event=cancel_event,
                )
            ids, located_older, located_newer = page_id_query(
                conn, table="action_evidence", where=plain_where, params=tuple(params),
                limit=limit, offset=0 if (before_id is not None or after_id is not None) else offset,
                order=order,
                known_count=known_count if before_id is None and after_id is None else None,
                count=accurate_count,
            )
            if ids:
                marks = ",".join("?" for _ in ids)
                fetched = conn.execute(
                    "SELECT e.id, e.ts, e.group_ref, e.sender_ref, e.message_id, e.action,"
                    " e.ok, e.status, e.code, e.detail, e.mute_seconds, e.dry_run"
                    f" FROM action_evidence e WHERE e.id IN ({marks})", tuple(ids)
                ).fetchall()
                by_id = {int(row[0]): row for row in fetched}
                raw_rows = [by_id[row_id] for row_id in ids]
            else:
                raw_rows = []
            has_more = located_older
            raw_rows = raw_rows[:limit]
            if after_id is not None:
                raw_rows.reverse()
            out = [
                {
                    "id": r[0],
                    "ts": float(r[1] or 0.0),
                    "group_ref": str(r[2] or ""),
                    "sender_ref": str(r[3] or ""),
                    "message_id": str(r[4] or ""),
                    "action": str(r[5] or ""),
                    "ok": bool(r[6]),
                    # 老证据可能 status 为空；按 ok+code 兜底，避免 UI 把跳过当失败。
                    "status": str(r[7] or "").strip().lower() or (
                        "ok" if r[6] else (
                            "skipped"
                            if str(r[8] or "") in
                            ("skipped", "suppressed_recent", "dry_run", "disabled", "not_enabled")
                            else "failed"
                        )
                    ),
                    "code": str(r[8] or ""),
                    "detail": str(r[9] or ""),
                    "mute_seconds": int(r[10] or 0),
                    "dry_run": bool(r[11]),
                    "violation_id": None,
                    "message_excerpt": "",
                    "raw_id": None,
                }
                for r in raw_rows
            ]
            self._attach_action_links(out, conn, cancel_event)
            if before_id is not None:
                has_newer = _action_evidence_exists(
                    conn, group_ref, snapshot_id, "id >=", before_id
                )
                has_older = has_more
            elif after_id is not None:
                has_newer = has_more
                has_older = _action_evidence_exists(
                    conn, group_ref, snapshot_id, "id <", after_id
                )
            else:
                has_older = has_more
                has_newer = located_newer
        return out, has_older, snapshot_id, has_newer

    async def count_action_evidence(
        self, *, group_ref: str = "", snapshot_id: Any = None,
        cancel_event: Any = None
    ) -> int | None:
        """准确统计动作证据总量，按群筛选与列表保持同一条件。

        使用 ``(group_ref,id)`` 覆盖索引，无需读取 ``detail`` 等宽列。存储
        未就绪或查询失败返回 ``None``，调用方不得把它显示成 0。取消与预算
        超时传播给请求管理器。
        """
        if not self.ready:
            return None
        try:
            group = _evidence_group(group_ref)
            frozen_id = _evidence_snapshot(snapshot_id)
            return await asyncio.to_thread(
                self._count_action_evidence, group, frozen_id, cancel_event
            )
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 统计动作证据总量失败：%s", type(exc).__name__)
            return None

    def _count_action_evidence(
        self, group_ref: str, snapshot_id: int | None, cancel_event: Any = None
    ) -> int:
        with read_snapshot(self, cancel_event=cancel_event) as conn:
            return exact_page_count(
                self, conn, table="action_evidence", where="", params=(),
                group_ref=group_ref, snapshot_id=snapshot_id, unfiltered=True,
                cancel_event=cancel_event,
            )

    def _attach_action_links(
        self, rows: list[dict[str, Any]], conn: Any = None, cancel_event: Any = None
    ) -> None:
        """给一页证据补「触发消息」关联（**批量查询，不逐行扫表**）。

        必须在只读连接上下文中调用。测试与旧调用可省略连接并使用宿主连接，
        但生产列表路径始终传入本次请求自己的只读连接。
        查询失败只记 warning：证据基础行仍然可用，不因为关联查询失败把整页打空。
        """
        pairs: list[tuple[str, str]] = []
        for row in rows:
            group = str(row.get("group_ref") or "")
            message = str(row.get("message_id") or "")
            if group and message:
                pairs.append((group, message))
        if not pairs:
            return
        db = conn if conn is not None else self._conn
        try:
            violations = self._lookup_latest_links("violations", "text", pairs, db)
            raws = self._lookup_latest_links("raw_messages", "rendered", pairs, db)
        except Exception as exc:
            if cancel_event is not None and cancel_event.is_set():
                raise ReadCancelled("evidence link lookup cancelled") from exc
            if isinstance(exc, sqlite3.OperationalError) and "interrupt" in str(exc).lower():
                # The private connection's progress handler only interrupts on
                # cancellation or the hard query budget. Do not turn either
                # control outcome into a successfully loaded page.
                raise ReadBudgetExceeded("evidence link lookup exceeded its budget") from exc
            _log.warning("[N-Guard] 动作证据关联查询失败（仅保留基础行）：%s", type(exc).__name__)
            return
        for row in rows:
            key = (str(row.get("group_ref") or ""), str(row.get("message_id") or ""))
            violation = violations.get(key)
            raw = raws.get(key)
            if violation is not None:
                row["violation_id"] = violation[0]
                row["message_excerpt"] = violation[1]
            if raw is not None:
                row["raw_id"] = raw[0]
                if not row["message_excerpt"]:
                    row["message_excerpt"] = raw[1]

    def _lookup_latest_links(
        self, table: str, text_col: str, pairs: list[tuple[str, str]], conn: Any = None
    ) -> dict[tuple[str, str], tuple[int, str]]:
        """按 ``(group_ref, message_id)`` 批量取最新一条关联记录。

        ``table`` / ``text_col`` 只由本模块传入固定字面量，不接受外部输入；
        ``group_ref`` / ``message_id`` 全部参数绑定。
        """
        found: dict[tuple[str, str], tuple[int, str]] = {}
        #: 每批 200 对：两个 IN 列表最多 400 个参数，远低于 SQLite 变量上限。
        for start in range(0, len(pairs), 200):
            chunk = pairs[start:start + 200]
            groups = sorted({group for group, _message in chunk if group})
            messages = sorted({message for _group, message in chunk if message})
            if not groups or not messages:
                continue
            gmarks = ",".join("?" for _ in groups)
            mmarks = ",".join("?" for _ in messages)
            sql = (
                f"SELECT id, group_ref, message_id, substr({text_col}, 1, 120)"
                f" FROM {table}"
                f" WHERE group_ref IN ({gmarks}) AND message_id IN ({mmarks})"
                " ORDER BY id DESC"
            )
            chunk_keys = set(chunk)
            db = conn if conn is not None else self._conn
            for r in db.execute(sql, tuple(groups) + tuple(messages)).fetchall():
                key = (str(r[1] or ""), str(r[2] or ""))
                if key in found or key not in chunk_keys:
                    continue
                #: ORDER BY id DESC ⇒ 每个键第一次出现就是最新一条。
                found[key] = (int(r[0]), str(r[3] or ""))
        return found

    async def purge_action_evidence(self, *, before: float) -> int:
        """按保留期删除动作证据，返回实际删除条数。

        ``before`` 是截止时间戳（早于它的删除）。保留期由维护任务读取配置后传入，
        存储层不猜“多少天” —— 与其它保留期清理同一纪律。
        """
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(self._purge_action_evidence, float(before))
        except Exception as exc:
            _log.warning("[N-Guard] 清理过期动作证据失败：%s", type(exc).__name__)
            return 0

    def _purge_action_evidence(self, cutoff: float) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM action_evidence WHERE ts < ?", (cutoff,)
            )
            removed = int(cursor.rowcount or 0)
            self._conn.commit()
        return removed
