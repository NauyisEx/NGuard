# N-Guard 架构设计 v1（评审稿）

> 本文保留早期架构设计背景，当前运行链路与模块状态参见 [系统架构说明](./SYSTEM-ARCHITECTURE.md)。  
> 目的：先把「消息怎么进来、怎么被分发、怎么被处理、功能怎么挂上去」这四件事定死，  
> 之后再逐个往上加功能时，**不需要改主干**。

---

## 0. 这份文档要解决什么

旧项目（`astrbot_plugin_n_security` v1.2.x）的失效模式不是"某个功能写错了"，  
而是**结构性的**：

| 症状      | 根因                                      |
| :------ | :-------------------------------------- |
| 越加越乱    | 每加一个功能都要改 `main.py`；主干从"装配"退化成"业务逻辑集散地" |
| 改 A 坏 B | 功能之间直接互相调用（通知层读处置层的内部状态、报告层读采集层的缓存）     |
| 配置改了没反应 | 配置键散落在各处字面量里，`advanced.xxx` 被按顶层读取      |
| 静默失效    | "跳过"路径没有统一的计数与告警出口，功能不工作时没人知道           |
| 测不动     | 业务逻辑与 AstrBot SDK 缠在一起，无法脱离框架运行         |

所以本文档的核心不是"支持哪些功能"，而是**四个契约**：  
单一入口契约、分发契约、阶段契约、扩展契约。

---

## 1. 设计目标与不变量

### 目标

1. **加功能不改主干**：新功能以"模块"形式挂载，主干（`main.py` + `core/`）不动。
2. **可升级**：配置、平台能力、扩展点都带版本与兼容策略。
3. **可测试**：领域层零框架依赖，单测不需要起机器人。
4. **失败隔离**：任一功能崩溃只影响自己，且必定留下可观测痕迹。

### 不变量（违反即视为设计错误）

- **I1 领域逻辑零平台依赖**：`core/` 除统一日志入口 `core/log.py` 按 AstrBot Cloud 审核要求导入 logger 外，不得 import AstrBot / botpy / 任何平台 SDK。
- **I2 输入校验**。原始入站消息通过 `Gate` 集中校验。各模块仍需检查依赖返回、持久化旧数据与调用参数的类型、范围、时序及失败状态。
- **I3 禁止静默 return**：任何"不处理 / 跳过 / 放过"的路径必须带原因计数。
- **I4 阶段之间不互相调用**：只通过不可变的 `ReviewContext` 传递数据。
- **I5 处置顺序是策略**：动作顺序由决策层裁定，不由动作自己决定。
- **I6 配置键单一定义**：所有键在 `core/keys.py` 定义一次，并有契约测试守住。

---

## 2. 分层总览

```
┌──────────────────────────────────────────────────────────────┐
│ L0 接入层 Ingress                                            │
│    平台适配器：AstrBot 事件 → NormalizedEvent（未校验）        │
├──────────────────────────────────────────────────────────────┤
│ L1 校验层 Gate                                               │
│    零信任校验 → MessageEnvelope（已校验） / 拒绝并计数         │
├──────────────────────────────────────────────────────────────┤
│ L2 分发层 Dispatch                                           │
│    分发链 → DispatchDecision(plan) → 选一条处理通道            │
│      ├─ IGNORE   → 计数结束                                   │
│      ├─ COMMAND  → CommandPipeline（群内命令）                 │
│      └─ REVIEW   → ReviewPipeline（内容审核）                  │
├──────────────────────────────────────────────────────────────┤
│ L3 策略层 Policy                                             │
│    EffectivePolicy = 群级字段默认层 + 分群覆盖（不可变快照）          │
├──────────────────────────────────────────────────────────────┤
│ L4 处理层 Stages                                             │
│    有序阶段：Collect → Judge → Decide → Act → Record          │
├──────────────────────────────────────────────────────────────┤
│ L5 能力层 Ports                                              │
│    PlatformPort / LlmPort / NotifierPort / StorePort / Clock  │
├──────────────────────────────────────────────────────────────┤
│ L6 扩展层 Registry                                           │
│    Feature / Stage / Rule / Action / Dispatcher / Command     │
└──────────────────────────────────────────────────────────────┘
```

依赖方向**严格单向向下**：L4 依赖 L3/L5，L3 依赖 L6，L6 依赖 L1 的数据类型；  
反向依赖一律禁止（用契约测试守住）。

---

## 3. 消息处理与分发机制（本文档的核心）

### 3.1 单一入口

`main.py` 只做三件事，**不含任何业务逻辑**：

```python
@filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
async def on_group_message(self, event): ...      # → 交给 Guard.handle_event
```

