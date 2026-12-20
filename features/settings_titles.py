"""面板呈现层的**文案单一来源** —— 字段短标题与主题说明。

为什么标题要单独维护
--------------------
内部设置 schema 里，``description`` 是**字段说明**、
``hint`` 是**输入框提示**，**两个都不是标题**（真正的标题是键名本身）。

面板早前借 ``hint`` 当标题（旧 ``settings_schema._label_of``），于是出现了
用户 2026-10-03 报的那个颠倒：

> 「几乎所有设置项主标题与副标题，你是都搞错了。大字你反倒用的是详细说明，
>   小字你才用是这个不应该用的主标题。」

因为凡是写了 ``hint`` 的项，**大字**显示的就是那整段长解释，而本该当标题的
短句（``description``）反而被挤进**小字** —— 正好反了。

修法：标题必须由面板**自己**给出（就是本模块的 :data:`KEY_TITLES`），
而 ``description`` 与 ``hint`` 一律降级为小字（两者都作为副标题，去重后分两行）。

键为什么用**基名**
------------------
:data:`KEY_TITLES` 的键是**基名**：顶层键就是它自己，高级项写去掉前缀的基名
（例如 ``limits_max_text_chars``）。两条理由：

1. 项目契约禁止在 ``core/keys.py`` 之外的任何文件里出现以 ``advanced`` 前缀
   加点的字符串字面量（⚠️ 那条「裸配置键」判据**目前没有实现**，靠自觉）；
2. 顶层键与高级项基名当前**无重名**（有契约测试守着，见
   ``tests/test_panel_contract``），所以基名可作唯一键。

覆盖范围：内部设置 schema 的每一个顶层键与高级项（数量随 schema 走）。
漏一个，``tests/test_panel_contract`` 的覆盖率断言就会变红。
"""

from __future__ import annotations

from typing import Mapping

#: schema 键 → 群字段名 的**异名映射**、以及"设置页必须隐藏的键全集" ——
#: 唯一定义在 :mod:`features.settings_meta`（同事维护）。这里**只消费，不另抄名单**：
#: 两张表必然漂移，而漂移的后果是"某个按群配置的键又悄悄回到设置页、改了不生效"，
#: 正是本项目最忌讳的假成功。
from features.settings_meta import SCHEMA_KEY_TO_GROUP_FIELD, effective_group_scoped_keys  # noqa: F401

