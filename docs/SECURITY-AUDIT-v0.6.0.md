> 【归档说明】这份报告是 v0.6.0 那一批新增攻击面的**独立安全审计**原文，
> 由 gstack-security-officer 出具，按当时的状态记录、**未做回溯修改**。
> 其中标为 F-01…F-09 的问题**已全部修复**（清单见 CHANGELOG.md 的 v0.6.0 条目）。
> 保留原文是为了留下「当时审出了什么」的证据，不要拿它当当前状态说明。

---

# N-Guard 新增攻击面 独立安全审计报告

- **审计对象**：`astrbot_plugin_n_guard`（AstrBot QQ 群审核插件 + Web 控制台）本批新增的 4 个攻击面
- **审计日期**：2026-10-02
- **审计姿态**：只读为主。**未修改任何产品代码**。验证脚本写在 `_audit_tmp/`（非产品代码，可删）
- **判定依据**：按项目既定安全纪律（零信任 / 禁止静默失效 / 禁止假成功 / 失败安全降级 / 受限姿态不是故障）
- **实测环境**：Python 3.13.14、Node v22.22.2；**本机未安装 pytest、未安装 astrbot**
  - 因此所有验证用**独立脚本**直调真实 handler / 真实 `SqliteStore` / 真实前端 `app.js`（假 DOM）
  - 无 astrbot 时 `json_ok/json_err` 返回 `(payload, status)` 元组，脚本按此解析

---

## 结论先行

| 级别 | 数量 | 编号 |
|---|---|---|
| 严重 | 0 | — |
| **高** | **1** | F-02 |
| 中等 | 4 | F-01, F-03, F-04, F-05 |
| 轻微/信息 | 4 | F-06, F-07, F-08, F-09 |
| 无问题（已实测取证） | 11 项 | 见「四、无问题项」 |

**最需要先处理的一条**：**F-02** —— 设置页允许保存 22 个「群级」配置键（含 `enforcement_mode`、`min_severity`、`actions`、`judge_system_prompt` 等），并如实回报「已保存 N 项，立即生效」，但在默认「每群一份配置」语义下**这些全局值对任何群都不生效**。按本项目「宁可多发一封邮件，也不要误撤回、误禁言」的取向，这是最危险的一类：运维把全局处置调成「只通知」、以为生效，实际各群仍按自身/默认策略**撤回、禁言**。

---

## 环境与范围

审计覆盖（新增面）：
1. 面板图片上传 —— `features/webui_image_actions.py` / `features/webui_actions.py` / `infra/storage_hashes.py`
2. 面板改配置 —— `features/webui_actions.py::settings_save` / `features/settings_schema.py` / `infra/storage_settings.py` / `core/config.py`
3. 平台调用 —— `features/webui_group_actions.py` / `features/groupmeta_feature.py` / `core/ports.py` / `adapters/qq_official.py`
4. 前端 XSS —— `pages/console/app.js` / `pages/console/index.html`

复现脚本（均真实可跑）：
| 脚本 | 覆盖 |
|---|---|
| `_audit_tmp/audit_images.py` | 面 1 |
| `_audit_tmp/audit_settings.py` | 面 2 |
| `_audit_tmp/audit_settings_followup.py` | 面 2 后续（跨作用域 / 落库值） |
| `_audit_tmp/audit_groupinfo.py` | 面 3 |
| `_audit_tmp/audit_xss.mjs` | 面 4 |

运行：`python _audit_tmp/audit_images.py`、…、`node _audit_tmp/audit_xss.mjs`（均从项目根运行）。

---

## 二、问题清单

### 【F-02】高 · 设置页保存 22 个群级键 = 假成功 + 静默不生效（可能造成非预期撤回/禁言）

