"""低价中转站的配置模型与边界校验。

本模块只处理纯数据和规则，不碰数据库、网络或控制台。
Web 表单、数据库中的旧值、调度器读到的线路快照都要经过这里，避免
“页面已经校验过”成为其他层跳过检查的理由。
"""

from __future__ import annotations

import ipaddress
import math
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

PROTOCOL_OPENAI_CHAT = "openai_chat"
SUPPORTED_PROTOCOLS = (PROTOCOL_OPENAI_CHAT,)

MAX_NAME_CHARS = 80
MAX_MODEL_CHARS = 200
MAX_URL_CHARS = 2048
MAX_SECRET_CHARS = 8192
MIN_FALLBACK_WINDOW_SECONDS = 1.0

DEFAULT_POLICY: dict[str, Any] = {
    "mode_enabled": False,
    "total_timeout_seconds": 30.0,
    "initial_wait_seconds": 8.0,
    "wait_multiplier": 1.15,
    "min_wait_seconds": 2.0,
    "jitter_ratio": 0.10,
    "comparison_window_seconds": 8.0,
    "normal_concurrency": 2,
    "max_attempts": 3,
    "capacity_wait_seconds": 3.0,
    "stats_half_life_minutes": 30.0,
    "stats_lookback_hours": 24.0,
    "min_samples": 20,
    "explore_ratio": 0.05,
    "circuit_failures": 5,
    "circuit_failure_ratio": 0.60,
    "circuit_min_samples": 10,
    "circuit_cooldown_seconds": 30.0,
    "circuit_max_cooldown_seconds": 300.0,
    "fallback_enabled": False,
    "fallback_kind": "astrbot",
    "fallback_target": "",
    "fallback_after_seconds": 12.0,
}


class RelayConfigError(ValueError):
    """配置不合法。消息面向用户，但不能包含密钥原值。"""


def _text(
    value: Any,
    field: str,
    *,
    required: bool = True,
    max_chars: int = 500,
) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise RelayConfigError(f"{field} 必须是字符串")
    text = value.strip()
    if required and not text:
        raise RelayConfigError(f"{field} 不能为空")
    if len(text) > max_chars:
        raise RelayConfigError(f"{field} 不能超过 {max_chars} 个字符")
    if any(ord(ch) < 32 and ch not in "\t" for ch in text):
        raise RelayConfigError(f"{field} 不能包含控制字符")
    return text


def _number(
    value: Any,
    field: str,
    *,
    minimum: float,
    maximum: float,
) -> float:
    if isinstance(value, bool):
        raise RelayConfigError(f"{field} 必须是数字")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RelayConfigError(f"{field} 必须是数字") from exc
    if not math.isfinite(number) or number < minimum or number > maximum:
        raise RelayConfigError(f"{field} 必须在 {minimum:g} 到 {maximum:g} 之间")
    return number


def _integer(
    value: Any,
    field: str,
    *,
    minimum: int,
    maximum: int,
) -> int:
    if isinstance(value, bool):
        raise RelayConfigError(f"{field} 必须是整数")
    if isinstance(value, str):
        try:
            if value.strip() != str(int(value.strip())):
                raise ValueError
            number = int(value.strip())
        except ValueError as exc:
            raise RelayConfigError(f"{field} 必须是整数") from exc
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise RelayConfigError(f"{field} 必须是整数")
        number = int(value)
    elif isinstance(value, int):
        number = value
    else:
        raise RelayConfigError(f"{field} 必须是整数")
    if number < minimum or number > maximum:
        raise RelayConfigError(f"{field} 必须在 {minimum} 到 {maximum} 之间")
    return number


def _boolean(value: Any, field: str) -> bool:
    if isinstance(value, bool):
        return value
    raise RelayConfigError(f"{field} 必须是布尔值")


