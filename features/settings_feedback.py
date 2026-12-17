"""把「保存失败」翻译成**用户能照着做**的话。

为什么需要这一支（2026-10-21 用户实测）
---------------------------------------
面板保存失败时只回一行小字：

    未生效：advanced.collect_max_audit_chars（不能大于 20000）

三件事都错：① 写的是**英文键名**，用户在面板上根本搜不到；② 没说**范围**是多少；
③ 没说**为什么**有这个上限、**调大有什么后果**。用户原话：「这让人怎么去找呢？」

本模块只做一件事：把 ``{键: 原因}`` 变成「中文名 + 范围 + 你填的值 + 在哪一栏 + 为什么」，
**面板只负责排版，一个字都不自己猜**（本项目铁律：文案不许两处各算一遍）。

设计约束
--------
* 键名仍然**保留**（放进 ``key`` 字段）—— 排查/搜索时它有用，只是不再当主语；
* 中文名按 ``settings_titles.title_of``（单一来源）；群字段回退到 ``FIELD_SPECS`` 的展示名；
* 范围取自 schema 的 ``min``/``max``（**唯一来源**，所以 C 案的对齐做在 schema 上，
  这里不改任何判定）；
* ★ v0.67.3：上限分两种，文案也必须分两种 ——
  ``max``（**语义上限**，有 ``bound_kind: semantic``，真的会拦）配 ``bound_note``；
  ``recommend_max``（**建议值**，只提醒不拦）配 ``recommend_note``。
  两者混用会让用户以为"建议"也是拦人的，正是他抱怨的那件事；
* **用户填的值要回显**（截断到 40 字）：只说"不能大于 20000"而不说"你填了 25000"，
  用户还得自己回去看一眼。
"""

from __future__ import annotations

from typing import Any, Mapping

from features.settings_schema import THEMES, _iter_schema_fields, _theme_of, load_schema
from features.settings_titles import title_of

#: 主题 id → 人话标题（"去哪一栏改"用它）。
_THEME_LABELS: Mapping[str, str] = dict(THEMES)

#: 回显用户填的值的上限（够看清"我填了多少"，又不会被超长文本撑爆一行）。
VALUE_PREVIEW_MAX = 40


def _specs() -> dict[str, tuple[Mapping[str, Any], str]]:
    """``{dotted 键: (schema 片段, 高级分组名)}``。"""
    return {
        dotted: (spec, group)
        for dotted, spec, group in _iter_schema_fields(load_schema())
    }


def _preview(value: Any) -> str:
    if value is None:
        return ""
    text = str(value)
    return text if len(text) <= VALUE_PREVIEW_MAX else text[:VALUE_PREVIEW_MAX] + "…"


def _range_text(spec: Mapping[str, Any]) -> str:
    low, high = spec.get("min"), spec.get("max")
    if low is not None and high is not None:
        return f"{low:g}–{high:g}" if isinstance(low, float) or isinstance(high, float) else f"{low}–{high}"
    if high is not None:
        return f"不超过 {high}"
    if low is not None:
        return f"不小于 {low}"
    return ""


def _group_bounds(key: str) -> tuple[Any, Any] | None:
    """群字段的 ``(min, max)`` —— 来自**解析器自己**挂的 ``bounds``。

    为什么要单独取一份：v0.67.3 之后全局 schema 的同类字段只剩"建议值"，
    而**群配置页仍然按解析器的上下限硬校验**。两边口径不同，报错里的范围
    就必须跟着各自的来源走，否则会给用户一个"其实不是这个范围"的范围。
    """
    try:
        from infra.groupfields import FIELD_SPECS

        spec = FIELD_SPECS.get(key)
        if spec is None:
            return None
        bounds = getattr(spec[0], "bounds", None)
        return (bounds[0], bounds[1]) if bounds else None
    except Exception:  # noqa: BLE001 - 提示文案不许把保存流程带崩
        return None


def _group_label(key: str) -> str:
    """群配置字段的展示名（``FIELD_SPECS`` 里那句人话）。取不到就返回空串。"""
    try:
        from infra.groupfields import FIELD_SPECS

        spec = FIELD_SPECS.get(key)
        if spec is not None and len(spec) > 1:
            return str(spec[1] or "")
    except Exception:  # noqa: BLE001 - 提示文案不许把保存流程带崩
        pass
    return ""


