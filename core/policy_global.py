"""从**全局配置**构造策略快照。

从 ``core/policy.py`` 拆出（那支已经贴着行数上限）。

拆分边界很清楚：``policy.py`` 放**数据结构与解析器**（EffectivePolicy /
PolicyResolver / 分层机制），本模块只负责**一件事** ——
把 ``Settings`` 翻译成一份 :class:`EffectivePolicy`。

注意：全局层里那些"群配置管辖"的字段（提示词、判定模型、阈值、动作、
图片审查参数…）在"每群一份配置"语义下只是**默认值** ——
真正生效的值由 :mod:`infra.grouppolicy` 的配置层覆盖。
"""

from __future__ import annotations

from typing import Any

from . import keys
from .decision import DEFAULT_ACTIONS, parse_actions
from .policy import (
    MODE_FULL,
    RECALL_SCOPE_WINDOW,
    EffectivePolicy,
    parse_enforcement_mode,
)


def from_global(settings: Any) -> EffectivePolicy:
    """从全局配置构造策略快照。``settings`` 为 ``None`` 时返回全默认值。"""
    if settings is None:
        return EffectivePolicy()

    tokens = settings.get_items(keys.ACTIONS, ("warn", "recall", "notify"))
    actions = parse_actions(tokens) or DEFAULT_ACTIONS

    durations = tuple(
        d
        for d in settings.get_int_list(keys.ADV_PUNISH_DURATIONS, (60, 300, 1800, 7200))
        if d > 0
    ) or (60, 300, 1800, 7200)

    return EffectivePolicy(
        enabled=settings.get_bool(keys.ENABLED, True),
        dry_run=settings.get_bool(keys.DRY_RUN, False),
        # exempt_users 现在是**群配置管辖**字段（见 infra.groupfields）。
        # 这里仍读全局值，只服务于"没有分群策略层"的直连调用场景；
        # 已建配置的群由 GroupPolicyLayer 用本群名单覆盖。
        exempt_users=tuple(settings.get_items(keys.EXEMPT_USERS, ())),
        exempt_group_admin=settings.get_bool(keys.EXEMPT_GROUP_ADMIN, False),
        review_card=settings.get_bool(keys.REVIEW_CARD, True),
        collect_max_audit_chars=settings.get_int(
            keys.ADV_COLLECT_MAX_AUDIT_CHARS, 8000, minimum=256),
        image_blacklist_enable=settings.get_bool(keys.IMAGE_BLACKLIST_ENABLE, True),
        image_hash_max=settings.get_int(
            keys.IMAGE_HASH_MAX, 4, minimum=1),
        image_max_bytes=settings.get_int(
            keys.ADV_IMAGE_MAX_MB, 5, minimum=1)
        * 1024
        * 1024,
        image_timeout=settings.get_float(
            keys.ADV_IMAGE_TIMEOUT_SECONDS, 10.0, minimum=1.0),
        image_phash_enable=settings.get_bool(keys.IMAGE_PHASH_ENABLE, True),
        image_phash_max_distance=settings.get_int(
            keys.ADV_IMAGE_PHASH_MAX_DISTANCE, 16, minimum=0, maximum=128
        ),
        # 图片送审：这些是**群配置管辖**的字段，全局这里的值只是默认值
        vision_image_max=settings.get_int(
            keys.VISION_IMAGE_MAX, 3, minimum=0),
        vision_total_max_mb=settings.get_int(
            keys.VISION_TOTAL_MAX_MB, 8, minimum=0),
        vision_normalize_enable=settings.get_bool(keys.VISION_NORMALIZE_ENABLE, True),
        vision_supported_formats=tuple(
            str(x).strip().lower()
            for x in settings.get_items(
                keys.VISION_SUPPORTED_FORMATS, ("jpeg", "jpg", "png", "webp", "gif")
            )
            if str(x).strip()
        ),
        vision_convert_format=settings.get_str(keys.VISION_CONVERT_FORMAT, "jpeg"),
        vision_convert_max_side=settings.get_int(
            keys.VISION_CONVERT_MAX_SIDE, 1280, minimum=0),
        vision_convert_quality=settings.get_int(
            keys.VISION_CONVERT_QUALITY, 85, minimum=0, maximum=100
        ),
        regex_enabled=settings.get_bool(keys.ADV_RULES_REGEX_ENABLED, False),
        regex_patterns=tuple(settings.get_lines(keys.ADV_RULES_REGEX_PATTERNS, ())),
        llm_enabled=settings.get_bool(keys.LLM_ENABLE, True),
        judge_provider_id=settings.get_str(keys.JUDGE_PROVIDER_ID, ""),
        # 专用审图模型与判定模型一样是**群级字段**：这里读全局值只服务于
        # "没有分群策略层"的直连调用场景，已建配置的群由 GroupPolicyLayer 覆盖。
        vision_provider_id=settings.get_str(keys.VISION_PROVIDER_ID, ""),
        judge_system_prompt=settings.get_str(keys.JUDGE_SYSTEM_PROMPT, ""),
        # 降级链的全局默认（群级字段，此处只服务「没有分群策略层」的直连场景）。
        judge_fallback_providers=tuple(
            settings.get_lines(keys.JUDGE_FALLBACK_PROVIDERS, ())
        ),
        min_severity=settings.get_int(keys.MIN_SEVERITY, 5, minimum=0, maximum=10),
        actions=actions,
        enforcement_mode=parse_enforcement_mode(
            settings.get_str(keys.ENFORCEMENT_MODE, MODE_FULL)
        ),
        punish_enable=settings.get_bool(keys.PUNISH_ENABLE, True),
        punish_threshold=settings.get_int(
            keys.PUNISH_THRESHOLD, 3, minimum=1),
        punish_durations=durations,
        punish_max_seconds=settings.get_int(
            keys.ADV_PUNISH_MAX_SECONDS, 2_592_000, minimum=60),
        punish_window_hours=settings.get_int(
            keys.ADV_PUNISH_WINDOW_HOURS, 24, minimum=1),
        reminder_text=settings.get_str(keys.REMINDER_TEXT, ""),
        notify_email_enable=settings.get_bool(keys.NOTIFY_EMAIL_ENABLE, False),
        notify_email_to=settings.get_str(keys.NOTIFY_EMAIL_TO, ""),
        context_enabled=settings.get_bool(keys.ENABLE_CONTEXT_REVIEW, False),
        context_message_count=settings.get_int(
            keys.CONTEXT_MESSAGE_COUNT, 5, minimum=1),
        context_window_seconds=settings.get_int(
            keys.CONTEXT_WINDOW_SECONDS, 300, minimum=10),
        recall_context=settings.get_bool(keys.RECALL_CONTEXT, False),
        recall_context_scope=settings.get_str(
            keys.RECALL_CONTEXT_SCOPE, RECALL_SCOPE_WINDOW
        ),
        recall_context_max=settings.get_int(
            keys.ADV_RECALL_CONTEXT_MAX, 5, minimum=1),
        rule_flags={
            "regex": settings.get_bool(keys.ADV_RULES_REGEX_ENABLED, False),
            "llm": settings.get_bool(keys.LLM_ENABLE, True),
            "image_blacklist": settings.get_bool(keys.IMAGE_BLACKLIST_ENABLE, True),
        },
    )