```python
class Guard:
    """唯一的业务入口。"""
    async def handle_event(self, event) -> None:
        raw = self._adapter.to_raw(event)      # L0：平台 → RawInbound
        outcome = await self._dispatcher.dispatch(raw)   # L1 + L2 + L3 + L4
        self._apply_side_effects(event, outcome)         # 唯一允许碰框架的地方
```

要点：**只有 `Guard` 一个入口**。旧项目有 6 个事件处理入口，  
每个入口各自做一半校验、各自决定要不要审核，这是混乱的直接来源。

### 3.2 校验层 Gate（零信任）

```python
def validate(raw: RawInbound) -> MessageEnvelope      # 失败抛 ValidationFailed
```

- 所有字段先校验后使用：类型、长度、编码、角色、时间戳；
- 剥离控制字符 / 不可见字符 / 孤立代理项；
- **失败即丢弃并计数**（`invalid:<field>`），不进入分发层。

### 3.3 分发层 Dispatch —— 责任链

分发层只回答一个问题：**这条消息该走哪条通道**。它不做任何审核判断。

```python
class DispatchPlan(str, Enum):
    IGNORE  = "ignore"    # 与本插件无关 → 计数结束
    COMMAND = "command"   # 群内命令 → CommandPipeline
    REVIEW  = "review"    # 内容审核 → ReviewPipeline
    OBSERVE = "observe"   # 只记录不处置（未绑定群 / 演练）

@dataclass(frozen=True)
class DispatchDecision:
    plan: DispatchPlan
    reason: str                    # 必填，用于计数与可观测性
    handler: str = ""              # COMMAND 时的具体命令名

class Dispatcher(Protocol):
    name: str
    priority: int
    def decide(self, env: MessageEnvelope, ctx: DispatchContext) -> DispatchDecision | None: ...
    # 返回 None = "我不表态，交给下一个"
```

内置分发链（**顺序即优先级，可注册新项**）：

| 顺序 | 分发器             | 回答的问题             | 命中后的 plan |
| :- | :-------------- | :---------------- | :-------- |
| 1  | `PlatformGate`  | 平台/事件类型是本插件关心的吗   | IGNORE    |
| 2  | `CommandGate`   | 是不是群内命令（最长优先匹配）   | COMMAND   |
| 3  | `ScopeGate`     | 本群是否在生效范围         | IGNORE    |
| 4  | `ExemptionGate` | 发送者是否豁免（用户/角色）    | IGNORE    |
| 5  | `CacheGate`     | 复读去重 / 图片哈希缓存是否命中 | IGNORE    |
| —  | 默认              | 以上都不表态            | REVIEW    |

**为什么用责任链而不是一堆 if**：  
每条分发规则是独立文件、独立测试、独立开关。  
加一条分发规则 = 加一个类 + 注册一行，主干一行不改。

### 3.4 处理层 Stage Pipeline

```python
class StageOutcome(str, Enum):
    CONTINUE      = "continue"
    SHORT_CIRCUIT = "short_circuit"    # 提前结束（例如已确定无需继续）

@dataclass(frozen=True)
class StageResult:
    outcome: StageOutcome
    context: ReviewContext             # 派生后的**新**上下文

class Stage(Protocol):
    name: str
    enabled_path: str | None           # 启用开关（None = 常开）
    async def run(self, ctx: ReviewContext) -> StageResult: ...
```

内置阶段（顺序即执行顺序）：

| 阶段             | 职责                       | 未来承载的功能                |
| :------------- | :----------------------- | :--------------------- |
| `CollectStage` | 把消息补全成"可判定的完整材料"         | 图片/语音/链接/卡片/合并转发/上下文历史 |
| `JudgeStage`   | 跑规则集合，产出 `RuleResult`    | 关键词、正则、链接、LLM 语义       |
| `DecideStage`  | 汇总结论 → `Decision`（含升级禁言） | 阈值、递增档位                |
| `ActStage`     | 按决策执行动作（顺序固定）            | 撤回、警告、禁言、通知、转发保真       |
| `RecordStage`  | 落盘 + 计数                  | 违规记录、统计                |

**关键设计**：阶段是**唯一**的功能挂载点。未来加"人工复审队列"，  
就是加一个 `ReviewQueueStage` 插在 Decide 与 Act 之间 —— 其它阶段一行不改。

### 3.5 上下文对象 ReviewContext

