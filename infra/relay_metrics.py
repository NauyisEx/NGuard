"""中转站线路的历史统计与批量落盘。

审核热路径只更新内存中的分钟桶。统计写盘由后台批量完成，页面读取聚合结果。
动态排序不需要扫描逐条调用记录。
"""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from core.log import get_logger
from infra.relay_client import (
    OUTCOME_CONFIG_ERROR,
    OUTCOME_CONTENT_FILTER,
    OUTCOME_HTTP_ERROR,
    OUTCOME_INVALID,
    OUTCOME_NETWORK,
    OUTCOME_OK,
    OUTCOME_RATE_LIMITED,
    OUTCOME_TIMEOUT,
)

_log = get_logger()

LATENCY_UPPER_MS = (
    250,
    500,
    750,
    1000,
    1500,
    2000,
    3000,
    4000,
    6000,
    8000,
    12000,
    16000,
    24000,
    32000,
    60000,
)
LATENCY_BIN_COUNT = len(LATENCY_UPPER_MS) + 1
OUTCOME_FIELDS: Mapping[str, str] = {
    OUTCOME_OK: "ok_count",
    OUTCOME_INVALID: "invalid_count",
    OUTCOME_TIMEOUT: "timeout_count",
    OUTCOME_RATE_LIMITED: "rate_limit_count",
    OUTCOME_NETWORK: "network_count",
    OUTCOME_HTTP_ERROR: "http_error_count",
    OUTCOME_CONTENT_FILTER: "content_filter_count",
    OUTCOME_CONFIG_ERROR: "config_error_count",
}


@dataclass
class _Bucket:
    ok_count: int = 0
    invalid_count: int = 0
    timeout_count: int = 0
    rate_limit_count: int = 0
    network_count: int = 0
    http_error_count: int = 0
    content_filter_count: int = 0
    config_error_count: int = 0
    latency_bins: list[int] = field(default_factory=lambda: [0] * LATENCY_BIN_COUNT)
    latency_sum_ms: float = 0.0
    extra_count: int = 0
    fallback_count: int = 0

    def count(self, field_name: str) -> int:
        return int(getattr(self, field_name, 0) or 0)

    def add_outcome(self, outcome: str, latency_ms: int) -> None:
        field_name = OUTCOME_FIELDS.get(outcome, "invalid_count")
        setattr(self, field_name, self.count(field_name) + 1)
        if outcome == OUTCOME_OK:
            latency = max(0, int(latency_ms))
            self.latency_bins[_bin_of(latency)] += 1
            self.latency_sum_ms += float(latency)

    def total_calls(self) -> int:
        return sum(self.count(name) for name in OUTCOME_FIELDS.values())

    def copy_row(
        self, *, route_id: str, generation: int, modality: str, size_band: str, bucket_ts: int
    ) -> dict[str, Any]:
        return {
            "route_id": route_id,
            "generation": int(generation),
            "modality": modality,
            "size_band": size_band,
            "bucket_ts": int(bucket_ts),
            "ok_count": self.ok_count,
            "invalid_count": self.invalid_count,
            "timeout_count": self.timeout_count,
            "rate_limit_count": self.rate_limit_count,
            "network_count": self.network_count,
            "http_error_count": self.http_error_count,
            "content_filter_count": self.content_filter_count,
            "config_error_count": self.config_error_count,
            "latency_bins": list(self.latency_bins),
            "latency_sum_ms": self.latency_sum_ms,
            "extra_count": self.extra_count,
            "fallback_count": self.fallback_count,
        }

    def subtract(self, row: Mapping[str, Any]) -> None:
        for name in OUTCOME_FIELDS.values():
            setattr(self, name, max(0, self.count(name) - int(row.get(name, 0) or 0)))
        old_bins = list(row.get("latency_bins") or [])
        for index, value in enumerate(old_bins[:LATENCY_BIN_COUNT]):
            self.latency_bins[index] = max(0, self.latency_bins[index] - int(value or 0))
        self.latency_sum_ms = max(0.0, self.latency_sum_ms - float(row.get("latency_sum_ms", 0) or 0))
        self.extra_count = max(0, self.extra_count - int(row.get("extra_count", 0) or 0))
        self.fallback_count = max(0, self.fallback_count - int(row.get("fallback_count", 0) or 0))


def _bin_of(latency_ms: int) -> int:
    for index, upper in enumerate(LATENCY_UPPER_MS):
        if latency_ms <= upper:
            return index
    return len(LATENCY_UPPER_MS)


def _empty_bucket(bucket_ts: int) -> _Bucket:
    return _Bucket()


def _safe_count(row: Mapping[str, Any], name: str) -> int:
    try:
        return max(0, int(row.get(name, 0) or 0))
    except (TypeError, ValueError):
        return 0