#: 字段的**短标题** —— 面板上的大字就是它。刻意写短（建议 ≤14 个汉字），
#: 一眼看懂"这一项是什么"；"为什么/怎么用"交给小字（description + hint）。
KEY_TITLES: Mapping[str, str] = {
    # ── 总开关与运行模式 ──────────────────────────────────────────
    "enabled": "插件总开关",
    "dry_run": "演练模式（只判定不处置）",
    # 它决定"插件在不在这个机器人上工作" —— 与总开关同属运行模式。
    "enabled_platform_ids": "生效的机器人",
    # ── 生效范围与豁免 ────────────────────────────────────────────
    "exempt_users": "免审成员",
    "members_enabled": "群成员名录",
    "exempt_group_admin": "豁免群管",
    "admin_ids": "全局管理员名单",
    "super_admin_ids": "超级管理员名单",
    "recall_unauthorized_command": "撤回无权限命令",
    # ── 判定通道 ──────────────────────────────────────────────────
    "review_card": "卡片文本审查",
    # ── 语义判定 ──────────────────────────────────────────────────
    "llm_enable": "语义判定开关",
    "judge_provider_id": "判定模型",
    "judge_system_prompt": "判定提示词",
    # ── 上下文审核与连带撤回 ──────────────────────────────────────
    "enable_context_review": "上下文审核",
    "context_message_count": "附带历史条数",
    "context_window_seconds": "历史时间窗（秒）",
    "recall_context": "连带撤回",
    # ── 违规处置 ──────────────────────────────────────────────────
    "min_severity": "处置最低严重度",
    "enforcement_mode": "处置模式",
    "actions": "处置动作",
    "reminder_text": "群内警告文案",
    "punish_enable": "递增禁言（新群默认）",
    "punish_threshold": "禁言起始次数（新群默认）",
    # ── 图片与表情包 ──────────────────────────────────────────────
    "image_blacklist_enable": "图片黑名单",
    "image_phash_enable": "图片感知哈希开关",
    "image_hash_max": "单条算指纹张数",
    # 专用审图模型：只在消息**带图**时启用。用户可以把主模型换便宜、图片交给它。
    "vision_provider_id": "专用审图模型",
    "vision_image_max": "送审图片张数上限",
    "vision_total_max_mb": "送审图片体积预算",
    "vision_normalize_enable": "送审前归一化",
    "vision_supported_formats": "免转换格式",
    "vision_convert_format": "归一化目标格式",
    "vision_convert_max_side": "缩放长边上限",
    "vision_convert_quality": "转 JPEG 质量",
    #: v0.67.2：这一项原先**没有中文标题**，面板上直接显示 `advanced.image_phash_max_distance`
    #: —— 用户抱怨"小字写的是英文键名，我上哪找"。标题缺失也是同一类问题，一并补。
    "image_list_max_items": "单表条目上限",
    "image_list_match_rows": "比对条目数上限",
    "image_phash_max_distance": "图片指纹最大距离",
    # ── 缓存与去重 ────────────────────────────────────────────────
    "dedup_enable": "复读去重",
    "dedup_cache_size": "去重缓存条数",
    "dedup_ttl_minutes": "缓存有效期（分钟）",
    "dedup_max_hits": "最多豁免次数",
    # 图片缓存**独立**的一套（标题前缀「图片」以区别于上面那组文本参数）
    "dedup_image_ttl_minutes": "图片缓存有效期（分钟）",
    "dedup_image_cache_size": "图片缓存条数",
    "dedup_image_max_hits": "图片最多豁免次数",
    # ── 邮件通知 ──────────────────────────────────────────────────
    "notify_email_enable": "邮件通知开关",
    "notify_email_to": "告警收件人",
    "notify_mail_from": "发件人地址",
    "notify_smtp_host": "SMTP 服务器",
    "notify_smtp_port": "SMTP 端口",
    "notify_smtp_user": "SMTP 用户名",
    "notify_smtp_password": "SMTP 密码 / 授权码",
    "notify_smtp_tls": "SMTP 加密",
    "notify_truncated": "未完整送审通知",
    "notify_truncated_quote": "引用被截也通知",
    "notify_truncated_interval_minutes": "合并通知间隔（分钟）",
    # 高级「通知」组：告警邮件是否附原始内容（标题与 raw_archive_enable 区分开）。
    "raw_archive_mail": "告警邮件附原始内容",
    # ── 群绑定 ────────────────────────────────────────────────────
    "group_binding_enable": "群绑定",
    "group_policy_enable": "分群策略",
    # ── 高级：字段上限 ────────────────────────────────────────────
    "limits_max_text_chars": "送审文本上限",
    "limits_max_ref_chars": "标识长度上限",
    "limits_max_name_chars": "昵称长度上限",
    "limits_max_message_id_chars": "消息 ID 长度上限",
    # ── 高级：采集上限 ────────────────────────────────────────────
    "limits_max_attachments": "附件条数上限",
    "limits_max_card_fields": "卡片字段数上限",
    "limits_max_quoted": "引用段数上限",
    "limits_max_mention_ids": "被 @ 成员数上限",
    "limits_max_nest_depth": "嵌套深度上限",
    "collect_max_audit_chars": "送审文本总长上限",
    # ── 高级：群成员名录 / 原始记录（v0.67.2 补齐标题：原先回退成英文键名）──
    "members_flush_after": "群成员名录批量落盘条数",
    "members_flush_interval_seconds": "群成员名录落盘间隔",
    "members_max_rows": "群成员名录容量上限",
    "raw_archive_max_kb": "单条原始记录体积上限（KB）",
    "raw_archive_max_rows": "原始记录总条数上限",
    "raw_archive_mail_max_kb": "原始记录邮件附件体积上限（KB）",
    # 顶层「原始消息留痕」开关（与上面几个高级上限同属"原始记录"这一组）。
    "raw_archive_enable": "原始消息留痕",
    # ── 高级：通道定级 ────────────────────────────────────────────
    "severity_regex": "正则严重度",
    "severity_image_black": "图片黑名单严重度",
    # ── 高级：图片与表情包 ────────────────────────────────────────
    "image_max_mb": "单图体积上限",
    "image_timeout_seconds": "图片下载超时",
    "image_blacklist_min_prefix": "拉黑最短哈希前缀",
    # ── 高级：群绑定 ──────────────────────────────────────────────
    "binding_ttl_minutes": "绑定码有效期",
    # ── 高级：链接 / 正则规则 ─────────────────────────────────────
    "rules_regex_enabled": "自定义正则开关",
    "rules_regex_patterns": "自定义正则规则",
    # ── 高级：语义判定 ────────────────────────────────────────────
    "judge_timeout_seconds": "模型调用超时",
    # 降级链 / 熔断（2026-10-05）。标题要短，解释放 schema 的 description。
    "judge_breaker_threshold": "连续失败几次停用",
    "judge_breaker_cooldown_seconds": "停用多久后恢复",
    "judge_notify_interval_minutes": "模型健康邮件间隔",
    # 模型并发池（2026-10-06 用户要求"多模型并发使用"）。
    "judge_parallel_enabled": "多模型并行分担",
    "judge_model_concurrency": "模型并发额度",
    # 断网自动重试 / 网络闸门（2026-10-17：用户机器会断网几秒到数十秒再自动连上）。
    # 标题要短；"调大/调小会怎样"一律放 schema 的 description / hint。
    "judge_network_deadline_seconds": "断网重试预算",
    "judge_retry_backoff_seconds": "重试退避阶梯",
    "judge_outage_gate_failures": "断网闸门阈值",
    "judge_outage_gate_cooldown_seconds": "断网闸门冷却",
    "judge_outage_gate_max_cooldown_seconds": "断网闸门冷却上限",
    # 断网补偿判定（补判，2026-10-17）：断网期间判不了的消息入队、恢复后补判并照常处置。
    # ⚠️ 标题必须登记：不登记就会回落到 description 的整句 —— 面板大字变成一长句
    # （2026-10-16 波次 1 已经踩过一次）。短标题 ≤10 字，"调大/调小会怎样"在 schema。
    "judge_backfill_enable": "断网补判",
    "judge_backfill_ttl_minutes": "补判等待上限",
    "judge_backfill_max_rows": "补判队列上限",
    "judge_backfill_interval_seconds": "补判轮询间隔",
    "judge_backfill_max_attempts": "补判最多次数",
    "judge_trace_enable": "判定留痕",
    "judge_trace_keep_reply": "留存模型原文",
    "judge_trace_max_chars": "原文保存上限",
    "judge_trace_max_calls": "每条最多留痕几条",
    "wordlist_match_level": "默认匹配档位（每张表可单独设）",
    "join_request_enable": "入群审批（人工）",
    "join_request_page_size": "每次拉取条数",
    "join_request_keep_days": "已处理记录保留天数",
    "join_request_poll_seconds": "自动刷新间隔", 
    "group_admin_max": "本群管理员名单上限",
    "wordlist_fuzzy_max_chars": "模糊匹配文本上限",
    "wordlist_fuzzy_budget_ms": "模糊匹配时间预算",
    "judge_concurrency_wait_ms": "并发等待上限（毫秒）",
    "judge_severity_min": "严重度下钳制边界",
    "judge_severity_max": "严重度上钳制边界",
    "judge_category_len": "违规类别长度上限",
    "judge_reason_len": "判定理由长度上限",
    # 用户要的"框架段"：只讲**怎么答**（字段说明 / 输出格式 / 安全规则）。
    # "什么算违规"归**分群判定提示词**（judge_system_prompt），送审时两段拼接。
    # 标题要短 —— 长解释一律放 schema 的 description / hint（面板的小字行）。
    "prompt_full_override": "框架段提示词",
    # ── 高级：注入防护 ────────────────────────────────────────────
    "judge_security_prefix": "护栏前文案",
    "judge_security_suffix": "护栏后文案",
    "judge_sanitize_chars": "送审删除字符",
    "judge_sanitize_words": "送审删除词句",
    "judge_injection_words": "注入检测词表",
    # ── 高级：处置与禁言 ──────────────────────────────────────────
    "punish_durations": "禁言时长档位（新群默认）",
    "punish_max_seconds": "单次禁言时长上限（新群默认）",
    "punish_window_hours": "违规计数窗口（新群默认）",
    # ── 高级：通知 ────────────────────────────────────────────────
    "notify_dry_run_notify": "演练也发通知",
    "notify_mail_subject": "告警邮件主题",
    "notify_smtp_timeout": "SMTP 发送超时",
    # 模型运维告警（与各群的违规通知收件人是两回事）。
    "judge_alert_enable": "模型告警开关",
    "judge_alert_email_to": "模型告警收件人",
    # ⚠️ 默认关闭：各群的邮箱是按「本群违规提醒」留的，
    #    拿去发运维告警属于扩大用途（这条是有过事故才加的，见 core/keys.py）。
    "judge_alert_use_group_recipients": "模型告警使用各群收件人",
    # 图片违规时消息正文是空的，不带图的告警邮件等于「什么都没说」。
    "notify_attach_image": "告警邮件附图",
    "notify_attach_max": "最多附几张图",
    "notify_attach_max_mb": "附件总大小上限",
    "notify_include_context": "告警邮件附上下文",
    # ── 高级：平台调用 ────────────────────────────────────────────
    "api_timeout_seconds": "平台调用超时",
    "mute_hard_cap_seconds": "平台禁言硬上限",
    "event_dedup_ttl_seconds": "事件去重窗口",
    "event_dedup_max_entries": "事件去重容量",
    # ── 高级：存储与运维 ──────────────────────────────────────────
    "storage_retention_days": "违规记录保留天数",
    "evidence_retention_days": "动作证据保留天数",
    "admin_audit_retention_days": "使用审计保留天数",
    "maintenance_interval_minutes": "维护任务周期",
    # ── 高级：缓存与去重 ──────────────────────────────────────────
    "dedup_fingerprint_len": "去重指纹长度",
    # ── 高级：上下文审核 ──────────────────────────────────────────
    "recall_context_max": "连带撤回条数上限",
    "recall_context_scope": "连带撤回范围",
    "history_max_per_sender": "每发送者历史条数",
    "history_ttl_seconds": "历史保留时长",
}

