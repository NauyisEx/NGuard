"""「模型调用管理」控制台页面的数据构造与写接口。"""

from __future__ import annotations

import time
from typing import Any, Callable, Mapping

from core import keys
from core.log import get_logger
from core.rules.llm_parse import extract_json_obj, normalize_verdict
from features.webui_io import json_body, json_err, json_ok, merge_payload, pick_param
from features.webui_settings import known_provider_ids, list_providers
from infra.relay_config import RelayConfigError, RelayRoute, RelaySnapshot
from infra.relay_store import RelayRevisionConflict

_log = get_logger()

_RANGES: dict[str, tuple[float, int]] = {
    "1h": (3600.0, 60),
    "24h": (86400.0, 3600),
    "7d": (604800.0, 3600),
}


def _validator_from_settings(settings: Any) -> Callable[[str], bool]:
    def read_int(path: str, default: int) -> int:
        try:
            return int(settings.get_int(path, default))
        except Exception:
            return default

    options = {
        "severity_min": read_int(keys.ADV_JUDGE_SEVERITY_MIN, 0),
        "severity_max": read_int(keys.ADV_JUDGE_SEVERITY_MAX, 10),
        "category_len": read_int(keys.ADV_JUDGE_CATEGORY_LEN, 64),
        "reason_len": read_int(keys.ADV_JUDGE_REASON_LEN, 256),
        "context_count": 0,
    }

    def validate(text: str) -> bool:
        try:
            return normalize_verdict(extract_json_obj(text), **options) is not None
        except Exception:
            return False

    return validate


def _expected_revision(data: Mapping[str, Any]) -> int:
    raw = data.get("expected_revision")
    if isinstance(raw, bool) or raw is None:
        raise RelayConfigError("缺少配置版本号，请刷新页面后重试")
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise RelayConfigError("配置版本号必须是整数") from exc
    if value < 0 or str(value) != str(raw).strip():
        raise RelayConfigError("配置版本号不合法")
    return value


def _range_value(raw: Any) -> tuple[str, float, int]:
    key = str(raw or "24h").strip().lower()
    if key not in _RANGES:
        raise RelayConfigError("统计时间范围只能是 1h、24h 或 7d")
    seconds, bucket = _RANGES[key]
    return key, seconds, bucket


def _modality(raw: Any) -> str:
    value = str(raw or "text").strip().lower()
    if value not in ("text", "vision"):
        raise RelayConfigError("统计内容只能是 text 或 vision")
    return value


def _status_of(
    runtime: Any,
    route: RelayRoute,
    modality: str,
    recent: Mapping[str, Any],
) -> tuple[str, str]:
    if not route.enabled:
        return "disabled", "已停用"
    if not route.supports(modality):
        return "unsupported", "不支持当前内容"
    circuit = runtime.circuit_status(route, modality)
    state = str(circuit.get("state") or "closed")
    if state == "config_error":
        return "config_error", "配置错误，需修改或重新测试"
    if state == "cooldown":
        remaining = int(max(0.0, float(circuit.get("remaining", 0))) + 0.999)
        return "cooldown", f"限流或冷却中，约 {remaining} 秒后探测"
    if state == "probing":
        return "probing", "恢复探测中"
    inflight = runtime.in_flight(route, modality)
    if inflight >= route.concurrency:
        return "busy", "当前并发已满"
    if not recent.get("calls"):
        return "idle", "尚无调用样本"
    if not recent.get("known"):
        return "observing", f"观察中，有效样本约 {recent.get('n_eff', 0)}"
    return "running", "运行中"


