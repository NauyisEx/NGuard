"""把 schema 的 ``type`` 翻译成**面板控件类型** —— 从 settings_schema 拆出。

为什么单独一支
--------------
``settings_schema.py`` 反复贴着 400 行上限（每加一个键就要抠注释），
而"控件类型怎么判"是**独立职责**：它只回答"这个键在面板上长什么样"，
不关心有哪些键、也不关心取值。按项目纪律 —— 逻辑膨胀要拆分，不抬预算。

⚠️ 一条真机踩出来的规则（用户当场质问过）：

    「在完全接管提示词那个框和注入词检测不到的那个框，
      为什么要用单行文本框呢？你明知道这是多行内容。」

AstrBot 的 schema 里 ``text`` **就是多行**、``string`` 才是单行 ——
以前这里只认 ``LONG_TEXT_KEYS`` 白名单，于是**新增的多行键会被塞进单行框**
（提示词、注入词表都中招）。现在**按 schema 声明判**，白名单只作历史键的兜底。
"""

from __future__ import annotations

from typing import Any, Mapping

from features.settings_meta import (
    CHOICES_FROM_PROVIDERS,
    KEY_CHOICES,
    LIST_KEYS,
    LONG_TEXT_KEYS,
    MULTI_CHOICE_KEYS,
)


def _kind_of(spec: Mapping[str, Any], dotted: str = "") -> str:
    """把 schema 的 type 翻译成面板控件类型。"""
    raw = str(spec.get("type") or "string")
    if raw == "bool":
        return "bool"
    if raw == "int":
        return "int"
    if raw == "float":
        return "float"
    if raw == "list":
        return "list"
    # ⚠️ AstrBot 的 schema 里 ``text`` **就是多行文本**，``string`` 才是单行。
    # 以前只认 LONG_TEXT_KEYS 白名单，于是新增的多行键会被塞进单行框
    # （用户当场质问："你明知道这是多行内容"）。现在按 schema 声明判，白名单留作兜底。
    if raw == "text" or dotted in LONG_TEXT_KEYS:
        return "multiline"
    return "text"


#: 面板能认的**基础**控件类型（choice / multi / provider 由选项元数据派生，不在这里）。
_BASE_KINDS = frozenset({"bool", "int", "float", "list", "text", "multiline"})


def _field_options(dotted: str) -> list[dict[str, str]]:
    """选项的**统一形状**：``[{"value": …, "label": …}, …]``。

    为什么是对象数组而不是二元数组：面板要的是"值"和"给人看的中文"两样，
    二元数组只能靠位置记忆哪项是标签，前端一换语言或加字段就会错位。
    """
    return [
        {"value": str(value), "label": str(label)}
        for value, label in KEY_CHOICES.get(dotted, ())
    ]


def _panel_kind(
    dotted: str, spec: Mapping[str, Any], options: list[dict[str, str]]
) -> str:
    """按**固定优先级**决定控件类型（面板不硬编码任何字段名）。

    1. 多选键 → 勾选框组（用户点名要的："为什么不直接提供勾选框来勾选"）；
    2. 选项来自运行期模型清单 → 下拉；
    3. 有静态选项 → 下拉；
    4. 否则按 schema 的 type。
    """
    if dotted in MULTI_CHOICE_KEYS:
        return "multi"
    if dotted in CHOICES_FROM_PROVIDERS:
        return "provider"
    if options:
        return "choice"
    kind = "list" if dotted in LIST_KEYS else _kind_of(spec, dotted)
    return kind if kind in _BASE_KINDS else "text"


__all__ = ["_BASE_KINDS", "_field_options", "_kind_of", "_panel_kind"]