```python
@dataclass(frozen=True)
class ReviewContext:
    envelope: MessageEnvelope
    policy: EffectivePolicy
    now: float
    materials: MaterialSet = ...        # CollectStage 产出
    rule_results: tuple[RuleResult, ...] = ()
    decision: Decision | None = None
    action_results: tuple[ActionResult, ...] = ()
    diagnostics: tuple[str, ...] = ()

    def evolve(self, **changes) -> "ReviewContext": ...
```

- **不可变**，阶段用 `evolve()` 派生新对象 → 杜绝"阶段 A 悄悄改了阶段 B 依赖的数据"。
- 阶段之间**只通过它通信**，禁止直接互相调用（不变量 I4）。
- 它同时是**自检台的数据源**：面板可以直接展示每个阶段看到了什么、产出了什么。

### 3.6 策略层 Policy

```python
@dataclass(frozen=True)
class EffectivePolicy:
    """本群最终生效的策略快照。群级字段默认层（模板/内置默认）+ 分群覆盖的结果。

⚠️ 按群字段从 `_GROUP_SCOPED` 起不读全局设置；全局页不展示、也不给已配置群兜底。
"""
    enabled: bool
    dry_run: bool
    actions: tuple[ActionKind, ...]
    min_severity: int
    keyword_list: tuple[str, ...]
    link_blacklist: tuple[str, ...]
    ...

class PolicyResolver:
    def resolve(self, env: MessageEnvelope, settings: Settings) -> EffectivePolicy: ...
```

要点：

- **阶段只读 `EffectivePolicy`，不直接读 `Settings`**。分群覆盖、三态、叠加规则  
  只在 `PolicyResolver` 一处实现 —— 加一个策略字段不需要改任何阶段。
- 旧项目把"分群覆盖语义"散落在 50 个字段上（三态 int、叠加、完全替代、数值 0 沿用…），  
  这正是"改 A 坏 B"的温床。

#### 3.6.1 模型自动降级链（v0.44.0）

判定模型是可配的**有序候选链**（`judge_fallback_providers`）。  
调度逻辑放在 **`infra/` 的装饰器**里，而不是判定层：

```text
core/rules/llm.py  ──llm.chat(provider_id=A, fallbacks=(B,C))──▶  core.ports.LlmPort
                                                                        ▲
                                        ┌───────────────────────────────┘
                       infra/llm_chain.ChainLlm（按序尝试 + 熔断 + 通知）
                                        │
                                        └──▶ infra/llm.AstrBotLlm（真的调 AstrBot provider）
```

三条边界（改这块之前先读）：

1. **判定层不知道链的存在**。它只认 `LlmPort` 契约，多传一个 `fallbacks` 参数而已；  
   没装配链时这个参数被 `AstrBotLlm` **安全忽略** ⇒ 行为与改造前逐字相同。  
   ⇒ 降级不会渗进提示词构造、输出解析、缓存判定任何一处。
2. **`infra/llm.FAILURE_REASONS` 是唯一的"算不算失败"判据**。  
   ⚠️ **判定违规不在其中**（那是成功的调用）。
3. **带图走专用审图模型时不降级**（链里是文本模型）——  
   `core/rules/llm_compose.fallbacks_of` 负责这个裁剪，理由写在那个函数的文档里。

熔断器（`infra/model_breaker.py`）**只有状态、无 IO**，clock 可注入 ⇒ 可脱离网络单测；  
通知由 `ChainLlm` 按事件触发（`create_task`，不阻塞审核热路径）。

---

## 4. 扩展点：三级，按改动成本递增

**加功能时先问"最小改动落在哪一级"，能低不高。**

| 级别 | 扩展点                 | 适用                         | 改动成本            |
| :- | :------------------ | :------------------------- | :-------------- |
| L1 | **Rule**（规则）        | 新的判定手段（如"敏感图片指纹库"）         | 加 1 文件 + 注册 1 行 |
| L2 | **Action**（动作）      | 新的处置手段（如"发到人工复审群"）         | 加 1 文件 + 注册 1 行 |
| L2 | **Dispatcher**（分发器） | 新的分发条件（如"夜间免审"）            | 加 1 文件 + 注册 1 行 |
| L3 | **Stage**（阶段）       | 新的处理环节（如"人工复审队列"）          | 加 1 文件 + 插桩 1 行 |
| L4 | **Feature**（功能模块）   | 需要独立后台任务/独立存储的大功能（报告、离线告警） | 加 1 目录 + 注册 1 行 |

统一的功能模块契约：