#: 主题级说明 —— 渲染在该主题块的**顶部**一行小字。
#:
#: 为什么需要它：有些主题的规则是**跨字段**的（复读去重的三阶段、
#: 上下文只带同一发送者的发言…），单看每个字段的说明拼不出全貌。
THEME_NOTES: Mapping[str, str] = {
    #: v0.66.6 新增主题。说明必须回答"调高/调低各会怎样"——
    #: 这三项的用户问题永远是"我明明配了词，为什么不命中"。
    "wordlist": (
        "词表匹配分四档。档位越高，「同一个词换个写法」也照样命中："
        "字与字之间插符号·空格·字母·数字（档位 1）、写繁体（档位 2）、"
        "把数字写成中文数字（档位 3，默认）。"
        "档位只改变**怎么比对**，不会改动词表里存的内容；"
        "调低之后，原本靠这些写法命中的消息会重新漏过去。"
    ),
    "dedup": (
        "同一条内容第一次出现会正常审核并记下指纹；之后相同内容直接跳过；"
        "累计跳过到 N 次后会**强制重新审核一次**，"
        "防止把违规内容重复发够次数就永久绕过审核。"
    ),
    "channels": (
        "本地判定分两类，别混为一谈。①这里的「正则规则」，以及图片哈希、卡片文本这类"
        "本地命中，**不会替模型下定论** —— 需要模型结论的场合仍会送审；它们命中后的处置"
        "仍按「违规处置」里的**严重度阈值 + 动作**走（勾了哪些、阈值多少都由你定）。"
        "②**词表是独立的一页**（「内容黑名单 → 文字」）：每份词表自带生效范围与后果，"
        "命中后按词表自己处置，与这里的阈值无关；v0.64.0 起词表命中会**跳过模型调用**"
        "（除非该词表勾了「告知大模型」—— 勾了就一定送审）。"
    ),
    "keyword": (
        "这里只配**本地命中的严重度**（正则命中、图片哈希命中各算多少分）："
        "它是记录与「违规处置」阈值判定用的分数，**不改变「要不要送模型」**。"
    ),
    "context": (
        "上下文只附带**同一个发送者**的近期发言，不会把群里其他人的话带进来 —— "
        "用来识别「把违规话拆成多条发」这类绕过手法。"
    ),
}