**现象**
`settings/save` 接受并保存了 22 个同时属于全局 schema 与 `_GROUP_SCOPED` 的键（含 `enforcement_mode`、`min_severity`、`actions`、`judge_system_prompt`、`judge_provider_id`、`notify_email_to`、`recall_context`、`review_card`、`vision_*`、`punish_*`、`context_*`、`sensitive_words_enable`、`blacklist_words_enable`、`image_blacklist_enable`），回报 `{"saved": N, "failed": {}, "needs_restart": []}`（前端据此显示「已保存 N 项，立即生效」）。但在默认 `group_policy_enable=True` 下：
- 已配置群：群级字段取「群配置值，否则取 `EffectivePolicy()` **代码默认值**」，**全局页值从不参与**；
- 未配置群：`ConfiguredGate` 直接判定**不审核**。

**复现步骤**
1. 确认设置页确实展示这些键，且 handler 回报成功：
   `python _audit_tmp/audit_settings_followup.py`（Part A）
2. 直读策略解析：
   ```
   全局: min_severity= 9  enforcement_mode= notify_only
   群 G1 解析: min_severity= 5  enforcement_mode= full  (默认值)
   => 全局把 enforcement_mode 设成 notify_only，对已配置群完全无效 —— 仍会按默认 full 撤回/禁言。
   ```

**证据（真实输出，节选自 `audit_settings_followup.py`）**
```
设置页是否展示这些群级键：
    min_severity           展示=True
    judge_system_prompt    展示=True
    enforcement_mode       展示=True
    actions                展示=True
    notify_email_to        展示=True
已配置群 OPENID_A 解析结果（注意全局值从 9 变 1）：
    info from global=9 : min_severity=3 prompt='GROUP-PROMPT' review_enabled=True
    info from global=1 : min_severity=3 prompt='GROUP-PROMPT' review_enabled=True
    => 全局值变化对已配置群『零影响』；群配置胜出。
未配置群 OPENID_UNCONFIGURED：review_enabled=False (不审核)
走 handler 提交 {min_severity:9, judge_system_prompt:'X'} -> [200] {'saved': 2, 'failed': {}, 'needs_restart': []}
```
交集统计（脚本实测）：`schema 键 102 个，sk ∩ _GROUP_SCOPED = 22 个`。

**影响面**
运维在「设置」页下调全局 `min_severity`（期望少处置）或把 `enforcement_mode` 设为「只通知」（期望不撤回）——**面板说已生效，实际不生效**，已配置群仍按其自身配置/默认值执行撤回、禁言。直接违背「禁止假成功 / 禁止静默失效」，且落在本项目最不能出错的方向（避免误撤回、误禁言）。

**建议修法（不在此处改代码）**
二选一，但必须消除「回报成功却无作用」：
- 方案 A（推荐）：`build_settings_page` / `settings_save` 对 `_GROUP_SCOPED` 键**不展示、不接受**（这些键归「群与绑定 → 某群配置」）；
- 方案 B：保留展示，但明确标注为「仅默认值，会被群配置覆盖，不单独生效」，并在 `settings/save` 返回里把这些键标为 `no_effect`，前端不得显示「立即生效」。
- 若产品意图是"全局值作为未设该项的群的默认值"，则必须修改 `GroupPolicyLayer.apply` / `configured_baseline` 让它真的读取全局默认（当前不读）。

**置信度：9/10（实测确认）。** 唯一未覆盖的是"产品是否本就这么设计"——但无论意图如何，「承诺生效却不生效」都是缺陷。

---

### 【F-01】中 · 图片上传：8MB 上限在 **base64 解码之后**才生效（内存放大 ~1.75×）

**现象**
`images_add` 先 `base64.b64decode(payload, validate=True)`（且 `"".join(payload.split())` 会**再复制一份完整字符串**），之后才比较 `len(raw) > MAX_UPLOAD_BYTES`。即 8MB 上限**不是解码前防线**。

**复现步骤与风险控制**
`python _audit_tmp/audit_images.py`（Part 1）。为**不把机器搞崩**，采用受控 30MB 解码量（单次、固定大小、不进循环），并说明：未使用 200MB，仅按同比例外推。