```python
@dataclass(frozen=True)
class FeatureSpec:
    name: str
    config_keys: tuple[str, ...] = ()       # 本功能消费的配置键（契约测试核对）
    rules: tuple[Rule, ...] = ()
    actions: tuple[Action, ...] = ()
    dispatchers: tuple[Dispatcher, ...] = ()
    stages: tuple[Stage, ...] = ()
    commands: tuple[Command, ...] = ()
    setup: Callable[[FeatureContext], None] | None = None   # 启动后台任务等

class FeatureRegistry:
    def register(self, spec: FeatureSpec) -> None: ...
    def build(self) -> Assembled: ...        # 产出各注册表 + 启动自检报告
```

`main.py` 只做一件事：`Assembled = FeatureRegistry().register_all(BUILTIN_FEATURES).build()`。

---

## 5. 旧插件全部功能 → 新架构归属（28 项，逐条对应）

这一节是为了证明：**新地基能装下旧插件的全部功能，且不需要改主干**。

| #  | 旧功能                  | 新架构归属                                | 落点                                           |
| :- | :------------------- | :----------------------------------- | :------------------------------------------- |
| 1  | 文本审查（关键词 + 语义双通道）    | JudgeStage / Rule                    | `KeywordRule` + `LlmRule`                    |
| 2  | 图片审查（视觉 + OCR + 归一化） | CollectStage + Rule（**需先在主干补多模态端口**） | `VisionPort` + `ImageCollect` + `VisionRule` |

> ⚠️ **独立评审修正（2026-10-02）**：本表原写"落在 CollectStage + Rule，不改主干"，  
> 与代码不符。经核查 `core/ports.py` 的 `LlmPort.chat()` **只接受文本**，  
> `infra/llm.py` 也只调用 `text_chat` —— **全库没有图片输入通道**。  
> 因此图片语义审查必须先给主干补一个多模态入口（或新增 `VisionPort`），  
> 这属于"先补扩展点"的正常成本，不是往主干塞业务逻辑。  
> 已落地的**图片哈希黑名单**（S9a）不在此列 —— 它只取字节算哈希，纯文本链即可承载。

> ✅ **后续修正（2026-10-05）**：上面那段"全库没有图片输入通道"**已经过时**。  
> 经核对本机 AstrBot 源码，`Provider.text_chat` **原生支持 `image_urls`** ——  
> 于是**不需要新增 `VisionPort`**：`LlmPort.chat()` 加了 `image_urls` 参数，  
> `AstrBotLlm` 直接把它透传下去，图片语义审查已落地（含归一化 / 预算 / 缺失披露，  
> 以及"带图时换用专用审图模型"）。保留旧段落是因为它记录了**当时的判断依据**；  
> 读的人请看这条。  
> | 3 | 语音审查（STT / 腾讯云 AMS） | CollectStage + Rule | `VoiceCollect` + `VoiceRule` |  
> | 4 | 链接审查（黑白名单 + 裸域名） | Rule | `LinkRule`（已实现） |  
> | 5 | 卡片 / 文件名审查 | CollectStage + Rule | `CardCollect` + 文本并入 |  
> | 6 | 合并转发与嵌套解析 | CollectStage | `ForwardCollect`（限深限条） |  
> | 7 | 撤回（撤回前先转发保真） | Action | `ForwardAction` → `RecallAction`（顺序保证） |  
> | 8 | 连带撤回 | Action | `RecallContextAction` |  
> | 9 | 禁言 / 踢人（能力门控 + 递增） | Action | `MuteAction` / `KickAction` |  
> | 10 | 群内提醒 | Action | `WarnAction`（已实现） |  
> | 11 | 管理员通知（私聊 + 邮件） | Action + Port | `NotifyAction`（已实现）+ `NotifierPort` |  
> | 12 | 聚合报告 | Feature | `ReportFeature`（自带后台任务与存储） |  
> | 13 | 提示词注入防护 L1–L7 | Rule 内部协议 | `LlmRule` 的 `build_judge_prompt` / `normalize_verdict` |  
> | 14 | 上下文取用 + 违规段落模式 | CollectStage | `ContextCollect`（读历史，写回 ctx） |  
> | 15 | 复读去重 | Dispatcher | `CacheGate` |  
> | 16 | 图片哈希缓存与黑名单 | Dispatcher + Store | `CacheGate` + `StorePort` |  
> | 17 | 演练模式 | Policy（横切） | `EffectivePolicy.dry_run`，各动作自检 |  
> | 18 | QQ 风控限频 | Infra + Port | `SlidingWindowLimiter` 注入 `PlatformPort` 实现 |  
> | 19 | 离线告警 | Feature | `HealthFeature`（旁路心跳） |  
> | 20 | API 故障告警 | Infra | `FaultAlerter`（计数 + 冷却去重） |  
> | 21 | 统一收件人订阅表 | Notify 模块内部 | `RecipientResolver` |  
> | 23 | 多档案感知 | Infra | `SettingsLoader` |  
> | 24 | 能力门控与降级 | Port | `PlatformPort.supports()` fail-closed |  
> | 25 | 群内命令 | Dispatcher → CommandPipeline | `CommandGate` + `CommandRegistry` |  
> | 26 | Web 管理面板 | 独立层 | `WebApi`（只读装配，不改主干） |  
> | 27 | 自检台 | WebApi + Pipeline | `ReviewPipeline.selftest` |  
> | 28 | 诊断与落盘数据查看 | WebApi | 读 `StorePort` + 计数快照 |


