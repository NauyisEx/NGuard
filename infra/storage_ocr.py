"""OCR 结果持久化 —— 每张图片一条，供盘查“这张图识别出了什么/命中哪张表”。

用户 2026-11-04 明确要求：
* OCR 文本必须入库做盘查；
* 保留期**跟随原始记录（raw）的保留期**，不单独设；
* 删除必须跟 raw 一样留下 ``deletion_audit``（由维护任务统一记录）。

线程模型与其它 storage mixin 一致：同步 sqlite 操作全部丢到线程池；
**读方法不抛**，写失败返回 0/False，由上层留痕，绝不拖塌审核。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Iterable, Mapping

from core.log import get_logger

_log = get_logger()

#: 状态码（面板/证据都按这些值展示，不要写自由文本）。
STATUS_OK = "ok"
STATUS_TIMEOUT = "timeout"
STATUS_ERROR = "error"
STATUS_SKIPPED = "skipped"

_MAX_TEXT_CHARS = 200_000


class OcrResultMixin:
    """``ocr_results`` 表的读写/清理。"""

    async def add_ocr_result(
        self,
        *,
        ts: float | None = None,
        group_ref: str = "",
        sender_ref: str = "",
        platform: str = "",
        message_id: str = "",
        image_index: int = 0,
        image_sha256: str = "",
        engine: str = "",
        engine_version: str = "",
        profile: str = "",
        status: str = STATUS_OK,
        text: str = "",
        confidence: float | None = None,
        elapsed_ms: int = 0,
        matched_list_ids: Iterable[int] = (),
        detail: str | Mapping[str, Any] = "",
    ) -> int:
        """写一条 OCR 结果，返回自增 id；存储未就绪/失败返回 0。"""
        if not getattr(self, "ready", False):
            return 0
        raw_text = str(text or "")
        if len(raw_text) > _MAX_TEXT_CHARS:
            raw_text = raw_text[:_MAX_TEXT_CHARS]
        try:
            matched = sorted({int(x) for x in matched_list_ids if str(x).strip()})
        except Exception:
            matched = []
        detail_text = (
            json.dumps(detail, ensure_ascii=False, sort_keys=True)
            if isinstance(detail, Mapping)
            else str(detail or "")
        )
        try:
            return int(
                await asyncio.to_thread(
                    self._insert_ocr_result,
                    float(ts if ts is not None else time.time()),
                    str(group_ref or ""),
                    str(sender_ref or ""),
                    str(platform or ""),
                    str(message_id or ""),
                    max(0, int(image_index or 0)),
                    str(image_sha256 or ""),
                    str(engine or ""),
                    str(engine_version or ""),
                    str(profile or ""),
                    str(status or STATUS_OK),
                    raw_text,
                    len(raw_text),
                    None if confidence is None else float(confidence),
                    max(0, int(elapsed_ms or 0)),
                    json.dumps(matched, ensure_ascii=False),
                    detail_text,
                )
                or 0
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] OCR 结果写入失败：%s", type(exc).__name__)
            return 0

    async def list_ocr_results(
        self,
        *,
        message_id: str | None = None,
        group_ref: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict]:
        """按消息/群查 OCR 结果（新的在前）；读失败返回空列表。"""
        if not getattr(self, "ready", False):
            return []
        try:
            rows = await asyncio.to_thread(
                self._query_ocr_results,
                None if message_id is None else str(message_id),
                str(group_ref or ""),
                max(1, min(500, int(limit))),
                max(0, int(offset)),
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] OCR 结果读取失败：%s", type(exc).__name__)
            return []
        return [_ocr_row(row) for row in rows]

    async def get_ocr_results_for_message(
        self, message_id: str, group_ref: str = ""
    ) -> list[dict]:
        """原始记录详情用：取某条消息的所有 OCR 结果（按图片下标）。"""
        if not str(message_id or "").strip():
            return []
        rows = await self.list_ocr_results(
            message_id=str(message_id), group_ref=str(group_ref or ""), limit=100
        )
        return sorted(rows, key=lambda r: int(r.get("image_index") or 0))

    async def count_ocr_results(self) -> int:
        """当前 OCR 结果总条数（清理审计用；读失败返回 0）。"""
        if not getattr(self, "ready", False):
            return 0
        try:
            return int(await asyncio.to_thread(self._count_ocr_results) or 0)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] OCR 结果计数失败：%s", type(exc).__name__)
            return 0

    async def purge_ocr_results(self, before: float | None = None) -> int:
        """删除 ``ts < cutoff`` 的 OCR 结果；``before=None`` 用存储保留期。

        与 raw 清理共用 ``_retention_days``（用户要求：OCR 文本保留期跟 raw 一致）。
        """
        if not getattr(self, "ready", False):
            return 0
        cutoff = (
            float(before)
            if before is not None
            else time.time() - float(getattr(self, "_retention_days", 90) or 90) * 86400.0
        )
        try:
            return int(await asyncio.to_thread(self._purge_ocr_results_before, cutoff) or 0)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] OCR 结果清理失败：%s", type(exc).__name__)
            return 0

    async def purge_ocr_results_all(self) -> int:
        """清空 OCR 结果（面板数据清理用）；返回删除条数。"""
        if not getattr(self, "ready", False):
            return 0
        try:
            return int(await asyncio.to_thread(self._purge_ocr_results_all) or 0)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] OCR 结果全量清理失败：%s", type(exc).__name__)
            return 0

    # -- 同步实现（to_thread） ------------------------------------------------

    _OCR_COLS = (
        "id, ts, group_ref, sender_ref, platform, message_id, image_index,"
        " image_sha256, engine, engine_version, profile, status, text,"
        " char_count, confidence, elapsed_ms, matched_list_ids, detail"
    )

    def _insert_ocr_result(
        self,
        ts: float,
        group_ref: str,
        sender_ref: str,
        platform: str,
        message_id: str,
        image_index: int,
        image_sha256: str,
        engine: str,
        engine_version: str,
        profile: str,
        status: str,
        text: str,
        char_count: int,
        confidence: float | None,
        elapsed_ms: int,
        matched_list_ids: str,
        detail: str,
    ) -> int:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO ocr_results (ts, group_ref, sender_ref, platform,"
                " message_id, image_index, image_sha256, engine, engine_version,"
                " profile, status, text, char_count, confidence, elapsed_ms,"
                " matched_list_ids, detail)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    ts, group_ref, sender_ref, platform, message_id, image_index,
                    image_sha256, engine, engine_version, profile, status, text,
                    char_count, confidence, elapsed_ms, matched_list_ids, detail,
                ),
            )
            self._conn.commit()
            return int(cur.lastrowid or 0)

    def _query_ocr_results(
        self, message_id: str | None, group_ref: str, limit: int, offset: int
    ) -> list[Any]:
        clauses: list[str] = []
        params: list[Any] = []
        if message_id is not None:
            clauses.append("message_id = ?")
            params.append(message_id)
        if group_ref:
            clauses.append("group_ref = ?")
            params.append(group_ref)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        params.extend([int(limit), int(offset)])
        with self._lock:
            return self._conn.execute(
                f"SELECT {self._OCR_COLS} FROM ocr_results{where}"
                " ORDER BY ts DESC, id DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()

    def _count_ocr_results(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM ocr_results").fetchone()[0])

    def _purge_ocr_results_before(self, cutoff: float) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM ocr_results WHERE ts < ?", (float(cutoff),)
            )
            self._conn.commit()
            return int(cur.rowcount or 0)

    def _purge_ocr_results_all(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM ocr_results")
            self._conn.commit()
            return int(cur.rowcount or 0)


def _ocr_row(row: Any) -> dict:
    try:
        matched = json.loads(str(row[16] or "[]"))
        if not isinstance(matched, list):
            matched = []
    except Exception:
        matched = []
    try:
        detail = json.loads(str(row[17] or ""))
    except Exception:
        detail = str(row[17] or "")
    return {
        "id": int(row[0] or 0),
        "ts": float(row[1] or 0.0),
        "group_ref": str(row[2] or ""),
        "sender_ref": str(row[3] or ""),
        "platform": str(row[4] or ""),
        "message_id": str(row[5] or ""),
        "image_index": int(row[6] or 0),
        "image_sha256": str(row[7] or ""),
        "engine": str(row[8] or ""),
        "engine_version": str(row[9] or ""),
        "profile": str(row[10] or ""),
        "status": str(row[11] or ""),
        "text": str(row[12] or ""),
        "char_count": int(row[13] or 0),
        "confidence": None if row[14] is None else float(row[14]),
        "elapsed_ms": int(row[15] or 0),
        "matched_list_ids": [int(x) for x in matched if str(x).lstrip("-").isdigit()],
        "detail": detail,
    }


__all__ = [
    "OcrResultMixin",
    "STATUS_ERROR",
    "STATUS_OK",
    "STATUS_SKIPPED",
    "STATUS_TIMEOUT",
]
