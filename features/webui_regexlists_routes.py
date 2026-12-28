"""控制台「内容黑名单 → 自定义正则」路由。"""

from __future__ import annotations

import time
from typing import Any, Mapping

from core.log import get_logger
from core.regex_rules import (
    ENGINE_NAME,
    HAS_HARD_TIMEOUT,
    MESSAGE_BUDGET_MS,
    RegexBudget,
    RegexPatternError,
    compile_pattern,
)
from features.webui_filter import int_param
from features.webui_io import json_body, json_err, json_ok, merge_payload, pick_param, query_param
from features.webui_regexlists_io import (
    apply_regex_import,
    build_regex_export,
    parse_regex_import,
    regex_rule_limit,
)
from features.webui_views import configured_groups
from infra.regex_runtime import RegexRuleMatcher

_log = get_logger()
_MISSING = object()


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


def _changed(services: Mapping[str, Any]) -> None:
    from features.webui_actions import _on_wordlist_changed

    _on_wordlist_changed(services)


def build_regexlist_handlers(
    services: Mapping[str, Any], *, param: Any = None
) -> dict[str, Any]:
    get_param = param or query_param

    def _pick(kw: Mapping[str, Any], name: str, default: Any = "") -> Any:
        return pick_param(kw, name, default, get_param=get_param)

    def _store() -> Any:
        return services.get("store")

    def _matcher() -> Any:
        matcher = services.get("regex_rules")
        if matcher is None:
            matcher = RegexRuleMatcher(_store())
        return matcher

    async def lists(**_kw: Any) -> Any:
        store = _store()
        if store is None or not getattr(store, "ready", False):
            return json_ok({"ready": False, "lists": [], "groups": [], "message": "存储未就绪"})
        try:
            rows = list(await store.list_regex_lists())
            groups = await configured_groups(services)
        except Exception as exc:
            return json_err(f"读取自定义正则失败：{type(exc).__name__}")
        return json_ok({
            "ready": True, "lists": rows, "groups": groups,
            "engine": ENGINE_NAME, "hard_timeout": bool(HAS_HARD_TIMEOUT),
            "max_rules": regex_rule_limit(services), "message": "",
        })

    async def rules(**kw: Any) -> Any:
        store = _store()
        list_id = _as_int(_pick(kw, "list_id", 0))
        if store is None or list_id <= 0:
            return json_err("list_id 不能为空")
        rows, total = await store.list_regex_rules(
            list_id,
            offset=int_param(_pick(kw, "offset", 0), 0),
            limit=int_param(_pick(kw, "limit", 100), 100, minimum=1, maximum=500),
            query=str(_pick(kw, "q", "") or ""),
        )
        return json_ok({"ready": True, "rules": rows, "total": int(total)})

    async def save(**kw: Any) -> Any:
        store = _store()
        if store is None or not getattr(store, "ready", False):
            return json_err("存储未就绪，无法保存自定义正则", 503)
        data = merge_payload(await json_body(default={}), kw)
        name = str(data.get("name") or "").strip()
        if not name:
            return json_err("规则组名称不能为空")
        raw_id = data.get("list_id")
        list_id = None if raw_id in (None, "", 0, "0") else (_as_int(raw_id, 0) or None)
        targets = data.get("targets") if isinstance(data.get("targets"), list) else []
        targets = [str(x).strip() for x in targets if str(x).strip()]
        global_scope = _as_bool(data.get("global_scope"), True)
        try:
            new_id = await store.upsert_regex_list(
                list_id=list_id,
                name=name,
                enabled=_as_bool(data.get("enabled"), True),
                recall=_as_bool(data.get("recall"), False),
                warn=_as_bool(data.get("warn"), False),
                notify=_as_bool(data.get("notify"), False),
                mute=_as_bool(data.get("mute"), False),
                mute_seconds=max(0, _as_int(data.get("mute_seconds"), 600)),
                severity=max(0, min(10, _as_int(data.get("severity"), 10))),
                global_scope=global_scope,
                ocr_image_text=_as_bool(data.get("ocr_image_text"), False),
            )
            await store.set_regex_targets(new_id, [] if global_scope else targets)
        except ValueError as exc:
            return json_err(str(exc))
        except Exception as exc:
            return json_err(f"保存失败：{type(exc).__name__}", 503)
        _changed(services)
        return json_ok({"ok": True, "list_id": int(new_id), "saved": True})

    async def delete(**kw: Any) -> Any:
        store = _store()
        data = merge_payload(await json_body(default={}), kw)
        list_id = _as_int(data.get("list_id"), 0)
        if store is None or list_id <= 0:
            return json_err("list_id 不能为空")
        try:
            removed = int(await store.delete_regex_list(list_id))
        except Exception as exc:
            return json_err(f"删除失败：{type(exc).__name__}", 503)
        _changed(services)
        return json_ok({"removed": removed})

    async def rule_add(**kw: Any) -> Any:
        store = _store()
        data = merge_payload(await json_body(default={}), kw)
        list_id = _as_int(data.get("list_id"), 0)
        if store is None or list_id <= 0:
            return json_err("list_id 不能为空")
        if isinstance(data.get("patterns"), list):
            patterns = [str(x) for x in data["patterns"]]
        else:
            patterns = str(data.get("text") or data.get("pattern") or "").splitlines()
        patterns = [p for p in patterns if p.strip()]
        if not patterns:
            return json_err("请填写至少一条正则规则")
        for index, pattern in enumerate(patterns, start=1):
            try:
                compile_pattern(pattern)
            except RegexPatternError as exc:
                return json_err(f"第 {index} 条规则无效：{exc}")
        try:
            added, duplicate = await store.add_regex_rules(
                list_id, [(p, _as_bool(data.get("enabled"), True)) for p in patterns],
                max_rules=regex_rule_limit(services),
            )
        except RegexPatternError as exc:
            return json_err(str(exc))
        except ValueError as exc:
            return json_err(str(exc))
        except Exception as exc:
            return json_err(f"添加失败：{type(exc).__name__}", 503)
        _changed(services)
        return json_ok({"added": int(added), "duplicate": int(duplicate)})

    async def rule_update(**kw: Any) -> Any:
        store = _store()
        data = merge_payload(await json_body(default={}), kw)
        rule_id = _as_int(data.get("rule_id"), 0)
        pattern = str(data.get("pattern") or "")
        if store is None or rule_id <= 0:
            return json_err("rule_id 不能为空")
        enabled_raw = data.get("enabled", _MISSING)
        enabled = None if enabled_raw is _MISSING or enabled_raw is None else _as_bool(enabled_raw, True)
        try:
            changed = await store.update_regex_rule(rule_id, pattern=pattern, enabled=enabled)
        except RegexPatternError as exc:
            return json_err(str(exc))
        except ValueError as exc:
            return json_err(str(exc))
        except Exception as exc:
            return json_err(f"修改失败：{type(exc).__name__}", 503)
        if not changed:
            return json_err("规则不存在")
        _changed(services)
        return json_ok({"updated": True})

    async def rule_toggle(**kw: Any) -> Any:
        store = _store()
        data = merge_payload(await json_body(default={}), kw)
        rule_id = _as_int(data.get("rule_id"), 0)
        try:
            changed = bool(store and rule_id > 0 and await store.set_regex_rule_enabled(
                rule_id, _as_bool(data.get("enabled"), True)
            ))
        except RegexPatternError as exc:
            return json_err(f"规则无效，不能启用：{exc}")
        if changed:
            _changed(services)
        return json_ok({"updated": changed}) if changed else json_err("规则不存在")

    async def rule_remove(**kw: Any) -> Any:
        store = _store()
        data = merge_payload(await json_body(default={}), kw)
        rule_id = _as_int(data.get("rule_id"), 0)
        changed = bool(store and rule_id > 0 and await store.remove_regex_rule(rule_id))
        if changed:
            _changed(services)
        return json_ok({"removed": changed}) if changed else json_err("规则不存在")

    async def test(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        list_id = _as_int(data.get("list_id"), 0)
        sample = str(data.get("text") or "")[:4000]
        if list_id <= 0:
            return json_err("list_id 不能为空")
        if not sample:
            return json_err("请填写测试文本")
        result = await _matcher().test_list(list_id, sample, budget_ms=MESSAGE_BUDGET_MS)
        return json_ok(result) if result.get("ready") else json_err(str(result.get("message") or "测试失败"))

    async def preview(**kw: Any) -> Any:
        store = _store()
        list_id = _as_int(_pick(kw, "list_id", 0))
        if store is None or list_id <= 0:
            return json_err("list_id 不能为空")
        definition = await store.get_regex_list(list_id)
        if definition is None:
            return json_err("规则组不存在")
        cap = max(1, min(500, int_param(_pick(kw, "max_texts", 100), 100)))
        try:
            texts = list(await store.list_raw_texts(group_ref="", limit=cap, direction="in"))
        except Exception as exc:
            return json_err(f"读取历史消息失败：{type(exc).__name__}")
        matcher = _matcher()
        budget_hit = 0
        timed_out = 0
        hit_messages = 0
        scanned = 0
        deadline = time.monotonic() + 2.0
        for text in texts:
            if time.monotonic() > deadline:
                break
            scanned += 1
            budget = RegexBudget()
            result = await matcher.match_definitions(str(text or ""), [definition], budget=budget)
            if list_id in result.matched_list_ids:
                hit_messages += 1
            if result.timed_out:
                timed_out += 1
            if budget.exhausted:
                budget_hit += 1
        return json_ok({
            "ready": True, "list_id": list_id, "scanned": scanned,
            "hit_messages": hit_messages, "timed_out": timed_out,
            "budget_exhausted": budget_hit,
            "capped": len(texts) >= cap or scanned < len(texts), "engine": ENGINE_NAME,
            "hard_timeout": bool(HAS_HARD_TIMEOUT),
        })

    async def export(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        list_id = _as_int(data.get("list_id"), 0) or None
        return json_ok(await build_regex_export(
            services, fmt=str(data.get("format") or "json"), list_id=list_id
        ))

    async def import_preview(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        return json_ok(parse_regex_import(str(data.get("content") or "")))

    async def import_apply(**kw: Any) -> Any:
        data = merge_payload(await json_body(default={}), kw)
        result = await apply_regex_import(services, str(data.get("content") or ""))
        if result.get("ready"):
            _changed(services)
            return json_ok(result)
        return json_err(str(result.get("message") or "导入失败"))

    return {
        "regexlists/list": lists,
        "regexlists/rules": rules,
        "regexlists/save": save,
        "regexlists/delete": delete,
        "regexlists/rule_add": rule_add,
        "regexlists/rule_update": rule_update,
        "regexlists/rule_toggle": rule_toggle,
        "regexlists/rule_remove": rule_remove,
        "regexlists/test": test,
        "regexlists/preview": preview,
        "regexlists/export": export,
        "regexlists/import_preview": import_preview,
        "regexlists/import_apply": import_apply,
    }


__all__ = ["build_regexlist_handlers"]
