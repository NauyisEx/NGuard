"""配置键的**唯一定义处**。

为什么要有这个文件
------------------
旧项目栽过两个跟头，都属于同一类问题：

1. **越级读取**：代码按顶层键读 ``advanced.xxx``，实际它嵌在 ``advanced`` 对象里，
   于是永远读到默认值 —— 表现为「配置改了没反应」。
2. **面板有、代码没接线**：schema 里加了键，但代码从没读过它，
   用户以为开了某个功能，其实什么都没发生。

根治办法不是"仔细一点"，而是**让契约可被机器检查**：
所有配置路径在这里定义一次，代码只引用常量；
``_phash_lab/contract_check.py`` 会核对**若干关键键**与「主题 / 分群字段」的对齐（不是全量双向核对）与
``features/settings_schema.json`` 里声明的键，任何一侧漂移都会让测试变红。

命名约定
--------
``advanced`` 下的键刻意**保持扁平**（``advanced.judge_timeout_seconds``），
而不是两层嵌套（``advanced.judge.timeout_seconds``）——
因为 AstrBot 面板对 ``type: object`` 的嵌套支持只到一层，
两层嵌套会在面板上渲染不出来，配置就"改不了"了。分组靠前缀 + 子项的
``group`` 字段表达。
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# 顶层 · 基础开关
# ---------------------------------------------------------------------------

ENABLED = "enabled"
"""总开关。"""

DRY_RUN = "dry_run"
"""演练模式：只记日志、不撤回、不禁言。"""

ENABLED_PLATFORM_IDS = "enabled_platform_ids"
"""**生效的机器人实例白名单**（AstrBot 的 ``platform_id`` 列表）。

AstrBot 里可以同时挂多个 QQ 开放平台机器人；官方「唯一身份机制」说明
**不同 bot 获取到的群 / 用户 openid 均不相同**。因此插件必须能回答
"我到底在哪个机器人上工作"。

语义（**必须按字面理解**）：
* **只有列在这里的实例，插件才处理其消息（含群守卫命令）**；
* **空列表 = 一个都不管** —— 新接入的机器人默认不被处理，直到显式勾选。

这就是用户要的"新接入的平台如果没有绑定的话一律不管"的落地方式：
把"没有绑定"实现为"没有被显式启用"。刻意**不**做成"有群绑定才放行" ——
绑定码本身就是"在未绑定的群里发命令"，那样会把第一条绑定也挡掉，形成死锁。
"""

# 注：曾有一个 ``group_whitelist``（生效群列表）配置项，已删除。
# "哪些群生效"由「每群一份配置」直接决定 —— 没建过配置的群不审核。
# 再叠一层"生效群"既多余，又会让人误以为"配了这里别处就不用配"。

EXEMPT_USERS = "exempt_users"
"""免审成员列表。

**群级字段**：真正生效的是每个群自己的名单（见 ``infra.groupfields``）。
全局这份只作为"没有分群配置层时"的直连默认值，因此不在设置页展示。
成员标识用 openid，用户通常拿不到 —— 首选在群里由管理员用命令加人。
"""

EXEMPT_GROUP_ADMIN = "exempt_group_admin"
"""是否豁免群主/管理员。"""

ADMIN_IDS = "admin_ids"
"""管理员列表。**身兼权限**：群内管理命令的放行依据之一。"""

SUPER_ADMIN_IDS = "super_admin_ids"
"""**超级管理员**列表 —— 只有它能用那些"高于普通管理员"的功能。

★ 为什么要有这一档（2026-10-11 用户提出）：
普通管理员能执行「群守卫设为管理员」，于是**一个管理员就能无限拉管理员** ——
可以拉一堆人进来内斗，也可以**凭手速把别人的管理员撤掉**。
⇒ 把"改管理员名单"这类**能改变权限格局**的动作收进超级管理员。

⚠️ **只能在面板里设置**（用户明确要求）：群内**没有任何命令**能把自己或别人提成超级管理员。
口径与 ``admin_ids`` 一致（成员标识 openid，按机器人隔离）。
超级管理员**同时具备管理员能力**（他们是管理员集合的超集）。
"""

RECALL_UNAUTHORIZED_COMMAND = "recall_unauthorized_command"
"""识别到**普通成员发无权限命令**时，是否**直接撤回、不给解释**（默认否）。

用户原话：「识别到普通用户发送无权限群守卫命令时直接撤回，不给解释」，
并要求**做成可选开关**。默认 **False**（新行为默认不启用，避免升级后突然开始撤消息）。
⚠️ 撤回需要机器人在群里有撤回权限，失败会如实记录（不会假装成功）。
"""

# ---------------------------------------------------------------------------
# 顶层 · 审核范围与阈值
# ---------------------------------------------------------------------------

REVIEW_CARD = "review_card"
"""卡片文本审查开关。

开启后，结构化卡片（ARK）的文本化摘要与字段会被并入待审文本。

