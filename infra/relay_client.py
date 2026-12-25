"""OpenAI 兼容中转站的最小 HTTP 客户端。

这是一个不可信边界：DNS、TLS、状态码、响应体大小与 JSON 结构都在这里重新检查。
它不解析审核结论，业务格式由上层的结果校验函数决定。
"""

from __future__ import annotations

import asyncio
import http.client
import ipaddress
import json
import socket
import ssl
import time
import uuid
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit

from core.llm_reasons import (
    REASON_CONTENT_FILTER,
    REASON_EMPTY,
    REASON_ERROR,
    REASON_INVALID_OUTPUT,
    REASON_NETWORK_DOWN,
    REASON_OK,
    REASON_RATE_LIMITED,
    REASON_TIMEOUT,
)
from infra.relay_config import (
    RelayConfigError,
    RelayRoute,
    address_is_blocked,
    endpoint_url,
    models_endpoint_url,
)

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_CONTENT_CHARS = 262_144
MAX_REQUEST_BYTES = 40 * 1024 * 1024
MAX_IMAGES = 32
MAX_MODELS = 2000
TEST_IMAGE_DATA_URI = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)

OUTCOME_OK = "ok"
OUTCOME_INVALID = "invalid"
OUTCOME_TIMEOUT = "timeout"
OUTCOME_RATE_LIMITED = "rate_limited"
OUTCOME_NETWORK = "network"
OUTCOME_HTTP_ERROR = "http_error"
OUTCOME_CONTENT_FILTER = "content_filter"
OUTCOME_CONFIG_ERROR = "config_error"


@dataclass(frozen=True)
class RelayCallResult:
    text: str
    outcome: str
    reason: str
    detail: str
    elapsed_ms: int
    retry_after: float | None = None
    status_code: int = 0


@dataclass(frozen=True)
class RelayModelsResult:
    ok: bool
    models: tuple[str, ...] = ()
    code: str = "ok"
    detail: str = ""
    elapsed_ms: int = 0
    truncated: bool = False
    status_code: int = 0


def _redact(text: Any, secret: str = "", limit: int = 220) -> str:
    value = str(text or "").replace("\r", " ").replace("\n", " ").strip()
    if secret:
        value = value.replace(secret, "[密钥已隐藏]")
    return value[:limit]