#: 小字副标题里的句末标点：作为副标题片段时统一去掉（保留正文里的标点）。
_TRIM_CHARS = "。！？；"

#: 在全局设置页必须隐藏的 schema 键全集（基名口径）。启动时算一次：
#: 它来自静态的 `_GROUP_SCOPED` 与异名映射，运行期不会变。
_GROUP_HIDDEN: frozenset[str] = effective_group_scoped_keys()


def is_group_scoped(dotted: str) -> bool:
    """这个 schema 键是否归「群配置」管（于是它的全局值不参与判定）。

    比的是**基名**：高级项在 schema 里带前缀（``组前缀.xxx``），而隐藏集里既有
    群字段名、又有 schema 键名（形如 ``advanced.xxx``）—— 直接比点分键会漏掉
    高级项，所以统一取基名再判断。
    """
    return str(dotted).rsplit(".", 1)[-1] in _GROUP_HIDDEN



def _first_sentence(text: str, limit: int = 28) -> str:
    """取描述的首句（到第一个句末标点或换行为止），再按长度兜底截断。"""
    value = str(text or "").strip()
    if not value:
        return ""
    for sep in ("。", "；", "：", "！", "？", "\n"):
        if sep in value:
            value = value.split(sep, 1)[0]
            break
    return value[:limit].strip()