def _bucket_from_row(row: Mapping[str, Any]) -> _Bucket:
    raw_bins = row.get("latency_bins") or []
    bins: list[int] = []
    if isinstance(raw_bins, list):
        for value in raw_bins[:LATENCY_BIN_COUNT]:
            try:
                bins.append(max(0, int(value or 0)))
            except (TypeError, ValueError):
                bins.append(0)
    bins = (bins + [0] * LATENCY_BIN_COUNT)[:LATENCY_BIN_COUNT]
    try:
        latency_sum = max(0.0, float(row.get("latency_sum_ms", 0) or 0))
        if not math.isfinite(latency_sum):
            latency_sum = 0.0
    except (TypeError, ValueError):
        latency_sum = 0.0
    return _Bucket(
        ok_count=_safe_count(row, "ok_count"),
        invalid_count=_safe_count(row, "invalid_count"),
        timeout_count=_safe_count(row, "timeout_count"),
        rate_limit_count=_safe_count(row, "rate_limit_count"),
        network_count=_safe_count(row, "network_count"),
        http_error_count=_safe_count(row, "http_error_count"),
        content_filter_count=_safe_count(row, "content_filter_count"),
        config_error_count=_safe_count(row, "config_error_count"),
        latency_bins=bins,
        latency_sum_ms=latency_sum,
        extra_count=_safe_count(row, "extra_count"),
        fallback_count=_safe_count(row, "fallback_count"),
    )