def normalize_base_url(value: Any) -> str:
    """校验并规范化中转站基地址，不在这里做 DNS 查询。"""
    text = _text(value, "接口地址", max_chars=MAX_URL_CHARS)
    try:
        parsed = urlsplit(text)
        _ = parsed.port  # 非法端口在这里抛出 ValueError
    except ValueError as exc:
        raise RelayConfigError("接口地址的端口不合法") from exc
    if parsed.scheme not in ("http", "https"):
        raise RelayConfigError("接口地址只支持 http 或 https")
    if not parsed.hostname:
        raise RelayConfigError("接口地址缺少主机名")
    if parsed.username is not None or parsed.password is not None:
        raise RelayConfigError("接口地址不能包含账号或密码")
    if parsed.query or parsed.fragment:
        raise RelayConfigError("接口地址不能包含查询参数或片段")
    if any(ch.isspace() for ch in text):
        raise RelayConfigError("接口地址不能包含空白字符")
    path = parsed.path.rstrip("/")
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), path, "", ""))


def endpoint_url(base_url: str, protocol: str = PROTOCOL_OPENAI_CHAT) -> str:
    """由基地址得到实际请求地址。重复调用不会重复追加路径。"""
    base = normalize_base_url(base_url)
    if protocol != PROTOCOL_OPENAI_CHAT:
        raise RelayConfigError("不支持的接口类型")
    parsed = urlsplit(base)
    path = parsed.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path = (path if path else "") + "/chat/completions"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def models_endpoint_url(base_url: str, protocol: str = PROTOCOL_OPENAI_CHAT) -> str:
    """由线路基地址推导 OpenAI 兼容的模型列表地址。"""
    base = normalize_base_url(base_url)
    if protocol != PROTOCOL_OPENAI_CHAT:
        raise RelayConfigError("不支持的接口类型")
    parsed = urlsplit(base)
    path = parsed.path.rstrip("/")
    suffix = "/chat/completions"
    if path.endswith(suffix):
        path = path[: -len(suffix)]
    if not path.endswith("/models"):
        path = (path if path else "") + "/models"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def address_is_blocked(address: str) -> bool:
    """返回该 IP 是否属于不允许直连的本机/内网/特殊用途范围。"""
    try:
        ip = ipaddress.ip_address(str(address).split("%", 1)[0])
    except ValueError:
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def validate_secret(value: Any, *, required: bool) -> str:
    """API 密钥可以留空表示不修改，但非空时必须是一行且不含控制字符。"""
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise RelayConfigError("API 密钥必须是字符串")
    text = value.strip()
    if required and not text:
        raise RelayConfigError("API 密钥不能为空")
    if len(text) > MAX_SECRET_CHARS:
        raise RelayConfigError("API 密钥过长")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise RelayConfigError("API 密钥不能包含换行或控制字符")
    return text


def validate_route_payload(
    data: Mapping[str, Any],
    *,
    creating: bool,
) -> dict[str, Any]:
    """校验页面提交的线路配置。返回规范化的非敏感字段和明文 secret。"""
    if not isinstance(data, Mapping):
        raise RelayConfigError("线路配置必须是一个对象")
    name = _text(data.get("name"), "显示名称", max_chars=MAX_NAME_CHARS)
    base_url = normalize_base_url(data.get("base_url"))
    model = _text(data.get("model"), "模型 ID", max_chars=MAX_MODEL_CHARS)
    protocol = _text(
        data.get("protocol") or PROTOCOL_OPENAI_CHAT,
        "接口类型",
        max_chars=64,
    )
    if protocol not in SUPPORTED_PROTOCOLS:
        raise RelayConfigError("第一版只支持 OpenAI 兼容的 Chat Completions 接口")
    text_enabled = _boolean(data.get("text_enabled", True), "文本审核")
    vision_enabled = _boolean(data.get("vision_enabled", False), "带图片审核")
    if not text_enabled and not vision_enabled:
        raise RelayConfigError("一条线路至少需要支持文本或带图片审核中的一种")
    concurrency = _integer(data.get("concurrency", 4), "允许同时调用", minimum=1, maximum=64)
    timeout_seconds = _number(
        data.get("timeout_seconds", 30.0),
        "单次最长等待",
        minimum=1.0,
        maximum=300.0,
    )
    allow_private = _boolean(data.get("allow_private", False), "允许本机或内网地址")
    if urlsplit(base_url).scheme != "https" and not allow_private:
        raise RelayConfigError("公网中转站必须使用 HTTPS；HTTP 仅用于已显式允许的本机或内网地址")
    enabled = _boolean(data.get("enabled", True), "启用线路")
    secret = validate_secret(data.get("api_key"), required=creating)
    return {
        "name": name,
        "base_url": base_url,
        "model": model,
        "protocol": protocol,
        "text_enabled": text_enabled,
        "vision_enabled": vision_enabled,
        "concurrency": concurrency,
        "timeout_seconds": timeout_seconds,
        "allow_private": allow_private,
        "enabled": enabled,
        "api_key": secret,
    }