**证据（真实输出）**
```
输入 base64 字符串长度 : 41,943,040 字符
目标解码后字节          : 31,457,280 (30.0 MB)
MAX_UPLOAD_BYTES        : 8,388,608 (8 MB)
[独立验证] base64.b64decode 一次成功，解出 31,457,280 字节，耗时 0.080s
[handler images/add] status=400  elapsed=0.087s
  payload        = {'status': 'error', 'message': '图片太大（上限 8 MB），请先压缩', 'data': None}
  tracemalloc peak = 70.0 MB
  存储是否被触碰   = False
  放大系数(peak/输入字符数) ≈ 1.75x
```
另有前端侧的同类缺口：`pages/console/app.js::renderImages` 的「加入黑名单」**不检查 `file.size`**，直接 `readAsDataURL` 后整串 POST —— 浏览器侧也无前置拦截。

**影响面**
一个足够大的请求可在被拒之前吃掉约「输入长度 × 1.75」的峰值内存。**真实可利用性取决于框架层是否对请求体设上限**（见「五、未能审计」）。若框架无上限且接口可达，是内存耗尽型 DoS。

**建议修法**
- 解码前按 base64 字符串长度做**前置**上限判断（`len(payload) > ceil(MAX/3)*4 + 松弛` 即拒），或流式/分块解码并在超限时提前中止；
- 避免 `"".join(payload.split())` 的整串复制（可对去空白后的长度先判）；
- 前端 `renderImages` 增加 `file.size` 校验（提示"先压缩"）。

**置信度：9/10（时序与放大实测确认；"能否真正打崩"取决于框架体量上限，未实测 → 见 F-01 备注）。**

---

### 【F-03】中 · settings/save：字符串类无长度上限；非 secret 字段提交 `null` 会静默清空

**现象与证据**（`python _audit_tmp/audit_settings_followup.py` Part B）
```
非 secret 字符串提交 null      [200] saved=1 DB='' len=0
嵌套对象当字符串                 [200] saved=1 DB="{'x': 1}" len=8
1MB 超长字符串                [200] saved=1 DB='长长…' len=1000000
字典当 list                 [200] saved=1 DB='["{\'a\': 1}"]' len=1

null 清空验证：预先 'smtp.existing.com' -> 提交 null 后 DB=''
```

**影响面**
- **`null` 静默清空**：非密码键（如 `notify_smtp_host`）提交 `null` → `coerce_value` 返回 `""` → 写库覆盖旧值。**这是"静默清除配置"**，与密码键"留空=不改"的语义不一致（密码键被 `SECRET_KEYS` 特判跳过，非密码键没有）。
- **超长字符串无上限**：string 类型完全无长度约束（schema 里也无 `maxLength`），1MB 字符串被直接写入 `plugin_settings`（DB 膨胀/内存）。
- 嵌套对象/字典被 `str()` 化后写入，语义错误但不致命。

**建议修法**
- 对 string 类键引入长度上限（schema 显式声明 + `coerce_value` 统一校验），拒绝而非截断；
- 明确并实现非密码键的 `null` 语义（拒绝 or 视为"不改"），不要静默写 `""`；
- 对 `list` 类键，非 list/tuple 输入应先报错，而不是 `str()` 后当一项塞进去。

**置信度：9/10（实测确认落库值）。**

---

### 【F-04】中 · 密码字段：提交纯空格 `"   "` 会覆盖已存密码并回报成功

**现象**
`features/settings_schema.py::validate` 的跳过条件为 `value in ("", None)`（仅空串/None）。**纯空格不是空串**，于是被 `coerce_value` 变成 `"   "` 写库。