**注意**：即便关闭，普通文本通道仍然审 ``content`` —— 平台已把卡片摘要
写进了 ``content``，所以关闭它并不会让卡片变成审核盲区。
"""

# 注：曾有一整套"链接黑白名单"配置（review_link / link_blacklist /
# link_whitelist）与对应的 LinkRule 规则，已整条删除。理由：链接本身就是文本，
# 关键词表与语义判定已经覆盖它；再单独维护一份域名黑白名单属于重复配置。
# 想拦某个域名，把域名写进关键词表即可。

LLM_ENABLE = "llm_enable"
LLM_RELAY_ENABLED = "llm_relay_enabled"
"""语义判定开关。"""

JUDGE_PROVIDER_ID = "judge_provider_id"
"""本群判定模型（首选）。留空用插件级默认。"""

#: 判定模型的**降级链**（备用模型，按顺序尝试）。**群级字段**。
#: 用户 2026-10-05 要求：中转站不稳定，希望按指定顺序依次调用，
#: 前一个没成功才用下一个，以便平时一直用最便宜的那个。
JUDGE_FALLBACK_PROVIDERS = "judge_fallback_providers"

#: 连续失败几次就把该模型**暂时弃用**（熔断阈值）。
ADV_JUDGE_BREAKER_THRESHOLD = "advanced.judge_breaker_threshold"

#: 弃用持续多少秒后自动恢复。
ADV_JUDGE_BREAKER_COOLDOWN_SECONDS = "advanced.judge_breaker_cooldown_seconds"

#: 模型健康通知的合并间隔（秒）。0 = 不合并（每次都发）。
ADV_JUDGE_NOTIFY_INTERVAL_MINUTES = "advanced.judge_notify_interval_minutes"

# -- 模型并发池（2026-10-06 用户要求"多模型并发使用"）------------------------
#
# 用户原话：「多加一个参数，模型允许的并发数量…方便我同时用多个API key。
#           **不是**像上次那样的降级使用，而是多模型并发使用」
#
# ⚠️ 这三个键放**全局 advanced**、**不放分群**：同一个 key 被多群共用，
# 按群各配一份 = 额度形同虚设（各群各放行一份，相加仍超账号上限）。
ADV_JUDGE_PARALLEL_ENABLED = "advanced.judge_parallel_enabled"
"""是否开启"多模型并行分担"（**默认关闭** ⇒ 与旧版逐字相同：纯顺序降级）。

开启后按 :data:`ADV_JUDGE_MODEL_CONCURRENCY` 的额度，用 least-in-flight 并行分担；
降级仍在、只在失败时发生（两层叠加，不是二选一）。
"""

ADV_JUDGE_MODEL_CONCURRENCY = "advanced.judge_model_concurrency"
"""并发额度。每项形如 ``provider_id=槽位数`` 或 ``provider_id=槽位数@组名``；空 = 不限。

**额度维度 = 凭证（key / 账号）**，不是模型：同一个 key 上的两个模型各放行一份
⇒ 相加超账号上限 ⇒ 1302 照旧复发（且**只在多模型并发时才炸**）。
所以同一 key 上多个模型要声明**同一个额度组**：``A/1=1@my-key,B/2=1@my-key``。
"""

ADV_JUDGE_CONCURRENCY_WAIT_MS = "advanced.judge_concurrency_wait_ms"
"""额度全满时最多等多少毫秒找一个空位（默认 3000）。0 = 立刻返回 busy（不计失败）。"""

#: **模型告警专用收件人**（运维告警）—— 与各群的"违规通知收件人"是两回事。
#: 用户「你没有给专门的模型超时告警通知的邮件地址」；旧实现读的是插件级
#: ``notify_email_to``，而那个键**根本没配** ⇒ 收件人恒为空 ⇒ 一封都没发出去。
#: 解析链见 :func:`features.judge_alert.resolve_recipients`。
ADV_JUDGE_ALERT_EMAIL_TO = "advanced.judge_alert_email_to"

#: **模型告警的独立开关**（默认开）。刻意**不**跟随 ``notify_email_enable``：
#: 用户可能想关"违规告警邮件"却保留"模型坏了"的运维告警。
ADV_JUDGE_ALERT_ENABLE = "advanced.judge_alert_enable"

#: 是否允许模型告警**回落到「各群收件人」**。**默认关闭**（2026-10-07 改）。
#:
#: ⚠️ 这条是**踩过事故才加的**：原实现把「各群收件人并集」当成默认回落层，
#: 于是模型运维告警会发到**生产群里那些配了"违规通知"的人**手上 ——
#: 而他们当初同意的是"本群违规提醒"，不是"机器人运维告警"。
#:
#: 触发事故的具体经过：做"专门告警收件人"这个功能时，专用键还没配，
#: 回落链就取到了**生产群的收件人**，于是一封**测试邮件真的发给了两个真实的人**
#: （用户明令禁止用生产环境的数据做测试）。用户原话：
#: 「我说了多少次不要用生产环境的数据去测试，你为什么还是把收件人设置为了
#:   某个生产群的两个人？」
#:
#: ⇒ 所以**默认不回落**：没有专用收件人就**不发**（并如实告警"没人可发"），
#: 而不是**替用户挑一批人**。要回落必须在面板显式打开这一项。
ADV_JUDGE_ALERT_USE_GROUP_RECIPIENTS = "advanced.judge_alert_use_group_recipients"

VISION_PROVIDER_ID = "vision_provider_id"
"""**专用审图模型**（AstrBot provider id），群级；带图时才用，留空 = 跟随主判定模型。"""
JUDGE_SYSTEM_PROMPT = "judge_system_prompt"
"""语义判定的系统提示词（用户的审核要求）；群级，留空 = 用内置默认规则。"""

MIN_SEVERITY = "min_severity"
"""触发处置的最低严重度（0–10）。低于它的违规只记录不处置。"""

ACTIONS = "actions"
"""处置动作集合。"""

# ---------------------------------------------------------------------------
# 顶层 · 处置
# ---------------------------------------------------------------------------

PUNISH_ENABLE = "punish_enable"
"""递增禁言开关。"""

PUNISH_THRESHOLD = "punish_threshold"
"""累计违规多少次后开始禁言。"""

REMINDER_TEXT = "reminder_text"
"""群内提醒文案（支持 {nick} {reason} {category} {severity} {qq} {group}）。"""

# ---------------------------------------------------------------------------
# 顶层 · 邮件通知
# ---------------------------------------------------------------------------

NOTIFY_EMAIL_ENABLE = "notify_email_enable"
"""邮件通知开关。"""

NOTIFY_EMAIL_TO = "notify_email_to"
"""收件人（逗号分隔）。"""

NOTIFY_SMTP_HOST = "notify_smtp_host"
NOTIFY_SMTP_PORT = "notify_smtp_port"
NOTIFY_SMTP_USER = "notify_smtp_user"
NOTIFY_SMTP_PASSWORD = "notify_smtp_password"
"""SMTP 密码 / 授权码（schema 里标记 secret，面板脱敏展示）。"""

NOTIFY_SMTP_TLS = "notify_smtp_tls"
"""是否使用 STARTTLS。"""

NOTIFY_MAIL_FROM = "notify_mail_from"
"""发件人。留空 = 复用 SMTP 用户名。"""

NOTIFY_TRUNCATED = "notify_truncated"
"""消息**没能完整送审**时通知管理员。

