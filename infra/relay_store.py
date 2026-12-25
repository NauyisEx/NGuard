"""模型调用管理的持久化：配置、按线路隔离的密钥与聚合统计。"""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from core.log import get_logger

_log = get_logger()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS relay_meta (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS relay_routes (
    id                  TEXT PRIMARY KEY,
    name                TEXT NOT NULL,
    base_url            TEXT NOT NULL,
    model               TEXT NOT NULL,
    protocol            TEXT NOT NULL,
    text_enabled        INTEGER NOT NULL DEFAULT 1,
    vision_enabled      INTEGER NOT NULL DEFAULT 0,
    concurrency         INTEGER NOT NULL DEFAULT 4,
    timeout_seconds     REAL NOT NULL DEFAULT 30,
    allow_private       INTEGER NOT NULL DEFAULT 0,
    enabled             INTEGER NOT NULL DEFAULT 1,
    generation          INTEGER NOT NULL DEFAULT 1,
    position            INTEGER NOT NULL DEFAULT 0,
    last_test_at        REAL NOT NULL DEFAULT 0,
    last_test_ok        INTEGER NOT NULL DEFAULT 0,
    last_test_code      TEXT NOT NULL DEFAULT '',
    last_test_latency_ms INTEGER NOT NULL DEFAULT 0,
    created_at          REAL NOT NULL,
    updated_at          REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS relay_route_secrets (
    route_id   TEXT PRIMARY KEY,
    api_key    TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS relay_metrics_minute (
    route_id              TEXT NOT NULL,
    generation            INTEGER NOT NULL,
    modality              TEXT NOT NULL,
    size_band             TEXT NOT NULL,
    bucket_ts             INTEGER NOT NULL,
    ok_count              INTEGER NOT NULL DEFAULT 0,
    invalid_count         INTEGER NOT NULL DEFAULT 0,
    timeout_count         INTEGER NOT NULL DEFAULT 0,
    rate_limit_count      INTEGER NOT NULL DEFAULT 0,
    network_count         INTEGER NOT NULL DEFAULT 0,
    http_error_count      INTEGER NOT NULL DEFAULT 0,
    content_filter_count  INTEGER NOT NULL DEFAULT 0,
    config_error_count    INTEGER NOT NULL DEFAULT 0,
    latency_bins          TEXT NOT NULL DEFAULT '[]',
    latency_sum_ms        REAL NOT NULL DEFAULT 0,
    extra_count           INTEGER NOT NULL DEFAULT 0,
    fallback_count        INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (route_id, generation, modality, size_band, bucket_ts)
);
CREATE INDEX IF NOT EXISTS idx_relay_metrics_time
    ON relay_metrics_minute(bucket_ts);
CREATE INDEX IF NOT EXISTS idx_relay_metrics_route_time
    ON relay_metrics_minute(route_id, generation, modality, bucket_ts);
"""

_COUNT_FIELDS = (
    "ok_count",
    "invalid_count",
    "timeout_count",
    "rate_limit_count",
    "network_count",
    "http_error_count",
    "content_filter_count",
    "config_error_count",
    "extra_count",
    "fallback_count",
)


class RelayRevisionConflict(RuntimeError):
    """控制台读取后配置已被其他操作修改。"""


class RelayStore:
    """独立的 SQLite 连接，使用与主库相同的 WAL 数据库文件。"""

    def __init__(self, db_path: str | Path) -> None:
        self._path = Path(db_path)
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._ready = False

    @property
    def ready(self) -> bool:
        return self._ready and self._conn is not None

    async def initialize(self) -> bool:
        if self.ready:
            return True
        try:
            await asyncio.to_thread(self._connect)
            return True
        except Exception as exc:  # noqa: BLE001 - 持久化失败由上层如实回报
            _log.warning("[N-Guard] 模型调用管理存储初始化失败：%s", type(exc).__name__)
            return False

    def _connect(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self._path), check_same_thread=False, timeout=10.0
        )
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.executescript(_SCHEMA)
            conn.commit()
        except Exception:
            conn.close()
            raise
        with self._lock:
            self._conn = conn
            self._ready = True

    async def close(self) -> None:
        conn = self._conn
        if conn is None:
            return
        try:
            await asyncio.to_thread(self._close, conn)
        except Exception:
            _log.debug("[N-Guard] 关闭模型调用管理存储连接失败", exc_info=True)

    def _close(self, conn: sqlite3.Connection) -> None:
        with self._lock:
            if self._conn is not conn:
                return
            try:
                conn.close()
            finally:
                self._conn = None
                self._ready = False

    # -- 元数据与配置 -----------------------------------------------------

    async def load_state(self) -> tuple[int, dict[str, Any], list[dict[str, Any]], dict[str, str]]:
        if not self.ready:
            return 0, {}, [], {}
        return await asyncio.to_thread(self._load_state)

    def _load_state(self) -> tuple[int, dict[str, Any], list[dict[str, Any]], dict[str, str]]:
        with self._lock:
            assert self._conn is not None
            meta = {
                str(row["key"]): str(row["value"])
                for row in self._conn.execute("SELECT key, value FROM relay_meta").fetchall()
            }
            route_rows = [
                dict(row)
                for row in self._conn.execute(
                    "SELECT * FROM relay_routes ORDER BY position, created_at, id"
                ).fetchall()
            ]
            secret_rows = self._conn.execute(
                "SELECT route_id, api_key FROM relay_route_secrets"
            ).fetchall()
        try:
            revision = max(0, int(meta.get("revision", "0")))
        except ValueError:
            revision = 0
        try:
            policy = json.loads(meta.get("policy", "{}"))
            if not isinstance(policy, dict):
                policy = {}
        except Exception:
            _log.warning("[N-Guard] 中转站调度策略不是合法 JSON，已按无效配置处理")
            policy = {}
        route_secrets = {
            str(row["route_id"]): str(row["api_key"] or "") for row in secret_rows
        }
        return revision, policy, route_rows, route_secrets

    def _revision_in_tx(self, conn: sqlite3.Connection) -> int:
        row = conn.execute(
            "SELECT value FROM relay_meta WHERE key='revision'"
        ).fetchone()
        try:
            return max(0, int(row[0])) if row else 0
        except (TypeError, ValueError):
            return 0

    def _check_revision(self, conn: sqlite3.Connection, expected: int) -> int:
        current = self._revision_in_tx(conn)
        if int(expected) != current:
            raise RelayRevisionConflict("配置已被其他页面修改，请刷新后重试")
        return current + 1

    def _set_revision(self, conn: sqlite3.Connection, revision: int, now: float) -> None:
        conn.execute(
            "INSERT INTO relay_meta(key, value, updated_at) VALUES('revision', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (str(int(revision)), now),
        )

    async def save_policy(
        self,
        policy: Mapping[str, Any],
        *,
        expected_revision: int,
        now: float | None = None,
    ) -> int:
        if not self.ready:
            raise RuntimeError("存储未就绪")
        return await asyncio.to_thread(self._save_policy, dict(policy), int(expected_revision), now)

    def _save_policy(
        self, policy: dict[str, Any], expected_revision: int, now: float | None
    ) -> int:
        payload = json.dumps(policy, ensure_ascii=False, separators=(",", ":"))
        timestamp = time.time() if now is None else float(now)
        with self._lock:
            assert self._conn is not None
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                revision = self._check_revision(conn, expected_revision)
                self._set_revision(conn, revision, timestamp)
                conn.execute(
                    "INSERT INTO relay_meta(key, value, updated_at) VALUES('policy', ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (payload, timestamp),
                )
                conn.commit()
                return revision
            except Exception:
                conn.rollback()
                raise

    async def save_route(
        self,
        payload: Mapping[str, Any],
        *,
        route_id: str,
        expected_revision: int,
        now: float | None = None,
    ) -> dict[str, Any]:
        if not self.ready:
            raise RuntimeError("存储未就绪")
        return await asyncio.to_thread(
            self._save_route, dict(payload), str(route_id or ""), int(expected_revision), now
        )

    def _save_route(
        self,
        payload: dict[str, Any],
        route_id: str,
        expected_revision: int,
        now: float | None,
    ) -> dict[str, Any]:
        timestamp = time.time() if now is None else float(now)
        with self._lock:
            assert self._conn is not None
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                revision = self._check_revision(conn, expected_revision)
                existing = None
                if route_id:
                    existing = conn.execute(
                        "SELECT * FROM relay_routes WHERE id=?", (route_id,)
                    ).fetchone()
                    if existing is None:
                        raise KeyError("线路不存在")
                else:
                    route_id = secrets.token_hex(8)
                identity_changed = False
                if existing is None:
                    generation = 1
                    position_row = conn.execute(
                        "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM relay_routes"
                    ).fetchone()
                    position = int(position_row["p"] if position_row else 0)
                    conn.execute(
                        "INSERT INTO relay_routes("
                        "id,name,base_url,model,protocol,text_enabled,vision_enabled,"
                        "concurrency,timeout_seconds,allow_private,enabled,generation,position,"
                        "last_test_at,last_test_ok,last_test_code,last_test_latency_ms,"
                        "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,0,0,'',0,?,?)",
                        (
                            route_id,
                            payload["name"],
                            payload["base_url"],
                            payload["model"],
                            payload["protocol"],
                            1 if payload["text_enabled"] else 0,
                            1 if payload["vision_enabled"] else 0,
                            int(payload["concurrency"]),
                            float(payload["timeout_seconds"]),
                            1 if payload["allow_private"] else 0,
                            1 if payload["enabled"] else 0,
                            generation,
                            position,
                            timestamp,
                            timestamp,
                        ),
                    )
                else:
                    generation = int(existing["generation"])
                    position = int(existing["position"])
                    identity_changed = any(
                        (
                            str(existing["base_url"]) != payload["base_url"],
                            str(existing["model"]) != payload["model"],
                            str(existing["protocol"]) != payload["protocol"],
                            bool(existing["text_enabled"]) != bool(payload["text_enabled"]),
                            bool(existing["vision_enabled"]) != bool(payload["vision_enabled"]),
                        )
                    )
                    if identity_changed:
                        generation += 1
                    conn.execute(
                        "UPDATE relay_routes SET name=?,base_url=?,model=?,protocol=?,"
                        "text_enabled=?,vision_enabled=?,concurrency=?,timeout_seconds=?,"
                        "allow_private=?,enabled=?,generation=?,last_test_at=0,last_test_ok=0,"
                        "last_test_code='',last_test_latency_ms=0,updated_at=? WHERE id=?",
                        (
                            payload["name"],
                            payload["base_url"],
                            payload["model"],
                            payload["protocol"],
                            1 if payload["text_enabled"] else 0,
                            1 if payload["vision_enabled"] else 0,
                            int(payload["concurrency"]),
                            float(payload["timeout_seconds"]),
                            1 if payload["allow_private"] else 0,
                            1 if payload["enabled"] else 0,
                            generation,
                            timestamp,
                            route_id,
                        ),
                    )
                api_key = str(payload.get("api_key") or "")
                if api_key:
                    conn.execute(
                        "INSERT INTO relay_route_secrets(route_id, api_key, updated_at) VALUES(?,?,?) "
                        "ON CONFLICT(route_id) DO UPDATE SET api_key=excluded.api_key, "
                        "updated_at=excluded.updated_at",
                        (route_id, api_key, timestamp),
                    )
                self._set_revision(conn, revision, timestamp)
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        return {
            "route_id": route_id,
            "generation": generation,
            "position": position,
            "identity_changed": identity_changed,
            "revision": revision,
        }

    async def set_route_enabled(
        self,
        route_id: str,
        enabled: bool,
        *,
        expected_revision: int,
        now: float | None = None,
    ) -> int:
        if not self.ready:
            raise RuntimeError("存储未就绪")
        return await asyncio.to_thread(
            self._set_route_enabled, str(route_id), bool(enabled), int(expected_revision), now
        )

    def _set_route_enabled(
        self, route_id: str, enabled: bool, expected_revision: int, now: float | None
    ) -> int:
        timestamp = time.time() if now is None else float(now)
        with self._lock:
            assert self._conn is not None
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                revision = self._check_revision(conn, expected_revision)
                cursor = conn.execute(
                    "UPDATE relay_routes SET enabled=?,updated_at=? WHERE id=?",
                    (1 if enabled else 0, timestamp, route_id),
                )
                if cursor.rowcount != 1:
                    raise KeyError("线路不存在")
                self._set_revision(conn, revision, timestamp)
                conn.commit()
                return revision
            except Exception:
                conn.rollback()
                raise

    async def delete_route(
        self,
        route_id: str,
        *,
        delete_stats: bool,
        expected_revision: int,
        now: float | None = None,
    ) -> int:
        if not self.ready:
            raise RuntimeError("存储未就绪")
        return await asyncio.to_thread(
            self._delete_route, str(route_id), bool(delete_stats), int(expected_revision), now
        )

    def _delete_route(
        self, route_id: str, delete_stats: bool, expected_revision: int, now: float | None
    ) -> int:
        timestamp = time.time() if now is None else float(now)
        with self._lock:
            assert self._conn is not None
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                revision = self._check_revision(conn, expected_revision)
                cursor = conn.execute("DELETE FROM relay_routes WHERE id=?", (route_id,))
                if cursor.rowcount != 1:
                    raise KeyError("线路不存在")
                conn.execute("DELETE FROM relay_route_secrets WHERE route_id=?", (route_id,))
                if delete_stats:
                    conn.execute("DELETE FROM relay_metrics_minute WHERE route_id=?", (route_id,))
                self._set_revision(conn, revision, timestamp)
                conn.commit()
                return revision
            except Exception:
                conn.rollback()
                raise

    async def record_test(
        self,
        route_id: str,
        *,
        ok: bool,
        code: str,
        latency_ms: int,
        now: float | None = None,
    ) -> None:
        if not self.ready or not route_id:
            return
        await asyncio.to_thread(
            self._record_test, str(route_id), bool(ok), str(code), int(latency_ms), now
        )

    def _record_test(
        self, route_id: str, ok: bool, code: str, latency_ms: int, now: float | None
    ) -> None:
        timestamp = time.time() if now is None else float(now)
        with self._lock:
            assert self._conn is not None
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE relay_routes SET last_test_at=?,last_test_ok=?,last_test_code=?,"
                    "last_test_latency_ms=? WHERE id=?",
                    (timestamp, 1 if ok else 0, code[:80], max(0, latency_ms), route_id),
                )
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    # -- 聚合统计 ---------------------------------------------------------

    async def upsert_metrics(self, rows: Sequence[Mapping[str, Any]]) -> int:
        if not self.ready or not rows:
            return 0
        return await asyncio.to_thread(self._upsert_metrics, [dict(r) for r in rows])

    def _upsert_metrics(self, rows: list[dict[str, Any]]) -> int:
        with self._lock:
            assert self._conn is not None
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                for row in rows:
                    incoming = [max(0, int(value or 0)) for value in (row.get("latency_bins") or [])]
                    existing = conn.execute(
                        "SELECT latency_bins FROM relay_metrics_minute WHERE route_id=? AND generation=? "
                        "AND modality=? AND size_band=? AND bucket_ts=?",
                        (
                            str(row["route_id"]), int(row["generation"]), str(row["modality"]),
                            str(row["size_band"]), int(row["bucket_ts"]),
                        ),
                    ).fetchone()
                    if existing is not None:
                        try:
                            old_bins = json.loads(existing[0] or "[]")
                        except Exception:
                            old_bins = []
                        merged = [0] * max(len(incoming), len(old_bins))
                        for index in range(len(merged)):
                            merged[index] = int(old_bins[index] if index < len(old_bins) else 0) + int(
                                incoming[index] if index < len(incoming) else 0
                            )
                        incoming = merged
                    bins = json.dumps(incoming, separators=(",", ":"))
                    conn.execute(
                        "INSERT INTO relay_metrics_minute("
                        "route_id,generation,modality,size_band,bucket_ts,"
                        "ok_count,invalid_count,timeout_count,rate_limit_count,network_count,"
                        "http_error_count,content_filter_count,config_error_count,"
                        "latency_bins,latency_sum_ms,extra_count,fallback_count"
                        ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                        "ON CONFLICT(route_id,generation,modality,size_band,bucket_ts) DO UPDATE SET "
                        "ok_count=ok_count+excluded.ok_count,"
                        "invalid_count=invalid_count+excluded.invalid_count,"
                        "timeout_count=timeout_count+excluded.timeout_count,"
                        "rate_limit_count=rate_limit_count+excluded.rate_limit_count,"
                        "network_count=network_count+excluded.network_count,"
                        "http_error_count=http_error_count+excluded.http_error_count,"
                        "content_filter_count=content_filter_count+excluded.content_filter_count,"
                        "config_error_count=config_error_count+excluded.config_error_count,"
                        "latency_bins=excluded.latency_bins,"
                        "latency_sum_ms=latency_sum_ms+excluded.latency_sum_ms,"
                        "extra_count=extra_count+excluded.extra_count,"
                        "fallback_count=fallback_count+excluded.fallback_count",
                        (
                            str(row["route_id"]),
                            int(row["generation"]),
                            str(row["modality"]),
                            str(row["size_band"]),
                            int(row["bucket_ts"]),
                            *(int(row.get(name, 0) or 0) for name in _COUNT_FIELDS[:-2]),
                            bins,
                            float(row.get("latency_sum_ms", 0) or 0),
                            int(row.get("extra_count", 0) or 0),
                            int(row.get("fallback_count", 0) or 0),
                        ),
                    )
                conn.commit()
                return len(rows)
            except Exception:
                conn.rollback()
                raise

    async def load_metrics(self, since_ts: float) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        return await asyncio.to_thread(self._load_metrics, float(since_ts))

    def _load_metrics(self, since_ts: float) -> list[dict[str, Any]]:
        with self._lock:
            assert self._conn is not None
            rows = self._conn.execute(
                "SELECT * FROM relay_metrics_minute WHERE bucket_ts>=? ORDER BY bucket_ts",
                (int(since_ts),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            try:
                bins = json.loads(item.get("latency_bins") or "[]")
                if not isinstance(bins, list):
                    bins = []
            except Exception:
                bins = []
            item["latency_bins"] = [max(0, int(x or 0)) for x in bins]
            out.append(item)
        return out

    async def aggregate_metrics(
        self, start_ts: float, end_ts: float
    ) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        return await asyncio.to_thread(self._aggregate_metrics, float(start_ts), float(end_ts))

    def _aggregate_metrics(self, start_ts: float, end_ts: float) -> list[dict[str, Any]]:
        sums = ",".join(f"SUM({name}) AS {name}" for name in _COUNT_FIELDS[:-2])
        with self._lock:
            assert self._conn is not None
            rows = self._conn.execute(
                f"SELECT route_id,generation,modality,{sums},SUM(latency_sum_ms) AS latency_sum_ms "
                "FROM relay_metrics_minute WHERE bucket_ts>=? AND bucket_ts<=? "
                "GROUP BY route_id,generation,modality",
                (int(start_ts), int(end_ts)),
            ).fetchall()
        return [dict(row) for row in rows]

    async def hourly_metrics(
        self,
        start_ts: float,
        end_ts: float,
        *,
        route_id: str,
        generation: int,
        modality: str,
    ) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        return await asyncio.to_thread(
            self._hourly_metrics, float(start_ts), float(end_ts), route_id, int(generation), modality
        )

    def _hourly_metrics(
        self, start_ts: float, end_ts: float, route_id: str, generation: int, modality: str
    ) -> list[dict[str, Any]]:
        with self._lock:
            assert self._conn is not None
            rows = self._conn.execute(
                "SELECT CAST(bucket_ts / 3600 AS INTEGER) AS hour_ts,"
                "SUM(ok_count) AS ok_count,"
                "SUM(invalid_count+timeout_count+rate_limit_count+network_count+"
                "http_error_count+content_filter_count+config_error_count) AS fail_count,"
                "SUM(latency_sum_ms) AS latency_sum_ms "
                "FROM relay_metrics_minute WHERE route_id=? AND generation=? AND modality=? "
                "AND bucket_ts>=? AND bucket_ts<=? GROUP BY hour_ts ORDER BY hour_ts",
                (route_id, generation, modality, int(start_ts), int(end_ts)),
            ).fetchall()
        return [dict(row) for row in rows]

    async def series_metrics(
        self,
        start_ts: float,
        end_ts: float,
        *,
        modality: str,
        bucket_seconds: int,
    ) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        bucket = max(60, int(bucket_seconds))
        return await asyncio.to_thread(
            self._series_metrics, float(start_ts), float(end_ts), str(modality), bucket
        )

    def _series_metrics(
        self, start_ts: float, end_ts: float, modality: str, bucket_seconds: int
    ) -> list[dict[str, Any]]:
        with self._lock:
            assert self._conn is not None
            rows = self._conn.execute(
                "SELECT (CAST(bucket_ts / ? AS INTEGER) * ?) AS time_bucket,"
                "route_id,generation,"
                "SUM(ok_count) AS ok_count,"
                "SUM(invalid_count+timeout_count+rate_limit_count+network_count+"
                "http_error_count+content_filter_count+config_error_count) AS fail_count,"
                "SUM(extra_count) AS extra_count,SUM(fallback_count) AS fallback_count "
                "FROM relay_metrics_minute WHERE bucket_ts>=? AND bucket_ts<=? "
                "AND modality=? GROUP BY time_bucket,route_id,generation "
                "ORDER BY time_bucket,route_id",
                (bucket_seconds, bucket_seconds, int(start_ts), int(end_ts), modality),
            ).fetchall()
        return [dict(row) for row in rows]

    async def count_metrics(self, before_ts: float | None = None) -> int:
        if not self.ready:
            return 0
        return await asyncio.to_thread(self._count_metrics, before_ts)

    def _count_metrics(self, before_ts: float | None) -> int:
        with self._lock:
            assert self._conn is not None
            if before_ts is None:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM relay_metrics_minute"
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT COUNT(*) FROM relay_metrics_minute WHERE bucket_ts < ?",
                    (int(before_ts),),
                ).fetchone()
            return int(row[0])

    async def purge_metrics(self, before_ts: float, *, route_id: str = "") -> int:
        if not self.ready:
            return 0
        return await asyncio.to_thread(self._purge_metrics, float(before_ts), str(route_id or ""))

    def _purge_metrics(self, before_ts: float, route_id: str) -> int:
        with self._lock:
            assert self._conn is not None
            conn = self._conn
            try:
                conn.execute("BEGIN IMMEDIATE")
                if route_id:
                    cursor = conn.execute(
                        "DELETE FROM relay_metrics_minute WHERE route_id=? AND bucket_ts<?",
                        (route_id, int(before_ts)),
                    )
                else:
                    cursor = conn.execute(
                        "DELETE FROM relay_metrics_minute WHERE bucket_ts<?", (int(before_ts),)
                    )
                conn.commit()
                return max(0, int(cursor.rowcount))
            except Exception:
                conn.rollback()
                raise


__all__ = ["RelayRevisionConflict", "RelayStore"]