**证据**（`python _audit_tmp/audit_settings.py` Part 3，真实 `SqliteStore` + 读库核对）
```
预置旧密码后，库里 = 'OLD-SECRET'
提交 空串 '' + 合法键        -> [200] saved:1   DB = 'OLD-SECRET'   (正确：不改)
提交 None               -> [200] saved:1   DB = 'OLD-SECRET'   (正确：不改)
提交 纯空格 '   '          -> [200] saved:2   DB = '   '          (★ 被覆盖成三个空格)
提交 新值 'NEW'           -> [200] saved:2   DB = 'NEW'
```

**影响面**
已存 SMTP 密码/授权码被静默替换为 `"   "`，回报"已保存"。后果是发信认证失败（不是凭据泄露）；但属于「静默破坏 + 假成功」。前端密码框 `read()` 原样回传用户输入，误输空格即触发；API 调用者更容易。

**建议修法**：密码键的"留空=不改"判定应包含 `value.strip() == ""`（或对密钥键做 strip 后再判空）。

**置信度：9/10（实测确认）。**

---

### 【F-05】中 · groups/info：无服务端限流/缓存，一次刷新 = 2 次平台调用，可连点打爆 30 QPM

**现象**
`groups_info` → `group_meta.refresh(group_ref)` 每次都调用平台端口（无缓存、无 TTL）；`QQOfficialPlatform.group_profile` 一次内部发 **2 个 HTTP**（`/info` + `/bot_state`）。

**证据**（`python _audit_tmp/audit_groupinfo.py` Part 2）
```
QQOfficialPlatform.group_profile 一次 -> 平台 HTTP 调用 2 次
    GET /v2/groups/{group_openid}/info {'group_openid': 'OPENID_GROUP_1'}
    GET /v2/groups/{group_openid}/bot_state {'group_openid': 'OPENID_GROUP_1'}
groupmeta.refresh 连调 2 次 -> 端口被调 2 次（无缓存/TTL 则为 2）
=> 面板点一次『取群信息』= 2 次平台 HTTP；30 QPM ⇒ 最多 ~15 次刷新/分钟
```

**影响面**
- 30 QPM ÷ 2 = **15 次刷新/分钟即触顶**。
- UI 只在**单个按钮 await 期间**禁用（`app.js:396-399`），绕过手段：多行各自有按钮可并发点、多标签页、按钮恢复后再点、直接 `apiPost`。**服务端无任何节流/缓存**。
- 触发平台限频后取群信息会持续失败（代码把限频如实映射为 `rate_limited` 人话，属诚实降级，但**不阻止**打爆）。不影响审核主流程。

**建议修法**：服务端加节流与 TTL 缓存（如每群 N 秒内复用上次结果、全局令牌桶 ≤30/分钟）；前端对"查询中"做行级/表级互斥。

**置信度：9/10（调用次数与无缓存实测确认；"平台是否真触发风控"属平台侧行为，未实测）。**

---

### 【F-06】轻微 · 图片哈希移除：8 位十六进制下限是唯一防线（缺纵深防御）

**现象与证据**（`python _audit_tmp/audit_images.py` Part 4/5，真实 `SqliteStore`）
```
前缀位数合法性（regex ^[0-9a-fA-F]{8,64}$）：
    [400] 7 位十六进制   （拒绝）
    [200] 8 位十六进制   {'removed': 1}   ← 8 位即可删
    [401→实为400] 含 g / 0x 前缀（拒绝）
跨作用域删除（scope=OPENID_OTHER 删 scope=*）-> removed: 0   （删不掉，正确）
剩余条目: ['group-B']   ← 全局条目已被 8 位前缀删除
```
`images_remove` 用 `_resolve(service, "remove_image_hash", "remove")` **优先取存储层**方法，而 `infra/storage_hashes.py::remove_image_hash` **自身无 `min_prefix` 校验** —— 唯一下限来自 handler 正则，服务层 `ImageBlacklist.remove` 的 `min_prefix` 被绕过。