为什么单独一个开关：一条被上限截断的消息，其"没判违规"与真正的"没问题"
在判定层面无法区分（模型看不到的部分它本来就没法审）。与其在送审文本里对
模型说一句没用的话，不如**让管理员知道**、由人看一眼 —— 这正是本开关做的事。
关掉它，就没人在这一层兜底（面板计数仍会记）。"""

NOTIFY_TRUNCATED_QUOTE = "notify_truncated_quote"
"""**只**通知 / 压制**引用相关**的「未完整送审」告警。

为什么在总开关之外再要一个**范围化**的开关：用户 2026-10-07 报「引用一条普通
消息也被告警未完整送审」。查清后是"引用的**单段内容**超过送审上限被截"；
用户进一步明确：「要审查的消息其实和引用没太大关系，不能一条消息因为引用一条
超长消息就不审了……如果超长，应该首先考虑就是去掉引用部分，单审一条」。
他要的是**只**关掉引用类噪音，而不是被迫把整条"未完整送审"通知一起关掉。

⚠️ **范围**：涵盖全部引用类原因 —— ``REASON_QUOTED_TEXT_LONG``（引用单段过长）、
``REASON_QUOTED_LIMITS``（引用段数 / 层数超限）、``REASON_QUOTED_DROPPED``（引用被
放弃）。**绝不**涵盖 ``REASON_TEXT_CLIPPED`` / ``REASON_TOO_LONG`` ——
那两个说的是"**发送者自己的内容**没审全"，无论本开关如何都**必须**通知
（否则就是对真问题静默失效，本项目红线）。
语义与总开关 :data:`NOTIFY_TRUNCATED` **一致**：关掉只**停发信**，
不停检测、不停面板计数。**默认 ``False``**（用户 2026-10-07 明确要求："那个范围化
开关改成默认关掉"）—— 引用类噪音默认不打扰，但正文类照常告警。"""

ADV_NOTIFY_TRUNCATED_INTERVAL_MINUTES = "advanced.notify_truncated_interval_minutes"
"""同一群「未完整送审」通知的最小间隔（分钟）。0 = 不节流。

为什么要节流：一条被反复转发的长聊天记录可能连触发多条，逐条发信会把
管理员的收件箱刷爆。被压掉的条数**不会丢** —— 会并入下一次通知正文如实写明。"""

# ---------------------------------------------------------------------------
# 顶层 · 复读去重
# ---------------------------------------------------------------------------

DEDUP_ENABLE = "dedup_enable"
"""复读去重开关。"""

DEDUP_CACHE_SIZE = "dedup_cache_size"
"""每群缓存条数上限（LRU）。"""

DEDUP_TTL_MINUTES = "dedup_ttl_minutes"
"""缓存有效期（分钟）。0 = 不过期。"""

DEDUP_MAX_HITS = "dedup_max_hits"
"""同一内容最多可被豁免多少次；达上限强制重新送审。0 = 不设上限。"""

# ── 图片复读缓存（**独立一套参数**，2026-10-04 用户要求"图片单独做长 TTL"）──
#:
#: 为什么图片要单独一套：表情包是**静态资产**，同一张图会在数周到数月里
#: 反复出现；文本的 60 分钟 TTL 对图片明显偏短，等于白花钱重复送视觉模型。
#: 反过来文本的缓存也不该跟着变长 —— 聊天语境变化快。
#:
#: ⚠️ 图片的「命中上限」**不建议设 0**：它是防止"重复发够次数就永久豁免"
#: 的那道安全阀（见 infra/dedup.py 模块开头的三条安全约束）。

DEDUP_IMAGE_TTL_MINUTES = "dedup_image_ttl_minutes"
"""图片缓存有效期（分钟）。默认 10080 = 7 天；0 = 不过期（不推荐，见 dedup.py 说明）。"""

DEDUP_IMAGE_CACHE_SIZE = "dedup_image_cache_size"
"""每群**图片**缓存条数上限（LRU）。与文本分开计，互不挤占。"""

DEDUP_IMAGE_MAX_HITS = "dedup_image_max_hits"
"""同一张图最多可被豁免多少次；达上限强制重新送审。**不建议填 0**。"""

# ---------------------------------------------------------------------------
# 顶层 · 上下文审核
# ---------------------------------------------------------------------------

ENABLE_CONTEXT_REVIEW = "enable_context_review"
"""上下文审核开关：送审时附带同一发送者的近期发言，识别「拆成多条绕过」。"""

CONTEXT_MESSAGE_COUNT = "context_message_count"
"""附带的历史发言条数。"""