def describe(key: str, reason: str, *, value: Any = None,
             specs: Mapping[str, tuple[Mapping[str, Any], str]] | None = None) -> dict[str, Any]:
    """一个失败项 → 结构化说明（前端照着排版即可）。"""
    table = _specs() if specs is None else specs
    spec, group = table.get(key, ({}, ""))
    label = title_of(key) if spec else (_group_label(key) or title_of(key))
    theme = _theme_of(key, group) if spec else ""
    #: 范围的口径：群字段以**解析器**为准（群配置页真的按它校验），其余以 schema 为准。
    bounds = _group_bounds(key)
    range_text = _range_text({"min": bounds[0], "max": bounds[1]}) if bounds else (
        _range_text(spec) if spec else ""
    )
    note = ""
    reason_text = str(reason or "")
    #: 只有"超范围"才给说明 —— 类型错误（"要填数字"）时给这个反而是噪音。
    #: v0.67.3 起"不能大于"只会来自**语义上限**，所以优先取 `bound_note`；
    #: 老 schema（或群字段）没有 `bound_note` 时回落到 `recommend_note`，不空手。
    if "不能大于" in reason_text:
        note = str(spec.get("bound_note") or spec.get("recommend_note") or "")
    elif "不能小于" in reason_text:
        note = str(spec.get("min_note") or "")
    return {
        "key": key,
        #: 中文名。取不到就空串 —— **前端不许拿键名冒充中文名**，宁可只显示键名一次。
        "label": label,
        "reason": reason_text,
        "range": range_text,
        "default": spec.get("default"),
        "value": _preview(value),
        "note": note,
        #: ★ v0.67.3：**只有群字段才给"去哪改"**。
        #: 原先是 `_THEME_LABELS[theme]` —— 也就是这一项自己所在的那一栏。
        #: 用户原话：「并且还提示说去运行参数与安全上限里改，我就是在这里改的呀」
        #: ⇒ 对 schema 里的项，这行是**循环提示**，一律不给。
        "where": _THEME_LABELS.get(theme, "") if (theme and not spec) else "",
    }


def describe_advisories(
    values: Mapping[str, Any] | None,
    specs: Mapping[str, tuple[Mapping[str, Any], str]] | None = None,
) -> dict[str, dict[str, Any]]:
    """**超过了建议值、但已经照存**的项 → 结构化提醒。

    与 :func:`describe` 的根本区别：那不是失败。文案例外 ——
    这里不许出现"未生效""不能大于"这类字眼，否则用户会以为被拦了。
    """
    table = _specs() if specs is None else specs
    out: dict[str, dict[str, Any]] = {}
    for key, raw in (values or {}).items():
        key = str(key)
        spec, group = table.get(key, ({}, ""))
        recommend = spec.get("recommend_max")
        if recommend is None:
            continue
        try:
            number = float(raw)
            ceiling = float(recommend)
        except (TypeError, ValueError):
            continue
        #: 0 常常是"关掉这个限制"的哨兵值（schema 里多处这么约定），不是超限。
        if number <= ceiling:
            continue
        out[key] = {
            "key": key,
            "label": title_of(key) if spec else (_group_label(key) or title_of(key)),
            "value": _preview(raw),
            "recommend_max": recommend,
            "note": str(spec.get("recommend_note") or ""),
        }
    return out


def advisory_line(item: Mapping[str, Any]) -> str:
    """建议超限的一行文字（后端日志 / 老前端兜底）。**措辞不许像报错**。"""
    label = str(item.get("label") or "")
    key = str(item.get("key") or "")
    head = f"{label}（{key}）" if label and label != key else key
    parts = [f"{head}：已按你填的 {item.get('value') or ''} 保存，超过建议值 "
             f"{item.get('recommend_max')}"]
    if item.get("note"):
        parts.append(str(item["note"]))
    return "；".join(p for p in parts if p)


def describe_failures(
    errors: Mapping[str, str] | None,
    values: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """批量版：``{键: 原因}`` → ``{键: 结构化说明}``。空输入返回空 dict。"""
    if not errors:
        return {}
    table = _specs()
    submitted = dict(values or {})
    return {
        str(key): describe(str(key), str(reason), value=submitted.get(key), specs=table)
        for key, reason in errors.items()
    }


def one_line(item: Mapping[str, Any]) -> str:
    """兜底的一行文字（后端日志 / 不支持结构化字段的老前端用）。"""
    label = str(item.get("label") or "")
    key = str(item.get("key") or "")
    head = f"{label}（{key}）" if label and label != key else key
    parts = [f"{head}：{item.get('reason') or ''}".rstrip("：")]
    if item.get("range"):
        parts.append(f"可填范围 {item['range']}")
    if item.get("value"):
        parts.append(f"你填的是 {item['value']}")
    if item.get("where"):
        parts.append(f"在「{item['where']}」里改")
    if item.get("note"):
        parts.append(str(item["note"]))
    return "；".join(p for p in parts if p)


__all__ = [
    "VALUE_PREVIEW_MAX",
    "advisory_line",
    "describe",
    "describe_advisories",
    "describe_failures",
    "one_line",
]