**误删风险量化（表上限 2000 条、条目为完整 64 位 sha256 前缀匹配）**
```
 4 位 = 16 bit: 任意一条被误命中 ≈ 3.052e-02
 6 位 = 24 bit: ≈ 1.192e-04
 7 位 = 28 bit: ≈ 7.451e-06
 8 位 = 32 bit: ≈ 4.657e-07   ← 当前下限，可接受
12 位 = 48 bit: ≈ 7.105e-12
```
**结论**：8 位（32bit）下限在当前规模下**够用**（误删概率 ~5e-7）；"多短算危险"——**≤7 位开始显著**（7 位 7e-6，6 位 1e-4，4 位 3%）。风险点是**下限只在单处**：若以后有人改 handler 或直接调服务/存储，下限就丢了。建议把 `min_prefix` 校验下沉到存储层（`remove_image_hash`）作为兜底。

**置信度：9/10。**

---

### 【F-07】轻微/信息 · 存储层 `note` 静默截断 `[:200]`

`features/webui_image_actions.py` 入口已挡 201+（400，不截断，实测确认）。但 `infra/storage_hashes.py:49` 的 `str(note)[:200]` 会**静默截断**；任何绕过 handler 的调用方（未来代码/直接服务层）都会被无声截断。与「禁止静默失效」相悖，属分层纪律风险。建议存储层改为拒绝或由调用方显式截断。

**证据**：`audit_images.py` Part 5 —— `存储层 add_image_hash(note=300字) -> 实际落库 note 长度 = 200`。
**置信度：8/10。**

---

### 【F-08】信息 · images/add 不校验 note 非空，但前端标注"必填"

`images_add`：`note = str(data.get("note") or "")`，无空值校验；前端 placeholder 写「备注，例如：刷屏表情包（**必填**）」，且 `addBtn` 不校验。提示与实际不符（空备注会成功）。建议二者取其一，保持一致。

**置信度：9/10（静态确认 + 实测空 note 被接受）。**

---

### 【F-09】信息/设计注意 · `record_id`（= `code_hash`）是绑定的"持有凭证"

**证据**（`audit_groupinfo.py` Part 3）
```
持有 HASH_A 查 A -> [200] name=A群名
猜一个 HASH_GUESS  -> [400]（不可用；code_hash=sha256(码明文)）
绑定码: 字母表=31 段数×段长=3×4 => 熵≈59.5 bit
build_groups 输出的 record_id=['HASH_A','HASH_B']（即 code_hash）
```
- 绑定码熵 ≈ 59.5 bit（`secrets` 生成），`code_hash` **不可猜**，因此无法凭猜测枚举任意群；
- 但 `record_id` 对该条绑定是**持有凭证**：谁能拿到它，就能读该群资料（`groups/info`）、改该群配置（`groups/config`）、撤销/移除（`bindings/revoke`、`bindings/delete`）；
- 它由 `GET groups` 发给**任何已鉴权面板调用者**。

**影响面**：在"面板=单管理员后台"的部署下影响有限。建议：不要把 `record_id` 写进日志/告警/邮件（当前 grep 未见其被写入日志）；若未来引入多用户/低权限面板读者，需按凭据对待。

**置信度：8/10。**

---

## 三、观察项（非缺陷，供决策）

- **就地生效的"半新半旧"**：`SmtpNotifier` **每次发送现读配置**（`infra/notifier.py:56-73`），因此改配置即时生效、无"半新半旧"的持久不一致。但若通过 API **只提交** `notify_smtp_port`（不改 host），会出现「旧 host + 新 port」组合。实测：
  ```
  只改端口后，下一次发信实际使用：
    {'host': 'old.example.com', 'port': 587, 'user': 'bot@example.com', ...}
  ```
  前端按主题**整组提交**（host/port 一起）可避免；单独提交会连到"同主机的错误端口"，后果有限（认证/连接失败）。建议端口与主机做关联校验或整组提交约束。