> 上表记录早期功能的架构归属，当前实现以 `SYSTEM-ARCHITECTURE.md` 为准。

---

## 6. 升级友好性设计

| 机制        | 做法                                                                                       |
| :-------- | :--------------------------------------------------------------------------------------- |
| **配置升级**  | SQLite 建表/补列与已落地的默认值迁移保留版本戳；运行设置由 Web 管理面板保存到 `plugin_settings`，启动按库载入 |
| **配置契约**  | `core/keys.py` 是配置键唯一定义处；`_phash_lab/contract_check.py` 核对**若干关键键**与主题归类（⚠️ **不是**全量双向核对，见下方「现状说明」） |
| **能力升级**  | 平台能力矩阵单一数据源 + `supports()` fail-closed；新平台只加适配器                                          |
| **扩展点升级** | 三级扩展点均向后兼容；新增阶段插桩即可，不改既有阶段                                                               |
| **数据目录**  | 当前持久数据目标目录为 AstrBot `<data>/plugin_data/astrbot_plugin_n_guard/`（主库 `n_guard.db`）；`infra/data_location.py` 保留旧布局复制和 SQLite `quick_check` 保护。旧目录需保留至首次启动，复制失败或校验失败时回退。该保护仍服务存量数据和自定义 `N_GUARD_DATA_DIR` 场景，后续删除需先确认全部部署完成外置。 |
| **版本号**   | 三处同步（`metadata.yaml` / `main.py:PLUGIN_VERSION` / `core/__init__.py:__version__`），契约测试联查 |
| **灰度**    | 每个规则/动作/分发器/阶段都有独立启用开关，可单独关闭而不影响其它                                                       |

---

## 7. 防「越加越乱」的工程纪律

这几条是从旧项目的 120 条踩坑记录里提炼的，**写进契约测试**，不靠自觉：

1. **禁止静默**：任何"跳过/未审/放过"必须调用统一的 `note_skip(reason)`，带原因计数。
2. **禁止裸 except**：捕获后必须计数或告警，不允许 `except: pass`。
3. **禁止跨层 import**：`core/` 不得 import `adapters/`、`infra/`、`astrbot`（契约测试用 AST 扫描强制）。
4. **禁止配置键字面量**：代码里不得出现裸的配置键字符串，必须引用 `core/keys.py`。
5. **禁止假成功**：写操作成功响应必须带 `changed: true`；失败必须非 200 + 框架信封。

> ⚠️ **独立评审修正（2026-10-02，2026-10-18 再次更正）**：本节 8 条纪律里，**真正被机器
> 强制**的目前只有下面这些（逐条都能指出判据在哪个脚本里）：
> * **领域逻辑零平台依赖** —— `_phash_lab/static_check.py` 的 **K 项**（扫 `ast.walk`，
>   覆盖函数内惰性导入；AstrBot logger 的统一入口按原因登记且会打印；反证见 `_phash_lab/falsify_layer_imports.py`）；
> * **禁止裸 except** —— 同上的 cleaner 检查（`check_cleaners`）；
> * **阶段顺序 / 动作顺序 / 分发器优先级唯一性** —— `_phash_lab/` 下的契约脚本。
>
> ⚠️ **目前没有机器判据**（2026-10-18 实测，本文此前误称"已强制"）：
> * **主干行数预算** + `BUDGET_RAISES` / `KNOWN_DEBT` / `DEBT_MARKERS` 账本 ——
>   那支 `tests/test_no_debt_contract.py` **不存在**；
> * **配置键全量双向核对**（代码 ↔ `features/settings_schema.json`）—— 那支
>   `tests/test_schema_contract.py` **不存在**，`contract_check.py` 只核对若干关键键；
> * **禁止裸配置键字面量** —— 也没有判据。
> 这三项**已登记为债**（见本段），**在补上之前，本文不得再宣称它们已被强制**。
>
> 尤其「禁止假成功」**全库零实现**：`infra/storage.py` 的写路径没有 `changed` 语义，  
> 也没有任何测试断言"写成功必须真的改到了数据"。  
> 这条已登记为待补项 —— **在补上之前，本文不得再宣称它已被强制**。