class RelayMetrics:
    def __init__(
        self,
        store: Any,
        *,
        wall_now: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._wall_now = wall_now
        # (线路, 代次, 模态) -> (输入规模, 分钟桶) -> 计数
        self._by_route: dict[tuple[str, int, str], dict[tuple[str, int], _Bucket]] = {}
        self._pending: dict[tuple[str, int, str, str, int], _Bucket] = {}
        self._cache: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
        self._memory_hours = 24.0
        self._loaded = False
        self._last_prune = 0.0
        self._writes_since_prune = 0

    def invalidate_cache(self) -> None:
        self._cache.clear()

    @property
    def loaded(self) -> bool:
        return self._loaded

    async def initialize(self, lookback_hours: float = 24.0) -> None:
        self._memory_hours = max(24.0, min(168.0, float(lookback_hours or 24.0)))
        if self._loaded:
            return
        since = self._wall_now() - self._memory_hours * 3600.0
        rows = await self._store.load_metrics(since)
        for row in rows:
            self._remember_row(row)
        self._loaded = True

    async def ensure_lookback(self, hours: float) -> None:
        target = max(24.0, min(168.0, float(hours or 24.0)))
        if target <= self._memory_hours:
            return
        now = self._wall_now()
        old_cutoff = now - self._memory_hours * 3600.0
        rows = await self._store.load_metrics(now - target * 3600.0)
        for row in rows:
            try:
                if int(row["bucket_ts"]) >= old_cutoff:
                    continue
                self._remember_row(row)
            except Exception:
                continue
        self._memory_hours = target
        self._cache.clear()

    def _remember_row(self, row: Mapping[str, Any]) -> None:
        route_key = (str(row["route_id"]), int(row["generation"]), str(row["modality"]))
        bucket_key = (str(row["size_band"]), int(row["bucket_ts"]))
        self._by_route.setdefault(route_key, {})[bucket_key] = _bucket_from_row(row)

    def _key(
        self, route_id: str, generation: int, modality: str, size_band: str, now: float
    ) -> tuple[str, int, str, str, int]:
        return (
            str(route_id),
            int(generation),
            str(modality),
            str(size_band),
            int(float(now) // 60) * 60,
        )

    def record_attempt(
        self,
        *,
        route_id: str,
        generation: int,
        modality: str,
        size_band: str,
        outcome: str,
        latency_ms: int,
        extra: bool = False,
    ) -> None:
        now = self._wall_now()
        key = self._key(route_id, generation, modality, size_band, now)
        route_key = (str(route_id), int(generation), str(modality))
        bucket_key = (str(size_band), key[4])
        bucket = self._by_route.setdefault(route_key, {}).setdefault(bucket_key, _Bucket())
        bucket.add_outcome(str(outcome), int(latency_ms))
        if extra:
            bucket.extra_count += 1
        pending = self._pending.setdefault(key, _Bucket())
        pending.add_outcome(str(outcome), int(latency_ms))
        if extra:
            pending.extra_count += 1
        self._writes_since_prune += 1
        self._prune(now)

    def record_extra(self, *, route_id: str, generation: int, modality: str, size_band: str) -> None:
        now = self._wall_now()
        key = self._key(route_id, generation, modality, size_band, now)
        route_key = (str(route_id), int(generation), str(modality))
        self._by_route.setdefault(route_key, {}).setdefault(
            (str(size_band), key[4]), _Bucket()
        ).extra_count += 1
        self._pending.setdefault(key, _Bucket()).extra_count += 1

    def record_fallback_trigger(self) -> None:
        now = self._wall_now()
        key = self._key("__fallback__", 0, "all", "all", now)
        self._by_route.setdefault(("__fallback__", 0, "all"), {}).setdefault(
            ("all", key[4]), _Bucket()
        ).fallback_count += 1
        self._pending.setdefault(key, _Bucket()).fallback_count += 1

    def _prune(self, now: float) -> None:
        if self._last_prune and now - self._last_prune < 60.0 and self._writes_since_prune < 4096:
            return
        self._last_prune = now
        self._writes_since_prune = 0
        cutoff = now - self._memory_hours * 3600.0
        empty_routes = []
        for route_key, series in self._by_route.items():
            stale = [key for key in series if key[1] < cutoff]
            for key in stale:
                series.pop(key, None)
            if not series:
                empty_routes.append(route_key)
        for route_key in empty_routes:
            self._by_route.pop(route_key, None)

    async def flush(self) -> int:
        if not self._pending:
            return 0
        snapshot = {
            key: bucket.copy_row(
                route_id=key[0],
                generation=key[1],
                modality=key[2],
                size_band=key[3],
                bucket_ts=key[4],
            )
            for key, bucket in self._pending.items()
        }
        saved = await self._store.upsert_metrics(list(snapshot.values()))
        for key, row in snapshot.items():
            pending = self._pending.get(key)
            if pending is not None:
                pending.subtract(row)
        self._pending = {
            key: bucket
            for key, bucket in self._pending.items()
            if bucket.total_calls() > 0
            or bucket.extra_count > 0
            or bucket.fallback_count > 0
        }
        return int(saved)

    def snapshot(
        self,
        route: Any,
        *,
        modality: str,
        size_band: str,
        policy: Mapping[str, Any],
    ) -> dict[str, Any]:
        now = self._wall_now()
        lookback_s = max(1.0, float(policy.get("stats_lookback_hours", 24))) * 3600.0
        half_life_s = max(60.0, float(policy.get("stats_half_life_minutes", 30)) * 60.0)
        comparison_ms = max(1.0, float(policy.get("comparison_window_seconds", 8))) * 1000.0
        min_samples = float(policy.get("min_samples", 20))
        cache_key = (
            route.id, route.generation, modality, size_band,
            int(now // 60), round(lookback_s, 3), round(half_life_s, 3),
            round(comparison_ms, 3), round(min_samples, 3),
        )
        cached = self._cache.get(cache_key)
        monotonic_now = time.monotonic()
        if cached is not None and cached[0] > monotonic_now:
            return dict(cached[1])
        cutoff = now - lookback_s
        old_cutoff = now - self._memory_hours * 3600.0
        all_bucket = _Bucket()
        band_bucket = _Bucket()
        all_weight = all_weight_sq = 0.0
        band_weight = band_weight_sq = 0.0
        all_within = band_within = 0.0
        raw_calls = raw_ok = 0
        series = self._by_route.get((route.id, route.generation, modality), {})
        for (stored_band, bucket_ts), bucket in series.items():
            if bucket_ts < cutoff or bucket_ts < old_cutoff:
                continue
            calls = bucket.total_calls()
            if calls <= 0:
                continue
            age = max(0.0, now - float(bucket_ts))
            weight = 0.5 ** (age / half_life_s)
            raw_calls += calls
            raw_ok += bucket.ok_count
            all_weight += weight * calls
            all_weight_sq += (weight * weight) * calls
            _add_bucket(all_bucket, bucket)
            within = _within_weight(bucket.latency_bins, comparison_ms)
            all_within += weight * within
            if stored_band == size_band:
                band_weight += weight * calls
                band_weight_sq += (weight * weight) * calls
                band_within += weight * within
                _add_bucket(band_bucket, bucket)
        band_neff = (band_weight * band_weight / band_weight_sq) if band_weight_sq > 0 else 0.0
        all_neff = (all_weight * all_weight / all_weight_sq) if all_weight_sq > 0 else 0.0
        use_band = bool(size_band) and band_bucket.total_calls() > 0 and band_neff >= min_samples
        chosen = band_bucket if use_band else all_bucket
        chosen_weight = band_weight if use_band else all_weight
        chosen_within = band_within if use_band else all_within
        n_eff = band_neff if use_band else all_neff
        calls_weighted = max(0.0, chosen_weight)
        within_weighted = min(calls_weighted, max(0.0, chosen_within))
        score = (2.0 + within_weighted) / (4.0 + calls_weighted) if calls_weighted else 0.0
        p90_ms = _weighted_quantile(chosen.latency_bins, 0.90)
        mean_ms = (chosen.latency_sum_ms / chosen.ok_count) if chosen.ok_count else 0.0
        failure_total = sum(
            chosen.count(name) for name in OUTCOME_FIELDS.values() if name != "ok_count"
        )
        result = {
            "calls": raw_calls,
            "ok": raw_ok,
            "failures": failure_total,
            "n_eff": round(n_eff, 2),
            "known": n_eff >= min_samples,
            "score": score,
            "within_window_rate": (within_weighted / calls_weighted) if calls_weighted else 0.0,
            "success_rate": (chosen.ok_count / chosen.total_calls()) if chosen.total_calls() else 0.0,
            "mean_ms": mean_ms,
            "p90_ms": p90_ms,
            "invalid": chosen.invalid_count,
            "timeouts": chosen.timeout_count,
            "rate_limited": chosen.rate_limit_count,
            "network": chosen.network_count,
            "http_errors": chosen.http_error_count,
            "content_filter": chosen.content_filter_count,
            "config_errors": chosen.config_error_count,
        }
        if len(self._cache) > 1024:
            self._cache.clear()
        self._cache[cache_key] = (monotonic_now + 2.0, result)
        return dict(result)

    def clear_memory(self, *, before_ts: float | None = None) -> int:
        """清理内存镜像，避免面板清库后又被旧待刷数据写回。"""
        removed = 0
        for route_key, series in list(self._by_route.items()):
            keys = [
                key for key in series
                if before_ts is None or key[1] < int(before_ts)
            ]
            for key in keys:
                series.pop(key, None)
                removed += 1
            if not series:
                self._by_route.pop(route_key, None)
        pending_keys = [
            key for key in self._pending
            if before_ts is None or key[4] < int(before_ts)
        ]
        for key in pending_keys:
            self._pending.pop(key, None)
        self._cache.clear()
        return removed + len(pending_keys)

    def aggregate_snapshot_rows(self, rows: list[Mapping[str, Any]]) -> dict[str, Any]:
        ok = 0
        calls = 0
        latency_sum = 0.0
        extra = 0
        fallback = 0
        by_route: dict[str, dict[str, Any]] = {}
        for row in rows:
            route_id = str(row.get("route_id") or "")
            ok_count = int(row.get("ok_count", 0) or 0)
            total = ok_count + sum(
                int(row.get(name, 0) or 0)
                for name in (
                    "invalid_count",
                    "timeout_count",
                    "rate_limit_count",
                    "network_count",
                    "http_error_count",
                    "content_filter_count",
                    "config_error_count",
                )
            )
            if route_id == "__fallback__":
                fallback += int(row.get("fallback_count", 0) or 0)
                continue
            ok += ok_count
            calls += total
            latency_sum += float(row.get("latency_sum_ms", 0) or 0)
            extra += int(row.get("extra_count", 0) or 0)
            current = by_route.setdefault(
                route_id, {"ok": 0, "calls": 0, "latency_sum_ms": 0.0, "extra": 0}
            )
            current["ok"] += ok_count
            current["calls"] += total
            current["latency_sum_ms"] += float(row.get("latency_sum_ms", 0) or 0)
            current["extra"] += int(row.get("extra_count", 0) or 0)
        return {
            "ok": ok,
            "calls": calls,
            "valid_rate": (ok / calls) if calls else 0.0,
            "mean_ms": (latency_sum / ok) if ok else 0.0,
            "extra": extra,
            "extra_rate": (extra / calls) if calls else 0.0,
            "fallback_triggers": fallback,
            "routes": by_route,
        }


def _within_weight(bins: list[int], threshold_ms: float) -> float:
    total = 0.0
    for index, count in enumerate(bins):
        upper = LATENCY_UPPER_MS[index] if index < len(LATENCY_UPPER_MS) else threshold_ms + 1
        if upper <= threshold_ms:
            total += float(count or 0)
    return total


def _add_bucket(target: _Bucket, source: _Bucket) -> None:
    for name in OUTCOME_FIELDS.values():
        setattr(target, name, target.count(name) + source.count(name))
    target.latency_sum_ms += source.latency_sum_ms
    for index, count in enumerate(source.latency_bins):
        target.latency_bins[index] += int(count or 0)


def _weighted_quantile(bins: list[int], quantile: float) -> float:
    total = sum(max(0, int(x or 0)) for x in bins)
    if total <= 0:
        return 0.0
    target = max(1, int(math.ceil(total * quantile)))
    seen = 0
    for index, count in enumerate(bins):
        seen += max(0, int(count or 0))
        if seen >= target:
            if index < len(LATENCY_UPPER_MS):
                return float(LATENCY_UPPER_MS[index])
            return float(LATENCY_UPPER_MS[-1])
    return float(LATENCY_UPPER_MS[-1])


__all__ = ["LATENCY_BIN_COUNT", "LATENCY_UPPER_MS", "RelayMetrics"]