async def build_relay_page(
    services: Mapping[str, Any], *, modality: str = "text", time_range: str = "24h"
) -> dict[str, Any]:
    runtime = services.get("relay")
    if runtime is None:
        raise RuntimeError("模型调用管理服务不可用")
    await runtime.ensure_initialized()
    if not getattr(runtime, "_initialized", False):
        raise RuntimeError("模型调用管理存储尚未就绪")
    modality = _modality(modality)
    range_key, range_seconds, bucket_seconds = _range_value(time_range)
    clock = services.get("clock")
    now = float(clock.now()) if clock is not None else time.time()
    snapshot: RelaySnapshot = runtime.snapshot
    policy = dict(snapshot.policy)
    current_pairs = {(route.id, route.generation) for route in snapshot.routes}

    all_rows = await runtime.store.aggregate_metrics(now - range_seconds, now)
    selected_rows = [
        row
        for row in all_rows
        if str(row.get("modality")) == modality
        and (str(row.get("route_id")), int(row.get("generation", 0))) in current_pairs
    ]
    summary = runtime.metrics.aggregate_snapshot_rows(selected_rows)
    fallback_triggers = sum(
        int(row.get("fallback_count", 0) or 0)
        for row in all_rows
        if str(row.get("route_id")) == "__fallback__"
    )

    rows_by_route = {
        (str(row.get("route_id")), int(row.get("generation", 0))): row
        for row in selected_rows
    }
    recent_by_route: dict[str, dict[str, Any]] = {}
    for route in snapshot.routes:
        recent_by_route[route.id] = runtime.metrics.snapshot(
            route, modality=modality, size_band="", policy=policy
        )

    status_map = {
        route.id: _status_of(runtime, route, modality, recent_by_route[route.id])
        for route in snapshot.routes
    }
    ordered = sorted(
        [
            route for route in snapshot.routes
            if route.enabled
            and route.supports(modality)
            and status_map[route.id][0] not in ("config_error", "cooldown")
        ],
        key=lambda route: (
            0 if recent_by_route[route.id].get("known") else 1,
            -float(recent_by_route[route.id].get("score", 0.0)),
            float(recent_by_route[route.id].get("p90_ms", 0.0)),
            route.position,
        ),
    )
    rank_map = {route.id: index + 1 for index, route in enumerate(ordered)}

    route_views: list[dict[str, Any]] = []
    for route in snapshot.routes:
        recent = recent_by_route[route.id]
        raw = rows_by_route.get((route.id, route.generation), {})
        ok_count = int(raw.get("ok_count", 0) or 0)
        fail_count = sum(
            int(raw.get(name, 0) or 0)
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
        calls = ok_count + fail_count
        latency_sum = float(raw.get("latency_sum_ms", 0) or 0)
        status_code, status_text = status_map[route.id]
        capabilities = []
        if route.text_enabled:
            capabilities.append("文本")
        if route.vision_enabled:
            capabilities.append("图片")
        route_views.append(
            {
                "id": route.id,
                "name": route.name,
                "base_url": route.base_url,
                "model": route.model,
                "protocol": route.protocol,
                "text_enabled": route.text_enabled,
                "vision_enabled": route.vision_enabled,
                "capabilities": capabilities,
                "concurrency": route.concurrency,
                "timeout_seconds": route.timeout_seconds,
                "allow_private": route.allow_private,
                "enabled": route.enabled,
                "has_key": bool(runtime.secret_for(route.id)),
                "generation": route.generation,
                "position": route.position,
                "rank": rank_map.get(route.id) if route.supports(modality) else None,
                "status": status_code,
                "status_text": status_text,
                "in_flight": runtime.in_flight(route, modality),
                "last_test_at": route.last_test_at,
                "last_test_ok": route.last_test_ok,
                "last_test_code": route.last_test_code,
                "last_test_latency_ms": route.last_test_latency_ms,
                "recent": {
                    "calls": int(recent.get("calls", 0) or 0),
                    "ok": int(recent.get("ok", 0) or 0),
                    "samples": float(recent.get("n_eff", 0) or 0),
                    "known": bool(recent.get("known")),
                    "score": float(recent.get("score", 0) or 0),
                    "within_window_rate": float(recent.get("within_window_rate", 0) or 0),
                    "success_rate": float(recent.get("success_rate", 0) or 0),
                    "mean_ms": float(recent.get("mean_ms", 0) or 0),
                    "p90_ms": float(recent.get("p90_ms", 0) or 0),
                    "timeouts": int(recent.get("timeouts", 0) or 0),
                    "rate_limited": int(recent.get("rate_limited", 0) or 0),
                    "invalid": int(recent.get("invalid", 0) or 0),
                },
                "period": {
                    "calls": calls,
                    "ok": ok_count,
                    "failures": fail_count,
                    "valid_rate": (ok_count / calls) if calls else 0.0,
                    "mean_ms": (latency_sum / ok_count) if ok_count else 0.0,
                    "extra": int(raw.get("extra_count", 0) or 0),
                },
            }
        )

    series_rows = await runtime.store.series_metrics(
        now - range_seconds,
        now,
        modality=modality,
        bucket_seconds=bucket_seconds,
    )
    buckets: dict[int, dict[str, int]] = {}
    for row in series_rows:
        pair = (str(row.get("route_id")), int(row.get("generation", 0)))
        if pair not in current_pairs:
            continue
        bucket = int(row.get("time_bucket", 0) or 0)
        item = buckets.setdefault(bucket, {"ok": 0, "fail": 0})
        item["ok"] += int(row.get("ok_count", 0) or 0)
        item["fail"] += int(row.get("fail_count", 0) or 0)
    series = [
        {
            "ts": ts,
            "ok": values["ok"],
            "fail": values["fail"],
            "calls": values["ok"] + values["fail"],
        }
        for ts, values in sorted(buckets.items())
    ]

    context = services.get("context")
    providers = list_providers(context)
    fallback_for_current = True
    if policy.get("fallback_enabled") and policy.get("fallback_kind") == "relay":
        fallback_route = runtime.route(str(policy.get("fallback_target") or ""))
        fallback_for_current = bool(
            fallback_route is not None
            and fallback_route.enabled
            and fallback_route.supports(modality)
        )
    return {
        "revision": snapshot.revision,
        "mode": "relay" if runtime.enabled() else "astrbot",
        "modality": modality,
        "range": range_key,
        "policy": policy,
        "routes": route_views,
        "stats": {
            "calls": int(summary.get("calls", 0) or 0),
            "ok": int(summary.get("ok", 0) or 0),
            "valid_rate": float(summary.get("valid_rate", 0) or 0),
            "mean_ms": float(summary.get("mean_ms", 0) or 0),
            "extra": int(summary.get("extra", 0) or 0),
            "extra_rate": float(summary.get("extra_rate", 0) or 0),
            "fallback_triggers": int(fallback_triggers),
            "series": series,
        },
        "fallback_options": {
            "astrbot": providers,
            "relay": [
                {
                    "id": route.id,
                    "label": f"{route.name} · {route.model}",
                    "supports_current": route.supports(modality),
                }
                for route in snapshot.routes
                if route.enabled
            ],
        },
        "limits": {"min_total_timeout": 5.0, "max_total_timeout": 120.0},
        "fallback_for_current": bool(fallback_for_current),
        "now": now,
    }


def build_relay_handlers(services: Mapping[str, Any]) -> dict[str, Any]:
    async def relay_page(**kw: Any) -> Any:
        try:
            modality = _modality(pick_param(kw, "modality", "text"))
            range_key = str(pick_param(kw, "range", "24h") or "24h")
            return json_ok(
                await build_relay_page(services, modality=modality, time_range=range_key)
            )
        except RelayConfigError as exc:
            return json_err(str(exc), 400)
        except RuntimeError as exc:
            return json_err(str(exc), 503)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取模型调用管理页面失败：%s", type(exc).__name__)
            return json_err(f"读取中转站页面失败：{type(exc).__name__}", 503)

    async def relay_policy_save(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        policy = data.get("policy")
        if not isinstance(policy, Mapping):
            return json_err("policy 必须是一个对象", 400)
        try:
            expected = _expected_revision(data)
            if (
                policy.get("fallback_enabled") is True
                and str(policy.get("fallback_kind") or "") == "astrbot"
            ):
                target = str(policy.get("fallback_target") or "").strip()
                known = known_provider_ids(services.get("context"))
                if known is not None and target not in known:
                    raise RelayConfigError("所选的 AstrBot 兜底模型不存在")
            runtime = services.get("relay")
            if runtime is None:
                raise RuntimeError("模型调用管理服务不可用")
            revision = await runtime.save_policy(policy, expected_revision=expected)
            return json_ok({"revision": revision, "mode": "relay" if runtime.enabled() else "astrbot"})
        except RelayRevisionConflict as exc:
            return json_err(str(exc), 409)
        except RelayConfigError as exc:
            return json_err(str(exc), 400)
        except RuntimeError as exc:
            return json_err(str(exc), 503)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 保存中转站策略失败：%s", type(exc).__name__)
            return json_err(f"保存调度策略失败：{type(exc).__name__}", 503)

    async def relay_route_save(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        route = data.get("route")
        if not isinstance(route, Mapping):
            return json_err("route 必须是一个对象", 400)
        try:
            expected = _expected_revision(data)
            route_id = str(data.get("route_id") or route.get("id") or "").strip()
            runtime = services.get("relay")
            if runtime is None:
                raise RuntimeError("模型调用管理服务不可用")
            result = await runtime.save_route(
                route, route_id=route_id, expected_revision=expected
            )
            return json_ok(result)
        except RelayRevisionConflict as exc:
            return json_err(str(exc), 409)
        except KeyError as exc:
            return json_err(str(exc.args[0] if exc.args else "线路不存在"), 404)
        except RelayConfigError as exc:
            return json_err(str(exc), 400)
        except RuntimeError as exc:
            return json_err(str(exc), 503)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 保存中转站线路失败：%s", type(exc).__name__)
            return json_err(f"保存线路失败：{type(exc).__name__}", 503)

    async def relay_route_enable(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        route_id = str(data.get("route_id") or "").strip()
        enabled = data.get("enabled")
        if not route_id:
            return json_err("route_id 不能为空", 400)
        if not isinstance(enabled, bool):
            return json_err("enabled 必须是布尔值", 400)
        try:
            expected = _expected_revision(data)
            runtime = services.get("relay")
            if runtime is None:
                raise RuntimeError("模型调用管理服务不可用")
            revision = await runtime.set_route_enabled(
                route_id, enabled, expected_revision=expected
            )
            return json_ok({"revision": revision, "route_id": route_id, "enabled": enabled})
        except RelayRevisionConflict as exc:
            return json_err(str(exc), 409)
        except KeyError as exc:
            return json_err(str(exc.args[0] if exc.args else "线路不存在"), 404)
        except RelayConfigError as exc:
            return json_err(str(exc), 400)
        except RuntimeError as exc:
            return json_err(str(exc), 503)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 切换中转站线路状态失败：%s", type(exc).__name__)
            return json_err(f"切换线路状态失败：{type(exc).__name__}", 503)

    async def relay_route_delete(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        route_id = str(data.get("route_id") or "").strip()
        delete_stats = data.get("delete_stats", False)
        if not route_id:
            return json_err("route_id 不能为空", 400)
        if not isinstance(delete_stats, bool):
            return json_err("delete_stats 必须是布尔值", 400)
        try:
            expected = _expected_revision(data)
            runtime = services.get("relay")
            if runtime is None:
                raise RuntimeError("模型调用管理服务不可用")
            revision = await runtime.delete_route(
                route_id, delete_stats=delete_stats, expected_revision=expected
            )
            return json_ok({"revision": revision, "route_id": route_id, "deleted": True})
        except RelayRevisionConflict as exc:
            return json_err(str(exc), 409)
        except KeyError as exc:
            return json_err(str(exc.args[0] if exc.args else "线路不存在"), 404)
        except RelayConfigError as exc:
            return json_err(str(exc), 400)
        except RuntimeError as exc:
            return json_err(str(exc), 503)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 删除中转站线路失败：%s", type(exc).__name__)
            return json_err(f"删除线路失败：{type(exc).__name__}", 503)

    async def relay_models(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        route = data.get("route")
        if not isinstance(route, Mapping):
            return json_err("route 必须是一个对象", 400)
        route_id = str(data.get("route_id") or route.get("id") or "").strip()
        try:
            runtime = services.get("relay")
            if runtime is None:
                raise RuntimeError("模型调用管理服务不可用")
            result = await runtime.fetch_models(route, route_id=route_id)
            return json_ok(result)
        except RelayConfigError as exc:
            return json_err(str(exc), 400)
        except KeyError as exc:
            return json_err(str(exc.args[0] if exc.args else "线路不存在"), 404)
        except RuntimeError as exc:
            return json_err(str(exc), 503)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 获取上游模型列表失败：%s", type(exc).__name__)
            return json_err(f"获取模型列表失败：{type(exc).__name__}", 503)

    async def relay_test(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        route = data.get("route")
        if not isinstance(route, Mapping):
            return json_err("route 必须是一个对象", 400)
        route_id = str(data.get("route_id") or route.get("id") or "").strip()
        try:
            runtime = services.get("relay")
            if runtime is None:
                raise RuntimeError("模型调用管理服务不可用")
            result = await runtime.test_route(
                route,
                route_id=route_id,
                validator=_validator_from_settings(services.get("settings")),
            )
            return json_ok(result)
        except RelayConfigError as exc:
            return json_err(str(exc), 400)
        except KeyError as exc:
            return json_err(str(exc.args[0] if exc.args else "线路不存在"), 404)
        except RuntimeError as exc:
            return json_err(str(exc), 503)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 测试中转站线路失败：%s", type(exc).__name__)
            return json_err(f"测试线路失败：{type(exc).__name__}", 503)

    async def relay_recover(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        route_id = str(data.get("route_id") or "").strip()
        modality = str(data.get("modality") or "").strip().lower()
        if not route_id:
            return json_err("route_id 不能为空", 400)
        if modality and modality not in ("text", "vision"):
            return json_err("modality 只能是 text 或 vision", 400)
        try:
            runtime = services.get("relay")
            if runtime is None:
                raise RuntimeError("模型调用管理服务不可用")
            await runtime.ensure_initialized()
            cleared = runtime.recover_route(route_id, modality)
            return json_ok({"route_id": route_id, "cleared": cleared})
        except RuntimeError as exc:
            return json_err(str(exc), 503)

    return {
        "relay/page": relay_page,
        "relay/policy_save": relay_policy_save,
        "relay/route_save": relay_route_save,
        "relay/route_enable": relay_route_enable,
        "relay/route_delete": relay_route_delete,
        "relay/models": relay_models,
        "relay/test": relay_test,
        "relay/recover": relay_recover,
    }


__all__ = ["build_relay_handlers", "build_relay_page"]
