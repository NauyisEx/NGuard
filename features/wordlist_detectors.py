"""本地文字规则分派：关键词、自定义正则与系统内置规则。"""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from core.builtin_rules import evaluate_builtin_rule
from core.regex_rules import RegexBudget
from core.wordlist_detectors import (
    DETECTOR_KEYWORD,
    detector_type_of,
    is_builtin_detector,
    is_regex_detector,
)
from infra.wordlist import hit_item_for_definition


async def match_wordlist_definitions(
    matcher: Any,
    definitions: Sequence[Mapping[str, Any]],
    text: str,
    *,
    detector_text: str | None = None,
    regex_matcher: Any = None,
    regex_budget: RegexBudget | None = None,
    diagnostics: list[str] | None = None,
) -> list[dict[str, Any]]:
    """按规则类型分派匹配并返回统一命中形状。"""
    keyword_text = text if isinstance(text, str) else ""
    builtin_text = keyword_text if detector_text is None else detector_text
    if not isinstance(builtin_text, str):
        builtin_text = ""
    if not keyword_text.strip() and not builtin_text.strip():
        return []

    keyword_defs = [
        dict(definition) for definition in definitions
        if detector_type_of(definition) == DETECTOR_KEYWORD
    ]
    regex_defs = [
        dict(definition) for definition in definitions
        if is_regex_detector(definition)
    ]
    found: list[dict[str, Any]] = []
    if keyword_defs and matcher is not None and keyword_text.strip():
        found.extend(await matcher.match_lists(keyword_text, lists=keyword_defs))

    if regex_defs and regex_matcher is not None and keyword_text.strip():
        result = await regex_matcher.match_definitions(
            keyword_text, regex_defs, budget=regex_budget
        )
        if diagnostics is not None and isinstance(result.diagnostics, list):
            diagnostics.extend(result.diagnostics)
        matched_ids = set(int(x) for x in result.matched_list_ids)
        for definition in regex_defs:
            list_id = int(definition.get("id") or 0)
            if list_id in matched_ids:
                found.append(
                    hit_item_for_definition(definition, (), hit_count=1)
                )

    for definition in definitions:
        if not isinstance(definition, Mapping) or not is_builtin_detector(definition):
            continue
        if not builtin_text.strip():
            continue
        result = evaluate_builtin_rule(
            str(definition.get("rule_key") or "id_card_18"),
            body_text=builtin_text,
            ocr_texts=(),
        )
        count = int(result.get("count") or 0)
        if count > 0:
            found.append(
                hit_item_for_definition(definition, (), hit_count=count)
            )

    found.sort(
        key=lambda item: (
            -int(item.get("severity") or 0),
            int(item.get("list_id") or 0),
            str(item.get("hit_key") or ""),
        )
    )
    return found


def builtin_ocr_required(definitions: Sequence[Mapping[str, Any]]) -> bool:
    return any(
        isinstance(definition, Mapping)
        and is_builtin_detector(definition)
        and bool(definition.get("ocr_image_text"))
        for definition in definitions
    )


id_card_ocr_required = builtin_ocr_required


def regex_ocr_required(definitions: Sequence[Mapping[str, Any]]) -> bool:
    return any(
        isinstance(definition, Mapping)
        and is_regex_detector(definition)
        and bool(definition.get("ocr_image_text"))
        for definition in definitions
    )


__all__ = [
    "builtin_ocr_required",
    "id_card_ocr_required",
    "match_wordlist_definitions",
    "regex_ocr_required",
]
