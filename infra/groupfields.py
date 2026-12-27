"""群配置的**字段规格** —— 允许配什么、怎么校验、怎么呈现。

从 ``infra/grouppolicy.py`` 拆出（那支超出行数上限）。

拆分边界按"**描述字段**"与"**用字段**"划：

* 本模块：字段白名单、解析/校验、以及给面板用的呈现元数据（kind / choices）；
* ``grouppolicy.py``：把字段套进策略（``GroupPolicyLayer``）与读写服务。

这样"能配哪些项"与"配置怎么生效"互不干扰：加一个可配项只需动这个文件。

**字段名必须与** :class:`core.policy.EffectivePolicy` **的字段逐字一致** ——
曾经写成 ``llm_enable``（策略字段其实叫 ``llm_enabled``），结果
``dataclasses.replace`` 抛 TypeError 又被吞掉，"设置成功"却什么都没改。
``tests/test_group_policy.py`` 里有契约测试守着这条。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.models import ActionKind
from core.policy import (
    RECALL_SCOPE_DESIGNATED,
    RECALL_SCOPE_WINDOW,
)

# 取值解析器住在 infra/groupfield_parsers.py（本模块贴着 400 行兜底预算）。
# 这里 import 名字而不是抄一份实现：解析规则只有一处定义。
from .groupfield_parsers import (
    _make_int,
    _parse_actions,
    _parse_bool,
    _parse_durations,
    _parse_formats,
    _parse_image_format,
    _parse_members,
    _parse_providers,
    _parse_recipients,
    _parse_time,
    _parse_text,
)


# ---------------------------------------------------------------------------
# 字段规格
# ---------------------------------------------------------------------------


#: 允许分群覆盖的字段 → (是否可解析，解析函数，展示名)。
#: **这是安全边界**：不在这里的字段，命令改不动。
FIELD_SPECS: Mapping[str, tuple[Any, str]] = {
    # -- 「每群一份配置」的核心四项 ----------------------------------------
    "review_enabled": (_parse_bool, "本群审核开关（开启 / 关闭）"),
    "review_schedule_enabled": (_parse_bool, "每日定时审核（开启 / 关闭）"),
    "review_schedule_start": (_parse_time, "每日审核开始时间（HH:MM）"),
    "review_schedule_end": (_parse_time, "每日审核结束时间（HH:MM）"),
    "allow_member_report": (_parse_bool, "允许群成员举报"),
    "report_same_sender_limit": (
        _make_int(2, 200),
        "举报场景：同一发送者重复消息阈值",
    ),
    "report_multi_sender_limit": (
        _make_int(2, 100),
        "举报场景：多人重复消息阈值",
    ),
    "judge_system_prompt": (_parse_text, "本群判定提示词（随消息一起交给大模型）"),
    "judge_provider_id": (_parse_text, "本群判定模型（留空用插件级默认）"),
    # 专用审图模型：**只在消息带图时**启用。用户可以因此把主模型换成更便宜的，
    # 把图片交给更强的视觉模型。留空 = 跟随上面的判定模型（默认行为不变）。
    "vision_provider_id": (_parse_text, "专用审图模型（带图时才用；留空 = 用主判定模型）"),
    # 降级链：中转站不稳定时按顺序换模型。**顺序即优先级**（先便宜的）。
    "judge_fallback_providers": (
        _parse_providers,
        "判定模型的降级顺序（前一个没成功才用下一个；留空 = 不降级）",
    ),
    "notify_email_to": (_parse_recipients, "本群告警收件人（逗号分隔，留空则不发邮件）"),
    # 免审成员：这些人的消息在本群一律不审。**群级** —— 不同群想放行的人不同。
    "exempt_users": (_parse_members, "免审成员（逗号分隔；群内可用命令加人，不必手填 ID）"),
    # -- 处置姿态 -----------------------------------------------------------
    "min_severity": (_make_int(0, 10), "处置阈值（0–10）"),
    "actions": (_parse_actions, "普通违规处置动作（可留空）"),
    "punish_enable": (_parse_bool, "递增禁言（开启 / 关闭）"),
    "punish_threshold": (_make_int(1, 1000), "禁言起始次数"),
    # 普通禁言：固定时长，不受递增次数影响。0 = 本群不做普通禁言。
    "mute_default_seconds": (
        _make_int(0, 2_592_000),
        "普通禁言固定时长（秒；0 = 不普通禁言）",
    ),
    # 递增禁言的阶梯 / 封顶 / 窗口：**每群独立**（用户 2026-11-02 要求）。
    "punish_durations": (_parse_durations, "递增禁言档位（秒，逗号分隔）"),
    "punish_max_seconds": (_make_int(60, 2_592_000), "单次禁言时长上限（秒）"),
    "punish_window_hours": (_make_int(1, 8760), "违规累计窗口（小时）"),
    # -- 各判定通道开关 -----------------------------------------------------
    # ⚠️ 键名**必须与 EffectivePolicy 的字段名逐字一致** ——
    #    这里曾经写成 `llm_enable`（策略字段其实叫 `llm_enabled`），
    #    结果是 `dataclasses.replace(policy, llm_enable=…)` 抛 TypeError、
    #    被 except 吞掉 → "设置成功"但**什么都没改**，纯静默失效。
    #    `tests/test_group_policy.py::test_field_specs_match_policy_fields` 守着这条。
    "llm_enabled": (_parse_bool, "大模型语义判定（关闭后仅本地词表/规则/图片黑名单，邮件告警仍按设置发送）"),
    "image_blacklist_enable": (_parse_bool, "图片黑名单（开启 / 关闭）"),

    # 感知哈希（pHash）的两个参数**已从分群配置里移出**（v0.68.0，2026-10-22
    # 用户拍板）：它们本来就是"每张图表的属性"，放在群这一层等于同一件事
    # 配两遍，而且面板上那句「-1 = 跟随全局」跟的是一个**设置页不存在**的值
    # （它其实来自本群的 group_policies）⇒ 用户当场质疑「那这里跟的是哪个值」。
    # 现在：开关与阈值都在「内容黑名单 → 图片 → 某张表」里，看到什么就是什么。
    # ⚠️ 不要把它们加回来：`core/policy.py` 里那两个字段仍存在（历史兼容），
    #    但**不再接受群级覆盖**；加回来就等于恢复"两个地方管一个开关"。
    # -- 图片送审（视觉判定）------------------------------------------------
    "vision_image_max": (_make_int(0, 50), "单条消息送审图片张数上限"),
    "vision_total_max_mb": (_make_int(0, 500), "送审图片总体积预算（MB，0=不限）"),
    "vision_normalize_enable": (_parse_bool, "送审前归一化（动图取首帧 / 缩长边 / 转格式）"),
    "vision_supported_formats": (_parse_formats, "免转换的格式（逗号分隔）"),
    "vision_convert_format": (_parse_image_format, "归一化目标格式"),
    "vision_convert_max_side": (_make_int(0, 8000), "缩放长边上限（像素，0=不缩放）"),
    "vision_convert_quality": (_make_int(0, 100), "转 JPEG 质量（0=库默认）"),
    # -- 图片送审（视觉判定）------------------------------------------------
    "review_card": (_parse_bool, "卡片文本审查（开启 / 关闭）"),
    "context_enabled": (_parse_bool, "上下文审核：附带同一发送者近期发言（开启 / 关闭）"),
    "context_message_count": (_make_int(1, 50), "最多附带同一发送者最近 N 条发言，历史另用一份合成文本预算，优先保留最新的完整消息"),
    "context_window_seconds": (_make_int(10, 86400), "同一发送者的发言时间窗（秒）"),
    "recall_context": (_parse_bool, "连带撤回（只撤其中被判定参与违规的那几条）"),
    "recall_context_max": (_make_int(1, 50), "连带撤回最多撤几条（不含本条触发消息）"),
    "recall_context_scope": (
        _parse_text,
        "连带撤回范围（窗口内全撤 / 只撤模型指认的）",
    ),
}

#: 字段的**呈现方式** —— 面板据此渲染表单控件。
#:
#: 为什么要有它：面板**不允许硬编码字段列表**（那正是"零硬编码"约定要防的事）。
#: 加了新字段只要在这里补一行，面板就会自动多出对应的输入项。
#: kind：``bool`` 开关 / ``text`` 文本（``multiline`` 是它的多行变体，出面时归一）/
#: ``int`` 数字 / ``choice`` 下拉（附带可选项）/
#: ``multi`` 勾选框组 / ``provider`` 运行期模型下拉。
#: 群配置字段的常驻详细说明（面板在输入控件下方直接显示）。
FIELD_DESCRIPTIONS: Mapping[str, str] = {
    "report_same_sender_limit": (
        "仅用于群成员引用消息并发送「群守卫举报」时的重复内容聚合处理，"
        "不用于自动审核、词表、图片黑名单或「群守卫撤回」。系统会先排除管理员、"
        "免审成员、已撤回消息和机器人消息，再统计剩余有效消息。只有全部有效消息"
        "都来自同一发送者，且有效消息总数严格小于该值时才批量执行本群配置的动作。"
    ),
    "report_multi_sender_limit": (
        "仅用于群成员引用消息并发送「群守卫举报」时的多人重复内容聚合处理，"
        "不用于自动审核、词表、图片黑名单或「群守卫撤回」。系统会先排除管理员、"
        "免审成员、已撤回消息和机器人消息，再统计剩余有效消息。当有效消息来自"
        "两个及以上发送者（例如同一人的多个账号）且总数严格小于该值时才批量处理。"
        "只有一个有效发送者时使用「同一发送者重复消息阈值」。"
    ),
}

FIELD_KINDS: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "review_enabled": ("bool", ()),
    "review_schedule_enabled": ("bool", ()),
    "review_schedule_start": ("time", ()),
    "review_schedule_end": ("time", ()),
    "allow_member_report": ("bool", ()),
    "report_same_sender_limit": ("int", ()),
    "report_multi_sender_limit": ("int", ()),
    "judge_system_prompt": ("multiline", ()),
    "judge_provider_id": ("provider", ()),
    "vision_provider_id": ("provider", ()),
    # 「有序的模型列表」——与 multi（无序集合）不同，顺序有语义。
    "judge_fallback_providers": ("provider_chain", ()),
    "notify_email_to": ("text", ()),
    "exempt_users": ("text", ()),
    "min_severity": ("int", ()),
    "actions": ("multi", ("recall", "warn", "mute", "notify")),
    "punish_enable": ("bool", ()),
    "punish_threshold": ("int", ()),
    "mute_default_seconds": ("int", ()),
    "punish_durations": ("text", ()),
    "punish_max_seconds": ("int", ()),
    "punish_window_hours": ("int", ()),
    "llm_enabled": ("bool", ()),
    "image_blacklist_enable": ("bool", ()),
    "vision_image_max": ("int", ()),
    "vision_total_max_mb": ("int", ()),
    "vision_normalize_enable": ("bool", ()),
    "vision_supported_formats": ("text", ()),
    "vision_convert_format": ("choice", ("jpeg", "png")),
    "vision_convert_max_side": ("int", ()),
    "vision_convert_quality": ("int", ()),
    "review_card": ("bool", ()),
    "context_enabled": ("bool", ()),
    "context_message_count": ("int", ()),
    "context_window_seconds": ("int", ()),
    "recall_context": ("bool", ()),
    "recall_context_max": ("int", ()),
    "recall_context_scope": (
        "choice",
        (RECALL_SCOPE_DESIGNATED, RECALL_SCOPE_WINDOW),
    ),
}

#: 可选值的**中文标签** —— 面板直接显示它，不需要自己维护一份映射。
#:
#: 为什么要有它：用户明确说过
#: > 「在处置动作那里，为什么不直接提供勾选框来勾选，要用英文参数来代替？
#: >   这样对用户来说很不方便。」
#: 英文取值是给代码看的，中文标签才是给人看的。标签集中在这里，
#: 就不会出现"某个字段加了英文取值却忘了配标签"的漂移（有契约测试守着）。
FIELD_OPTION_LABELS: Mapping[str, Mapping[str, str]] = {
    "actions": {
        "recall": "撤回消息",
        "warn": "群内警告",
        "mute": "禁言",
        "notify": "邮件通知管理员",
    },
    "vision_convert_format": {"jpeg": "JPEG", "png": "PNG"},
    "recall_context_scope": {
        RECALL_SCOPE_WINDOW: "窗口内全撤（推荐：不依赖模型填字段）",
        RECALL_SCOPE_DESIGNATED: "只撤模型指认参与违规的那几条",
    },
}

#: 高级项 → 分组名（人话）。面板按它把这些项折叠成几个主题块。
#:
#: 用户原话：「每一项有关的管理参数，在这一项的普通设置后面加一个高级按钮，
#: 点了之后直接在旁边展开。」所以高级项必须**按主题分组**，
#: 而不是糊成一块"更多设置"。不在表里的高级项统一落到 ``其他``。
#:
#: 写成"分组 → 字段"再反转：每个字段名只出现一次，增删字段时不会漏改分组。
_SECTION_FIELDS: Mapping[str, tuple[str, ...]] = {
    # 生效范围与豁免（成员标识列表，用户通常用群内命令维护，不手填）
    "生效范围与豁免": ("exempt_users",),
    "各判定通道开关": (
        "llm_enabled", "review_card",
        "image_blacklist_enable",
    ),
    # 上下文审核与连带撤回（用户点名要这两项可配）
    "上下文审核与连带撤回": (
        "context_enabled", "context_message_count", "context_window_seconds",
        "recall_context", "recall_context_max",
        "recall_context_scope",
    ),
    "图片送审（视觉）": (
        "vision_provider_id",
        "vision_image_max", "vision_total_max_mb", "vision_normalize_enable",
        "vision_supported_formats", "vision_convert_format", "vision_convert_max_side",
        "vision_convert_quality",
    ),
    "处置与禁言": (
        "min_severity", "mute_default_seconds",
        "punish_enable", "punish_threshold", "punish_durations",
        "punish_max_seconds", "punish_window_hours",
    ),
}

ADVANCED_SECTIONS: Mapping[str, str] = {
    field: section for section, fields in _SECTION_FIELDS.items() for field in fields
}

#: 高级项的兜底分组：新增字段忘了归类时至少有个去处（契约测试要求 section 非空）。
SECTION_OTHER = "其他"

#: 面板表单里**首要展示**的字段（其余归入"更多设置"，避免一屏塞满）。
PRIMARY_FIELDS: tuple[str, ...] = (
    "review_enabled",
    "review_schedule_enabled",
    "review_schedule_start",
    "review_schedule_end",
    "allow_member_report",
    "report_same_sender_limit",
    "report_multi_sender_limit",
    "judge_system_prompt",
    "judge_provider_id",
    "judge_fallback_providers",
    "actions",
    "mute_default_seconds",
    "notify_email_to",
)

#: 字段的默认值（用于面板回显）。**取自 EffectivePolicy 的默认值**，
#: 不再从全局配置借 —— 全局策略字段已经不下放到群了。
def default_values() -> dict[str, Any]:
    from core.policy import EffectivePolicy

    defaults = EffectivePolicy()
    out: dict[str, Any] = {}
    for name in FIELD_SPECS:
        value = getattr(defaults, name, None)
        out[name] = _encode(value) if value is not None else ""
    return out


#: 面板能认的 kind 取值集合（与 ``features/settings_schema.py`` 对齐）。
#:
#: ``provider_chain`` 是 2026-10-05 为「判定模型降级顺序」加的：它与 ``multi``
#: 的区别是**顺序有语义**，所以不能渲染成勾选框组（勾选框组的顺序由 DOM 决定，
#: 用户改不了）。前端的渲染实现在 ``pages/console/app.js`` 的 ``renderField``。
_PANEL_KINDS = frozenset(
    {"bool", "int", "float", "list", "text", "time", "multiline", "choice", "multi",
     "provider", "provider_chain"}
)


def _panel_options(name: str, choices: tuple[str, ...]) -> list[dict[str, str]]:
    """选项的统一形状 —— 与设置页一致：``[{"value": …, "label": …}, …]``。

    标签取自 :data:`FIELD_OPTION_LABELS`（唯一来源）；缺标签时回落到英文取值，
    由契约测试把"忘了配标签"变红。
    """
    labels = FIELD_OPTION_LABELS.get(name, {})
    return [{"value": str(v), "label": str(labels.get(v, v))} for v in choices]


def _panel_fields(name: str, label: str, value: str, default: Any) -> dict[str, Any]:
    """把一个群配置字段翻译成面板条目。

    kind 的派生顺序（**固定**，与设置页同一套）：
    1. 声明为多选 → ``multi``（勾选框组）；
    2. 声明为运行期模型 → ``provider``（下拉，选项来自 ``providers/list``）；
    3. 有静态选项 → ``choice``（下拉）；
    4. 否则按声明的类型（``multiline`` 就是多行文本，**不再归一成 ``text``**：
       提示词用单行输入框是看不见内容的，用户明确要求过这一项要能改）。
    """
    declared, choices = FIELD_KINDS.get(name, ("text", ()))
    options = _panel_options(name, choices)
    if declared in ("multi", "provider", "provider_chain"):
        # 这三种的取值形态与「有静态选项」不同，**不**降级成 choice：
        # multi 是勾选框组、provider 的选项来自运行期模型清单、
        # provider_chain 是一个**有序**列表（选项同样来自运行期）。
        kind = declared
    elif options:
        kind = "choice"
    else:
        kind = declared
    if kind not in _PANEL_KINDS:
        kind = "text"
    primary = name in PRIMARY_FIELDS
    #: ★ v0.67.2：范围来自**解析器自己**（``_make_int`` 挂的 ``bounds``），
    #: 面板把它写成「可填 1–50；默认 5」——`min`/`max` 属性不给人看，
    #: 这是"隐性上限"的另一半（群配置页也有同样的问题）。
    parser = FIELD_SPECS.get(name, (None, ""))[0]
    bounds = getattr(parser, "bounds", None)
    low, high = (bounds if bounds else (None, None))
    return {
        "name": name,
        "label": label,
        "kind": kind,
        "options": options,
        "value": value,
        "min": low,
        "max": high,
        "default": default,
        "description": FIELD_DESCRIPTIONS.get(name, ""),
        "primary": primary,
        # 高级项要能按主题分组展开 —— 基础项没有分组（section 为空串）。
        "advanced": not primary,
        "section": "" if primary else ADVANCED_SECTIONS.get(name, SECTION_OTHER),
    }


def describe_for_panel(current: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """把字段清单交给面板（**面板不硬编码任何字段名**）。

    ``current`` 是该群已经设置过的值；没设置过的回落到默认值。
    这样面板既知道"能配什么"，也知道"现在是什么"。

    每个条目都带 ``advanced`` 与 ``section``：基础项直接展示，
    高级项按 ``section`` 折叠成一个可展开的主题块（用户点名的交互）。
    """
    defaults = default_values()
    merged = dict(defaults)
    for name, value in (current or {}).items():
        if name in FIELD_SPECS:
            merged[name] = _encode(value)
    return [
        _panel_fields(name, label, merged.get(name, ""), defaults.get(name))
        for name, (_parser, label) in FIELD_SPECS.items()
    ]


#: **群配置管辖的字段** —— 也就是"从全局配置里下放到每个群"的那一批。
#:
#: 在"每群一份配置"语义下，这份集合是判定"某个字段该由谁说了算"的唯一依据：
#: 属于它的字段**只认群配置**（不再与全局值合并），不属于它的字段
#: （插件总开关、SMTP 连接、限流、素材大小上限等运行参数）继续继承全局。
_GROUP_SCOPED: frozenset[str] = frozenset(FIELD_SPECS)


#: 允许分群覆盖的字段名（供诊断与测试使用）。
ALLOWED_FIELDS: tuple[str, ...] = tuple(FIELD_SPECS)


def parse_field(field: str, value: str) -> Any:
    """解析并校验一个字段值。非法时抛 ``ValueError``（带可读提示）。"""
    spec = FIELD_SPECS.get(str(field).strip())
    if spec is None:
        raise ValueError(
            f"不支持覆盖字段「{field}」。可用的有：{'、'.join(ALLOWED_FIELDS)}"
        )
    parser, _label = spec
    return parser(value)


def describe_fields() -> str:
    return "\n".join(
        f"· {name} —— {label}" for name, (_p, label) in FIELD_SPECS.items()
    )




def _encode(value: Any) -> str:
    """把解析后的值编码成存储字符串。"""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, ActionKind):
        return value.value
    if isinstance(value, (tuple, list)):
        return ",".join(
            item.value if isinstance(item, ActionKind) else str(item) for item in value
        )
    return str(value)

