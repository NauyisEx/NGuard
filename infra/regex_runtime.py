"""自定义正则的编译缓存与限时匹配服务。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from core.log import get_logger
from core.regex_rules import (
    ENGINE_NAME,
    HAS_HARD_TIMEOUT,
    MESSAGE_BUDGET_MS,
    PATTERN_TIMEOUT_MS,
    RegexBudget,
    RegexPatternError,
    compile_pattern,
    search_pattern,
)

_log = get_logger()


@dataclass(frozen=True)
class RegexCacheEntry:
    version: int
    compiled: tuple[tuple[int, str, Any], ...]
    invalid: tuple[tuple[int, str], ...]


@dataclass
class RegexMatchResult:
    matched_list_ids: list[int]
    diagnostics: list[str]
    timed_out: bool
    elapsed_ms: float


class RegexRuleMatcher:
    """按规则组版本缓存编译结果，并在消息预算内执行搜索。"""

    def __init__(self, store: Any = None) -> None:
        self._store = store
        self._cache: dict[int, RegexCacheEntry] = {}
        self._version: int = -1

    @property
    def ready(self) -> bool:
        return self._store is not None and bool(getattr(self._store, "ready", False))

    @property
    def engine_info(self) -> dict[str, Any]:
        return {"engine": ENGINE_NAME, "hard_timeout": bool(HAS_HARD_TIMEOUT)}

    def invalidate(self) -> None:
        self._cache.clear()
        self._version = -1

    async def _current_version(self) -> int:
        if self._version >= 0:
            return self._version
        if not self.ready:
            return 0
        try:
            self._version = int(await self._store.wordlist_version())
        except Exception:
            self._version = 0
        return self._version

    async def _entry_for(self, list_id: int, version: int) -> RegexCacheEntry:
        cached = self._cache.get(list_id)
        if cached is not None and cached.version == version:
            return cached
        rows = await self._store.list_enabled_regex_rules(int(list_id))
        compiled: list[tuple[int, str, Any]] = []
        invalid: list[tuple[int, str]] = []
        for row in rows:
            rule_id = int(row.get("id") or 0)
            pattern = str(row.get("pattern") or "")
            try:
                compiled.append((rule_id, pattern, compile_pattern(pattern)))
            except RegexPatternError as exc:
                invalid.append((rule_id, str(exc)))
        entry = RegexCacheEntry(
            version=version,
            compiled=tuple(compiled),
            invalid=tuple(invalid),
        )
        self._cache[int(list_id)] = entry
        return entry

    async def match_definitions(
        self,
        text: str,
        definitions: Sequence[Mapping[str, Any]],
        *,
        budget: RegexBudget | None = None,
        message_budget: bool = True,
    ) -> RegexMatchResult:
        """在一段文本上匹配所有生效规则组，每组首条命中后停止。"""
        started = asyncio.get_running_loop().time()
        owned = budget is None
        run_budget = budget or RegexBudget()
        matched: list[int] = []
        diagnostics: list[str] = []
        timed_out = False
        if not self.ready or not isinstance(text, str) or not text:
            return RegexMatchResult([], [], False, 0.0)
        version = await self._current_version()
        for definition in definitions:
            if not isinstance(definition, Mapping):
                continue
            list_id = int(definition.get("id") or 0)
            if list_id <= 0:
                continue
            entry = await self._entry_for(list_id, version)
            for rule_id, _pattern, compiled in entry.invalid:
                diagnostics.append(f"regex:invalid:{list_id}:{rule_id}")
            if not entry.compiled:
                continue
            for rule_id, _pattern, compiled_pattern in entry.compiled:
                if run_budget.exhausted:
                    diagnostics.append(f"regex:budget_exhausted:{list_id}")
                    timed_out = True
                    break
                timeout_ms = min(float(PATTERN_TIMEOUT_MS), run_budget.remaining_ms)
                result = search_pattern(compiled_pattern, text, timeout_ms=timeout_ms)
                run_budget.consume(result.elapsed_ms)
                if result.timed_out:
                    timed_out = True
                    diagnostics.append(f"regex:timeout:{list_id}:{rule_id}")
                    continue
                if result.error:
                    diagnostics.append(f"regex:error:{list_id}:{rule_id}")
                    continue
                if result.matched:
                    matched.append(list_id)
                    break
            if run_budget.exhausted:
                break
        elapsed = (asyncio.get_running_loop().time() - started) * 1000.0
        if not HAS_HARD_TIMEOUT:
            diagnostics.append("regex:soft_timeout_unavailable")
        return RegexMatchResult(matched, diagnostics, timed_out, elapsed)

    async def test_list(
        self, list_id: int, text: str, *, budget_ms: int = MESSAGE_BUDGET_MS
    ) -> dict[str, Any]:
        """只读测试一个规则组，不写缓存、违规记录或审计。"""
        if not self.ready:
            return {"ready": False, "message": "存储未就绪"}
        version = await self._current_version()
        entry = await self._entry_for(int(list_id), version)
        budget = RegexBudget(limit_ms=max(1, int(budget_ms)), remaining_ms=float(max(1, int(budget_ms))))
        matched: list[int] = []
        details: list[dict[str, Any]] = []
        timed_out = False
        for rule_id, _pattern, compiled in entry.invalid:
            details.append({"rule_id": rule_id, "status": "invalid"})
        for rule_id, pattern, compiled_pattern in entry.compiled:
            if budget.exhausted:
                timed_out = True
                details.append({"rule_id": rule_id, "status": "budget_exhausted"})
                break
            result = search_pattern(
                compiled_pattern, str(text or ""),
                timeout_ms=min(float(PATTERN_TIMEOUT_MS), budget.remaining_ms),
            )
            budget.consume(result.elapsed_ms)
            status = "matched" if result.matched else (
                "timeout" if result.timed_out else ("error" if result.error else "no_match")
            )
            if result.timed_out:
                timed_out = True
            if result.matched:
                matched.append(rule_id)
            details.append({"rule_id": rule_id, "status": status,
                            "elapsed_ms": round(result.elapsed_ms, 3)})
        return {
            "ready": True, "list_id": int(list_id), "matched_rule_ids": matched,
            "matched": bool(matched), "timed_out": timed_out,
            "elapsed_ms": round(budget.limit_ms - budget.remaining_ms, 3),
            "remaining_ms": round(max(0.0, budget.remaining_ms), 3),
            "details": details, "engine": ENGINE_NAME,
            "hard_timeout": bool(HAS_HARD_TIMEOUT), "message": "",
        }


class BuiltinRuleService:
    """把代码注册的内置规则与数据库配置合成统一规则定义。"""

    def __init__(self, store: Any = None) -> None:
        self._store = store

    @property
    def ready(self) -> bool:
        return self._store is not None and bool(getattr(self._store, "ready", False))

    async def list_configs(self) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        await self._store.ensure_builtin_rule_configs()
        return await self._store.list_builtin_configs()

    async def definitions_for_group(self, group_ref: str) -> list[dict[str, Any]]:
        if not self.ready:
            return []
        from core.builtin_rules import builtin_definition, get_builtin_rule_spec

        rows = await self._store.builtin_configs_for_group(str(group_ref or ""))
        out: list[dict[str, Any]] = []
        for row in rows:
            spec = get_builtin_rule_spec(str(row.get("rule_key") or ""))
            if spec is None:
                continue
            out.append(builtin_definition(spec, row))
        return out

    async def save(self, rule_key: str, **kwargs: Any) -> bool:
        if not self.ready:
            return False
        await self._store.ensure_builtin_rule_configs()
        return await self._store.save_builtin_config(str(rule_key), **kwargs)


__all__ = [
    "BuiltinRuleService",
    "RegexCacheEntry",
    "RegexMatchResult",
    "RegexRuleMatcher",
]
