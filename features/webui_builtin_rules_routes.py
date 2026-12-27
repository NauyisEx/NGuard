"""控制台「内容黑名单 → 系统内置规则」路由。"""

from __future__ import annotations

from typing import Any, Mapping

from core.builtin_rules import (
    builtin_rule_specs,
    default_builtin_config,
    evaluate_builtin_rule,
    get_builtin_rule_spec,
)
from features.webui_filter import int_param
from features.webui_io import json_body, json_err, json_ok, merge_payload, pick_param, query_param
from features.webui_views import configured_groups


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("", "0", "false", "no", "off", "none", "null")


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def build_builtin_rule_handlers(
    services: Mapping[str, Any], *, param: Any = None
) -> dict[str, Any]:
    get_param = param or query_param

    def _pick(kw: Mapping[str, Any], name: str, default: Any = "") -> Any:
        return pick_param(kw, name, default, get_param=get_param)

    def _store() -> Any:
        return services.get("store")

    async def rules(**_kw: Any) -> Any:
        store = _store()
        if store is None or not getattr(store, "ready", False):
            return json_ok({"ready": False, "rules": [], "groups": [], "message": "存储未就绪"})
        try:
            await store.ensure_builtin_rule_configs()
            persisted = {str(x.get("rule_key") or ""): x for x in await store.list_builtin_configs()}
            groups = await configured_groups(services)
        except Exception as exc:
            return json_err(f"读取系统内置规则失败：{type(exc).__name__}")
        out = []
        for spec in builtin_rule_specs():
            cfg = default_builtin_config(spec)
            cfg.update(persisted.get(spec.key, {}))
            out.append({
                **cfg,
                "key": spec.key,
                "name": spec.name,
                "description": spec.description,
                "input_description": spec.input_description,
                "version": spec.version,
                "sensitive": bool(spec.sensitive),
                "public_label": spec.public_label,
                "public_category": spec.public_category,
                "requires_ocr": bool(spec.requires_ocr),
                "ocr_fixed": bool(spec.ocr_fixed),
            })
        return json_ok({"ready": True, "rules": out, "groups": groups})

    async def save(**kw: Any) -> Any:
        store = _store()
        if store is None or not getattr(store, "ready", False):
            return json_err("存储未就绪", 503)
        data = merge_payload(await json_body(default={}), kw)
        key = str(data.get("rule_key") or data.get("key") or "").strip()
        spec = get_builtin_rule_spec(key)
        if spec is None:
            return json_err("内置规则不存在")
        targets = data.get("targets") if isinstance(data.get("targets"), list) else []
        targets = [str(x).strip() for x in targets if str(x).strip()]
        global_scope = _as_bool(data.get("global_scope"), spec.default_global_scope)
        try:
            await store.ensure_builtin_rule_configs()
            saved = await store.save_builtin_config(
                key,
                enabled=_as_bool(data.get("enabled"), spec.default_enabled),
                recall=_as_bool(data.get("recall"), spec.default_recall),
                warn=_as_bool(data.get("warn"), spec.default_warn),
                notify=_as_bool(data.get("notify"), spec.default_notify),
                mute=_as_bool(data.get("mute"), spec.default_mute),
                mute_seconds=max(0, _as_int(data.get("mute_seconds"), spec.default_mute_seconds)),
                severity=max(0, min(10, _as_int(data.get("severity"), spec.default_severity))),
                global_scope=global_scope,
                targets=[] if global_scope else targets,
            )
        except ValueError as exc:
            return json_err(str(exc))
        except Exception as exc:
            return json_err(f"保存失败：{type(exc).__name__}", 503)
        if not saved:
            return json_err("保存失败")
        from features.webui_actions import _on_wordlist_changed

        _on_wordlist_changed(services)
        return json_ok({"ok": True, "rule_key": key, "saved": True})

    async def preview(**kw: Any) -> Any:
        store = _store()
        key = str(_pick(kw, "rule_key", "") or "").strip()
        spec = get_builtin_rule_spec(key)
        if store is None or spec is None:
            return json_err("内置规则不存在")
        cap = max(1, min(500, int_param(_pick(kw, "max_texts", 100), 100)))
        try:
            texts = list(await store.list_raw_texts(group_ref="", limit=cap, direction="in"))
        except Exception as exc:
            return json_err(f"读取历史消息失败：{type(exc).__name__}")
        hit = 0
        for text in texts:
            result = evaluate_builtin_rule(spec.key, body_text=str(text or ""))
            if result.get("matched"):
                hit += 1
        return json_ok({
            "ready": True, "rule_key": spec.key, "rule_name": spec.name,
            "scanned": len(texts), "hit_messages": hit,
            "capped": len(texts) >= cap,
        })

    return {
        "builtinrules/list": rules,
        "builtinrules/save": save,
        "builtinrules/preview": preview,
    }


__all__ = ["build_builtin_rule_handlers"]