CONTEXT_WINDOW_SECONDS = "context_window_seconds"
"""历史发言的时间窗（秒）。"""

RECALL_CONTEXT = "recall_context"
#: 连带撤回**范围**：designated（只撤模型指认的）| window（窗口内全撤）。为什么要有
#: window：连带撤回原先完全依赖模型填 context_violations，而小模型经常整条漏填 ——
#: 那意味着违规内容还挂在群里。窗口内全撤把这条链路变成确定的。代价：窗口里的无关
#: 发言也会被撤，所以它是**每群可配**的。
RECALL_CONTEXT_SCOPE = "recall_context_scope"
"""连带撤回：判定违规时，把本次送审的历史发言一并撤回。

针对「骂人言论通常是一段，只撤最后一条，后半部分还挂着」的场景。
"""

# ---------------------------------------------------------------------------
# 顶层 · 群绑定与分群策略
# ---------------------------------------------------------------------------

# ⚠️ 这两个功能开关**位于 advanced 之下**（配置键路径为 advanced.*）。
# 它们原先在顶层，为了让「设置」页只留日常项、把功能开关收进「高级」，
# 统一挪到了 advanced 对象里。这是**配置键路径变更**：升级后若配置文件里
# 还留着旧的顶层键，插件会读不到、按默认值（True）运行。见 CHANGELOG。

GROUP_BINDING_ENABLE = "advanced.group_binding_enable"
"""群绑定开关。

QQ 开放平台只给不透明 ``group_openid``，且**机器人没收到消息时拿不到任何群标识**。
本机制用于把"人类认得出的群"与 openid 对应起来：
控制台生成绑定码 → 在目标群发出 → 插件认出该群并绑定。

⚠️ 绑定记录里用户自填的「真实群号」**未经验证**，只作显示用途。
"""

# ---------------------------------------------------------------------------
# 顶层 · 分群策略
# ---------------------------------------------------------------------------

GROUP_POLICY_ENABLE = "advanced.group_policy_enable"
"""分群策略开关。群的审核时段、普通违规处置和本地规则在控制台配置。"""

# ---------------------------------------------------------------------------
# 顶层 · 图片哈希黑名单
# ---------------------------------------------------------------------------

IMAGE_BLACKLIST_ENABLE = "image_blacklist_enable"
"""图片哈希黑名单开关。

开启后对消息里的图片算 sha256 并与黑名单比对，命中即判违规。
**不需要视觉模型**，也不需要机器人是群管理员才能"发现"违规。
"""

IMAGE_HASH_MAX = "image_hash_max"

#: 感知哈希（pHash）开关。**独立开关**，关掉后行为与"只有 sha256 黑名单"完全一致。
#:
#: 为什么默认开：sha256 对"同一张图被平台重新编码后"**永远对不上**（2026-10-04
#: 真机事故的根因），而运营拉黑一张图想要的效果恰恰是"以后这张图都别再出现"。
#: 关掉它等于把那个 bug 放回去。
IMAGE_PHASH_ENABLE = "image_phash_enable"

# ---------------------------------------------------------------------------
# 顶层 · 原始消息留痕（2026-10-05 用户要求）
# ---------------------------------------------------------------------------

RAW_ARCHIVE_ENABLE = "raw_archive_enable"
"""**原始消息落盘**开关。

用户 2026-10-05 原话：

> 「我要求你把原始消息一样落盘，数据要留的越多越好，
>   转发给管理员的邮件也要附上原始内容。」

开启后，每条进入审核的消息都会把**平台原始结构**与**未截断的送审全文**
写进 ``raw_messages`` 表 —— 用于事后复核「平台到底发了什么」。

⚠️ **这是高敏感数据**（群聊原文）。所以：
* 有独立开关，关掉后一行不写、行为与改造前完全一致；
* 单条体积与总条数都有上限（见 ``advanced.raw_archive_*``）；
* 开启状态会在**启动自检**里明说 —— 不允许"悄悄存了聊天记录"。

**为什么不做成"按群配置"**：本项目其它开关都下放到了群（审核行为因群而异），
但这一项是**数据留存策略**而非审核策略。按群分会让
「为什么这个群的记录没落盘」变成一个只在事后才发现的坑，
而那时已经无从补救了。留存要么全留、要么不留，这样才可预期。
"""

# -- 图片送审（视觉判定）--------------------------------------------------
#
# 一组配置，全部**群配置管辖**（不同群对图片审查的诉求差别很大）。
# 键名沿用旧项目（astrbot_plugin_n_security）已验证过的一套，
# 便于从旧配置迁移，也便于对照它的实现读代码。
VISION_IMAGE_MAX = "vision_image_max"
"""单条消息**送给视觉模型**的图片张数上限（超限如实披露，不静默丢弃）。"""

VISION_TOTAL_MAX_MB = "vision_total_max_mb"
"""单条消息送审图片的**总体积预算**（MB）。超预算先尝试压缩，再跳过放不下的图片并披露。"""

VISION_NORMALIZE_ENABLE = "vision_normalize_enable"
"""送审前是否归一化（动图取首帧 / 白底合成 / 缩长边 / 转格式）。"""

VISION_SUPPORTED_FORMATS = "vision_supported_formats"
"""**可直接送审、免转换**的格式（在这些格式里就透传，省一次有损压缩）。"""

VISION_CONVERT_FORMAT = "vision_convert_format"
"""归一化的目标格式：jpeg / png。"""

VISION_CONVERT_MAX_SIDE = "vision_convert_max_side"
"""等比缩放的长边上限（像素）。0 = 不缩放。"""

VISION_CONVERT_QUALITY = "vision_convert_quality"
"""转 JPEG 的质量（1–100）。0 = 用库默认。"""
"""单条消息最多对几张图算哈希。"""