- **`RESTART_REQUIRED` 披露诚实**：实测这些键确实是构造期捕获（`infra/services_feature.py:61-63` 等 `get_int` 在工厂里读），"改后需重启"标注属实 —— **无问题**。
- **受限姿态（11253）在群资料路径处理正确**：`adapters/qq_official.py:356-366` 将 11253 → `not_enabled`，`features/groupmeta_feature.py:62` 给出人话（含"这不是故障"），`groups/info` 返回 **200 + hint**（实测 `not_enabled/no_client/rate_limited/timeout` 全部 200）。**符合"受限姿态不是故障"纪律。**
- **撤回/禁言路径的 11253 → `permission_denied`** 是**刻意**区分（`adapters/qq_official.py:72-77` + `core/models.py:76-82`）；其失败以「未成功(permission_denied)」出现在告警正文（`core/actions/notify.py:109-113`），**不触发独立故障告警**。属设计选择，未见"把受限当故障发告警"。若要更贴合纪律，可考虑撤回/禁言也区分"接口未开通"与"操作被拒"——但当前不构成缺陷。

---

## 四、无问题项（为什么判定安全 —— 均带证据）

1. **前端 XSS：0 注入**（`node _audit_tmp/audit_xss.mjs`）。把 `<img src=x onerror=...>` / `<script>` / 属性闭合三种载荷灌进所有来路不明字段（群名、label、declared_no、note/hash_short/scope、词条、违规 sender/reason/rules、能力表 label/field/note/name/reason、notify 的 host/user/sender/to、settings 的 label/description/group/section/options、错误 message、version、provider label/id），渲染 7 个视图 + 群配置表单后扫描：
   ```
   [overview] 无注入   [groups] 无注入   [violations] 无注入
   [words] 无注入      [images] 无注入   [settings] 无注入   [notify] 无注入
   config-form 注入：无
   首个 .fieldlabel 的 innerHTML = "<span>&lt;img src=x onerror=&quot;...&quot;&gt;</span>"
   ==== 汇总：共发现 0 处注入 ====
   ```
   静态核对：`app.js` 仅两个 HTML 注入汇点 —— `el()` 的 `node.innerHTML = html`（:53）与 `label.innerHTML` 转手（:647）；`esc()` 覆盖所有数据插值。启发式扫描出的 5 处 `+var` 拼接（L286/361/365/370/950）均为固定映射或数字。
2. **`renderField` 的 `label.innerHTML` 转手路径 —— 安全**（重点核对项）。`label` 的子节点均由 `esc()` 文本组成；`label.innerHTML` 序列化后重新 `innerHTML` 解析，round-trip 后仍是**转义文本**（fake DOM 实测 `.fieldlabel` 文本为 `&lt;img…&gt;`；真浏览器同样不产生元素）。**无注入、也无双重转义问题。**
3. **base64 解析健壮性 —— 正确拒绝**（`audit_images.py` Part 2）：缺 padding、urlsafe(`-`/`_`)、内嵌换行/空格/Tab 之外的非 base64、缺 `;base64,`、百分号编码 data URI、非 ASCII(中文/emoji)、纯空白、`data:;base64,` 空载荷 —— 全部 **400 且存储未被调用**；换行/空格被正确剥离后按裸 base64 处理。**无"静默误解码"。**
4. **scope 注入 —— 被挡**（`audit_images.py` Part 3）：`"A B"`、`"a;b"`、`"../../x"`、`"' OR 1=1"`、129 字符 → 400；`"*"`/`"*\n"`（strip 后）与合法群标识通过；SQL 全部参数化（`infra/storage_hashes.py` 用 `?` 占位）。
5. **note 长度 —— 不静默截断**（Part 3）：200 接受、201 → 400；CJK 与 emoji 按字符计数一致。
6. **未知键/深层键 —— 被挡在写库前**（`audit_settings.py` Part 1）：`nonexistent_key` / `advanced.not_a_real_key` / 把 `advanced` 当键 / `advanced.` —— 均 400，`store.save_settings` **0 次调用**。
7. **全部非法批次不写库**（`audit_settings_followup.py` Part C）：`[400]`，`store 被调用次数 = 0`。**部分非法**则逐项回报（`saved:1, failed:{bogus_key:..., notify_smtp_port:...}`）。
8. **密码绝不回显**（`audit_settings.py` Part 4）：
   ```
   settings/page 的 secret 字段 = {"key":"notify_smtp_password","secret":true,"is_set":false,"value":null}
   明文是否出现在整个 page JSON 里: False
   notify/status 的 smtp = {"host":..., "password_set":true, ...}（无 password 字段）
   明文是否出现在 notify/status 响应里: False
   ```