1. **禁止假绿**：反向证伪必须断言"补丁确实改变了行为"；测试装置不保真即视为失败。
2. **禁止不可逆破坏**：破坏性操作需二次确认 + 输入 id；测试只碰临时目录。
3. **每次改动必过**：`pytest` 全绿 → `py_compile` → 敏感扫描 → 独立复核。
4. **地基不可侵蚀**（用户明确要求，2026-10-02）：任何新功能**都不允许**破坏可扩展地基。  
   主干 = `main.py` + `core/`，功能代码必须长在 `features/` 与 `infra/` 里。  
   这条原则**目前部分靠机器、部分靠自觉**（2026-10-18 更正）：
   - 跨层依赖：**有**判据（`static_check.py` K 项 + 反证脚本）；
   - 主干**行数预算**：⚠️ **无判据**（原 `tests/test_no_debt_contract.py` 不存在）。
     纪律仍在：超预算就拆模块，**不许抬预算**；预算与理由写在对应模块的文档串里；
   - `main.py` 不得 import 具体功能模块（只能 import `features` 包）；
   - `core/` 不得 import `features/`（依赖方向不可反转）。
5. **撞到"必须改主干"时，先补扩展点**（不是把逻辑塞进主干）。  
   这是本项目的核心纪律 —— 旧项目正是死在这一条上。

---

## 8. 与已实现代码的关系

在收到"先设计架构"的要求之前，已完成的**地基部分**（约 2100 行 + 321 个测试全绿）：

| 已实现                                       | 与本文档的关系                                                      |
| :---------------------------------------- | :----------------------------------------------------------- |
| `core/models.py` / `errors.py` / `log.py` | ✅ 直接沿用（数据类型与不变量一致）                                           |
| `core/ports.py`                           | ✅ 直接沿用（L5 能力层）                                               |
| `core/config.py`（`Settings`）              | ✅ 直接沿用（L3 的取值底座）                                             |
| `core/validator.py`                       | ✅ 直接沿用（L1 Gate）                                              |
| `core/keys.py`                            | ✅ 直接沿用（不变量 I6）                                               |
| `core/registry.py`                        | 🔧 扩展为 `FeatureRegistry` + 各注册表                              |
| `core/rules/*`、`core/actions/*`           | ✅ 直接沿用（扩展点 L1/L2 的首批实现）                                      |
| `core/decision.py`                        | ✅ 直接沿用（DecideStage 的内核）                                      |
| `core/pipeline.py`                        | 🔧 **需要重构**：拆成 `Gate` + `DispatchChain` + `StagePipeline` 三段 |

也就是说：**已写的地基不需要推倒，只需要把 `pipeline.py` 按新分层拆开**，  
并补上 `DispatchChain` / `Stage` / `EffectivePolicy` / `FeatureRegistry` 四个新契约。

### 8.1 v0.66.6 新增模块（行数按文件里的 `\n` 个数实测）

| 模块 | 行数 | 所在层 | 职责 |
| :--- | ---: | :--- | :--- |
| `core/wordlist_norm.py` | 430 | 领域（L3 工具） | 词表匹配的**归一档位**唯一出处：档位定义、严格/去噪/数字三种归一函数、各通道收词判据。`infra/wordlist.py` 只调用它，不另写一套 |
| `core/zh_variants.py` | 144 | 领域（数据表） | 繁 → 简的**内置常用表**（约 320 组一字对一字）+ 用户补充表的追加/覆盖加载 + 覆盖缺口统计。**不是**全量 OpenCC。v0.69.0 起补充表存在 DB（`user_assets.zh_variants`），面板「设置 → 高级文本 · 繁简补充表」可编辑、保存立即生效；旧 `data/zh_variants.txt` 只在首次启动时迁入 DB（文件保留但不再读取） |
| `infra/storage_stats.py` | 441 | 基础设施（存储适配） | 总览「今天」四张卡的一次性聚合查询（`overview_today`）。查询失败返回 `error` 而不抛，避免整页空白 |

三条通道的边界（为什么不是一条）：

1. **严格通道**永远跑，保留字母/数字，英文词条只走这里 —— 它是历史口径，
   不能被档位削弱；
2. **去噪通道**只收「去掉空格后全是汉字」的词条 —— `广告abc` 不会退化成 `广告`，
   否则会把正常提到「广告」的发言也判成命中；
3. **数字通道**只收「含数字或中文数字、且不含字母」的词条，中文数字折成阿拉伯数字。