# ---------------------------------------------------------------------------
# 高级设置 · 词表匹配
# ---------------------------------------------------------------------------

#: 匹配档位：0 严格 / 1 去噪 / 2 去噪+繁简 / 3 去噪+繁简+数字（默认 3）。
#: 档位定义与判据在 ``core/wordlist_norm.py``（**唯一出处**），这里只放键名。
ADV_WORDLIST_MATCH_LEVEL = "advanced.wordlist_match_level"

#: 额外通道（去噪 / 数字）的**单条文本长度上限**（字符）。
#: 超过就只用严格通道，并**计数上报**（不静默少扫）。
ADV_WORDLIST_FUZZY_MAX_CHARS = "advanced.wordlist_fuzzy_max_chars"

#: 额外通道的**单条扫描时间预算**（毫秒）。超了就放弃本条的额外通道并计数上报。
ADV_WORDLIST_FUZZY_BUDGET_MS = "advanced.wordlist_fuzzy_budget_ms"

# ---------------------------------------------------------------------------
# 高级设置 · 入群审批（v0.67.0）
# ---------------------------------------------------------------------------

#: 入群审批总开关。关掉后：面板那一块显示"已关闭"，路由不再拉取/执行。
#: ★ 默认**开**（拍板 Q7）：功能本身不碰群成员，只有人点了「同意」才会真的批。
ADV_JOIN_REQUEST_ENABLE = "advanced.join_request_enable"

#: 每次从平台拉取的条数上限（平台允许 1–50）。
ADV_JOIN_REQUEST_PAGE_SIZE = "advanced.join_request_page_size"

#: 已处理申请的保留天数（0 = 不清理）。待处理的**永远不删**。
ADV_JOIN_REQUEST_KEEP_DAYS = "advanced.join_request_keep_days"

#: 自动刷新间隔（秒）。``0`` = 只手动点「刷新」（默认，拍板 Q4）。
#: >0 时**只在面板打开期间**由前端定时刷新 —— 后台不跑任何轮询。
ADV_JOIN_REQUEST_POLL_SECONDS = "advanced.join_request_poll_seconds"

#: 「本群管理员」名单的**条数上限**（面板保存与批量导入都按它判）。
#: 为什么要有这个旋钮：它是这一版新增的**上限**，而项目纪律要求"新增任何上限都要能调"。
#: 默认 200（够用），schema 的 ``maximum`` 是硬顶 512 —— 再大就不像"管理员"了。
#: ⚠️ 超了**拒绝保存并说明数量**，绝不静默截断（截断等于悄悄丢人）。
ADV_GROUP_ADMIN_MAX = "advanced.group_admin_max"

# ---------------------------------------------------------------------------
# 高级设置 · 字段上限
# ---------------------------------------------------------------------------

ADV_LIMITS_MAX_TEXT_CHARS = "advanced.limits_max_text_chars"
ADV_LIMITS_MAX_REF_CHARS = "advanced.limits_max_ref_chars"
ADV_LIMITS_MAX_NAME_CHARS = "advanced.limits_max_name_chars"
ADV_LIMITS_MAX_MESSAGE_ID_CHARS = "advanced.limits_max_message_id_chars"
ADV_LIMITS_MAX_ATTACHMENTS = "advanced.limits_max_attachments"
ADV_LIMITS_MAX_CARD_FIELDS = "advanced.limits_max_card_fields"
ADV_LIMITS_MAX_QUOTED = "advanced.limits_max_quoted"
ADV_LIMITS_MAX_NEST_DEPTH = "advanced.limits_max_nest_depth"

#: 单条消息最多采纳多少个**被 @ 成员**。
#:
#: 用途：群内授权类命令（「群守卫免审 @甲 @乙 …」）一次可以点几个人。
#: 为什么要有上限：一条消息 @ 出一大片会导致写入风暴，也是个拒绝服务面。
#: 为什么做成可配：默认 10 对"把一批管理员设成免审"这类操作可能不够；
#: 面板「群成员」页可以无限勾选，命令这边也该能调大（硬顶 100）。
ADV_LIMITS_MAX_MENTION_IDS = "advanced.limits_max_mention_ids"
ADV_COLLECT_MAX_AUDIT_CHARS = "advanced.collect_max_audit_chars"

#: ⚠️ v0.67.3 起，**长度类上限不再由插件设硬顶**（用户纪律：任何参数都要能改，不许写死）。
#: 这两项只保留 `minimum`（防 0 / 防负数这类无意义值），**不传 maximum**：
#: 填多大由使用者的模型上下文决定，插件不替他拍数字。
#: 面板上给的是 `recommend_max`（**建议**，只用于提示，不拦人）。

# ---------------------------------------------------------------------------
# 高级设置 · 各通道命中时的严重度
# ---------------------------------------------------------------------------

ADV_SEVERITY_REGEX = "advanced.severity_regex"
ADV_SEVERITY_IMAGE_BLACK = "advanced.severity_image_black"

# ---------------------------------------------------------------------------
# 高级设置 · 正则规则
# ---------------------------------------------------------------------------

ADV_RULES_REGEX_ENABLED = "advanced.rules_regex_enabled"
ADV_RULES_REGEX_PATTERNS = "advanced.rules_regex_patterns"

# ---------------------------------------------------------------------------
# 高级设置 · 语义判定
# ---------------------------------------------------------------------------