def _retry_after_seconds(value: Any) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
        if seconds == seconds and seconds >= 0:
            return min(max(seconds, 1.0), 3600.0)
    except ValueError:
        pass
    try:
        moment = parsedate_to_datetime(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        seconds = moment.timestamp() - time.time()
        return min(max(seconds, 1.0), 3600.0)
    except Exception:
        return None


def _resolve_addresses(host: str, port: int, *, allow_private: bool) -> list[tuple[int, int, int, tuple[Any, ...]]]:
    try:
        raw = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ConnectionError(f"DNS 解析失败: {type(exc).__name__}") from exc
    out: list[tuple[int, int, int, tuple[Any, ...]]] = []
    seen: set[tuple[Any, ...]] = set()
    for family, socktype, proto, _canon, sockaddr in raw:
        address = str(sockaddr[0])
        if address_is_blocked(address) and not allow_private:
            try:
                ipaddress.ip_address(address)
            except ValueError:
                pass
            raise RelayConfigError("目标解析到本机、内网或特殊用途地址；如确需连接请显式允许内网地址")
        if sockaddr in seen:
            continue
        seen.add(sockaddr)
        out.append((family, socktype, proto, sockaddr))
    if not out:
        raise ConnectionError("主机没有可用地址")
    return out


def _connect_any(
    addresses: Sequence[tuple[int, int, int, tuple[Any, ...]]], timeout: float
) -> socket.socket:
    last: Exception | None = None
    for family, socktype, proto, sockaddr in addresses:
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(max(0.05, timeout))
            sock.connect(sockaddr)
            return sock
        except OSError as exc:
            last = exc
            try:
                sock.close()
            except OSError:
                pass
    raise last or ConnectionError("无法连接目标地址")


class _PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, host: str, port: int, timeout: float, addresses: Any) -> None:
        super().__init__(host, port, timeout=timeout)
        self._addresses = addresses

    def connect(self) -> None:
        self.sock = _connect_any(self._addresses, float(self.timeout or 1.0))


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(
        self,
        host: str,
        port: int,
        timeout: float,
        addresses: Any,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(host, port, timeout=timeout, context=context)
        self._addresses = addresses

    def connect(self) -> None:
        raw = _connect_any(self._addresses, float(self.timeout or 1.0))
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
        except Exception:
            try:
                raw.close()
            except OSError:
                pass
            raise


def _extract_error_message(body: bytes) -> str:
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
    except Exception:
        return body.decode("utf-8", errors="replace")[:180]
    if isinstance(parsed, Mapping):
        error = parsed.get("error")
        if isinstance(error, Mapping):
            return str(error.get("message") or error.get("code") or "")[:180]
        if isinstance(error, str):
            return error[:180]
        if parsed.get("message"):
            return str(parsed.get("message"))[:180]
    return ""


def _looks_like_content_filter(status: int, message: str) -> bool:
    lower = message.lower()
    return status in (400, 422) and any(
        marker in lower
        for marker in (
            "content filter",
            "content_filter",
            "safety",
            "moderation policy",
            "敏感内容",
            "内容审核",
            "安全策略",
        )
    )


def _extract_content(response: Mapping[str, Any]) -> tuple[str, str]:
    if response.get("error"):
        error = response.get("error")
        message = error.get("message") if isinstance(error, Mapping) else str(error)
        return "", str(message or "upstream_error")
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], Mapping):
        return "", "缺少 choices"
    choice = choices[0]
    finish = str(choice.get("finish_reason") or "").lower()
    if finish in ("content_filter", "safety"):
        return "", "finish_reason=content_filter"
    message = choice.get("message")
    if not isinstance(message, Mapping):
        return "", "缺少 message"
    content = message.get("content")
    text = ""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if not isinstance(item, Mapping):
                continue
            part_type = str(item.get("type") or "")
            if part_type not in ("text", "output_text"):
                continue
            raw = item.get("text")
            if isinstance(raw, Mapping):
                raw = raw.get("value")
            if isinstance(raw, str):
                parts.append(raw)
        text = "".join(parts)
    else:
        return "", "content 不是文本"
    text = text.strip()
    if not text:
        return "", "回复正文为空"
    if len(text) > MAX_CONTENT_CHARS:
        return "", "回复正文超过上限"
    return text, ""


def _extract_model_ids(payload: Any) -> tuple[list[str], bool, str]:
    candidates: Any = payload
    if isinstance(payload, Mapping):
        if isinstance(payload.get("data"), list):
            candidates = payload.get("data")
        elif isinstance(payload.get("models"), list):
            candidates = payload.get("models")
        else:
            return [], False, "响应中缺少 data 或 models 数组"
    if not isinstance(candidates, list):
        return [], False, "模型列表格式不正确"
    models: list[str] = []
    seen: set[str] = set()
    for item in candidates:
        raw = item
        if isinstance(item, Mapping):
            raw = item.get("id") or item.get("model") or item.get("name")
        if not isinstance(raw, str):
            continue
        model = raw.strip()
        if not model or len(model) > 200 or any(ord(ch) < 32 or ord(ch) == 127 for ch in model):
            continue
        if model not in seen:
            seen.add(model)
            models.append(model)
    models.sort(key=lambda value: value.casefold())
    truncated = len(models) > MAX_MODELS
    return models[:MAX_MODELS], truncated, ""


