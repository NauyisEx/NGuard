"""判定留痕的读写（`judge_calls` 表）—— 独立 mixin，理由见文件头。

为什么单独一张表（而不是往 `raw_messages` 加列）
------------------------------------------------
1. **1:N**：一条消息可能被调多次（重试 / 降级 / 补判），列存不下；
2. **写入时刻不同**：`raw_archive` 阶段在 `judge` **之前**跑（`after="collect"`），
   往那一行补写需要 UPDATE + 回传行号，比"另写一行"脆弱；
3. **可单独清/单独统计**：体积增长与原始记录互不牵连。

关联键（K1：只按 message_id 精确关联，**空就不猜**）
--------------------------------------------------
「原始记录」那行与这里的行都来自**同一次入站报文**，所以
`(platform_id, group_ref, message_id)` 在 live 流量里是一致的。
历史上有过"平台在同一条消息上给两个标识"的实测（见 docs），
所以 `message_id` 为空时**不做时间窗近似匹配** —— 宁可界面上写"无法关联"，
也不把 A 消息的判定挂到 B 头上（撤错比撤不了严重得多）。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Mapping

from core.log import get_logger

_log = get_logger()

#: 单行原文的兜底上限（配置读不到时用它；正常走 `advanced.judge_trace_max_chars`）。
DEFAULT_REPLY_MAX = 8000

#: 一条消息最多几行（配置读不到时用它；正常走 `advanced.judge_trace_max_calls`）。
DEFAULT_MAX_CALLS = 8

_LIST_COLS = (
    "id, ts, call_ts, platform_id, group_ref, message_id, message_ts, source, ok, reason,"
    " provider_id, used_provider_id, latency_ms, reply_chars, reply, reply_truncated,"
    " parsed_ok, violation, severity, category, judge_reason, image_count"
)


class JudgeCallMixin:
    """`judge_calls` 的写入 / 查询 / 清理。宿主负责连接与锁（`self._conn` / `self._lock`）。"""

    # ------------------------------------------------------------------ 写
    async def add_judge_call(self, **fields: Any) -> int | None:
        """写一行判定留痕。返回行 id；未就绪 / 失败返回 None（**不抛**）。"""
        if not getattr(self, "ready", False):
            return None
        try:
            return await asyncio.to_thread(self._add_judge_call, fields)
        except Exception as exc:  # noqa: BLE001 留痕失败不许影响审核
            _log.warning("[N-Guard] 判定留痕写入失败：%s", type(exc).__name__)
            return None

    def _add_judge_call(self, f: Mapping[str, Any]) -> int:
        reply = str(f.get("reply") or "")
        reply_chars = int(f.get("reply_chars") or len(reply))
        cols = (
            "ts, call_ts, platform, platform_id, group_ref, message_id, message_ts,"
            " source, ok, reason, provider_id, used_provider_id, latency_ms,"
            " reply_chars, reply, reply_truncated, parsed_ok, violation, severity,"
            " category, judge_reason, image_count"
        )
        vals = (
            float(f.get("ts") or time.time()),
            float(f.get("call_ts") or 0.0),
            str(f.get("platform") or ""),
            str(f.get("platform_id") or ""),
            str(f.get("group_ref") or ""),
            str(f.get("message_id") or ""),
            float(f.get("message_ts") or 0.0),
            str(f.get("source") or "live"),
            1 if f.get("ok") else 0,
            str(f.get("reason") or ""),
            str(f.get("provider_id") or ""),
            str(f.get("used_provider_id") or ""),
            int(f.get("latency_ms") or 0),
            reply_chars,
            reply,
            1 if f.get("reply_truncated") else 0,
            1 if f.get("parsed_ok") else 0,
            1 if f.get("violation") else 0,
            int(f.get("severity") or 0),
            str(f.get("category") or ""),
            str(f.get("judge_reason") or ""),
            int(f.get("image_count") or 0),
        )
        marks = ", ".join("?" for _ in vals)
        with self._lock:
            cur = self._conn.execute(
                f"INSERT INTO judge_calls ({cols}) VALUES ({marks})", vals
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    async def add_judge_call_once(self, **fields: Any) -> int | None:
        """写一行**幂等**留痕（靠部分唯一索引 `idx_judge_calls_short_circuit`）。

        只用于 `source='short_circuit'`：同一条消息无论被补写几次，库里只有一行。
        `INSERT OR IGNORE` ⇒ 重复时静默跳过（返回 0），**不是失败**。
        """
        if not getattr(self, "ready", False):
            return None
        try:
            return await asyncio.to_thread(self._add_judge_call_once, fields)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 短路留痕写入失败：%s", type(exc).__name__)
            return None

    def _add_judge_call_once(self, f: Mapping[str, Any]) -> int:
        cols = (
            "ts, call_ts, platform, platform_id, group_ref, message_id, message_ts,"
            " source, ok, reason, provider_id, used_provider_id, latency_ms,"
            " reply_chars, reply, reply_truncated, parsed_ok, violation, severity,"
            " category, judge_reason, image_count"
        )
        vals = (
            float(f.get("ts") or time.time()), float(f.get("call_ts") or 0.0),
            str(f.get("platform") or ""), str(f.get("platform_id") or ""),
            str(f.get("group_ref") or ""), str(f.get("message_id") or ""),
            float(f.get("message_ts") or 0.0), str(f.get("source") or "short_circuit"),
            0, str(f.get("reason") or ""), "", "", 0, 0, "", 0, 0, 0, 0, "", "", 0,
        )
        marks = ", ".join("?" for _ in vals)
        with self._lock:
            cur = self._conn.execute(
                f"INSERT OR IGNORE INTO judge_calls ({cols}) VALUES ({marks})", vals
            )
            self._conn.commit()
            #: ⚠⚠ `lastrowid` 是**连接级**属性：`INSERT OR IGNORE` 被忽略时它仍是上一次的值；
            #: ⇒ 用 `rowcount` 判断，写进去了才给 id。
            return int(cur.lastrowid or 0) if int(cur.rowcount or 0) else 0

    # ------------------------------------------------------------------ 读
    async def list_judge_calls(
        self,
        *,
        platform_id: str = "",
        group_ref: str = "",
        message_id: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """按 **K1** 取某条消息的判定留痕。

        `message_id` 为空 ⇒ **直接返回空列表**（调用方要据此显示"无法关联"，
        不许退化成"全表最近 N 条"那种看起来像命中的东西）。
        """
        if not getattr(self, "ready", False) or not str(message_id or "").strip():
            return []
        try:
            return await asyncio.to_thread(
                self._list_judge_calls, str(platform_id or ""), str(group_ref or ""),
                str(message_id), max(1, min(200, int(limit))),
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取判定留痕失败：%s", type(exc).__name__)
            return []

    def _list_judge_calls(
        self, platform_id: str, group_ref: str, message_id: str, limit: int
    ) -> list[dict[str, Any]]:
        sql = (
            f"SELECT {_LIST_COLS} FROM judge_calls "
            "WHERE message_id = ?"
        )
        params: list[Any] = [message_id]
        if platform_id:
            sql += " AND platform_id = ?"
            params.append(platform_id)
        if group_ref:
            sql += " AND group_ref = ?"
            params.append(group_ref)
        sql += " ORDER BY id ASC LIMIT ?"
        params.append(limit)
        with self._lock:
            rows = self._conn.execute(sql, tuple(params)).fetchall()
        keys = [c.strip() for c in _LIST_COLS.split(",")]
        out: list[dict[str, Any]] = []
        for r in rows:
            item = dict(zip(keys, r))
            for flag in ("ok", "reply_truncated", "parsed_ok", "violation"):
                item[flag] = bool(item.get(flag))
            out.append(item)
        return out

    # ------------------------------------------------------------------ 清理
    async def purge_judge_calls(self, *, before: float) -> int:
        """删掉 `ts < before` 的行（保留期清理走这条）。返回删除条数。"""
        if not getattr(self, "ready", False):
            return 0
        try:
            return await asyncio.to_thread(self._purge_judge_calls, float(before))
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 清理判定留痕失败：%s", type(exc).__name__)
            return 0

    def _purge_judge_calls(self, before: float) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM judge_calls WHERE ts < ?", (before,))
            self._conn.commit()
            return int(cur.rowcount or 0)


__all__ = ["DEFAULT_MAX_CALLS", "DEFAULT_REPLY_MAX", "JudgeCallMixin"]