ADV_JUDGE_TIMEOUT_SECONDS = "advanced.judge_timeout_seconds"
ADV_RELAY_TOTAL_TIMEOUT_SECONDS = "advanced.relay_total_timeout_seconds"
ADV_JUDGE_SEVERITY_MIN = "advanced.judge_severity_min"
ADV_JUDGE_SEVERITY_MAX = "advanced.judge_severity_max"
ADV_JUDGE_CATEGORY_LEN = "advanced.judge_category_len"
ADV_JUDGE_REASON_LEN = "advanced.judge_reason_len"

#: 一次判定「等网络回来」的总预算（秒）。
#:
#: 用户 2026-10-17：「我部署的机器上就是可能偶尔有几秒到数十秒网络断开，
#: 然后再自动连接。」所以超时 / 连不上时**先等一等再试**，而不是立刻换候选。
#: 60 秒 = 覆盖"数十秒"并留一倍余量；再长只会让消息处理线等一个还不通的网络。
#: ⚠️ 它**不是**"平台撤回窗口"的推论 —— 那个窗口经实测不成立（N_GUARD_FACTS.md:63）。
ADV_JUDGE_NETWORK_DEADLINE_SECONDS = "advanced.judge_network_deadline_seconds"

#: 重试退避阶梯（秒，逗号分隔）。1–8 个正数、每个 ≤60、单调不减；
#: 不合法 ⇒ 回落默认并在日志留痕（见 infra.llm_outage.parse_backoff）。
#: ⚠️ 解析**只有一处**（infra.llm_outage.backoff_ladder），预算推导从那里取，
#: 否则会变成"重试按 A 跑、预算按 B 算"。
ADV_JUDGE_RETRY_BACKOFF_SECONDS = "advanced.judge_retry_backoff_seconds"

#: 连续几次**网络级**失败就打开断网闸门（之后直接返回、不调模型）。
ADV_JUDGE_OUTAGE_GATE_FAILURES = "advanced.judge_outage_gate_failures"
#: 闸门初始冷却（秒）；此后每失败一个窗口翻倍到下面的上限。
ADV_JUDGE_OUTAGE_GATE_COOLDOWN_SECONDS = "advanced.judge_outage_gate_cooldown_seconds"
ADV_JUDGE_OUTAGE_GATE_MAX_COOLDOWN_SECONDS = "advanced.judge_outage_gate_max_cooldown_seconds"

# -- 断网补偿判定（补判，2026-10-17）------------------------------------------
#
# 用户那台机器会断网几秒到数十秒。断网期间语义判定拿不到结论 —— 那些消息
# **既不是违规也不是合规，只是没判**。这一组参数管"没判的消息怎么补上"：
# 入队（`_ENABLE`）、等多久（`_TTL_MINUTES`）、队列多大（`_MAX_ROWS`）、
# 多久轮一次（`_INTERVAL_SECONDS`）、最多试几次（`_MAX_ATTEMPTS`）。
#
# ⚠️ 它们**不替代** `judge_network_deadline_seconds` / 闸门那一组：
# 那一组是"发送当下等一等网络"（秒级），这一组是"当场没等到、事后补判"（分钟级）。
# 两者是先后两段，不是二选一。
ADV_JUDGE_BACKFILL_ENABLE = "advanced.judge_backfill_enable"
ADV_JUDGE_BACKFILL_TTL_MINUTES = "advanced.judge_backfill_ttl_minutes"
ADV_JUDGE_BACKFILL_MAX_ROWS = "advanced.judge_backfill_max_rows"
ADV_JUDGE_BACKFILL_INTERVAL_SECONDS = "advanced.judge_backfill_interval_seconds"
ADV_JUDGE_BACKFILL_MAX_ATTEMPTS = "advanced.judge_backfill_max_attempts"

#: 判定留痕（2026-10-18 用户要求：「大模型返回的原始内容也要落盘，点开原始记录能看」）。
#: ⚠️ 与模型无关的失败（没配模型 / 断网闸门 / 短路）**也记一行**，只在 `reason` 里写原因码 ——
#: 否则界面上「没有判定」会与「判为合规」长得一模一样（本项目最忌讳的假成功）。
ADV_JUDGE_TRACE_ENABLE = "advanced.judge_trace_enable"
ADV_JUDGE_TRACE_KEEP_REPLY = "advanced.judge_trace_keep_reply"
ADV_JUDGE_TRACE_MAX_CHARS = "advanced.judge_trace_max_chars"
ADV_JUDGE_TRACE_MAX_CALLS = "advanced.judge_trace_max_calls"

ADV_PROMPT_FULL_OVERRIDE = "advanced.prompt_full_override"
"""**提示词「框架段」自定义**（高级设置；默认空 = 用插件的内置框架段）。

用户 2026-10-03 要求「我要求这里全部都由我控制」；
2026-10-04 收敛**接管范围**（用户原话：那个框"定义了各个分段是什么东西、要输出什么
JSON 格式，但**不应该定义什么是违规**，什么时候违规是分群提示词，实际送审的时候
应该把这两段拼接起来"）：

* 非空时 → 用它替换**框架段**（安全规则 / 输出格式 / 字段说明）；
* **判定标准（"什么算违规"）不再受影响** —— 始终来自分群
  ``judge_system_prompt``，送审时拼在框架段后面（见
  :func:`core.rules.llm_compose._system_prompt`）。

⚠️ 改造前的行为是 ``return override``，会把分群提示词**整段丢弃**且界面无提示 ——
静默失效。现行为已修正；改动史见 CHANGELOG。

⚠️ 仍要注意：输出格式里必须保留 ``violation`` 等字段名，否则解析器拿不到 →
整条判成「未判定」= 审核静默失效（群里毫无反应且不报错）。
启动自检与测试面板都会就此报警（hint 里也写了）。
"""
ADV_JUDGE_SECURITY_PREFIX = "advanced.judge_security_prefix"
ADV_JUDGE_SECURITY_SUFFIX = "advanced.judge_security_suffix"
ADV_JUDGE_SANITIZE_CHARS = "advanced.judge_sanitize_chars"
ADV_JUDGE_SANITIZE_WORDS = "advanced.judge_sanitize_words"
ADV_JUDGE_INJECTION_WORDS = "advanced.judge_injection_words"

