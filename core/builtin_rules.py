"""系统内置规则注册表。

内置规则由代码实现检测逻辑，数据库只保存用户对启用状态、生效范围和动作的
配置。以后新增需要专门代码的检测能力时，只需实现一个检测器并在这里登记。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .idcard import count_valid_id_cards
from .wordlist_detectors import (
    DETECTOR_ID_CARD_18,
    ID_CARD_TABLE_NAME,
    PERSONAL_INFO_LABEL,
    PUBLIC_PERSONAL_INFO_CATEGORY,
)


@dataclass(frozen=True)
class BuiltinRuleSpec:
    key: str
    name: str
    description: str
    input_description: str
    version: str
    detector_type: str
    sensitive: bool = False
    public_label: str = ""
    public_category: str = ""
    requires_ocr: bool = False
    ocr_fixed: bool = False
    default_enabled: bool = False
    default_recall: bool = True
    default_warn: bool = False
    default_notify: bool = True
    default_mute: bool = False
    default_mute_seconds: int = 600
    default_severity: int = 10
    default_global_scope: bool = False


ID_CARD_RULE = BuiltinRuleSpec(
    key=DETECTOR_ID_CARD_18,
    name=ID_CARD_TABLE_NAME,
    description="检测当前消息正文和图片 OCR 文本中的 18 位身份证号，并校验出生日期与 GB 11643 校验位。",
    input_description="当前消息正文与图片 OCR 文本",
    version="idcard-v1",
    detector_type=DETECTOR_ID_CARD_18,
    sensitive=True,
    public_label=PERSONAL_INFO_LABEL,
    public_category=PUBLIC_PERSONAL_INFO_CATEGORY,
    requires_ocr=True,
    ocr_fixed=True,
)

BUILTIN_RULES: tuple[BuiltinRuleSpec, ...] = (ID_CARD_RULE,)
_BY_KEY = {spec.key: spec for spec in BUILTIN_RULES}


def builtin_rule_specs() -> tuple[BuiltinRuleSpec, ...]:
    return BUILTIN_RULES


def get_builtin_rule_spec(key: str) -> BuiltinRuleSpec | None:
    return _BY_KEY.get(str(key or "").strip())


def default_builtin_config(spec: BuiltinRuleSpec) -> dict[str, Any]:
    return {
        "rule_key": spec.key,
        "enabled": bool(spec.default_enabled),
        "recall": bool(spec.default_recall),
        "warn": bool(spec.default_warn),
        "notify": bool(spec.default_notify),
        "mute": bool(spec.default_mute),
        "mute_seconds": int(spec.default_mute_seconds),
        "severity": int(spec.default_severity),
        "global_scope": bool(spec.default_global_scope),
        "ocr_image_text": bool(spec.requires_ocr),
    }


def evaluate_builtin_rule(
    key: str,
    *,
    body_text: str,
    ocr_texts: tuple[str, ...] | list[str] = (),
) -> dict[str, Any]:
    """执行一条内置检测器。只返回数量与内部诊断，不返回命中原文。"""
    spec = get_builtin_rule_spec(key)
    if spec is None:
        return {"matched": False, "count": 0, "diagnostic": "unknown_rule"}
    if spec.detector_type == DETECTOR_ID_CARD_18:
        count = count_valid_id_cards(str(body_text or ""))
        for text in ocr_texts or ():
            count += count_valid_id_cards(str(text or ""))
        return {"matched": count > 0, "count": int(count), "diagnostic": ""}
    return {"matched": False, "count": 0, "diagnostic": "unsupported_detector"}


def builtin_definition(spec: BuiltinRuleSpec, config: Mapping[str, Any]) -> dict[str, Any]:
    """把代码描述与用户配置合成为运行期统一规则形状。"""
    base = default_builtin_config(spec)
    base.update(dict(config or {}))
    return {
        "id": 0,
        "list_id": 0,
        "rule_key": spec.key,
        "hit_key": f"builtin:{spec.key}",
        "hit_type": "builtin",
        "name": spec.name,
        "detector_type": spec.detector_type,
        "sensitive": bool(spec.sensitive),
        "public_label": spec.public_label,
        "public_category": spec.public_category,
        "enabled": bool(base.get("enabled")),
        "recall": bool(base.get("recall")),
        "warn": bool(base.get("warn")),
        "notify": bool(base.get("notify")),
        "mute": bool(base.get("mute")),
        "mute_seconds": max(0, int(base.get("mute_seconds") or 0)),
        "severity": max(0, min(10, int(base.get("severity") or 0))),
        "global_scope": bool(base.get("global_scope")),
        "ocr_image_text": bool(spec.requires_ocr or base.get("ocr_image_text")),
    }


__all__ = [
    "BUILTIN_RULES",
    "BuiltinRuleSpec",
    "ID_CARD_RULE",
    "builtin_definition",
    "builtin_rule_specs",
    "default_builtin_config",
    "evaluate_builtin_rule",
    "get_builtin_rule_spec",
]
