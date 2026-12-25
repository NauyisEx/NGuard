"""设置页的**字段清单与校验** —— schema、主题分组、取值转换。

从 ``features/webui_settings.py`` 拆出（那支超了 400 行预算）。

边界很清楚：本模块**只跟配置打交道**（读 schema、分组、校验），
不碰面板路由、也不碰框架 —— 因此可以完全脱离框架单测。

为什么要有主题分组
------------------
用户嫌 AstrBot 那页"一长列从上往下滑"，并要求：

> 「每一项有关的管理参数，在这一项的普通设置后面加一个高级按钮，
>   点了之后直接在旁边展开。」

内部 ``settings_schema.json`` 的 ``advanced`` 项**自带 ``group`` 字段**
（"通知"、"图片与表情包"…）—— 那就是天然的"高级分组"，
本模块把它与顶层项**按主题对齐**，于是每个主题下面都是
"普通设置 + 高级按钮 → 展开该主题的高级项"。

⚠️ 每个 schema 键都必须能归到某个主题（有契约测试守着）。
漏掉的键会**无处可去**，那等于设置页藏了东西。
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any, Mapping

from core import keys
from core.log import get_logger

_log = get_logger()

SCHEMA_PATH = Path(__file__).resolve().parent / "settings_schema.json"

#: 设置页的主题（顺序即显示顺序）。``(id, 显示名)``
#:
#: ⚠️ **标题必须与"这个主题下实际还有什么字段"相符**（2026-10-13 修正）：
#: 「关键词」「链接」这两条通道连词表种类一起在 v0.64.0 删掉了，标题里再提它们
#: 就是"文案与事实不符"——用户会去找一个已经不存在的开关。
#: 主题下**一个字段都不剩**时，`:func:`build_settings_page` 会把它整个丢掉（见那里的
#: ``if themes[tid]["basic"] or themes[tid]["advanced"]``），不会渲染成空标题；
#: 所以这里保留条目的前提是"它还有字段"。
THEMES: tuple[tuple[str, str], ...] = (
    ("basic", "总开关与运行模式"),
    ("scope", "生效范围与豁免"),
    # keyword 通道已删，但「通道定级」这一组（正则命中 / 图片哈希命中的**严重度**）还在，
    # 所以这个主题保留，只是标题改成它现在真正装的东西。
    ("keyword", "本地命中严重度（正则 / 图片哈希）"),
    ("channels", "判定通道（正则规则）"),
    #: ★ 2026-10-19（v0.66.6）词表**匹配档位**是全局键，与"词表长什么样"（存库里）无关，
    #: 所以它需要一个自己的主题：塞进「运行参数」会让用户在"上限/超时"里找一个语义开关。
    ("wordlist", "词表匹配"),
    ("judge", "语义判定（大模型）"),
    ("vision", "图片与表情包"),
    ("context", "上下文审核与连带撤回"),
    ("enforce", "违规处置"),
    ("notify", "邮件通知"),
    ("dedup", "缓存与去重"),
    ("runtime", "运行参数与安全上限"),
    ("storage", "存储与运维"),
    ("binding", "群绑定与面板"),
    #: ★ v0.67.0：入群审批的 4 个旋钮。单独成主题而不是塞进「群绑定」——
    #: 它是**群成员进出**的事，与"面板怎么进"不是一类。
    ("join", "入群审批"),
)

#: 顶层键 → 主题。
KEY_THEME: Mapping[str, str] = {
    # 总开关与运行模式
    "enabled": "basic",
    "dry_run": "basic",
    # 它决定"插件在不在这个机器人上工作"，归总开关主题（而不是"生效范围与豁免"，
    # 后者讲的是"哪些人 / 哪些群"，这里讲的是"哪个机器人实例"）。
    "enabled_platform_ids": "basic",
    # 生效范围与豁免
    "exempt_users": "scope",
    #: 群成员名录与「免审名单」是同一件事的两面（它就是为了批量设免审而存在），
    #: 所以归到同一个主题，用户的认知路径最短。
    "members_enabled": "scope",
    "exempt_group_admin": "scope",
    "admin_ids": "scope",
    #: 超级管理员与管理员名单同主题：都是"谁能用哪些命令"的问题。
    "super_admin_ids": "scope",
    "recall_unauthorized_command": "scope",
    # 判定通道
    # ⚠️ 「链接」那三条（review_link / link_blacklist / link_whitelist）在更早的版本
    # 就已随链接通道一起删除；**别再回填**（映射留着只会让后来的人以为还有这条通道）。
    "review_card": "channels",
    # 语义判定
    "llm_enable": "judge",
    "llm_relay_enabled": "judge",
    "judge_provider_id": "judge",
    "judge_system_prompt": "judge",
    # 图片与表情包
    "image_blacklist_enable": "vision",
    "image_phash_enable": "vision",
    "image_hash_max": "vision",
    "vision_image_max": "vision",
    "vision_total_max_mb": "vision",
    "vision_normalize_enable": "vision",
    "vision_supported_formats": "vision",
    "vision_convert_format": "vision",
    "vision_convert_max_side": "vision",
    "vision_convert_quality": "vision",
    # 上下文审核与连带撤回
    "enable_context_review": "context",
    "context_message_count": "context",
    "context_window_seconds": "context",
    "recall_context": "context",
    # 违规处置
    "min_severity": "enforce",
    "actions": "enforce",
    "reminder_text": "enforce",
    "punish_enable": "enforce",
    "punish_threshold": "enforce",
    # 邮件通知
    "notify_email_enable": "notify",
    "notify_email_to": "notify",
    "notify_mail_from": "notify",
    "notify_smtp_host": "notify",
    "notify_smtp_port": "notify",
    "notify_smtp_user": "notify",
    "notify_smtp_password": "notify",
    "notify_smtp_tls": "notify",
    # 「未完整送审通知」也是通知主题的项（它和邮件设置一样，出现在「邮件通知」标签页）
    "notify_truncated": "notify",
    # 范围化开关：只关"引用被截"这一类（与总开关同主题，紧挨着显示）
    "notify_truncated_quote": "notify",
    # 缓存与去重
    "dedup_enable": "dedup",
    "dedup_cache_size": "dedup",
    "dedup_ttl_minutes": "dedup",
    "dedup_max_hits": "dedup",
    "dedup_image_ttl_minutes": "dedup",
    "dedup_image_cache_size": "dedup",
    "dedup_image_max_hits": "dedup",
    # 存储与运维（原始消息留痕是**数据留存策略**，归这里而不是"判定通道"）
    "raw_archive_enable": "storage",
    # 群绑定与面板
    # ⚠️ 这里的「群绑定」三项（绑定开关 / 分群策略开关 / 面板开关）**已经搬进** ``advanced``
    # （schema 里是 ``advanced.group_binding_enable`` 等），因此它们**不再有顶层键** ——
    # 主题归属由 :data:`ADV_THEME` 的 ``"群绑定": "binding"`` 决定。
    # 2026-10-13 实测：删掉这里原来的三条同名字顶层映射后，**没有任何字段的主题发生变化**
    # （它们本来就是查不到的纯死映射）⇒ 已删，**别再回填**（回填只会让后来的人以为还有顶层键）。
    # 判据是可复现的：把这几条加回去再跑 `build_settings_page`，渲染出的主题一模一样。
}

#: ``advanced`` 里的 ``group`` 名 → 主题。
ADV_THEME: Mapping[str, str] = {
    #: 「生效范围与豁免」原本只承载 ``exempt_users``（一个按群配置的字段，
    #: 因而不出现在设置页），所以从来没有过自己的高级分组。
    #: 群成员名录的调优参数落在这里 —— 它与免审名单是同一件事的两面，
    #: 用户从 ``members_enabled`` 往下找，认知路径最短。
    "生效范围与豁免": "scope",
    "通道定级": "keyword",
    # ⚠️ 「链接」这一组随链接通道一起删除，**别再回填**（见 KEY_THEME 里的同一句话）。
    "正则规则": "channels",
    #: v0.66.6：词表匹配档位 / 额外通道的两道上限（它们决定"命中判得宽不宽"，
    #: 与「判定通道」是同一层的问题，但词表是**本地**匹配，所以单独成主题）。
    "词表匹配": "wordlist",
    "语义判定": "judge",
    "注入防护": "judge",
    "图片与表情包": "vision",
    #: v0.71.0：OCR 也是“图片里的内容”，面板归到同一个主题下，
    #: 但 schema 的 group 名保持“图片文字 OCR”，方便用户找到。
    "图片文字 OCR": "vision",
    "上下文审核": "context",
    "处置与禁言": "enforce",
    # 「通知」组含违规告警与「未完整送审通知」两类项，都归「邮件通知」主题。
    "通知": "notify",
    "缓存与去重": "dedup",
    "字段上限": "runtime",
    "采集上限": "runtime",
    "平台调用": "runtime",
    "存储与运维": "storage",
    "群绑定": "binding",
    #: v0.67.0：入群审批（拉取条数 / 保留期 / 自动刷新 / 总开关）。
    "入群审批": "join",
}

# 键的取值元数据（敏感 / 多选 / 需重启 / 列表型 / 选项）在 :mod:`features.settings_meta`，
# 这里只做再导出，保证老引用点不用改。
from features.settings_meta import (  # noqa: F401  (再导出)
    CHOICES_FROM_PROVIDERS,
    KEY_CHOICES,
    LIST_KEYS,
    LONG_TEXT_KEYS,
    MULTI_CHOICE_KEYS,
    RESTART_REQUIRED,
    SECRET_KEYS,
)

# 面板呈现层的单一来源（标题 / 主题说明 / 标题口径）。为什么标题必须由面板自己给：
# AstrBot 的 `description` 是字段说明、`hint` 是输入框提示，**两个都不是标题**
# （真正的标题是键名）。早前借 `hint` 当标题，于是大字显示的是那段长解释、小字才是
# 本该当标题的短句 —— 正好反了（用户 2026-10-03 点名）。
from features.settings_titles import THEME_NOTES, is_group_scoped, subtitles, title_of

# 「搬到别的标签页」的键（键 → 去哪儿改，人话）—— **契约定义在**
# :mod:`features.settings_meta`。这里只消费、不另抄名单：两份名单必然漂移。
from features.settings_meta import ELSEWHERE_KEYS
from features.prompt_prefill import prefill_full_prompt  # noqa: F401
from features.settings_kinds import (  # noqa: F401  (再导出，既有引用点不用改)
    _BASE_KINDS,
    _field_options,
    _kind_of,
    _panel_kind,
)

#: 「按群配置」的字段名集合 —— **唯一定义在** `infra.groupfields`。
#: 这里 import 而不是抄一份名单：两份名单必然会漂移，而"面板管了却永不生效"
#: 正是这类漂移的产物。设置页「按群配置键」的报告口径仍以它为准。
from infra.groupfields import _GROUP_SCOPED  # noqa: F401


def load_schema() -> dict[str, Any]:
    """读 Web 管理面板的内部 schema（设置字段清单与默认值的唯一来源）。"""
    try:
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        if not isinstance(schema, dict):
            raise TypeError("设置 schema 顶层必须是对象")
        return schema
    except Exception as exc:
        _log.warning("[N-Guard] 读取配置 schema 失败：%s", type(exc).__name__)
        return {}


def _iter_schema_fields(schema: Mapping[str, Any]):
    """产出 ``(点分键, 定义, 高级分组名)``。顶层项的高级分组为空。"""
    for name, spec in schema.items():
        if not isinstance(spec, Mapping):
            continue
        if spec.get("type") == "object":
            items = spec.get("items")
            if not isinstance(items, Mapping):
                continue
            for sub, sub_spec in items.items():
                if isinstance(sub_spec, Mapping):
                    yield f"{name}.{sub}", sub_spec, str(sub_spec.get("group") or "")
            continue
        yield str(name), spec, ""


def default_settings() -> dict[str, Any]:
    """返回内部 schema 中声明的运行默认值，使用点分键表示高级项。"""
    return {
        dotted: deepcopy(spec["default"])
        for dotted, spec, _group in _iter_schema_fields(load_schema())
        if "default" in spec
    }


def _theme_of(dotted: str, adv_group: str) -> str:
    if "." not in dotted:
        return KEY_THEME.get(dotted, "runtime")
    return ADV_THEME.get(adv_group, "runtime")


#: 整个主题都已搬到其他页面、并由该页面单独读取完整字段的主题。
#: 只有这里登记的主题才能被主题级移除；普通主题里单个字段搬到别处时，
#: 必须只剔除那个字段，不能让同主题的其他设置一起消失（v0.81.4 修复）。
WHOLE_THEME_ELSEWHERE: frozenset[str] = frozenset({"notify"})


def build_settings_page(settings: Any) -> dict[str, Any]:
    """构造设置页的数据：按主题分组 + 每组的基础项与高级项。

    ⚠️ **绝不回显密码类字段**：只回答"设了没有"，面板据此显示"已设置（留空=不改）"。

    除了 ``themes``，还返回两块"解释性"数据（前端据此说人话）：``notify_fields``
    ——「邮件通知」主题的字段（已从 ``themes`` 移走但仍**单独**带一份，好让该标签页
    照旧渲染 SMTP 表单；这是消除重复，不是删功能）；``elsewhere_keys`` —— 被搬到
    别的标签页的键 → 去哪儿改（分组的人话指引）。
    """
    schema = load_schema()
    themes: dict[str, dict[str, Any]] = {
        tid: {"id": tid, "label": label, "note": THEME_NOTES.get(tid, ""),
              "basic": [], "advanced": []}
        for tid, label in THEMES
    }

    #: 被"搬到群配置"的键 —— 设置页**不展示**。它们在「每群一份配置」语义下全局值
    #: **从不参与**（见 `infra.grouppolicy.configured_baseline`）：继续展示并回报
    #: "已保存、立即生效"，用户会以为全局改了就压住了所有群，实际各群仍按默认值跑。
    #: 宁可拿掉并明说，也不做假成功（口径与 `snapshot` 一致，都以 `is_group_scoped` 为准）。
    group_scoped = sorted(
        dotted for dotted, _s, _g in _iter_schema_fields(schema)
        if is_group_scoped(dotted)
    )

    #: 被"搬到别的标签页"的键 → 目标标签页的人话名（契约见 `settings_meta.ELSEWHERE_KEYS`）。
    elsewhere: dict[str, list[str]] = {}
    #: 含"别处"键的主题 —— 整体从「设置」页移走（键仍在 bucket 里，供别的标签页取用）。
    elsewhere_themes: set[str] = set()

    for dotted, spec, adv_group in _iter_schema_fields(schema):
        if is_group_scoped(dotted):
            continue
        theme = _theme_of(dotted, adv_group)
        target = ELSEWHERE_KEYS.get(dotted)
        whole_theme_moved = theme in WHOLE_THEME_ELSEWHERE
        if target:
            elsewhere.setdefault(target, []).append(dotted)
            if whole_theme_moved:
                elsewhere_themes.add(theme)
        # 稀疏迁移只隐藏这个字段；同主题其余设置继续留在设置页。
        if target and not whole_theme_moved:
            continue
        bucket = themes.setdefault(
            theme, {"id": theme, "label": theme, "note": THEME_NOTES.get(theme, ""),
                    "basic": [], "advanced": []}
        )
        is_secret = dotted in SECRET_KEYS
        value: Any = None
        if not is_secret:
            try:
                value = settings.raw(dotted, spec.get("default")) if settings is not None else spec.get("default")
            except Exception:
                value = spec.get("default")
        if dotted == keys.ADV_PROMPT_FULL_OVERRIDE and not value:
            value = prefill_full_prompt(settings)  # 「空框等于没给」——见 prompt_prefill
        options = _field_options(dotted)
        title = _title_of(spec, dotted)
        # description 与 hint 都降级为**小字副标题**（去重、去句末标点）；
        # 大字由面板自己给（不再借 hint —— 那正是"大字是长解释"的根因）。
        subtitle, hint_line = subtitles(
            str(spec.get("description") or ""), str(spec.get("hint") or ""), title
        )
        field = {
            "key": dotted,
            "label": title,
            "kind": _panel_kind(dotted, spec, options),
            "description": subtitle,
            "hint": hint_line,
            "default": spec.get("default"),
            "min": spec.get("min"),
            #: ★ v0.67.3：`max` 只在**语义上限**里出现（0–10 的刻度、0–100 的百分比…
            #: 见 schema 的 `bound_kind`），这类真的会拦；其余字段走 `recommend_max`，
            #: 面板显示成「建议」，超出只提醒、照存 —— 用户原话「用户填什么是用户的意愿，
            #: 可以给警告，但不要拦着用户」。
            "max": spec.get("max"),
            "recommend_max": spec.get("recommend_max"),
            #: `bound_kind == "semantic"` 表示这个上限有语义理由（不是替用户拍数字）。
            "bound_kind": spec.get("bound_kind") or ("semantic" if spec.get("max") is not None else ""),
            #: 为什么有这个硬上限 / 为什么建议别超过（可选，文案只在 schema 里写一处）。
            "bound_note": spec.get("bound_note") or "",
            "recommend_note": spec.get("recommend_note") or "",
            #: 兼容字段：老前端读 `max_note`。语义上限的说明放 `bound_note`，
            #: 建议值的说明放 `recommend_note`，这里取"当前生效的那个"。
            "max_note": spec.get("recommend_note") or spec.get("bound_note") or "",
            "secret": is_secret,
            # 密码类：只告诉面板"设过没有"
            "is_set": bool(value) if is_secret else None,
            "value": None if is_secret else value,
            "restart_required": dotted in RESTART_REQUIRED,
            "group": adv_group,
            # 选项由后端给（前端不硬编码任何字段名或取值）
            "options": options,
            "choices_source": "providers" if dotted in CHOICES_FROM_PROVIDERS else "",
            "multi": dotted in MULTI_CHOICE_KEYS,
        }
        (bucket["advanced"] if "." in dotted else bucket["basic"]).append(field)

    ordered = [
        {"id": tid, "label": label, "note": THEME_NOTES.get(tid, ""),
         "basic": themes[tid]["basic"], "advanced": themes[tid]["advanced"],
         "advanced_groups": sorted({f["group"] for f in themes[tid]["advanced"] if f["group"]})}
        for tid, label in THEMES
        if themes[tid]["basic"] or themes[tid]["advanced"]
    ]
    # 「设置」页只保留不是"别处"的主题；被移走的（如邮件通知）单独给一份字段。
    notify_fields = next((t for t in ordered if t["id"] == "notify"), None)
    return {
        "themes": [t for t in ordered if t["id"] not in elsewhere_themes],
        # 「邮件通知」标签页独立取数途径：缺了它那块 SMTP 表单会变空 ——
        # 那就是"我把重复消除了，顺手把功能删了"。前端拿不到要**明说**。
        "notify_fields": notify_fields,
        "restart_required": sorted(RESTART_REQUIRED),
        # 面板据此给用户一句"这些项已改到各群的配置里"的解释（前端负责显示）。
        "group_scoped_keys": group_scoped,
        # 面板据此给一句"邮件设置都在「邮件通知」标签里"的指引。
        "elsewhere_keys": {label: sorted(keys) for label, keys in elsewhere.items()},
    }


def _title_of(spec: Mapping[str, Any], dotted: str) -> str:
    """字段标题（面板上的**大字**）：面板自维护的短标题，没登记才退回 ``description`` 首句。

    **刻意不再优先 hint** —— hint 是输入框提示、description 是字段说明，两个都
    不是标题；早前拿 hint 当标题，于是大字显示长解释、小字才是本该当标题的短句。
    """
    return title_of(dotted, str(spec.get("description") or ""))


# 取值转换与校验搬到了 :mod:`features.settings_validate`（本模块贴着 400 行预算）。
# **不再在这里再导出**：调用方应直接 `from features.settings_validate import validate`，
# 避免"这个函数到底住在哪"的漂移（本轮修复的 1 号缺陷正是这种 import 漂移）。
