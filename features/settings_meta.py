"""设置键的**取值元数据** —— 哪些敏感 / 多选 / 要重启 / 是列表。

从 ``features/settings_schema.py`` 拆出（那支超了 400 行预算）。

与 ``settings_schema.py`` 的分工：

* 那里回答「有哪些键、怎么分组、怎么校验」；
* 这里回答「某个键在面板上该长什么样、提交后要注意什么」。

两个模块都**只跟配置打交道**，不碰框架，可以脱离 AstrBot 单测。
"""

from __future__ import annotations

from typing import Mapping  # noqa: F401  (类型标注可读性)

from core import keys

#: 改了**必须重启**才生效的键 —— 它们在服务构造期就被取值捕获了。
#:
#: 诚实标注比"看起来能改"重要：不标的话用户改完以为生效了，
#: 实际要等下次重启，而"改了没反应"是最难查的一类问题。
RESTART_REQUIRED: frozenset[str] = frozenset(
    {
        keys.ADV_STORAGE_RETENTION_DAYS,  # 存储构造期
        keys.ADV_MAINTENANCE_INTERVAL_MINUTES,  # 后台任务周期
        keys.ADV_DEDUP_FINGERPRINT_LEN,
        "dedup_cache_size",         # 去重缓存构造期
        "dedup_ttl_minutes",
        "dedup_max_hits",
        keys.ADV_IMAGE_BLACKLIST_MIN_PREFIX,
    }
)

#: 值天然是**多行**的键 —— 面板要渲染成多行输入框。
#:
#: 为什么必须显式列出来：这些键在 schema 里都是普通 ``string``，只按类型推
#: 会把提示词塞进一个单行输入框 —— 用户看不到自己写了什么，也没法改。
#: 「单群要可以配置提示词」是他明确提过的需求，提示词控件不能用单行糊过去。
LONG_TEXT_KEYS: frozenset[str] = frozenset(
    {
        "judge_system_prompt",
        "reminder_text",
    }
)

#: 这些键的值是**敏感**的：存进去可以，但**绝不回显**。
SECRET_KEYS: frozenset[str] = frozenset({keys.NOTIFY_SMTP_PASSWORD})

#: 值需要"一行一项"的列表型键（面板用多行文本渲染）。
LIST_KEYS: frozenset[str] = frozenset(
    {
        "exempt_users",
        "admin_ids",
        "super_admin_ids",
        "actions",
        "vision_supported_formats",
        # 机器人实例白名单：面板主入口是「群与绑定 → 生效的机器人」的勾选框，
        # 这里仍列出以便设置页用多行文本回显（同一个键两处都能看到、都能改）。
        "enabled_platform_ids",
        # 并发额度：一行一项（``模型=槽位[@组名]``），多行输入框才对。
        "judge_model_concurrency",
    }
)


#: 单条文本类设置的**长度上限**。
#:
#: 为什么是 4000：真正走这条通道的，是提示词、正则、邮箱收件人列表这类
#: "人写出来的短文本"，最长也就几千字符。它会撞上这个上限的场景只有一个 ——
#: 有人把一大段东西粘进了单行输入框。而几十万条的敏感词走的是**词表/导入通道**
#: （``features.webui_actions.words_import`` 一次事务批量写），不经过这里，
#: 所以 4000 不会误伤"大词表"这个正当用法。
#:
#: 超限一律**拒绝**（``ValueError``）而不是截断：截断是静默失效 ——
#: 用户以为存进去了，其实被砍了一截，且没有任何提示。
MAX_STRING_LEN = 4000

#: 需要「选项」而不是自由文本的键 —— **选项由后端给，面板不硬编码**。
#:
#: 用户点名的两条：
#: > 「这个本群判定模型，为什么不直接用下拉菜单找在 AstrBot 里面已经添加的模型？」
#: > 「在处置动作那里，为什么不直接提供勾选框来勾选，要用英文参数来代替？」
#:
#: ``choices_source == "providers"`` 表示选项来自 AstrBot 的模型清单（运行期才知道）。
KEY_CHOICES: Mapping[str, tuple[tuple[str, str], ...]] = {
    "enforcement_mode": (
        ("full", "撤回 / 警告 / 禁言（按「处置动作」执行）"),
        ("notify_only", "只通知，不做任何平台操作"),
    ),
    "actions": (
        ("recall", "撤回消息"),
        ("warn", "群内警告"),
        ("mute", "禁言"),
        ("notify", "邮件通知管理员"),
    ),
    # 目标格式在群配置里就是下拉（见 infra/groupfields.py 的 FIELD_KINDS）；
    # 全局设置页必须跟它一致 —— 否则同一个键在两处长得不一样，用户会以为其中一个坏了。
    "vision_convert_format": (
        ("jpeg", "JPEG"),
        ("png", "PNG"),
    ),
    #: 覆盖安装时 core.keys 可能还是旧模块（见 ocr_feature 的说明）。
    getattr(keys, "ADV_OCR_ENGINE", "advanced.ocr_engine"): (
        ("auto", "自动（按已安装引擎选择）"),
        ("rapidocr", "RapidOCR（跨平台，推荐）"),
        ("paddleocr", "PaddleOCR（中文精度，依赖大）"),
        ("tesseract", "Tesseract（轻量）"),
    ),
    "judge_provider_id": (),
}