class RelayHttpClient:
    """单次线路适配器。

    OpenCode Go 是明确的供应商特例。普通线路不发送其专用请求头；如果未知的
    中转站返回“缺少 x-opencode-session”的精确 400，则自动补带头重试一次，并
    在当前进程内记住该线路代次。
    """

    def __init__(self) -> None:
        self._session_required_routes: set[tuple[str, int]] = set()

    @staticmethod
    def _prefers_opencode_session(route: RelayRoute) -> bool:
        try:
            parsed = urlsplit(route.base_url)
        except Exception:
            return False
        host = str(parsed.hostname or "").lower()
        path = str(parsed.path or "").lower()
        return (host == "opencode.ai" or host.endswith(".opencode.ai")) and (
            path.startswith("/inference") or path.startswith("/zen")
        )

    @staticmethod
    def _session_id(route: RelayRoute, explicit: str = "") -> str:
        """返回一次逻辑审核使用的稳定匿名会话标识。"""
        value = str(explicit or "").strip()
        return value or str(uuid.uuid4())

    async def list_models(
        self,
        route: RelayRoute,
        api_key: str,
        *,
        timeout: float | None = None,
    ) -> RelayModelsResult:
        """查询 OpenAI 兼容的 /models。只读操作，不重试，不写线路统计。"""
        started = time.monotonic()
        budget = max(0.1, min(20.0, float(route.timeout_seconds if timeout is None else timeout)))
        try:
            endpoint = models_endpoint_url(route.base_url, route.protocol)
        except RelayConfigError as exc:
            return RelayModelsResult(False, code=OUTCOME_CONFIG_ERROR, detail=str(exc))
        try:
            payload = await asyncio.wait_for(
                asyncio.to_thread(
                    self._perform_models,
                    endpoint,
                    api_key,
                    route.allow_private,
                    budget,
                ),
                timeout=budget + 0.05,
            )
        except asyncio.TimeoutError:
            elapsed = max(1, int((time.monotonic() - started) * 1000))
            return RelayModelsResult(
                False, code=OUTCOME_TIMEOUT, detail="获取模型列表超时", elapsed_ms=elapsed
            )
        except RelayConfigError as exc:
            elapsed = max(1, int((time.monotonic() - started) * 1000))
            return RelayModelsResult(
                False, code=OUTCOME_CONFIG_ERROR, detail=str(exc), elapsed_ms=elapsed
            )
        except Exception as exc:  # noqa: BLE001
            elapsed = max(1, int((time.monotonic() - started) * 1000))
            return RelayModelsResult(
                False, code=OUTCOME_NETWORK, detail=_redact(type(exc).__name__, api_key), elapsed_ms=elapsed
            )
        elapsed = max(1, int((time.monotonic() - started) * 1000))
        if payload.get("outcome"):
            return RelayModelsResult(
                False,
                code=str(payload.get("outcome") or OUTCOME_INVALID),
                detail=_redact(payload.get("detail") or "", api_key),
                elapsed_ms=elapsed,
                status_code=int(payload.get("status_code") or 0),
            )
        try:
            raw_value = payload.get("raw")
            if isinstance(raw_value, (bytes, bytearray)):
                raw_text = bytes(raw_value).decode("utf-8", errors="replace")
            else:
                raw_text = str(raw_value or "")
            decoded = json.loads(raw_text)
        except Exception:
            return RelayModelsResult(
                False, code=OUTCOME_INVALID, detail="模型列表响应不是合法 JSON", elapsed_ms=elapsed,
                status_code=int(payload.get("status_code") or 0),
            )
        models, truncated, error = _extract_model_ids(decoded)
        if error:
            return RelayModelsResult(
                False, code=OUTCOME_INVALID, detail=error, elapsed_ms=elapsed,
                status_code=int(payload.get("status_code") or 0),
            )
        if not models:
            return RelayModelsResult(
                False, code=OUTCOME_INVALID, detail="上游返回的模型列表为空", elapsed_ms=elapsed,
                status_code=int(payload.get("status_code") or 0),
            )
        return RelayModelsResult(
            True, tuple(models), code=REASON_OK, detail="", elapsed_ms=elapsed,
            truncated=truncated, status_code=int(payload.get("status_code") or 0),
        )

    async def call(
        self,
        route: RelayRoute,
        api_key: str,
        *,
        system_prompt: str,
        prompt: str,
        image_urls: Sequence[str] = (),
        timeout: float | None = None,
        session_id: str = "",
    ) -> RelayCallResult:
        started = time.monotonic()
        budget = max(0.1, float(route.timeout_seconds if timeout is None else timeout))
        try:
            endpoint = endpoint_url(route.base_url, route.protocol)
            body = self._body(route, system_prompt, prompt, image_urls)
        except RelayConfigError as exc:
            return RelayCallResult(
                "", OUTCOME_CONFIG_ERROR, REASON_ERROR, str(exc), 0
            )

        deadline = started + budget
        session_value = self._session_id(route, session_id)
        route_key = (route.id, route.generation)
        send_session = route_key in self._session_required_routes or self._prefers_opencode_session(route)

        async def send(with_session: bool) -> dict[str, Any]:
            remaining = max(0.1, deadline - time.monotonic())
            return await asyncio.wait_for(
                asyncio.to_thread(
                    self._perform,
                    endpoint,
                    api_key,
                    body,
                    route.allow_private,
                    remaining,
                    session_value if with_session else "",
                ),
                timeout=remaining + 0.05,
            )

        try:
            result = await send(send_session)
            if result.get("session_required") and not send_session:
                # 兼容包装了 OpenCode Go 的第三方中转站。只在收到明确缺头错误时
                # 重试一次，普通站点永远看不到这个供应商专用请求头。
                result = await send(True)
                self._session_required_routes.add(route_key)
        except asyncio.TimeoutError:
            elapsed = max(1, int((time.monotonic() - started) * 1000))
            return RelayCallResult(
                "", OUTCOME_TIMEOUT, REASON_TIMEOUT, "请求超过线路等待上限", elapsed
            )
        except RelayConfigError as exc:
            elapsed = max(1, int((time.monotonic() - started) * 1000))
            return RelayCallResult(
                "", OUTCOME_CONFIG_ERROR, REASON_ERROR, str(exc), elapsed
            )
        except Exception as exc:  # 防御性兜底：客户端不得把异常泄漏到审核主流程
            elapsed = max(1, int((time.monotonic() - started) * 1000))
            return RelayCallResult(
                "", OUTCOME_NETWORK, REASON_ERROR, _redact(type(exc).__name__, api_key), elapsed
            )
        elapsed = max(1, int((time.monotonic() - started) * 1000))
        return RelayCallResult(
            text=str(result.get("text") or ""),
            outcome=str(result.get("outcome") or OUTCOME_INVALID),
            reason=str(result.get("reason") or REASON_ERROR),
            detail=_redact(result.get("detail") or "", api_key),
            elapsed_ms=elapsed,
            retry_after=result.get("retry_after"),
            status_code=int(result.get("status_code") or 0),
        )

    @staticmethod
    def _body(
        route: RelayRoute,
        system_prompt: str,
        prompt: str,
        image_urls: Sequence[str],
    ) -> bytes:
        if len(prompt) > 1_000_000 or len(system_prompt) > 200_000:
            raise RelayConfigError("提示词超过允许上限")
        images = [str(url) for url in (image_urls or ()) if isinstance(url, str) and url]
        if len(images) > MAX_IMAGES:
            raise RelayConfigError("送审图片数量超过上限")
        if images:
            user_content: Any = [{"type": "text", "text": prompt}] + [
                {"type": "image_url", "image_url": {"url": url}} for url in images
            ]
        else:
            user_content = prompt
        payload = {
            "model": route.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
            "stream": False,
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(raw) > MAX_REQUEST_BYTES:
            raise RelayConfigError("请求体超过 40 MiB 上限")
        return raw

    def _perform_models(
        self,
        endpoint: str,
        api_key: str,
        allow_private: bool,
        timeout: float,
    ) -> dict[str, Any]:
        parsed = urlsplit(endpoint)
        host = parsed.hostname or ""
        port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
        path = parsed.path or "/"
        addresses = _resolve_addresses(host, port, allow_private=bool(allow_private))
        if parsed.scheme == "https":
            context = ssl.create_default_context()
            conn: http.client.HTTPConnection = _PinnedHTTPSConnection(
                host, port, timeout, addresses, context
            )
        else:
            conn = _PinnedHTTPConnection(host, port, timeout, addresses)
        headers = {
            "Authorization": "Bearer " + api_key,
            "Accept": "application/json",
            "Connection": "close",
            "User-Agent": "N-Guard-Relay/1",
        }
        try:
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            status = int(response.status)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            retry_after = _retry_after_seconds(response.getheader("Retry-After"))
        except (socket.timeout, TimeoutError):
            return {"outcome": OUTCOME_TIMEOUT, "detail": "连接或读取超时"}
        except ssl.SSLError as exc:
            return {"outcome": OUTCOME_CONFIG_ERROR, "detail": f"TLS 校验失败: {type(exc).__name__}"}
        except (OSError, http.client.HTTPException) as exc:
            return {"outcome": OUTCOME_NETWORK, "detail": f"连接失败: {type(exc).__name__}"}
        finally:
            try:
                conn.close()
            except Exception:
                pass
        if len(raw) > MAX_RESPONSE_BYTES:
            return {"outcome": OUTCOME_INVALID, "detail": "响应超过 2 MiB 上限", "status_code": status}
        if status == 429:
            return {"outcome": OUTCOME_RATE_LIMITED, "detail": "上游返回 429 限流", "status_code": status}
        if status in (301, 302, 303, 307, 308):
            return {"outcome": OUTCOME_CONFIG_ERROR, "detail": "接口发生重定向；为避免泄露认证头已拒绝跟随", "status_code": status}
        if status in (401, 403):
            return {"outcome": OUTCOME_CONFIG_ERROR, "detail": f"鉴权失败（HTTP {status}）", "status_code": status}
        if status == 404:
            return {"outcome": OUTCOME_CONFIG_ERROR, "detail": "上游未提供 /models 接口或接口地址错误（HTTP 404）", "status_code": status}
        if status in (408, 504):
            return {"outcome": OUTCOME_TIMEOUT, "detail": f"上游超时（HTTP {status}）", "status_code": status}
        if status < 200 or status >= 300:
            message = _extract_error_message(raw)
            return {"outcome": OUTCOME_HTTP_ERROR if status >= 500 else OUTCOME_INVALID, "detail": f"HTTP {status}: {message}", "status_code": status}
        return {"raw": raw, "status_code": status, "retry_after": retry_after}

    def _perform(
        self,
        endpoint: str,
        api_key: str,
        body: bytes,
        allow_private: bool,
        timeout: float,
        session_id: str,
    ) -> dict[str, Any]:
        parsed = urlsplit(endpoint)
        host = parsed.hostname or ""
        port = int(parsed.port or (443 if parsed.scheme == "https" else 80))
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        addresses = _resolve_addresses(host, port, allow_private=bool(allow_private))
        if parsed.scheme == "https":
            context = ssl.create_default_context()
            conn: http.client.HTTPConnection = _PinnedHTTPSConnection(
                host, port, timeout, addresses, context
            )
        else:
            conn = _PinnedHTTPConnection(host, port, timeout, addresses)
        headers = {
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Connection": "close",
            "User-Agent": "N-Guard-Relay/1",
        }
        if session_id:
            # 仅 OpenCode 推理入口或明确要求该头的线路使用。
            headers["x-opencode-session"] = session_id
        try:
            conn.request("POST", path, body=body, headers=headers)
            response = conn.getresponse()
            status = int(response.status)
            raw = response.read(MAX_RESPONSE_BYTES + 1)
            retry_after = _retry_after_seconds(response.getheader("Retry-After"))
        except (socket.timeout, TimeoutError):
            return {
                "outcome": OUTCOME_TIMEOUT,
                "reason": REASON_TIMEOUT,
                "detail": "连接或读取超时",
            }
        except ssl.SSLError as exc:
            return {
                "outcome": OUTCOME_CONFIG_ERROR,
                "reason": REASON_ERROR,
                "detail": f"TLS 校验失败: {type(exc).__name__}",
            }
        except (OSError, http.client.HTTPException) as exc:
            return {
                "outcome": OUTCOME_NETWORK,
                "reason": REASON_NETWORK_DOWN,
                "detail": f"连接失败: {type(exc).__name__}",
            }
        finally:
            try:
                conn.close()
            except Exception:
                pass

        if len(raw) > MAX_RESPONSE_BYTES:
            return {
                "outcome": OUTCOME_INVALID,
                "reason": REASON_INVALID_OUTPUT,
                "detail": "响应超过 2 MiB 上限",
                "status_code": status,
            }
        if status == 429:
            return {
                "outcome": OUTCOME_RATE_LIMITED,
                "reason": REASON_RATE_LIMITED,
                "detail": "上游返回 429 限流",
                "retry_after": retry_after,
                "status_code": status,
            }
        if status in (301, 302, 303, 307, 308):
            return {
                "outcome": OUTCOME_CONFIG_ERROR,
                "reason": REASON_ERROR,
                "detail": "接口发生重定向；为避免泄露认证头已拒绝跟随",
                "status_code": status,
            }
        if status in (401, 403):
            return {
                "outcome": OUTCOME_CONFIG_ERROR,
                "reason": REASON_ERROR,
                "detail": f"鉴权失败（HTTP {status}）",
                "status_code": status,
            }
        if status == 404:
            return {
                "outcome": OUTCOME_CONFIG_ERROR,
                "reason": REASON_ERROR,
                "detail": "接口路径或模型不存在（HTTP 404）",
                "status_code": status,
            }
        if status in (408, 504):
            return {
                "outcome": OUTCOME_TIMEOUT,
                "reason": REASON_TIMEOUT,
                "detail": f"上游超时（HTTP {status}）",
                "status_code": status,
            }
        if status < 200 or status >= 300:
            message = _extract_error_message(raw)
            normalized = message.lower()
            if status == 400 and "x-opencode-session" in normalized and (
                "missing" in normalized or "required" in normalized
            ):
                return {
                    "session_required": True,
                    "outcome": OUTCOME_INVALID,
                    "reason": REASON_ERROR,
                    "detail": f"HTTP 400: {message}",
                    "status_code": status,
                }
            if _looks_like_content_filter(status, message):
                return {
                    "outcome": OUTCOME_CONTENT_FILTER,
                    "reason": REASON_CONTENT_FILTER,
                    "detail": "上游内容过滤拒绝请求",
                    "status_code": status,
                }
            outcome = OUTCOME_HTTP_ERROR if status >= 500 else OUTCOME_INVALID
            return {
                "outcome": outcome,
                "reason": REASON_ERROR,
                "detail": f"HTTP {status}: {message}",
                "status_code": status,
            }
        try:
            parsed_body = json.loads(raw.decode("utf-8", errors="replace"))
        except Exception:
            return {
                "outcome": OUTCOME_INVALID,
                "reason": REASON_INVALID_OUTPUT,
                "detail": "响应不是合法 JSON",
                "status_code": status,
            }
        if not isinstance(parsed_body, Mapping):
            return {
                "outcome": OUTCOME_INVALID,
                "reason": REASON_INVALID_OUTPUT,
                "detail": "响应顶层不是对象",
                "status_code": status,
            }
        text, error = _extract_content(parsed_body)
        if error:
            is_filter = error.lower().startswith("finish_reason=content_filter")
            return {
                "outcome": OUTCOME_CONTENT_FILTER if is_filter else OUTCOME_INVALID,
                "reason": REASON_CONTENT_FILTER if is_filter else REASON_INVALID_OUTPUT,
                "detail": error,
                "status_code": status,
            }
        return {
            "text": text,
            "outcome": OUTCOME_OK,
            "reason": REASON_OK,
            "detail": "",
            "status_code": status,
        }


def test_prompt() -> tuple[str, str]:
    """无真实群内容的最小协议测试提示词。"""
    return (
        "你是内容审核接口的格式测试器。只输出一个 JSON 对象，不要输出 Markdown。",
        '请审核文本"天气不错"。只返回 {"violation":false,"severity":0,'
        '"category":"","reason":"正常"} 这一结构的 JSON。',
    )


__all__ = [
    "MAX_CONTENT_CHARS",
    "MAX_MODELS",
    "MAX_RESPONSE_BYTES",
    "OUTCOME_CONFIG_ERROR",
    "OUTCOME_CONTENT_FILTER",
    "OUTCOME_HTTP_ERROR",
    "OUTCOME_INVALID",
    "OUTCOME_NETWORK",
    "OUTCOME_OK",
    "OUTCOME_RATE_LIMITED",
    "OUTCOME_TIMEOUT",
    "RelayCallResult",
    "RelayHttpClient",
    "RelayModelsResult",
    "TEST_IMAGE_DATA_URI",
    "test_prompt",
]