def validate_policy(
    raw: Mapping[str, Any],
    *,
    total_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """逐项校验中转站调度策略。未知字段被忽略，避免把页面垃圾带入运行层。"""
    if not isinstance(raw, Mapping):
        raise RelayConfigError("调度策略必须是一个对象")
    source = {**DEFAULT_POLICY, **dict(raw)}
    policy: dict[str, Any] = {
        "mode_enabled": _boolean(source["mode_enabled"], "启用中转站模式"),
        "total_timeout_seconds": _number(
            source["total_timeout_seconds"], "单次审核最长等待（总上限）", minimum=5.0, maximum=120.0
        ),
        "initial_wait_seconds": _number(
            source["initial_wait_seconds"], "初始等待", minimum=1.0, maximum=120.0
        ),
        "wait_multiplier": _number(
            source["wait_multiplier"], "动态等待系数", minimum=1.0, maximum=3.0
        ),
        "min_wait_seconds": _number(
            source["min_wait_seconds"], "最短等待", minimum=0.5, maximum=30.0
        ),
        "jitter_ratio": _number(
            source["jitter_ratio"], "等待抖动", minimum=0.0, maximum=0.5
        ),
        "comparison_window_seconds": _number(
            source["comparison_window_seconds"], "比较窗口", minimum=1.0, maximum=120.0
        ),
        "normal_concurrency": _integer(
            source["normal_concurrency"], "普通线路同时调用", minimum=1, maximum=3
        ),
        "max_attempts": _integer(
            source["max_attempts"], "普通线路尝试上限", minimum=1, maximum=5
        ),
        "capacity_wait_seconds": _number(
            source["capacity_wait_seconds"], "并发已满时的等待上限", minimum=0.0, maximum=30.0
        ),
        "stats_half_life_minutes": _number(
            source["stats_half_life_minutes"], "历史半衰期", minimum=1.0, maximum=1440.0
        ),
        "stats_lookback_hours": _number(
            source["stats_lookback_hours"], "参考历史范围", minimum=1.0, maximum=168.0
        ),
        "min_samples": _integer(
            source["min_samples"], "正常排序样本数", minimum=5, maximum=1000
        ),
        "explore_ratio": _number(
            source["explore_ratio"], "新线路探索比例", minimum=0.0, maximum=0.5
        ),
        "circuit_failures": _integer(
            source["circuit_failures"], "连续失败熔断", minimum=1, maximum=100
        ),
        "circuit_failure_ratio": _number(
            source["circuit_failure_ratio"], "失败比例熔断", minimum=0.1, maximum=1.0
        ),
        "circuit_min_samples": _integer(
            source["circuit_min_samples"], "比例熔断样本数", minimum=5, maximum=100
        ),
        "circuit_cooldown_seconds": _number(
            source["circuit_cooldown_seconds"], "初始冷却", minimum=1.0, maximum=3600.0
        ),
        "circuit_max_cooldown_seconds": _number(
            source["circuit_max_cooldown_seconds"], "最长冷却", minimum=1.0, maximum=86400.0
        ),
        "fallback_enabled": _boolean(source["fallback_enabled"], "启用兜底模型"),
        "fallback_kind": _text(source["fallback_kind"], "兜底模型类型", max_chars=32),
        "fallback_target": _text(
            source["fallback_target"], "兜底模型", required=False, max_chars=256
        ),
        "fallback_after_seconds": _number(
            source["fallback_after_seconds"], "兜底触发时间", minimum=1.0, maximum=120.0
        ),
    }
    if policy["min_wait_seconds"] > policy["initial_wait_seconds"]:
        raise RelayConfigError("最短等待不能大于初始等待")
    if policy["max_attempts"] < policy["normal_concurrency"]:
        raise RelayConfigError("普通线路尝试上限不能小于同时调用数量")
    if policy["circuit_max_cooldown_seconds"] < policy["circuit_cooldown_seconds"]:
        raise RelayConfigError("最长冷却不能小于初始冷却")
    if policy["fallback_kind"] not in ("astrbot", "relay"):
        raise RelayConfigError("兜底模型类型只能是 AstrBot 模型或中转线路")
    if policy["fallback_enabled"] and not policy["fallback_target"]:
        raise RelayConfigError("启用兜底模型后必须选择一个目标")
    effective_total = (
        float(total_timeout_seconds)
        if total_timeout_seconds is not None
        else float(policy["total_timeout_seconds"])
    )
    if (
        policy["fallback_enabled"]
        and policy["fallback_after_seconds"] > effective_total - MIN_FALLBACK_WINDOW_SECONDS
    ):
        raise RelayConfigError(
            "兜底启动时间之后至少要在单次审核最长等待内预留 1 秒响应时间"
        )
    return policy


@dataclass(frozen=True)
class RelayRoute:
    """运行期不可变的线路快照。密钥永远不放进这个对象。"""

    id: str
    name: str
    base_url: str
    model: str
    protocol: str
    text_enabled: bool
    vision_enabled: bool
    concurrency: int
    timeout_seconds: float
    allow_private: bool
    enabled: bool
    generation: int
    position: int
    last_test_at: float
    last_test_ok: bool
    last_test_code: str
    last_test_latency_ms: int

    @classmethod
    def from_mapping(cls, row: Mapping[str, Any]) -> "RelayRoute":
        return cls(
            id=str(row.get("id") or ""),
            name=str(row.get("name") or ""),
            base_url=str(row.get("base_url") or ""),
            model=str(row.get("model") or ""),
            protocol=str(row.get("protocol") or PROTOCOL_OPENAI_CHAT),
            text_enabled=bool(row.get("text_enabled", True)),
            vision_enabled=bool(row.get("vision_enabled", False)),
            concurrency=max(1, min(64, int(row.get("concurrency", 4) or 4))),
            timeout_seconds=max(1.0, min(300.0, float(row.get("timeout_seconds", 30) or 30))),
            allow_private=bool(row.get("allow_private", False)),
            enabled=bool(row.get("enabled", True)),
            generation=max(1, int(row.get("generation", 1) or 1)),
            position=max(0, int(row.get("position", 0) or 0)),
            last_test_at=max(0.0, float(row.get("last_test_at", 0) or 0)),
            last_test_ok=bool(row.get("last_test_ok", False)),
            last_test_code=str(row.get("last_test_code") or ""),
            last_test_latency_ms=max(0, int(row.get("last_test_latency_ms", 0) or 0)),
        )

    def supports(self, modality: str) -> bool:
        if modality == "vision":
            return self.vision_enabled
        return self.text_enabled


@dataclass(frozen=True)
class RelaySnapshot:
    revision: int
    policy: dict[str, Any]
    routes: tuple[RelayRoute, ...]


def default_snapshot() -> RelaySnapshot:
    return RelaySnapshot(revision=0, policy=dict(DEFAULT_POLICY), routes=())


__all__ = [
    "DEFAULT_POLICY",
    "PROTOCOL_OPENAI_CHAT",
    "RelayConfigError",
    "RelayRoute",
    "RelaySnapshot",
    "address_is_blocked",
    "default_snapshot",
    "endpoint_url",
    "models_endpoint_url",
    "normalize_base_url",
    "validate_policy",
    "validate_route_payload",
    "validate_secret",
]