# ---------------------------------------------------------------------------
# 高级设置 · 处置与禁言
# ---------------------------------------------------------------------------

ADV_PUNISH_DURATIONS = "advanced.punish_durations"
ADV_PUNISH_MAX_SECONDS = "advanced.punish_max_seconds"
ADV_PUNISH_WINDOW_HOURS = "advanced.punish_window_hours"

# ---------------------------------------------------------------------------
# 高级设置 · 通知
# ---------------------------------------------------------------------------

ADV_NOTIFY_DRY_RUN_NOTIFY = "advanced.notify_dry_run_notify"
ADV_NOTIFY_MAIL_SUBJECT = "advanced.notify_mail_subject"
ADV_NOTIFY_SMTP_TIMEOUT = "advanced.notify_smtp_timeout"

#: 告警邮件：是否附图 / 最多几张 / 附件总大小上限（MB）。图片违规时
#: envelope.text 是空的，不带图的邮件等于"什么都没说"；但附件拖慢 SMTP。
ADV_NOTIFY_ATTACH_IMAGE = "advanced.notify_attach_image"
ADV_NOTIFY_ATTACH_MAX = "advanced.notify_attach_max"
ADV_NOTIFY_ATTACH_MAX_MB = "advanced.notify_attach_max_mb"

#: 告警邮件是否附上「同一发送者的近期发言」（模型当时一并看到的那几条）：拆条违规
#: 靠模型指认才能连带撤回；不指认时一条都不撤，但事实仍然存在。
ADV_NOTIFY_INCLUDE_CONTEXT = "advanced.notify_include_context"

# ---------------------------------------------------------------------------
# 高级设置 · 平台调用
# ---------------------------------------------------------------------------

ADV_API_TIMEOUT_SECONDS = "advanced.api_timeout_seconds"
ADV_MUTE_HARD_CAP_SECONDS = "advanced.mute_hard_cap_seconds"
ADV_EVENT_DEDUP_TTL_SECONDS = "advanced.event_dedup_ttl_seconds"
ADV_EVENT_DEDUP_MAX_ENTRIES = "advanced.event_dedup_max_entries"
ADV_IMAGE_MAX_MB = "advanced.image_max_mb"
ADV_IMAGE_TIMEOUT_SECONDS = "advanced.image_timeout_seconds"
ADV_IMAGE_BLACKLIST_MIN_PREFIX = "advanced.image_blacklist_min_prefix"

#: v0.71.0：图片文字本地 OCR。
#: 用户明确要求所有限制可配、默认不制造“后面的图不 OCR”的绕过：
#: ``ocr_max_images=0`` 表示全部图片；置信度/截断 0 表示不丢/不截。
ADV_OCR_ENGINE = "advanced.ocr_engine"
ADV_OCR_PIP_INDEX = "advanced.ocr_pip_index"
ADV_OCR_MAX_IMAGES = "advanced.ocr_max_images"
ADV_OCR_TIMEOUT_SECONDS = "advanced.ocr_timeout_seconds"
ADV_OCR_MIN_CONFIDENCE = "advanced.ocr_min_confidence"
ADV_OCR_MAX_CHARS = "advanced.ocr_max_chars"
ADV_OCR_CONCURRENCY = "advanced.ocr_concurrency"
ADV_OCR_STORE_TEXT = "advanced.ocr_store_text"
ADV_OCR_ENABLE = "advanced.ocr_enable"

#: 感知哈希的**精度**：两张图的 256 位指纹允许差多少位仍算"同一张"。
#:
#: 越小越保守（越不容易误判、越可能漏掉转码较狠的同图）；越大越宽松。
#: 默认 16 来自实测（脚本见 ``_phash_lab/phash_realworld_calibration.py``）：
#:   * 现实转码（q90→q45 / 缩到 55% / 亮度 ±10 / 重存 2 次 / WEBP）最坏 **10**；
#:   * 极端转码（q25 / 缩到 30% / 亮度 +25 / 重存 5 次）最坏 **20**；
#:   * 真实 400 张群图片、79,800 个配对里，"不同图"的距离**最小 106**。
#: 所以 16 覆盖全部现实转码，同时离"不同图"的地板还有 90 位。
#: ⚠️ 裁边/二次构图**不在覆盖范围内**（画面平移会让中频系数成片变号），
#: 调大这个值救不回来，只会开始引入误判。
ADV_IMAGE_PHASH_MAX_DISTANCE = "advanced.image_phash_max_distance"

#: 单张图片黑名单表最多存多少条。撞上限时**拒绝写入并告知原因**（不静默丢）。
#:
#: 一个群一年拉黑的图通常只有几十到几百张，所以默认 2000 相当宽；
#: 撞上限说明这张表该清理了 —— 它是「人工确认过的黑名单」，
#: 宁可见底，也不要它悄悄停止工作。
ADV_IMAGE_LIST_MAX_ITEMS = "advanced.image_list_max_items"

#: 每轮比对最多取多少条黑名单条目。撞上限会**打日志告警**（不静默截断）。
#:
#: 旧实现把 `LIMIT 2000` 写死在 SQL 里 ⇒ 超出的老条目「在库里但拦不住」，
#: 而且没有任何提示。现在这是保护值：正常规模远到不了，撞上就是该瘦身或调大它。
ADV_IMAGE_LIST_MATCH_ROWS = "advanced.image_list_match_rows"
ADV_BINDING_TTL_MINUTES = "advanced.binding_ttl_minutes"