#: 选项来自运行期（AstrBot 的模型清单），面板要另外去取。
CHOICES_FROM_PROVIDERS: frozenset[str] = frozenset({"judge_provider_id"})

#: 值本身是"多选"的键（面板渲染成勾选框组，而不是一行逗号分隔的英文）。
MULTI_CHOICE_KEYS: frozenset[str] = frozenset({"actions"})


# ---------------------------------------------------------------------------
# 「按群配置」的键 —— schema 键名 ↔ 群字段名
# ---------------------------------------------------------------------------

#: schema 键 → 群字段名。**只在两者不同名时才需要登记。**
#:
#: 为什么必须有这张表：过滤"按群配置的键"时如果靠名字相等来匹配，
#: 命名不一致的组合会**静默漏过** —— 结果是它留在全局设置页、改了却不生效
#: （因为运行时只认群字段，见 ``infra.grouppolicy.configured_baseline``）。
#: 这类"看起来能改、实际没用"的项最难被发现，正是本项目最要防的方向。
#:
#: ⚠️ **同名键不需要登记在这里。** ``judge_provider_id`` 与 ``vision_provider_id``
#: 在 schema 里就叫这个名字，而它们已经在 ``infra.groupfields._GROUP_SCOPED`` 里
#: （那份集合 = ``FIELD_SPECS`` 的键）—— ``effective_group_scoped_keys()`` 会把
#: 群字段名直接算进"要隐藏"的集合，于是设置页自动看不到它们。
#: 本表只补**改了名**的那几个（否则它们会留在设置页、改了却不生效）。
#:
#: 逐名对照 ``_GROUP_SCOPED`` 与内部设置 schema 后，全部异名组合如下：
SCHEMA_KEY_TO_GROUP_FIELD: Mapping[str, str] = {
    keys.ENABLE_CONTEXT_REVIEW: "context_enabled",
    keys.ADV_RECALL_CONTEXT_MAX: "recall_context_max",
    keys.LLM_ENABLE: "llm_enabled",
}


def effective_group_scoped_keys() -> frozenset[str]:
    """返回**在全局设置页必须隐藏**的 schema 点分键全集。

    组成（见 :data:`infra.groupfields._GROUP_SCOPED` 与
    :data:`SCHEMA_KEY_TO_GROUP_FIELD`）：

    * 群字段名与 schema 键同名的那批 —— 直接落在集合里；
    * 异名的那批 —— 由映射表补上 schema 侧的键名。

    返回的是 **schema 键空间** 的集合：*调用方拿 schema 点分键去 ``in`` 判断*
    即可，无需再关心群字段名。设置页（``features/settings_schema``）与提交校验
    （``features/settings_validate``）都应以它为准。
    """
    from infra.groupfields import _GROUP_SCOPED

    return frozenset(_GROUP_SCOPED) | frozenset(SCHEMA_KEY_TO_GROUP_FIELD)


#: 这些键**不在「设置」标签里展示**，因为它们在别处有更合适的入口。
#:
#: 与 :func:`effective_group_scoped_keys` 的区别：那里是"按群配置、要去群面板改"；
#: 这里是"仍在插件级、只是搬到了另一个标签页"。值是"该去哪儿改"的人话，
#: 面板据此给用户一句指引 —— 少了这句指引，用户会以为功能没了
#: （"设置项怎么变少了"）。
#:
#: 当前只有邮件相关：它们统一在「邮件通知」标签里设置（那里还有状态检查与测试发信）。
#: 注意 ``notify_email_to`` **不在本表** —— 它是按群配置的收件人，归
#: :func:`effective_group_scoped_keys` 管。
ELSEWHERE_KEYS: Mapping[str, str] = {
    keys.NOTIFY_EMAIL_ENABLE: "邮件通知",
    keys.NOTIFY_MAIL_FROM: "邮件通知",
    keys.NOTIFY_SMTP_HOST: "邮件通知",
    keys.NOTIFY_SMTP_PORT: "邮件通知",
    keys.NOTIFY_SMTP_USER: "邮件通知",
    keys.NOTIFY_SMTP_PASSWORD: "邮件通知",
    keys.NOTIFY_SMTP_TLS: "邮件通知",
    keys.ADV_NOTIFY_DRY_RUN_NOTIFY: "邮件通知",
    keys.ADV_NOTIFY_MAIL_SUBJECT: "邮件通知",
    keys.ADV_NOTIFY_SMTP_TIMEOUT: "邮件通知",
    # 「未完整送审通知」也是通知类设置，与 SMTP 一起放在「邮件通知」标签页。
    keys.NOTIFY_TRUNCATED: "邮件通知",
    # 范围化开关（只压引用类告警；正文类永远通知）—— 与总开关同处「邮件通知」。
    keys.NOTIFY_TRUNCATED_QUOTE: "邮件通知",
    keys.ADV_NOTIFY_TRUNCATED_INTERVAL_MINUTES: "邮件通知",
}
