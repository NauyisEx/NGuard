"""群资料的持久化（``group_meta`` 表）—— 面板要显示"这个群叫什么、机器人收什么"。

用户的话
--------
> 「QQ开放平台是能够获取到群聊名称的，这个也要显示在控制台当中。」

数据形态
--------
一行一个群，主键是平台给的**不透明 openid**（``group_ref``）。
存的是"上一次从平台取到的结果"，包括 ``code`` / ``detail`` ——
于是面板再次打开时仍能看到"上次为什么没取到"，而不是一片空白。

为什么失败不抛
--------------
持久化只服务于"显示得更清楚"。它坏了绝不该影响审核主流程，
因此读写都吞掉异常并记一条 warning —— **但绝不静默**：
读失败面板退回「未知」，写失败由上层如实反映（见 GroupMetaService.refresh）。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Mapping, Sequence

from core.log import get_logger

_log = get_logger()

#: 群资料版本键（任何一次写入 +1，供上层判断是否要重读）。
KV_GROUPMETA_VERSION = "groupmeta_version"

#: 表列顺序 —— 读写共用，避免两处手写列名漂移。
_COLUMNS: tuple[str, ...] = (
    "group_ref",
    "name",
    "member_num",
    "finger_memo",
    "class_text",
    "tags",
    "recv_msg_setting",
    "member_role",
    "allow_proactive",
    "joined_at",
    "code",
    "detail",
    "updated_at",
)

_SELECT = ", ".join(_COLUMNS)
_PLACEHOLDERS = ", ".join("?" for _ in _COLUMNS)
_UPSERT_SET = ", ".join(f"{col}=excluded.{col}" for col in _COLUMNS if col != "group_ref")


class GroupMetaMixin:
    """``group_meta`` 表的读写。主键是 ``group_ref``（群 openid）。"""

    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    def _bump_kv(self, conn: Any, key: str) -> None:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    # -- 读 ---------------------------------------------------------------

    async def load_group_meta(self) -> dict[str, dict[str, Any]]:
        """一次读出全部群资料，``{group_ref: 记录}``。

        读失败返回**空字典**（面板退回「未知」），不抛异常。
        """
        if not self.ready:
            return {}
        try:
            return await asyncio.to_thread(self._load_group_meta)
        except Exception as exc:
            _log.warning("[N-Guard] 读取群资料失败（面板将显示「未知」）：%s", exc)
            return {}

    def _load_group_meta(self) -> dict[str, dict[str, Any]]:
        assert self._conn is not None
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_SELECT} FROM group_meta"
            ).fetchall()
        return {record["group_ref"]: record for record in map(_record_from_row, rows)}

    async def get_group_meta(self, group_ref: str) -> dict[str, Any] | None:
        """读单个群的资料；没有或不可读时返回 ``None``。"""
        ref = str(group_ref or "")
        if not ref or not self.ready:
            return None
        try:
            return await asyncio.to_thread(self._get_group_meta, ref)
        except Exception as exc:
            _log.warning("[N-Guard] 读取群资料 %s 失败：%s", ref[:12], exc)
            return None

    def _get_group_meta(self, group_ref: str) -> dict[str, Any] | None:
        assert self._conn is not None
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_SELECT} FROM group_meta WHERE group_ref=?", (group_ref,)
            ).fetchone()
        return _record_from_row(row) if row else None

    # -- 写 ---------------------------------------------------------------

    async def save_group_meta(self, rows: Sequence[Mapping[str, Any]]) -> int:
        """**批量** upsert 群资料（一次事务），返回真正写入的条数。

        ``tags`` 用 JSON 序列化；``allow_proactive`` 转成 0/1。
        存储未就绪或缺 ``group_ref`` 的记录返回 0（**上层据此判断"没落盘"**）。
        """
        if not self.ready or not rows:
            return 0
        payload: list[tuple[Any, ...]] = []
        for row in rows:
            ref = str(row.get("group_ref") or "").strip()
            if not ref:
                # 没有群标识无处可存 —— 跳过并留痕，不静默
                _log.warning("[N-Guard] 群资料缺少 group_ref，已跳过一条")
                continue
            payload.append(_payload_from_record(ref, row))
        if not payload:
            return 0
        try:
            return await asyncio.to_thread(self._save_group_meta, payload)
        except Exception as exc:
            _log.warning("[N-Guard] 写入群资料失败：%s", exc)
            return 0

    def _save_group_meta(self, payload: list[tuple[Any, ...]]) -> int:
        assert self._conn is not None
        with self._lock:
            self._conn.executemany(
                f"INSERT INTO group_meta ({_SELECT}) VALUES ({_PLACEHOLDERS})"
                f" ON CONFLICT(group_ref) DO UPDATE SET {_UPSERT_SET}",
                payload,
            )
            self._bump_kv(self._conn, KV_GROUPMETA_VERSION)
            self._conn.commit()
        return len(payload)


def _payload_from_record(ref: str, row: Mapping[str, Any]) -> tuple[Any, ...]:
    """记录 dict → 表行元组。tags 序列化成 JSON 数组文本。"""
    return (
        ref,
        str(row.get("name") or ""),
        int(row.get("member_num") or 0),
        str(row.get("finger_memo") or ""),
        str(row.get("class_text") or ""),
        _encode_tags(row.get("tags")),
        str(row.get("recv_msg_setting") or ""),
        str(row.get("member_role") or ""),
        1 if row.get("allow_proactive") else 0,
        str(row.get("joined_at") or ""),
        str(row.get("code") or ""),
        str(row.get("detail") or ""),
        float(row.get("updated_at") or time.time()),
    )


def _encode_tags(value: Any) -> str:
    if value is None:
        return "[]"
    try:
        return json.dumps([str(item) for item in value], ensure_ascii=False)
    except (TypeError, ValueError):
        _log.warning("[N-Guard] 群标签无法序列化，已按空处理")
        return "[]"


def _decode_tags(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        _log.warning("[N-Guard] 群标签不是合法 JSON，已按空处理")
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]


def _record_from_row(row: Sequence[Any]) -> dict[str, Any]:
    """表行 → 记录 dict（键即列名，tags 反序列化成 list，allow_proactive 转 bool）。"""
    record = dict(zip(_COLUMNS, row))
    return {
        "group_ref": str(record.get("group_ref") or ""),
        "name": str(record.get("name") or ""),
        "member_num": int(record.get("member_num") or 0),
        "finger_memo": str(record.get("finger_memo") or ""),
        "class_text": str(record.get("class_text") or ""),
        "tags": _decode_tags(record.get("tags")),
        "recv_msg_setting": str(record.get("recv_msg_setting") or ""),
        "member_role": str(record.get("member_role") or ""),
        "allow_proactive": bool(record.get("allow_proactive")),
        "joined_at": str(record.get("joined_at") or ""),
        "code": str(record.get("code") or ""),
        "detail": str(record.get("detail") or ""),
        "updated_at": float(record.get("updated_at") or 0.0),
    }


__all__ = ["KV_GROUPMETA_VERSION", "GroupMetaMixin"]