档位只决定**额外通道开不开**（1 开去噪、2 再加繁简、3 再加数字），
所以调低档位**只会减少命中**。（v0.66.7 起档位**按表**取值：
`word_list_defs.match_level` 为 `-1` 时取 `advanced.wordlist_match_level` 这个默认值，
否则以该列为准 —— 这属于取值来源，没有改变上面"档位 → 通道开关"的映射。）
额外通道受「单条长度上限」与「扫描时间预算」两道闸门
约束，被闸住时**计数并告警**（`WordListMatcher.stats()` 的 `fuzzy_skipped_long` /
`fuzzy_budget_hits`），不静默变慢。

> 层依赖方向没有变：这两个 `core/` 模块不 import `infra/`；`infra/storage_stats.py`
> 只被存储层登记。跨层依赖的判据是 `_phash_lab/static_check.py` 的 **K 项**
> （扫 `ast.walk`，覆盖函数内惰性导入），有反证脚本 `falsify_layer_imports.py`。

---

## 9. 评审决议（2026-10-01 已确认）

| #  | 决策点   | 决议                                                 | 影响                                                                      |
| :- | :---- | :------------------------------------------------- | :---------------------------------------------------------------------- |
| 1  | 扩展点级别 | ✅ **三级**（Rule/Action/Dispatcher → Stage → Feature） | 大功能（报告、离线告警）做成独立 Feature 模块，主干永不变                                       |
| 2  | 分发层形式 | ✅ **责任链**（`DispatchChain` + 可注册 `Dispatcher`）      | 加分发规则 = 加 1 文件 + 注册 1 行                                                 |
| 3  | 上下文对象 | ✅ **不可变 + `evolve()`**                             | 阶段之间无隐式耦合；代价是多写一点代码                                                     |
| 4  | 分群策略  | ✅ **先留接口，不实现**                                     | `PolicyResolver` 与 `EffectivePolicy` 一次到位，分群覆盖后续填入，不返工                  |
| 5  | 已写地基  | ✅ **保留并拆分**                                        | 321 个测试资产不丢；`pipeline.py` 拆成 `Gate` + `DispatchChain` + `StagePipeline` |

### 据此确定的实施顺序

**第一阶段（地基，本次）**——目标：跑通一条最小链路，且四个契约全部就位。

1. `core/context.py` —— `ReviewContext`（不可变 + `evolve()`）
2. `core/policy.py` —— `EffectivePolicy` + `PolicyResolver`（仅全局，留分群接口）
3. `core/dispatch.py` —— `DispatchPlan` / `DispatchDecision` / `Dispatcher` / `DispatchChain`
   - 内置 5 个 Gate（平台 / 命令 / 范围 / 豁免 / 缓存）
4. `core/stages.py` —— `Stage` / `StageResult` / `StagePipeline`
   - 内置 5 个 Stage（采集 / 判定 / 决策 / 处置 / 记录），内核复用已实现的  
     `decision.decide`、`actions/*`、`rules/*`
5. `core/features.py` —— `FeatureSpec` / `FeatureRegistry` / `Assembled`
6. 重构 `core/pipeline.py` → 变成薄编排层（Gate → Dispatch → StagePipeline）
7. `main.py` + `adapters/qq_official.py` + `infra/*` —— 最小可运行闭环
8. `features/settings_schema.json` —— Web 管理面板的基础区与 `advanced` 高级设置
9. `_phash_lab/contract_check.py` —— 配置/主题/分群字段三处契约对齐（**部分键**）
10. `_phash_lab/static_check.py` —— 用 AST 扫描强制不变量  
    （禁止跨层 import（K 项）、禁止重复定义 / 未绑定名字、禁止 `except: pass`）

**后续阶段（逐个加功能，每次只动扩展点，不动主干）**

| 顺序 | 功能                 | 落点                                        |
| :- | :----------------- | :---------------------------------------- |
| 1  | 存储落盘（SQLite）+ 违规记录 | `infra/storage.py` + `StorePort`          |
| 2  | 邮件通知               | `infra/notifier.py` + `NotifierPort`      |
| 3  | Web 管理面板 + 自检台     | `webapi.py` + `pages/`                    |
| 4  | 上下文审核 / 复读去重       | `ContextCollect` Stage + `CacheGate`      |
| 5  | 图片 / 语音审查          | `ImageCollect` / `VoiceCollect` + 对应 Rule |
| 6  | 合并转发解析             | `ForwardCollect` Stage                    |
| 7  | 分群策略               | 填入 `PolicyResolver`（接口已就位）                |
| 8  | 聚合报告 / 离线告警        | `ReportFeature` / `HealthFeature`         |