def title_of(dotted: str, description: str = "") -> str:
    """字段短标题。

    优先级：:data:`KEY_TITLES` 登记 → ``description`` 的首句 → 键名。
    **不再回落到 hint** —— 那正是"大字用了详细说明"的根因。
    """
    base = str(dotted).rsplit(".", 1)[-1]
    registered = str(KEY_TITLES.get(base) or "").strip()
    if registered:
        return registered
    return _first_sentence(description) or str(dotted)


def subtitles(description: str, hint: str, title: str) -> tuple[str, str]:
    """把 ``description`` 与 ``hint`` 加工成两行**小字副标题**。

    规则（按用户要求"去重、去掉末尾重复句号"）：

    * 两行都去掉末尾的句末标点（它们是副标题片段，不是完整句子）；
    * 与小字大字（``title``）相同的那一行**略过**（返回空串）；
    * 两行彼此相同 → 只留一行，避免重复。

    返回 ``(description_line, hint_line)``，空串表示该行不显示。
    """

    def clean(text: str) -> str:
        value = str(text or "").strip()
        value = value.rstrip(_TRIM_CHARS).strip()
        if value and value == str(title or "").strip():
            return ""
        return value

    desc = clean(description)
    extra = clean(hint)
    if extra and extra == desc:
        extra = ""
    return desc, extra