# ---------------------------------------------------------------------------
# 高级设置 · 存储与运维
# ---------------------------------------------------------------------------

ADV_STORAGE_RETENTION_DAYS = "advanced.storage_retention_days"
#: 动作执行证据（action_evidence）的保留天数。由维护任务按天清理；
#: 与违规/原始消息的保留期**分开**：审计证据通常需要留得更久。
ADV_EVIDENCE_RETENTION_DAYS = "advanced.evidence_retention_days"
#: 管理命令与操作台审计记录的保留天数。由维护任务分批清理。
ADV_ADMIN_AUDIT_RETENTION_DAYS = "advanced.admin_audit_retention_days"
ADV_MAINTENANCE_INTERVAL_MINUTES = "advanced.maintenance_interval_minutes"

#: 单条**原始结构**的体积上限（KB）。防一条超长消息撑爆磁盘。
#: 512KB 的依据见 ``infra/storage_raw.DEFAULT_MAX_PAYLOAD_CHARS``。
ADV_RAW_MAX_KB = "advanced.raw_archive_max_kb"

#: ``raw_messages`` 表最多保留多少条（超出从最旧删）。
#: 为什么按条数而不是只按天数：消息量与群活跃度成正比、无法预估，
#: 热闹的群一天能顶清净群一个月。条数是最后一道兜底。
ADV_RAW_MAX_ROWS = "advanced.raw_archive_max_rows"

#: 引用反查的时间窗口（小时）。QQ 的 ref_msg_idx 与原消息 msg_idx 不保证相等时，
#: 需要按被引用正文/图片文件名回查本地记录；这里决定最近多久的记录参与回查。
ADV_QUOTE_LOOKUP_WINDOW_HOURS = "advanced.quote_lookup_window_hours"

#: 引用反查最多检查最近多少条消息。和上面的时间窗口同时生效，防止大库全表扫描。
ADV_QUOTE_LOOKUP_MAX_MESSAGES = "advanced.quote_lookup_max_messages"

#: 告警邮件是否附上**原始内容**（原始结构 + 未截断全文）。
ADV_RAW_MAIL_ENABLE = "advanced.raw_archive_mail"

#: 邮件里原始内容的体积上限（KB）。邮件不是数据库，
#: 超大的正文会被收件方拒收或截断 —— 宁可少附也不能让整封邮件发不出去。
ADV_RAW_MAIL_MAX_KB = "advanced.raw_archive_mail_max_kb"

# ---------------------------------------------------------------------------
# 顶层 · 群成员名录（2026-10-05 用户要求：批量设置群成员免审）
# ---------------------------------------------------------------------------

MEMBERS_ENABLED = "members_enabled"
"""**群成员名录**开关。

用户 2026-10-05 的诉求：

> 「QQ机器人能直接获取群内所有群成员的信息吗。我现在想批量设置群成员免审，
>   挨个艾特人太麻烦。」

⚠️ 先说清平台事实：QQ 开放平台**不提供**群成员列表接口
（`GET /v2/groups/{openid}/members` 处于"内邀接入中"，仅白名单机器人可用，
未开通返回 `11253`；见 ``docs/PLATFORM-CAPABILITY.md`` §9.4）。
所以**拿不到"全部成员"**。

本开关打开后，改走一条平台没堵死的路：**从到达的消息里积累**。
每条群消息都带发送者标识与昵称，于是"**发过言的人**"会被自动记下来，
面板「群成员」页按群列出，勾选即可批量设置免审。

**边界（面板上会显著标注）**：名录里是"见过的成员"，不是全部成员；
从没说过话的人不会出现。把"见过的"当成"全部"会让人按错误名单做决策。

关掉后不记也不刷，行为与改造前一致。
"""

ADV_MEMBERS_FLUSH_AFTER = "advanced.members_flush_after"
"""群成员名录：待刷多少条就落一次盘。

为什么要有刷盘节奏而不是每条消息写库：名录**不需要秒级精确**
（面板查询前会强制刷一次），而每条消息一次 SQLite 写入是纯浪费。
"""

ADV_MEMBERS_FLUSH_INTERVAL = "advanced.members_flush_interval_seconds"
"""群成员名录：距上次刷盘超过多少秒就落一次盘（防止很久没消息时一直挂着）。"""

ADV_MEMBERS_MAX_ROWS = "advanced.members_max_rows"
"""群成员名录条数上限。超出后从**最久没出现**的开始删。

为什么要有：成员记录只增不减（平台不给成员变更事件，人退群我们也不知道），
长期运行会一直涨。
"""
ADV_DEDUP_FINGERPRINT_LEN = "advanced.dedup_fingerprint_len"
ADV_RECALL_CONTEXT_MAX = "advanced.recall_context_max"
ADV_HISTORY_MAX_PER_SENDER = "advanced.history_max_per_sender"
ADV_HISTORY_TTL_SECONDS = "advanced.history_ttl_seconds"

# ---------------------------------------------------------------------------
# 汇总（供契约测试枚举）
# ---------------------------------------------------------------------------

#: 全部配置键。新增配置项时**必须**在这里登记，
#: 否则面板上会出现「键在代码里、面板上没有」的漂移（目前靠 `_phash_lab/contract_check.py` 抽查）。
ALL_KEYS: tuple[str, ...] = tuple(
    value
    for name, value in sorted(globals().items())
    if not name.startswith("_") and isinstance(value, str) and value
)