> 关键：**第 4 步之后的每一步，都只新增文件 + 注册一行，主干零改动。**  
> 如果某一步发现必须改主干，说明扩展点设计有缺口，应当先补扩展点再继续。

---

## 10. 实施进度

### 第一阶段（地基）—— ✅ 已完成 2026-10-01

| #  | 交付物                                                         | 状态          |
| :- | :---------------------------------------------------------- | :---------- |
| 1  | `core/context.py` —— `ReviewContext`（不可变 + `evolve()`）      | ✅           |
| 2  | `core/policy.py` —— `EffectivePolicy` + `PolicyResolver` 接口 | ⚠️ **部分完成** |

> ⚠️ **独立评审修正（2026-10-02）**：`PolicyLayer` 协议**已定义但没有任何注入通道** ——  
> `FeatureContext` 没有 `add_policy_layer`，`Assembled` 没有 `policy_layers`，  
> `main.py` 构造 `GuardPipeline` 时也不传 resolver，于是运行时恒为零层。  
> 换句话说：**只有测试在用这个接口，生产路径根本走不到。**
>
> 这直接导致「分群独立策略」目前**无法只靠新增文件实现**（见 §5）。  
> 两个选择，必须选一个，不允许继续孤悬：
>
> - **补完**：加注入通道（`FeatureContext.add_policy_layer` → `Assembled.policy_layers`  
>   → 主干传给 `GuardPipeline`）；
> - **删掉**：等真要分群策略时再加。
>
> 补通道会撞到 `core/features.py` 的行数预算（当前 317/320，仅剩 3 行），  
> 因此顺序必须是：**先拆 `core/features.py`，再加通道** —— 不许抬这个文件的预算。  
> | 3 | `core/dispatch.py` —— `DispatchPlan` / `DispatchChain` + 6 个内置 Gate | ✅ |  
> | 4 | `core/stages.py` —— `Stage` / `StagePipeline` + 5 个内置阶段 | ✅ |  
> | 5 | `core/features.py` —— `FeatureSpec` / `FeatureRegistry` / `Assembled` | ✅ |  
> | 6 | `core/pipeline.py` 重构为薄编排层（Gate → Dispatch → StagePipeline） | ✅ |  
> | 7 | `main.py` + `adapters/qq_official.py` + `infra/*`（clock / storage / notifier / llm） | ✅ |  
> | 8 | `features/settings_schema.json` —— Web 面板内部设置 schema | ✅ |  
> | 9 | `_phash_lab/contract_check.py` —— 配置/主题/分群字段契约（**部分键**） | ✅ |  
> | 10 | `_phash_lab/static_check.py` —— AST 扫描强制不变量（含 2026-10-18 新增的**层依赖 K 项**） | ✅ |  
> | 11 | `core/commands.py` + `features/commands_feature.py` —— 命令通道（最小闭环） | ✅ |

**规模（历史快照，下面第 1–11 步的早期落地阶段；不是当前指标）**：
当时记录为 55 个 Python 文件 / 9658 行（其中测试 3600 行）；当前测试与脚本规模以
`repo/dev/TESTING-GUIDE.md` 为准（2026-12-07：75 个插件测试、282 个模块导入通过）。

**已落地的不变量检查**（违反即测试变红）：

- `core/` 不得 import astrbot / botpy / adapters / infra（AST 扫描）；
- `core/` 不得出现裸配置键字面量（调用点感知的 AST 扫描）；
- 不得出现 `except: pass`；不得出现 `print`；
- Web 设置的字段、范围与说明由 `features/settings_schema.json` 声明，AstrBot 的 `_conf_schema.json` 保持为空；
- `advanced` 必须保持扁平（面板对 object 的嵌套只支持一层）；
- 阶段顺序、动作顺序、分发器优先级唯一性均有断言。

**已知待验证项**（必须真机确认，不得凭推测当作已完成）：

- `botpy.http.Route` 的真实行为与 QQ 开放平台错误码映射 —— 已在  
  `QQOfficialPlatform` 中做成可注入的 `route_factory`，真机联调时替换即可；
- AstrBot `get_provider_by_id` / `text_chat` 的实际返回结构 ——  
  `infra/llm.py` 的 `_extract_text` 做了多形态兼容，真机需确认命中哪一支。

### 后续阶段（待开工）

按 §9 的顺序表推进：存储落盘 → 邮件通知 → 面板 → 上下文/去重 → 图片语音 →  
转发解析 → 分群策略 → 报告/告警。

**每一步的验收口径**：新增文件 + 注册一行，主干零改动；`pytest` 全绿；  
契约测试不变红。若某步必须改主干，先补扩展点。
