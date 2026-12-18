# N-Guard 代码解析

> **适用版本**：v0.48.6
> **适用对象**：要读代码、改代码、或排查"为什么它这个行为是这样的"的人。
> **这份文档的目标**：让你在**半小时内**建立起"哪块代码在哪、数据怎么流、改哪里安全"的地图，
> 并且知道这个项目里**哪些坑已经踩过**（避免重复踩）。

---

## 目录

1. [先读这一节：这个项目的三条工程纪律](#1-先读这一节这个项目的三条工程纪律)
2. [目录地图](#2-目录地图)
3. [一条消息的旅程](#3-一条消息的旅程)
4. [核心不变量](#4-核心不变量)
5. [逐层讲解](#5-逐层讲解)
6. [模型链路详解（最容易出问题的一条）](#6-模型链路详解最容易出问题的一条)
7. [邮件链路详解](#7-邮件链路详解)
8. [配置系统：三层与校验链](#8-配置系统三层与校验链)
9. [存储模型](#9-存储模型)
10. [扩展点：怎么加东西](#10-扩展点怎么加东西)
11. [测试与证伪体系](#11-测试与证伪体系)
12. [这个项目踩过的坑（改代码前必看）](#12-这个项目踩过的坑改代码前必看)

---

## 1. 先读这一节：这个项目的三条工程纪律

读代码之前先知道这三条，否则很多写法你会觉得"啰嗦"。

### ① 禁止静默失效

> **凡是"配了却不生效""做了却没成功""截断了却不标注"的形态，都是缺陷。**

具体表现：
* 配置项**必须**真的被读到（曾出现"面板能改、代码不读"）；
* 失败**必须**带出**服务端原话**（曾只记异常类型名 ⇒ 用户无从下手）；
* 截断**必须**有可见信号（曾把被截断的聊天记录当"读全了"）；
* 结果**必须**与事实一致（曾把"其实已发出的邮件"报成"发送超时"）。

### ② 零信任入口 + 端口隔离

* 所有平台数据**只经一个入口**（`core/validator.py`）校验后才进领域层；
* 领域业务逻辑（`core/`）不直接调用 AstrBot；`core/log.py` 是统一的日志适配入口，按 Cloud 审核要求使用 AstrBot logger；其它外部能力仍走 `core/ports.py` 的端口；
* `astrbot` import 集中在 `infra/`、`adapters/` 和统一日志入口 `core/log.py`；业务逻辑模块不直接依赖 AstrBot。

### ③ 文件 400 行预算：膨胀就拆，不抬预算

`core/lifecycle` 里没写这条，但**每个接近 400 行的文件都在注释里标注了**。
历史上每次"再挤一点"都会导致职责混杂，所以现在的做法是**拆新模块**：

```
infra/llm.py          → llm_reasons.py（失败归因）
infra/llm_chain.py    → llm_notice.py（告警正文）+ model_pool*.py（并发池）
infra/model_pool.py   → model_pool_config.py（配置归一 + 组状态）
infra/notifier.py     → smtp_diag.py（SMTP 归因与措辞）
core/rules/llm.py     → llm_compose.py / llm_parse.py / llm_prompt.py / llm_spec.py / llm_guard.py
```

---

## 2. 目录地图

```
astrbot_plugin_n_guard/
├── main.py                    插件入口：装配功能 → 注册路由 → 启动自检
├── core/          领域层：业务逻辑不依赖平台；core/log.py 统一适配 AstrBot logger
├── infra/         基础设施：存储 / 平台调用 / 媒体 / 模型 / 邮件
├── features/      功能装配：把 core+infra 组装成可插拔的 FeatureSpec
├── adapters/      平台适配：QQ 官方 API 的翻译层（唯一允许碰 astrbot 的地方之一）
├── pages/console/ 面板前端（单页应用，纯 JS，无框架）
├── docs/          文档
└── _conf_schema.json  AstrBot 原生配置 schema（空对象）
```

### 各层规模

| 层 | 文件数 | 行数 | 职责 | 允许 import astrbot？ |
| :--- | :-: | :-: | :--- | :-: |
| `core/` | 67 | ~16,600 | 领域逻辑：校验、分发、阶段、规则、动作、策略 | ❌ **绝对不许** |
| `infra/` | 51 | ~15,600 | 存储、模型调用、媒体、邮件、去重、哈希 | ✅（模型与邮件） |
| `features/` | 83 | ~22,100 | 装配与面板后端（路由 handler） | ❌ |
| `adapters/` | 5 | ~2,100 | QQ 开放平台的读写翻译 | ✅ |
| `pages/` | 2 | ~6,400 | 面板前端（app.js + index.html） | — |

> 「允许 import astrbot」这条不是风格问题：`core/` 一旦依赖框架，
> 就无法脱离框架单测，也无法换平台。**静态检查会拦。**

### 模块清单

下面是**逐文件**清单 —— 一行为一个模块，职责说明取该模块 docstring 的第一句。
「行数」是该文件的总行数（含空行与注释），仅用于衡量规模；表中数值是
**v0.67.0 发布时点的实测值**（按文件字节里 `\n` 的个数计）—— 它会随代码演进过期，
**不一致时以代码为准**。「共 N 个文件」即该层的**全部**文件（`pages/` 列的是前端资源
`app.js` / `index.html`），各层小计即下表各行之**和**。

#### `core/` —— 核心领域层 —— 唯一不依赖框架的一层

共 **68** 个文件、**16,691** 行。

| 模块 | 行数 | 职责 |
| :--- | --: | :--- |
| `core/__init__.py` | 18 | N-Guard 领域层。 |
| `core/actions/__init__.py` | 33 | 处置动作包。 |
| `core/actions/base.py` | 100 | 处置动作的基类与上下文。 |
| `core/actions/mute.py` | 109 | 禁言动作。 |
| `core/actions/notify.py` | 385 | 邮件通知动作。 |
| `core/actions/recall.py` | 178 | 撤回动作。 |
| `core/actions/recall_context.py` | 193 | 连带撤回动作 —— 把「同一段违规」的其它几条历史一起撤掉。 |
| `core/actions/warn.py` | 183 | 群内警告动作。 |
| `core/assembly.py` | 128 | 装配执行器 —— 把 `FeatureSpec` 列表跑成 `Assembled`。 |
| `core/collect.py` | 282 | 采集层 —— 把一条消息**榨成可判定的文本**。 |
| `core/collect_fields.py` | 50 | 平台字段名的**单一出处**（QQ 开放平台事件体里的字面键）。 |
| `core/collect_mention.py` | 157 | 从群消息文本里提取「被 @ 成员的标识」（**回退路径**）。 |
| `core/collect_mention_struct.py` | 211 | 从平台**结构化**的 `mentions` 数组取「被 @ 成员的标识」（**主路径**）。 |
| `core/collect_nested.py` | 347 | `msg_elements` 的递归摊平 —— 引用 / 聊天记录 / 并行消息的文本提取。 |
| `core/collect_quote.py` | 447 | 从 `msg_elements` 里**尽力**提取「被引用消息的标识」。 |
| `core/commands.py` | 708 | 群内命令通道 —— 基础设施部分（协议、注册表、权限判定）。 |
| `core/compose.py` | 223 | 送审文本的**合成** —— 把一条消息榨成"送给规则 / 模型的那段字"。 |
| `core/config.py` | 282 | 配置读取层 —— **永不抛异常**。 |
| `core/context.py` | 222 | 审核上下文 —— 阶段之间**唯一**的数据载体。 |
| `core/decision.py` | 570 | 决策引擎 —— 把多条规则的结论汇总成一个可执行的决定。 |
| `core/dispatch.py` | 498 | 分发层 —— 责任链，只回答一个问题：**这条消息该走哪条通道**。 |
| `core/dispatch_types.py` | 101 | 分发表决的**类型与归一化** —— 从 `core.dispatch` 拆出。 |
| `core/ducktype.py` | 126 | 结构化类型判断 —— 替代跨模块边界的 `isinstance`。 |
| `core/errors.py` | 51 | 领域异常。 |
| `core/features.py` | 286 | 功能装配 —— 三级扩展点的统一入口。 |
| `core/history_sink.py` | 70 | 把「插件看到的每一条消息」写进上下文历史 —— **与判定无关**。 |
| `core/keys.py` | 724 | 配置键的**唯一定义处**。 |
| `core/log.py` | 43 | 统一日志入口（只依赖标准库）。 |
| `core/matcher.py` | 159 | AC 自动机 —— 大词表的高效多模式匹配。 |
| `core/media_urls.py` | 98 | 剔除**平台自己生成的媒体下载链接** —— 让"可审核长度"不被机器生成的字符吃掉。 |
| `core/models.py` | 678 | 领域模型 —— 纯数据结构，零平台依赖。 |
| `core/mute_guard.py` | 177 | 短窗内**不重复禁言同一成员**的保护。 |
| `core/pipeline.py` | 718 | 审核流水线 —— **薄编排层**。 |
| `core/policy.py` | 270 | 策略层 —— 把"配置"翻译成"本群此刻生效的策略"。 |
| `core/policy_global.py` | 131 | 从**全局配置**构造策略快照。 |
| `core/ports.py` | 453 | 端口（Ports）—— 领域层对外部世界的抽象接口。 |
| `core/preempt.py` | 400 | 抢先处置 —— 把"处置型词表命中"的动作提到**判定之前**执行（规格 §12.3 ② / §12.4）。 |
| `core/raw_sink.py` | 348 | 被**分发门**拦下的消息，也要落进原始留痕（`raw_messages`）。 |
| `core/registry.py` | 117 | 规则注册表 —— 扩展性的落点。 |
| `core/rule_names.py` | 93 | 规则名与「直接处置通道」的具名常量 —— **跨模块契约的唯一来源**。 |
| `core/rules/__init__.py` | 50 | 规则包。 |
| `core/rules/base.py` | 95 | 规则的基类与公共工具。 |
| `core/rules/image_blacklist.py` | 152 | 图片哈希黑名单规则 —— 命中即违规，**不需要视觉模型**。 |
| `core/rules/llm.py` | 373 | LLM 语义判定规则 —— 把一条消息交给模型，取回结构化结论。 |
| `core/rules/llm_compose.py` | 271 | 「送审前先组装」的那点逻辑 —— 系统提示词怎么拼、用哪个模型。 |
| `core/rules/llm_context.py` | 81 | 上下文编号的容错解析 —— `context_violations` 的归一。 |
| `core/rules/llm_guard.py` | 122 | 注入防护 —— 送审副本净化与注入特征识别。 |
| `core/rules/llm_parse.py` | 188 | 模型输出解析 —— 从自由文本里取回结构化判定。 |
| `core/rules/llm_prompt.py` | 85 | 提示词构造 —— 用随机 nonce 定界符包裹待审内容。 |
| `core/rules/llm_spec.py` | 242 | 判定提示词的**文案单一来源** —— 每一段话为什么这么写，都在这里。 |
| `core/rules/llm_trace.py` | 116 | 自检台的「送审留痕」 —— **只在自检模式下工作**，正常流量零开销、零泄漏。 |
| `core/rules/regex.py` | 95 | 正则规则。 |
| `core/rules/wordlist.py` | 88 | 词表规则 —— 黑名单词表（判违规）与敏感词表（出信号）。 |
| `core/sanitize.py` | 106 | 字符净化 —— 把不可信文本变成"安全、长度受控"的字符串。 |
| `core/stage_budgets.py` | 476 | 超时预算的**单一推导处** —— 「外层必须 ≥ 内层」只在这里实现一次。 |
| `core/stages.py` | 220 | 处理层**框架** —— 阶段协议、结果类型与流水线执行器。 |
| `core/stages_builtin.py` | 1271 | 内置阶段的**实现**。 |
| `core/stages_context.py` | 373 | 上下文阶段 —— 「同一发送者的近期发言」的采集与**选择性连带撤回**。 |
| `core/trace.py` | 100 | 消息去向留痕 —— 「这条消息到底去哪了」的**唯一**答案来源。 |
| `core/trace_summary.py` | 120 | 把一条消息渲染成**一行可读的摘要** —— 供 `core.trace` 写日志用。 |
| `core/trace_text.py` | 76 | 把**消息正文**安全地写进日志 —— 截断、压成单行、受一个开关控制。 |
| `core/validator.py` | 456 | 零信任入站校验器 —— 所有不可信数据的**唯一**入口。 |
| `core/version.py` | 64 | 版本号 —— **单一来源**。 |

#### `infra/` —— 基础设施层 —— 存储 / 模型 / 媒体 / 邮件

共 **52** 个文件、**16,777** 行。

| 模块 | 行数 | 职责 |
| :--- | --: | :--- |
| `infra/__init__.py` | 7 | 基础设施层。 |
| `infra/clock.py` | 33 | 时间源实现。 |
| `infra/dedup.py` | 574 | 复读去重 —— 大群里"同一句话刷 N 遍"只审一次。 |
| `infra/dedup_store.py` | 196 | 去重缓存的**落盘镜像** —— 把内存里的两张桶写穿到 `dedup_cache` 表。 |
| `infra/event_dedup.py` | 142 | 事件级去重 —— 防平台**重复推送同一条消息**。 |
| `infra/groupfield_parsers.py` | 337 | 群配置字段的**取值解析器** —— 从 `infra/groupfields.py` 拆出。 |
| `infra/groupfields.py` | 385 | 群配置的**字段规格** —— 允许配什么、怎么校验、怎么呈现。 |
| `infra/grouppolicy.py` | 441 | 群配置 —— 每个群一份自己的判定与处置姿态。 |
| `infra/grouppurge.py` | 76 | 清理「已经不存在于插件里的分群覆盖字段」。 |
| `infra/groupref.py` | 89 | 群标识（`group_ref`）的**身份纪律** —— 不许再出现"谁都认领不了"的配置。 |
| `infra/grouptemplate.py` | 207 | 新群默认模板 —— 群级字段的「默认层」。 |
| `infra/history.py` | 181 | 发言历史 —— 上下文审核的数据底座。 |
| `infra/imagecache.py` | 185 | 图片哈希黑名单 —— 「拉黑某张表情包」的落地。 |
| `infra/llm.py` | 383 | LLM 端口实现 —— 包住 AstrBot 的 provider。 |
| `infra/llm_chain.py` | 405 | 模型调度链 —— **并发分担** + **失败兜底**，两层职责分明、可独立开关。 |
| `infra/llm_notice.py` | 364 | 模型健康告警邮件的**正文构造** —— 从 `infra.llm_chain` 拆出。 |
| `infra/llm_reasons.py` | 50 | 模型调用的**失败原因分类与归因** —— 从 `infra.llm` 拆出。 |
| `infra/media.py` | 392 | 素材获取 —— 只依赖标准库。 |
| `infra/media_local.py` | 144 | **受限**的本地素材读取 —— AstrBot 已经下好的图，别让它白下。 |
| `infra/member_registry.py` | 279 | 群成员名录的**内存聚合**与**批量刷盘**。 |
| `infra/model_breaker.py` | 251 | 模型熔断器 —— 连续失败就**暂时弃用**，到期自动恢复。 |
| `infra/model_pool.py` | 479 | 模型并发池 —— 按「额度组」限制**同时在途**的判定调用数。 |
| `infra/model_pool_config.py` | 231 | 并发额度：**配置归一化** + **额度组状态** —— 从 `infra.model_pool` 拆出。 |
| `infra/notifier.py` | 334 | 邮件通知实现（SMTP）。 |
| `infra/pairing.py` | 389 | 群绑定服务 —— 把"不透明 openid"与"人类认得出的群"对应起来。 |
| `infra/perceptual.py` | 359 | 感知哈希（pHash）—— 判断"这两张图是不是同一张"，**允许字节不同**。 |
| `infra/reply.py` | 107 | 把命令回复发回群里 —— **每一步都留痕**。 |
| `infra/settings_migration.py` | 172 | 一次性配置迁移：把**仍是旧默认值**的存量配置抬到新默认。 |
| `infra/smtp_diag.py` | 154 | SMTP 的**失败归因与措辞** —— 纯函数，不做任何网络 IO。 |
| `infra/storage.py` | 1238 | SQLite 持久化 —— 违规记录与计数。 |
| `infra/storage_actions.py` | 251 | **动作执行证据**的持久化（`action_evidence` 表）。 |
| `infra/storage_binding_platform.py` | 115 | 群绑定的**实例归属**（`group_bindings.platform_id`）。 |
| `infra/storage_dedup.py` | 206 | 复读 / 同图去重缓存的**持久化**（`dedup_cache` 表）。 |
| `infra/storage_group_admins.py` | 196 | **本群管理员**名单的持久化（`group_admins` 表）—— **刻意独立建表**：写进 `group_policies` 会顺带把该群标成"已配置"＝**连带打开审核**。读失败返回 `None`（不是 `{}`），否则一次库抖动会抹掉所有人的管理员身份。 |
| `infra/storage_groupmeta.py` | 212 | 群资料的持久化（`group_meta` 表）—— 面板要显示"这个群叫什么、机器人收什么"。 |
| `infra/storage_hashes.py` | 286 | 图片哈希黑名单的持久化（`image_blacklist` 表）。 |
| `infra/storage_join.py` | 582 | **入群申请**的持久化（`join_requests` 表）—— 含"只批一次"的唯一保证 `claim_join_request`（`UPDATE … WHERE status='pending'`，`rowcount>0` = 抢到）与卡死回收 `reclaim_stale_join_requests`。 |
| `infra/storage_members.py` | 359 | **群成员名录**的持久化（`group_members` 表）。 |
| `infra/storage_pairings.py` | 363 | 群绑定的持久化（`group_bindings` 表）。 |
| `infra/storage_policies.py` | 198 | 分群策略的持久化（`group_policies` 表）。 |
| `infra/storage_raw.py` | 1089 | **原始消息留痕**的持久化（`raw_messages` 表）。 |
| `infra/storage_settings.py` | 131 | 插件设置的持久化（`plugin_settings` 表）—— **配置不再只活在 AstrBot 那页**。 |
| `infra/storage_wordlists.py` | 910 | 新词表系统的持久化 —— `word_list_defs` / `word_list_targets` / `word_list_entries`。 |
| `infra/storage_words.py` | 329 | 词表（黑名单 / 敏感词）的持久化 —— `word_lists` 表。 |
| `infra/wordlist.py` | 851 | 词表服务 —— 黑名单词表与敏感词表。 |

#### `features/` —— 装配与面板后端

共 **84** 个文件、**22,529** 行。

| 模块 | 行数 | 职责 |
| :--- | --: | :--- |
| `features/__init__.py` | 171 | 功能包 —— 所有可插拔功能的登记处。 |
| `features/cache_feature.py` | 390 | 复读去重功能 —— 激活早已就位的 `CacheGate`。 |
| `features/capability_notes.py` | 131 | 平台能力清单 —— 「审核能从平台读到什么」与「平台给不到什么」。 |
| `features/command_catalog.py` | 234 | 群内命令清单 —— 面板「群内命令」页与群内 `群守卫帮助` 的**唯一数据源**。 |
| `features/command_hint.py` | 138 | 命令打错时的提示（2026-10-11 用户要求）。 |
| `features/commands_feature.py` | 172 | 内置命令功能：群内只读状态查询。 |
| `features/context_feature.py` | 144 | 上下文审核功能 —— 识别「把违规话拆成多条发」。 |
| `features/core_feature.py` | 131 | 内置核心功能：分发链 + 五阶段流水线。 |
| `features/group_feature.py` | 390 | 分群策略功能 —— 每个群自己的判定与处置姿态。 |
| `features/groupmeta_cache.py` | 108 | 群资料刷新的**本插件自限流** —— 每群 TTL 缓存 + 全局滑动窗口节流。 |
| `features/groupmeta_feature.py` | 383 | 群资料功能 —— 把 QQ 开放平台能给的群信息取回、落库，供面板显示。 |
| `features/groupmeta_view.py` | 42 | 群资料 → 面板文案的适配层。 |
| `features/image_command_feature.py` | 410 | 群内拉黑命令 —— 「引用/直接发图，一句话拉黑某张表情包」。 |
| `features/image_feature.py` | 504 | 图片/表情包哈希黑名单功能。 |
| `features/judge_alert.py` | 331 | **模型告警的收件人** —— 解析链、独立开关、测试发信、面板支持。 |
| `features/maintenance_feature.py` | 190 | 后台维护功能 —— 定期清理过期数据。 |
| `features/members_feature.py` | 120 | 群成员名录功能 —— 提供 `members` 服务，把成员记账挂进主干。 |
| `features/mention_commands.py` | 492 | "@ 成员"命令的实现 —— 6 条群内命令 + 它们共用的解析与播报。 |
| `features/mention_exempt.py` | 191 | 「免审名单」三条命令 —— 从 `features.mention_commands` 再拆出。 |
| `features/mention_feature.py` | 50 | "群内 @ 成员授权"功能的**装配**部分。 |
| `features/moderation_common.py` | 275 | 群内**管理动作**命令的共用件：取端口、解析、播报文案。 |
| `features/moderation_feature.py` | 38 | 装配：把「管理动作」三条群内命令挂到注册表。 |
| `features/mute_commands.py` | 188 | 群内命令：**禁言 / 解除禁言**。 |
| `features/outbound_archive.py` | 143 | 出站消息登记 —— 把**机器人自己发的**消息落盘，使「引用撤回」对它也能用。 |
| `features/pairing_feature.py` | 410 | 群绑定功能 —— 用「授权码」把不透明 openid 与人类认得出的群对应起来。 |
| `features/pairing_list.py` | 114 | `群守卫绑定列表` 命令 —— 查看已绑定 / 待绑定 / 已撤销的记录。 |
| `features/platform_feature.py` | 303 | 平台适配功能 —— 按事件提供 QQ 开放平台端口。 |
| `features/platform_instances.py` | 179 | AstrBot 平台实例清单 —— **安全提取（绝不泄漏机密）**。 |
| `features/prompt_prefill.py` | 44 | 「提示词框架段」那个框的**预填**内容。 |
| `features/purge_targets.py` | 155 | 「数据清理」页的**目标声明表** —— 清什么、怎么说、支持哪些范围。 |
| `features/raw_feature.py` | 383 | **原始消息留痕** —— 把平台原始结构与未截断的送审全文落盘。 |
| `features/raw_kind.py` | 133 | 「这条消息内容上是什么」的判定 —— 纯函数，与面板无关。 |
| `features/recall_commands.py` | 651 | 群内命令：**引用一条消息 → 撤回它**。 |
| `features/recent_images.py` | 238 | 最近「带图消息」的小缓存 —— 只存指纹与时间，供引用拉黑尽力反查。 |
| `features/selftest_feature.py` | 652 | 测试面板（自检台）—— 拿一条消息跑完整判定，把**送给模型的一切**摊开给你看。 |
| `features/services_feature.py` | 377 | 基础设施服务功能 —— 声明并初始化插件依赖的外部服务。 |
| `features/settings_kinds.py` | 87 | 把 schema 的 `type` 翻译成**面板控件类型** —— 从 settings_schema 拆出。 |
| `features/settings_meta.py` | 182 | 设置键的**取值元数据** —— 哪些敏感 / 多选 / 要重启 / 是列表。 |
| `features/settings_schema.py` | 399 | 设置页的**字段清单与校验** —— schema、主题分组、取值转换。 |
| `features/settings_titles.py` | 337 | 面板呈现层的**文案单一来源** —— 字段短标题与主题说明。 |
| `features/settings_validate.py` | 149 | 设置提交的**取值转换与校验** —— 从 `features/settings_schema.py` 拆出。 |
| `features/startup_checks.py` | 491 | 启动自检：**配置是不是根本不会生效**。 |
| `features/trace_feature.py` | 60 | 消息去向留痕功能 —— 把「这条消息到底去哪了」写进日志。 |
| `features/truncation_feature.py` | 378 | 未完整送审 → **通知管理员**（而不是告诉模型）。 |
| `features/truncation_mail.py` | 228 | 「未完整送审」通知邮件的**正文构造**。 |
| `features/webui_actions.py` | 362 | 面板后端的**写**操作 handler —— 从 `features/webui_feature.py` 拆出（那支超了行数上限）。 |
| `features/webui_feature.py` | 400 | 面板后端 —— 给 `pages/console/` 提供 JSON 接口。 |
| `features/webui_filter.py` | 133 | 面板**筛选参数**的共享工具 —— 时间解析、整数钳制、取值优先级。 |
| `features/webui_group_actions.py` | 253 | 面板的**群资料写操作** —— 点一下「取群信息」就把群名/人数/接收设置抓回来。 |
| `features/webui_groups_view.py` | 423 | 「群与绑定」视图的数据构造（从 `features/webui_views.py` 拆出）。 |
| `features/webui_image_actions.py` | 324 | 面板的**图片黑名单写操作** —— 直接上传拉黑 / 按前缀移除。 |
| `features/webui_io.py` | 151 | 面板后端的框架 I/O —— 请求读取与响应信封。 |
| `features/webui_join_routes.py` | 249 | 入群审批与**本群管理员**的 5 条路由：`join/list`(GET) `join/refresh`(POST) `join/decide`(POST) `group_admins/list`(GET) `group_admins/save`(POST)。 |
| `features/webui_join_view.py` | 400 | 入群申请的数据构造：平台原始字段 → 库字段的**别名映射层**（`_ITEM_ALIASES`），认不出就留空、**绝不编造**；含 `reclaim_stale_join_requests` 兜底回收。 |
| `features/webui_members_routes.py` | 98 | 面板「群成员」页的路由 handler。 |
| `features/webui_members_view.py` | 368 | 面板「群成员」页 —— 按群列出**见过的成员**，勾选即可批量设置免审。 |
| `features/webui_notify.py` | 163 | 邮件通知的**面板支持** —— 状态回显 + 测试发信。 |
| `features/webui_ops_actions.py` | 574 | 操作台的**每个操作具体做什么**。 |
| `features/webui_ops_catalog.py` | 436 | 「操作台」的**操作清单** —— 声明式单一来源。 |
| `features/webui_ops_health.py` | 233 | 面板「操作台 → 模型健康」—— 让人看得见"哪个模型被停用了"。 |
| `features/webui_ops_markdown.py` | 304 | 「以机器人身份发 Markdown 消息」这个操作的**具体实现**。 |
| `features/webui_ops_mention.py` | 176 | 操作台「＠某人」：候选成员 + **出站 @ 标签的唯一构造处**。 |
| `features/webui_ops_platform.py` | 380 | 操作台的**平台侧基础设施** —— 连接状态、参数校验、结果包装。 |
| `features/webui_ops_quote.py` | 262 | 操作台的「引用哪条消息」候选 —— 把**可引用消息**整理成下拉项。 |
| `features/webui_ops_routes.py` | 193 | 面板「操作台」的路由 handler。 |
| `features/webui_ops_unavailable.py` | 66 | 「操作台」里**平台明确做不到**的操作 —— 如实列出，避免反复调研。 |
| `features/webui_ops_view.py` | 370 | 面板「操作台」的**入口与调度** —— 页面构造、单发、批量。 |
| `features/webui_purge_routes.py` | 67 | 面板「数据清理」的路由 handler。 |
| `features/webui_purge_view.py` | 466 | 面板「数据清理」页 —— 看清有什么、然后按范围清掉。 |
| `features/webui_raw_export.py` | 132 | 原始记录的**导出渲染** —— 把记录行变成 json / jsonl / txt 文本。 |
| `features/webui_raw_routes.py` | 114 | 面板「原始记录」页的三个路由 handler —— 按群 / 时间翻看与导出。 |
| `features/webui_raw_view.py` | 434 | 面板「原始记录」页的**数据构造** —— 按群 / 时间翻看与导出原始消息。 |
| `features/webui_route_methods.py` | 140 | 面板路由的 **HTTP 方法登记表** —— 唯一来源，且**未登记就拒绝注册**。 |
| `features/webui_settings.py` | 135 | 设置页的**面板侧**支持 —— 可用模型清单（给"下拉选已有模型"用）。 |
| `features/webui_view_common.py` | 143 | 面板视图的**公共小工具**（纯函数，无框架依赖）。 |
| `features/webui_views.py` | 968 | 面板各视图的数据构造。 |
| `features/webui_violation_view.py` | 206 | 面板「违规记录」页的数据构造 —— **分页** + 按群 / 时间 / 关键词筛选。 |
| `features/webui_wordlists_export.py` | 175 | 词表**导出渲染**（新词表系统）—— 把词表定义 + 词条渲染成 JSON / CSV 文本。 |
| `features/webui_wordlists_io.py` | 610 | 词表**导入**（新词表系统）—— 解析 / 预演 / 落库。 |
| `features/webui_wordlists_routes.py` | 329 | 面板「词表」页的 handler（新词表系统）—— 定义 / 词条 / 试算 / 导入导出。 |
| `features/wordlist_feature.py` | 206 | 词表功能 —— 黑名单词表与敏感词表（存数据库，支持大表）。 |

#### `adapters/` —— 平台适配层

共 **5** 个文件、**2,127** 行。

| 模块 | 行数 | 职责 |
| :--- | --: | :--- |
| `adapters/__init__.py` | 9 | 平台适配层。 |
| `adapters/qq_content.py` | 312 | QQ 平台富内容提取 —— 从 AstrBot 事件里取出卡片 / 附件 / 引用字段。 |
| `adapters/qq_markdown.py` | 267 | QQ 群聊 Markdown 消息的**纯构造逻辑** —— 不 import astrbot、不碰平台 SDK。 |
| `adapters/qq_official.py` | 1296 | QQ 开放平台适配器 —— 平台 SDK 的**唯一**出入口之一。 |
| `adapters/qq_role.py` | 243 | 从平台给的群成员数据里**尽力**推导发送者的群角色。 |

#### `pages/` —— 面板前端

共 **2** 个文件、**6,696** 行。

| 模块 | 行数 | 职责 |
| :--- | --: | :--- |
| `pages/console/app.js` | 6377 | 面板前端逻辑：路由、视图渲染、与后端 JSON 接口交互（无框架） |
| `pages/console/index.html` | 319 | 面板前端外壳：样式与 DOM 骨架 |


## 3. 一条消息的旅程

从平台推送到最终处置，经过这些环节（**顺序即依赖**）：

```
平台事件
   │
   ▼
adapters/qq_official.py      把平台事件体翻译成 MessageEnvelope
   │
   ▼
core/validator.py            零信任校验：字段类型/长度/字符集/群标识合法性
   │                         ⚠️ 不过关的直接丢，且**留下原因**
   ▼
core/dispatch.py             责任链：这条消息该走哪条通道？
   │                         （命令 / 审核 / 忽略 / 自检…）
   ├── 是命令 → features/*commands* → 回执
   └── 是普通消息
        ▼
   core/pipeline.py          薄编排层：跑阶段
        │
        ▼
   ┌── 阶段流水线（顺序固定）───────────────────────────────┐
   │ collect          把消息榨成可判定文本（含引用/转发/图片） │
   │ wordlist         词表命中（产出 wl_hits，不判违规）       │
   │ image_hash       图片 pHash 黑名单                       │
   │ image_dedup      重复图片只审一次                        │
   │ vision_prepare   视觉送审前的准备（格式归一/预算）        │
   │ context          采集该用户近期发言（供上下文审核）       │
   │ raw_archive      原始消息落盘（平台原始结构 + 送审全文）   │
   │ truncation       截断标记（**有截断必须有信号**）          │
   │ judge            调用规则：regex / llm / 词表 / 图片哈希 │
   │ context_targets  从模型指认里挑出要连带撤回的历史         │
   │ decide           把多条规则结论汇总成一个决定             │
   │ act              执行动作：撤回/警告/禁言/邮件            │
   │ review_trace     写"这条消息去哪了"的留痕                 │
   │ record           写违规记录与计数                        │
   │ dedup_write      去重缓存的写入                          │
   └────────────────────────────────────────────────────────┘
```

**规则集**（`judge` 阶段调用）：`regex`、`llm`、`wordlist`、`image_blacklist`
（后两条由功能层注册 —— 见 `features/wordlist_feature.py` / `features/image_feature.py`；
早期版本里的 `keyword` 与 `sensitive` 两条通道**已删**（`core/rules/` 下已无 `keyword.py`；
词表已收敛成单一规则，见 `core/rule_names.py`）。

**上下文对象**：阶段之间**只通过** `core/context.py` 的 `ReviewContext` 传递数据 ——
这是"阶段可插拔"的前提（否则每个阶段都要认识彼此的私有字段）。

---

## 4. 核心不变量

改代码时如果这些被破坏，就是设计错误（不是"风格问题"）：

| # | 不变量 | 在哪实现 | 破坏了会怎样 |
| :-: | :--- | :--- | :--- |
| 1 | 平台数据**只经 validator 进领域** | `core/validator.py` | 不可信数据直达决策 ⇒ 误判/注入 |
| 2 | `core/` 业务模块不 import astrbot；`core/log.py` 是唯一登记的 logger 入口 | `_phash_lab/static_check.py` K 项及明确白名单 | 框架依赖扩散到业务代码 |
| 3 | 阶段之间**只经 ReviewContext** | `core/context.py` | 阶段耦合，无法插拔 |
| 4 | 模型/邮件**不得抛异常**出端口 | `infra/llm.py`、`infra/notifier.py` | 一次网络抖动打断审核 |
| 5 | **外层超时 ≥ 内层超时** | `core/stage_budgets.py` | 内层还没跑完就被外层掐断 ⇒ 永远失败 |
| 6 | 失败**必须带原因**（含服务端原话） | `infra/llm_reasons.py`、`smtp_diag.py` | 用户无从下手（已是历史缺陷） |
| 7 | **非幂等操作**结果不确定时必须说"不确定" | `smtp_diag.interrupt_detail` | 用户重发 ⇒ 重复投递 |
| 8 | 配置改动**要么立即生效，要么明确说要重启** | `features/*_feature.py` 的 `_refresh()` | "配了没生效"（头号历史缺陷） |
| 9 | 每个配置键**必须**有主题归属 | `features/settings_schema.py` + 契约测试 | 设置页藏了东西 |
| 10 | 领域动作**先撤回**再其它 | `core/decision.py`、`core/actions/` | "警告发出去了、违规消息还挂着" |

---

## 5. 逐层讲解

### `core/` —— 领域层

按职责分成四组：

| 组 | 模块 | 职责 |
| :--- | :--- | :--- |
| **入口** | `validator.py` | 零信任校验，所有不可信数据的唯一入口 |
| | `dispatch.py` / `dispatch_types.py` | 责任链：决定这条消息走哪条通道 |
| **流程** | `pipeline.py` | 薄编排（只负责"按顺序跑阶段"，不含业务） |
| | `stages.py` | 阶段协议与执行器 |
| | `stages_builtin.py` / `stages_context.py` | 内置阶段实现 |
| | `stage_budgets.py` | **超时预算的唯一推导处**（外层≥内层只在这里实现一次） |
| **判定** | `rules/` | 各条规则（regex / llm / 图片哈希 / 词表） |
| | `decision.py` | 把多规则结论汇总成一个可执行决定 |
| | `policy.py` / `policy_global.py` | 把配置翻译成"本群此刻生效的策略" |
| | `collect*.py` | 把消息**榨成可判定文本**（引用/转发/提及/图片） |
| **动作** | `actions/` | 撤回 / 连带撤回 / 警告 / 禁言 / 邮件 |
| **支撑** | `models.py` | 领域模型（纯数据结构） |
| | `ports.py` | 对外部世界的**抽象接口**（端口） |
| | `keys.py` | 配置键唯一出处 |
| | `trace*.py` | "这条消息去哪了"的留痕 |

**最该先读的三个文件**：

1. `core/models.py` —— 数据长什么样（`MessageEnvelope` / `ReviewContext` / `ActionResult`）；
2. `core/ports.py` —— 外部世界的能力边界（端口契约）；
3. `core/pipeline.py` —— 主流程，读完就知道全局。

### `infra/` —— 基础设施

| 组 | 模块 | 说明 |
| :--- | :--- | :--- |
| **存储** | `storage.py` + `storage_*.py` | SQLite；按**表**拆文件（`raw_messages` / `group_policies` / `group_members` / `image_blacklist` / `word_lists` / `plugin_settings` / `group_bindings` / `group_meta`） |
| **模型** | `llm.py` | 薄封装，包住 AstrBot provider |
| | `llm_reasons.py` | **失败归因**（限流/内容过滤/超时/空回复） |
| | `llm_chain.py` | **并发分担 + 失败兜底**两层调度 |
| | `model_pool*.py` | 并发池（按**额度组**限在途） |
| | `model_breaker.py` | 熔断（连续失败 → 暂时弃用 → 到期自动恢复） |
| | `llm_notice.py` | 模型告警邮件**正文构造** |
| **通知** | `notifier.py` | SMTP 发送 |
| | `smtp_diag.py` | SMTP **失败归因与措辞**（纯函数） |
| **素材** | `media.py` / `media_local.py` | 图片/语音获取（多候选回退） |
| | `perceptual.py` | pHash（判断"是不是同一张图"） |
| **去重** | `dedup.py` / `event_dedup.py` | 复读去重 / **平台重复推送**去重 |
| **群** | `grouppolicy.py` / `groupfields.py` / `groupfield_parsers.py` / `grouptemplate.py` / `grouppurge.py` / `groupref.py` | 分群配置的字段规格、解析、模板、清理、身份纪律 |
| **成员** | `member_registry.py` | 群成员名录（内存聚合 + 批量刷盘） |

### `features/` —— 装配与面板后端

`features/` 里有两类东西，**别混**：

| 类型 | 命名 | 职责 |
| :--- | :--- | :--- |
| **功能装配** | `*_feature.py` | 声明 `FeatureSpec`（提供哪些服务、注册哪些阶段/规则/命令），由 `main.py` 装配 |
| **面板后端** | `webui_*.py` | 路由 handler（29 条）+ 纯数据构造（`*_view.py`） |
| **命令** | `*_commands.py` | 群内命令实现 |
| **其他服务** | `settings_*.py`、`judge_alert.py`、`startup_checks.py`… | 配置系统、告警收件人、启动自检 |

**面板接线的固定做法**（照抄即可）：

```
handler  →  features/webui_<名>_routes.py::build_<名>_handlers(services)
纯数据    →  features/webui_<名>_view.py
排版      →  另拆一支（可脱离存储单测）
注册      →  features/webui_feature.py（⚠️ 该文件贴近 400 行预算，新东西必须拆出去）
```

### `adapters/` —— 平台适配

| 模块 | 职责 |
| :--- | :--- |
| `qq_official.py` | QQ 官方 API 的读写：发消息（主动/被动/引用）、撤回、禁言、群资料；**错误码 → 结构化结果码**的映射 |
| `qq_content.py` / `qq_role.py` | 事件体解析（内容元素 / 角色） |

**两个易错点**（都有注释）：

* 发消息有**两个不同的 ID**：`message_reference`（决定**显示成引用**）与
  `msg_id`（决定**算不算被动回复**）。填错格子不会有任何报错，只是"看起来没引用"。
* `_report_outbound()` 是**唯一**把"我刚发了一条消息"告诉宿主的地方 ——
  它丢了会导致"机器人自己发的消息撤不了"，而且**不报错**（详见第 12 节）。

### `pages/console/` —— 面板前端

单页应用，**无框架**。两条硬约束：

| 约束 | 原因 |
| :--- | :--- |
| **禁用 `confirm()` / `alert()`** | 沙箱是 `allow-scripts allow-forms allow-downloads`，**缺 `allow-modals`** ⇒ `confirm()` 恒返回 false。二次确认用**按钮两步法**（`armed()`） |
| 下载用 Blob + `<a download>` | 沙箱允许 downloads |

⚠️ **JS 顶层同名函数 = 后定义者赢**（静默覆盖）。静态检查有专门的检查项。

---

## 6. 模型链路详解（最容易出问题的一条）

### 调用栈

```
core/rules/llm.py
  │  选模型：pick_provider()（带图→审图模型；否则→判定模型）
  │  取降级链：fallbacks_of()
  ▼
infra/llm_chain.ChainLlm.chat_ex()
  │  ① 并发池（judge_parallel_enabled 时）：pick() 选有空槽的候选 + acquire()
  │  ② 失败兜底：按顺序换下一个
  │  ③ 熔断：跳过硬弃用的模型
  ▼
infra/llm.AstrBotLlm.chat_ex()
  │  取 provider（**每次现取，不缓存**）
  │  调用 + 超时控制 + **失败重试一次**（超时/限流/内容过滤**不重试**）
  │  失败归因 → infra/llm_reasons.py
  ▼
AstrBot provider（adapters 之外，由框架提供）
```

### 归因决定一切

`infra/llm_reasons.py` 把失败分成几类，**每一类的下一步完全不同**：

| 原因 | 判据 | 会不会计入熔断 | 要不要重试 | 用户该做什么 |
| :--- | :--- | :-: | :-: | :--- |
| `rate_limited` | 异常含 `429` / `1302` / 「速率限制」 | ✅ | ❌ **不重试** | 配并发额度、加 key |
| `content_filter` | 含 `400` / `1301` / `contentFilter` | ❌（**模型是好的**，是提示词被拒） | ❌ **不重试** | 改提示词或换模型 |
| `timeout` | 超时 | ✅ | ❌（交给降级链） | 关思考模式 / 调大超时 |
| `error` | 其它异常 | ✅ | ✅ 一次 | 看平台原话 |
| `empty` | 调用成功但无内容 | ✅ | ✅ 一次 | — |
| `busy` | **并发池没有空位** | ❌ **不计失败** | — | 配更多额度/加模型 |

> ⚠️ **`busy` 绝不能被算成失败**：否则"它现在很忙"会把健康的免费模型**熔断掉**。

### 并发池的两条记账纪律（血泪）

`infra/model_pool.py` 的 `acquire` / `release` 是**成对记账**，而它们之间**配置可能已经变了**：

| 纪律 | 错误写法 | 后果 |
| :--- | :--- | :--- |
| **释放按"谁持有"找组，不按"当前映射"** | `release()` 用当前 `_group_of` 找组 | 改额度组后，**旧组的在途永久残留** |
| **释放不得按"当前是否开关"短路** | `if not self._enabled: return` | 开关切换期间完成的请求**永久漏槽** |

两者都**不报错**，表现是"跑一阵之后永远 busy、免费模型再也用不了"。
不变量：**`in_flight == sum(holders)`**。

### 熔断

`infra/model_breaker.py`：连续 N 次失败（默认 3）→ 弃用 cooldown 秒（默认 300）→ 到期自动恢复。
* 「模型判定内容违规」**不算失败**（那是成功的调用）；
* 冷却中的模型**跳过且不记账**（否则它永远出不来）。

---

## 7. 邮件链路详解

```
调用方（违规告警 / 模型告警）
   ▼
features/judge_alert.resolve_recipients()   模型告警的**收件人四层回落**
   │  ① judge_alert_email_to  ② 全局 notify_email_to
   │  ③ 各群收件人并集（**默认不用**，需显式开关）
   │  ④ 都空 ⇒ 启动自检报警 + 面板横幅
   ▼
infra/notifier.SmtpNotifier.send_mail()
   │  force=True 旁路"违规邮件总开关"（模型告警有自己的开关）
   │  附件总量兜底
   ▼
_send_sync() → smtplib
   │  socket 超时**来自配置**（不是写死的）
   │  QUIT 用独立短超时、失败不影响结果
   │  TimeoutError / SMTPServerDisconnected → SmtpSendInterrupted(phase, how)
   ▼
infra/smtp_diag.interrupt_detail() / failure_reason()
      按"信有没有可能已发出"分档措辞；失败带状态码 + 平台原话 + 下一步
```

### 三个必须记住的点

1. **`sendmail()` 返回时信已确定收下**（等的是 DATA 之后的 `250`）。
   所以发信阶段超时时，结果**不确定** —— 措辞必须说"可能已经发出"，不能报"失败"。
2. **`socket.timeout` 与 `asyncio.TimeoutError` 是同一个类**（Python 3.11+），
   所以内层超时会被外层 `except asyncio.TimeoutError` 接走 ⇒
   必须用**不继承 `TimeoutError`** 的自定义异常来区分。
3. **`smtplib.sendmail` 把 `OSError` 转成 `SMTPServerDisconnected`** ——
   而 `socket.timeout` 是 `OSError` 的子类 ⇒ 「超时」到了外面**长得像「掉线」**。

---

## 8. 配置系统：三层与校验链

```
features/settings_schema.json  ← Web 管理面板内部字段、范围与默认值声明
_conf_schema.json              ← AstrBot 原生配置 schema（空对象）
infra/groupfields.py           ← 哪些字段可以**按群**覆盖（FIELD_SPECS + FIELD_KINDS）
infra/groupfield_parsers.py    ← 取值解析（非法值**抛可读错误**，不静默丢弃）
features/settings_schema.py    ← 主题分组（每个键都必须能归到某个主题）
features/settings_titles.py    ← 中文标题（面板列表按单行展示）
features/settings_validate.py  ← 面板保存时的校验（含跨项校验）
```

**三层优先级（2026-11-03 更正）**：

* **插件级运行参数**：全局设置——只覆盖 SMTP / 限流 / 存储 / 平台调用等非群字段；
* **群级字段默认层**：新群默认模板 → `EffectivePolicy()` 内置默认；
* **某群覆盖**：群配置显式值，保存后立即生效。

⚠️ 群级字段（`_GROUP_SCOPED`，含判定提示词/模型/收件人/处置/禁言/上下文字段）**不读全局值**；
旧全局同名项已从设置页隐藏。全局设置不是它们的兜底层，别再按“全局 → 模板 → 群覆盖”理解。

**热更新**：
* 有些配置**改完立即生效**（各 feature 的 `_refresh()` 在每次使用前刷新）；
* 有些**必须重启**（构造期就捕获成字段的，如去重容量、TTL）——
  面板会明确标注哪些要重启。

⚠️ **加新配置键要同步的地方**（漏一处就会"配了不生效"或"设置页藏了东西"）：

```
core/keys.py  +  features/settings_schema.json  +  features/settings_titles.py
+  features/settings_meta.py（若需特殊渲染）+  对应的 *_feature.py 键清单
+  features/settings_schema.py 的主题归属（有契约测试守着）
```

⚠️ **改默认值 ≠ 改已部署实例的值**：设置库里存着旧值就永远赢。
"默认值即安全值"的设计，**升级路径必须单独走一遍**。

---

## 9. 存储模型

单库 `n_guard.db`（SQLite）。v0.69.0 起位置在 AstrBot 插件数据目录
`data/plugin_data/astrbot_plugin_n_guard/n_guard.db`（首次启动会把旧插件目录
`data/` 里的运行文件**复制**过来，旧文件保留；见 `infra/data_location.py`）。

| 表 | 存什么 | 关键点 |
| :--- | :--- | :--- |
| `plugin_settings` | 面板设置（键值 + `updated_at`） | 面板保存的全局运行设置，启动时仅从这里载入 |
| `group_policies` | 分群覆盖（EAV：`group_ref` + `field` + `value`） | 每群一份配置的落地 |
| `raw_messages` | **原始消息留痕** | 平台原始结构 + 未截断送审全文；`ts`（我们记录的时刻）与 `message_ts`（消息发生的时刻）**刻意分开存** |
| `violations` | 违规记录与计数 | 递增禁言的依据 |
| `image_blacklist` | 图片哈希黑名单 | pHash |
| `word_lists` | 词表（黑名单 / 敏感词） | — |
| `group_members` | 群成员名录 | **只记"见过的"**（发过言的人） |
| `group_bindings` | 群绑定 | 把不透明 openid 与"人类认得出的群"对应 |
| `group_meta` | 群资料缓存 | 平台接口可能未开通，如实标注 |
| `kv` | 内部版本戳等 | 升级迁移用 |

**两条时间字段的用法**（容易搞错）：用户说"按时间翻看"= 对着**群聊时间线**找 ⇒ 筛
`message_ts`，缺失时回落到 `ts`（否则这些记录在任何时间窗都被筛掉 = 丢数据）。

---

## 10. 扩展点：怎么加东西

三级扩展点（改动成本递增）：

| 级别 | 加什么 | 改哪里 |
| :-: | :--- | :--- |
| **L1** | 一条**词表/关键词** | 面板加，**不用改代码** |
| **L2** | 一条**规则** | 新建 `core/rules/xxx.py`（实现规则协议）→ 在 feature 里注册 |
| **L3** | 一个**阶段 / 动作 / 端口能力** | 实现协议 → `features/*_feature.py` 声明 → `main.py` 装配 |

### 加一条规则（照抄现有规则的结构）

```python
# core/rules/my_rule.py
class MyRule:
    name = "my_rule"          # 会出现在日志的 规则=… 里
    async def check(self, ctx) -> RuleResult:
        ...                   # 只读 ctx，不产生副作用
```

然后在对应的 `features/*_feature.py` 里注册进规则集。

### 加一条群内命令

```python
# features/my_commands.py
class MyCommand:
    name = "群守卫xxx"
    admin_only = True
    help = "用法：…"          # ⚠️ help 会被命令目录**取单行**展示
    async def run(self, ctx) -> str: ...
```

注册后会自动出现在「群内命令」页（数据来自命令注册表，不会漂移）。

### 加一个面板页

按第 5 节的"面板接线固定做法"四步走，并注意 `webui_feature.py` 的行数预算。

---

## 11. 测试与证伪体系

这个项目的验证分三类，**职责不同**：

| 类型 | 位置 | 做什么 |
| :--- | :--- | :--- |
| **e2e** | `_raw_archive_*/e2e_*.py` | 端到端行为验证（用**假端口/假替身**，不碰生产） |
| **falsify** | `_raw_archive_*/falsify_*.py` | **反向证伪**：把缺陷注回去，测试**必须变红** |
| **verify** | `_raw_archive_*/verify_*.py` | **真机/真实数据**验证（要连平台或读生产库副本；**需谨慎**） |

### 反向证伪（falsify）的价值

> 一个**从不失败**的测试与没有测试等价。

做法：把代码里每条关键判断**逐个注入缺陷**，跑测试，要求**变红**。
* 「注入后仍绿」必须查清原因 —— 要么我漏测了（补断言），要么是**纵深防御**（加注释说明）；
* 它同时也会**暴露测试自己的盲点**（历史上有两次"仍绿"最后查出来是断言写得太弱）。

### ⚠️ 证伪脚本的安全网（`falsify_guard.py`）

证伪脚本会**临时改工作区源码**，这已经出过两次事故（注入残留在源码里，
**且不报错**，只是某个功能静默失效）。所以：

```
启动先自检（assert_clean）：锚点必须在（LF/CRLF 两种形态都试）
                          锚点不在但注入形态在 ⇒ 判定"上一轮没还原"，**拒绝运行**
接管 SIGINT/SIGTERM/SIGHUP + atexit：**被掐掉也先还原**
还原后再验一遍
```

**跑证伪脚本的纪律**：
* **单独跑、输出写文件** —— 不要接管道（`| tail` 关闭时 SIGTERM ⇒ `finally` 不执行 ⇒ 残留）；
* 不要和长命令串在一起跑（整条超时同样会被 SIGTERM）。

### 发版前自检

发版前必须跑两项：

1. **锚点自检**：所有证伪脚本的锚点都在、无注入残留（117 个注入点）；
2. **全量检查** `_phash_lab/run_all_checks.py`：静态检查 + 契约 + 全部 e2e + 全树导入冒烟。

---

## 12. 这个项目踩过的坑（改代码前必看）

按"最容易再犯"排序：

| # | 坑 | 教训 |
| :-: | :--- | :--- |
| 1 | **只记异常类型名**（`BadRequestError` / `SMTPAuthenticationError`） | 接外部服务的调用，异常**必须带服务端原话与状态码**。修一处时要**全文搜同类写法**（同一个缺陷在旁边又躺了一次） |
| 2 | **改默认值对已部署实例不生效** | 设置库里的旧值永远赢。改默认值 ≠ 关掉 |
| 3 | **配置看着生效、实际没有**（如 socket 超时写死） | 配置项**必须**有断言证明它真的被读到、真的传到最底层 |
| 4 | **白名单字符集挡真值**（已犯 3 次：openid / message_id / 模型 id） | 用户要从别处复制过来的值，用**黑名单 + 金标准样本**，不要用白名单 |
| 5 | **`assert` 绑字符串存在性而非结构** | 「关键词出现」挡不住「条件被写死/短路」。要绑**结构与顺序关系** |
| 6 | **测试替身比真实实现宽容** | 替身必须**照抄**真实实现的**方法名 + 签名 + 返回类型**；否则测的是替身不是产品 |
| 7 | **把缺陷当成预期行为写进断言** | 最坏的一种"绿"。翻正断言时要在注释里写清**它原来错在哪** |
| 8 | **成对记账（acquire/release）按"当前状态"释放** | 释放必须依据**"谁持有"**，且必须**幂等**（负计数会放行超额并发） |
| 9 | **收尾代码影响主结果 / 吃掉预算** | 关闭连接/发通知/写审计：成败不改主结果，且要有**自己的短上限** |
| 10 | **非幂等操作报"失败"而非"不确定"** | 用户会重发 ⇒ 重复投递。必须说"可能已经发出" |
| 11 | **JS 顶层同名函数后定义者赢** | 静默覆盖。静态检查有专项 |
| 12 | **在真实环境测试** | ⛔ **绝对禁止**：真实动作只许打测试目标；生产库只读；要写先问 |
| 13 | **同一脚本里"按名字抽取源码来跑"** | 必须先断言这个名字**唯一**，否则抽到死代码、测试假绿 |
| 14 | 模块级 `def` 插进类方法体 / 常量定义在使用之后 | 前者 `IndentationError`、后者 `NameError`。用 `Edit` 时**确认插入点的缩进与顺序** |

---

## 相关文档

| 文档 | 讲什么 |
| :--- | :--- |
| `docs/SYSTEM-ARCHITECTURE.md` | 系统架构（分层、装配、数据流、不变量） |
| `docs/USER-GUIDE.md` | 使用说明（面向使用者：怎么装怎么配怎么排查） |
| `docs/PLATFORM-CAPABILITY.md` | 平台能力与边界（一手调研 + 纠错记录） |
| `docs/JUDGE-PROMPT.md` | 判定提示词的设计说明 |
| `CHANGELOG.md` | 每个版本改了什么、**为什么**（是最好的一手案例库） |