9. **上传任意文件 —— 只存内容哈希**（Part 6）：`images/add` 仅 `sha256(bytes)` 并写十六进制摘要，**字节从不落盘/送解码器/回显**；该哈希仅在"消息附件字节完全一致"时命中。**在当前设计（判定依据是内容哈希、不做图像解析）下可接受**，前提是：这些字节永不进入任何图像解码器、永不被服务端持久化、永不回显。前端 `accept="image/*"` 仅为提示。
10. **index.html 无内联脚本**（grep：仅 `<script src="./app.js">`），无 `onerror/onload` 内联属性。
11. **受限姿态返回 200 + 人话**（`audit_groupinfo.py` Part 1）：`not_enabled`（含 11253 文案）、`no_client`、`rate_limited`、`timeout` 全部 **200 + 非空 hint**；只有 `record_id` 本身有问题（未知/待绑定）才 400。

---

## 五、我没能审计到的部分（如实列出）

1. **AstrBot 的面板接口鉴权实现**。本仓库内**没有框架源码**。唯一间接证据是仓库自带的真机验证工具按「先 `/api/auth/login` 取 Bearer 令牌，再带 `Authorization: Bearer …` 请求 `/api/plug/astrbot_plugin_n_guard/<endpoint>`」的方式工作（`tests/browser/prep.py`、`tests/browser/host_shim.js:76,92`）。据此**倾向**认为 `/api/plug/*` 受登录保护，但**无法在本环境确认**其实现。**若某版本框架不鉴权**，本报告所有写接口（含 `images/add`、`settings/save`、`groups/info`）将变为未授权可达 —— 届时 F-01/F-02/F-05 的严重度都要上调。
2. **框架层请求体大小上限**（决定 F-01 真实可利用性）。uvicorn/FastAPI 默认不限制 body；但 AstrBot 可能自设上限 —— 未确认。
3. **平台侧 30 QPM 的真实触发行为**（未连真实 QQ 开放平台）：F-05 只证明"调用次数可达/超 30 QPM"，未实测平台风控反应。
4. **真浏览器渲染语义**：XSS 用仓库自带假 DOM（会真解析 HTML 片段）实测 0 注入；假 DOM 与真浏览器仅在"实体编码显示"上有差异，**不会新增注入**，但未在真 Chromium 中复跑。
5. `_conf_schema.json` 中全部 102 个键的**逐个语义审查**（本轮聚焦新增写路径与代表性键）。
6. 其余历史攻击面（词表导入、绑定撤销、通知发信等）不在本轮"新增面"范围内，未复审。

---

## 六、修复优先级建议（供参考）

| 优先级 | 项 | 理由 |
|---|---|---|
| P0 | F-02 | 假成功 + 可能导致非预期撤回/禁言 |
| P1 | F-04 | 静默破坏凭据（假成功） |
| P1 | F-03 | 静默清空 + 无上限写库 |
| P2 | F-01 | 内存放大（取决于框架体量上限） |
| P2 | F-05 | 平台限频打爆 |
| P3 | F-06/F-07/F-08/F-09 | 纵深防御 / 一致性 / 设计注意 |

> 所有结论均可由 `_audit_tmp/` 下脚本复现。脚本为临时验证用，非产品代码。
