# AstrBot 集成事实核对（源码级）

> **历史快照（核对基准 2026-10-01/02）**：AstrBot 版本与接口可能已变化；
> 当前运行版本以实际安装的 AstrBot 与插件日志为准，本文件只作为当时源码核对证据。
> （2026-11-03 文档审计补注。）
>
> **核对方式**：浅克隆 AstrBot 官方仓库（`github.com/AstrBotDevs/AstrBot`），
> 逐文件阅读真实实现。**核对基准 commit**：`9d4f523`（2026-10-01）。
> **核对时间**：2026-10-02。
>
> 这份文档替代了此前 `PLATFORM-CAPABILITY.md` 里的"待真机验证"清单。
> 所有结论都指向具体文件与行号，可以复现。

---

## 一、事件对象结构（**最重要的一项**）

**来源**：`astrbot/core/platform/sources/qqofficial/qqofficial_platform_adapter.py`

AstrBot 给 qq-botpy 的消息类**打了补丁**，把 QQ v2 事件里 botpy 不暴露的字段挂上去：

```python
class PatchedGroupMessage(botpy.message.GroupMessage):
    __slots__ = ("raw_data", "message_type", "msg_elements")

    def __init__(self, api, event_id, data):
        super().__init__(api, event_id, data)
        message.raw_data = data                            # ★ 完整原始 payload
        message.message_type = data.get("message_type")
        message.msg_elements = data.get("msg_elements") or []
```

并且 `abm.raw_message = message`（约 L788）。因此事件上的**实际**结构是：

```
event.message_obj.raw_message            → PatchedGroupMessage
    ├─ .raw_data                         → 完整 dict（attachments / ark_data 都在这里）
    ├─ .message_type                     → 补丁槽位
    └─ .msg_elements                     → 补丁槽位
event.message_obj.message                → AstrBot 归一化后的 MessageChain
    └─ [Image / Record / Video / File / Plain]
```

### ⚠️ 这条事实修掉了我们的一个真实缺陷

我们最初的富内容提取**只读一层**（`event.message_obj.raw_message` 的直接属性）。
而 `attachments` 与 `ark_data` **只在 `raw_message.raw_data` 里** ——
后果是卡片审查、图片哈希黑名单、语音转写**三条链全部静默空转**，
而运营会以为它们开着。

已按点分路径逐层下钻修复，见 `adapters/qq_content.py`，并补了回归测试
（`tests/test_audit_regressions.py::TestR5AdapterFillsRichFields`）。

### 附件会被 AstrBot 转成组件（第二条可用路径）

`_append_attachments`（约 L633）把平台附件转成：

| 平台 `content_type` | AstrBot 组件 |
| :--- | :--- |
| `image/*` | `Image.fromURL(url)` |
| `voice` / 音频扩展名 | `Record`（会先转 wav） |
| `video/*` | `Video.fromURL(url)` |
| 其它 | `File(name=..., file=url, url=url)` |

因此即使原始 payload 拿不到，**归一化消息链里通常还有附件**。
我们的提取器把这条作为第二路径。

### 支持的事件名

```python
"group_at_message_create":   ("group_at_message_create",   PatchedGroupMessage),
"c2c_message_create":        (...),
"group_message_create":      ("group_message_create",      PatchedGroupMessage),  # 全量模式
```

**确认**：全量模式（`GROUP_MESSAGE_CREATE`）AstrBot **已支持**，我们不需要额外适配。

---

## 二、平台调用 API（确认我们自建的 Route 写法正确）

**来源**：同文件

```python
route = Route("POST", "/v2/groups/{group_openid}/files", group_openid=...)
result = await self.bot.api._http.request(route, json=payload)
```

**这与我们自建的撤回 / 禁言调用完全一致** ——
`botpy.http.Route` + `bot.api._http.request(route, json=...)` 是官方推荐用法。
（`get_group` 里也用 `Route("GET", "/v2/groups/{group_openid}/info", ...)`。）

另外确认了几个实用细节：

* `post_group_message(group_openid=..., **payload)`，payload 里带 `msg_id` + `msg_seq` 做被动回复；
* `msg_seq` 用 `random.randint(1, 10000)`（同一 `msg_id` 重复发送需递增）；
* 发送默认走 `msg_type=2`（markdown），被拒时**回退到 `msg_type=0`**（content）；
* C2C 流式仅支持单聊，富媒体会自动降级为非流式。

---

## 三、LLM Provider 接口

**来源**：`astrbot/core/provider/provider.py`、`astrbot/core/provider/entities.py`、
`astrbot/core/star/context.py`

### 取 provider：**同步**方法

```python
def get_provider_by_id(self, provider_id: str) -> Provider | ... | None:
    prov = self.provider_manager.inst_map.get(provider_id)
    if provider_id and not prov:
        logger.warning(f"Provider {provider_id} was not found. ...")
    return prov
```

* **不是协程** —— 不能 `await`（我们的实现没有 await，✓ 正确）；
* 取不到返回 `None`，**并会自己记一条 warning**。

### 对话：**原生支持图片**

```python
async def text_chat(
    self,
    prompt: str | None = None,
    ...
    image_urls: list[str] | None = None,     # ★ 原生多模态入口
    system_prompt: str | None = None,
    ...
) -> LLMResponse:
```

**重大结论**：**图片语义审查不需要新增端口** ——
`text_chat` 本来就吃 `image_urls`，我们只要把地址透传下去。
已据此给 `LlmPort.chat()` 与 `infra/llm.py` 加上 `image_urls` 参数。

### 响应结构

```python
class LLMResponse:
    role: str
    result_chain: MessageChain | None    # 文本可能在这里
    _completion_text: str = ""           # 通常在这里（有 completion_text 属性）
    raw_completion: ... | None
    is_chunk: bool
```

我们的 `_extract_text` 原先只查 `completion_text`。
**已补上 `result_chain` 与 `raw_completion`** —— 某些 provider 只填 `result_chain`，
只查一个属性会让判定永远拿到空文本、静默退化成"未判定"。

---

## 四、插件页面（面板）约定

**来源**：`astrbot/dashboard/services/plugin_page_service.py`

### ⚠️ 这里我一开始读错了，代价是面板根本显示不出来

代码里有**两处不同的东西**，很容易混淆：

| 位置 | 内容 | 用途 |
| :--- | :--- | :--- |
| `plugin_page_service.py` 第 25 行 | `PLUGIN_PAGE_ROOT_DIR_NAME = "pages"` | ★ **页面发现真正用的常量** |
| 别处（`star_manager` / 注释） | `PLUGIN_PAGE_ROOT_DIR_NAMES = ("views", "pages")` + 注释「views 是首选键」 | 用于 **metadata 声明**，**不是**目录发现 |

**目录发现只认 `pages/`。** 我当初看到那句"views is preferred"就用了 `views/`，
结果 AstrBot **完全发现不到页面**（`discover_plugin_pages` 返回空列表），
日志里也不会有任何报错 —— 纯静默失效。

**旧项目用的 `pages/console/` 是对的，我"改进"反而改坏了。**

### 发现规则（逐条）

```python
pages_root = plugin_root / "pages"          # ① 目录名写死 pages
page_dirs  = [d for d in pages_root.iterdir() if d.is_dir()]   # ② 每个子目录 = 一个页面
if not (page_dir / "index.html").is_file(): continue           # ③ 必须有 index.html，否则跳过
page_name  = normalize_plugin_page_name(page_dir.name)          # ④ 名字只挡空名与路径穿越
```

| 项 | 约定 |
| :--- | :--- |
| **页面目录** | `<plugin>/pages/<页面名>/index.html` |
| 入口文件 | 固定 `index.html`（`PLUGIN_PAGE_ENTRY_FILE_NAME`） |
| 静态资源 | 同目录相对引用（如 `./app.js`、`./style.css`） |
| 页面数量 | `pages/` 下**每个子目录**都是一个独立页面 |
| i18n | `<plugin>/.astrbot-plugin/i18n/<locale>.json`，键前缀 `views.{page}.title`（这里才是 views） |
| 开关 | **无** —— 靠目录自动发现，没有启用/停用配置 |

### 路由（★ 下表经**运行期实测**校正过，源码里的别名路径不一定是真实路径）

| 用途 | 路径 | 来源 |
| :--- | :--- | :--- |
| 页面列表 | `/api/plugin/get`（旧） | 源码 |
| 页面入口配置 | **`/api/plugin/page/entry?name=<插件>&page=<页面>`** | ★ 实测 200 |
| 页面内容（iframe 的 src） | **`/api/plugin/page/content/<插件>/<页面>/?asset_token=<JWT>`** | ★ 实测 200 |
| 通信 SDK | **`/api/plugin/page/bridge-sdk.js`**（**单数** `plugin`） | ★ 实测 200 |
| 插件自己的 Web API | `/api/plug/<插件>/<路由>` | ★ 实测 200 |

> ⚠️ 源码里另有 `legacy_router` 挂的 `/api/plugin/...` 与新 `router` 的
> `/api/plugins/{id}/pages/...`，**后者实测 404**。以运行期实测为准。
>
> **前端 bridge 只有 `apiGet` / `apiPost`**（无 put/delete），所以写操作要用 POST 别名。

### ★ bridge 是 **postMessage** 协议 —— 页面**不能单独跑起来**

来源：`astrbot/dashboard/plugin_page_bridge.js`（会被服务端注入到页面 HTML 里）。

```
页面 → window.parent.postMessage({channel:"astrbot-plugin-page", kind:"request", action, endpoint, params, body})
父页 → postMessage({... kind:"response", requestId, ok, data, error})
```

* 页面**不自己发 HTTP**，而是把请求交给**父页面（Dashboard）**代发；
* 因此 `pages/` 下的页面**无法脱离 Dashboard 单独打开**（会一直等不到响应）；
* 这决定了自动化验证的姿势：要么驱动整个 Dashboard，要么自己扮演父页面
  （见 `tests/browser/`）。

### ★ `asset_token` 只有 **60 秒** 有效期

`GET /api/plugin/page/entry` 返回的 `content_path` 里带的 JWT：
`iat` 与 `exp` 相差 60 秒。页面内容与所有静态资源（`app.js` / `bridge-sdk.js`）
都被重写成带这个 token 的 URL。

**做自动化必须"取一次 URL 立刻打开"，不能先取再慢慢跑。**
另外页面内容本身也接受 `Authorization: Bearer <面板令牌>`（实测 200），
所以长流程可以用 Bearer 起头。

---

### ★ 「重载插件」**不会**重新加载子模块 —— 改代码必须整进程重启

**实测记录（2026-10-02）**：

1. 把新代码同步到 `data/plugins/astrbot_plugin_n_guard`；
2. 调 `POST /api/plugin/reload {"name":"astrbot_plugin_n_guard"}` →
   返回 **`重载成功。`**；
3. 再请求 `/api/plug/astrbot_plugin_n_guard/groups` →
   **返回的还是旧结构**（新加的 `record_id` / `status_label` / `expires_at`
   一个都没有）；
4. 整进程重启后再请求 → 新字段全部出现。

**全程没有任何报错。** 属于典型的静默失效：以为自己改了，其实没生效。

原因推断：本插件的下属模块用的是**顶层模块名**（`core.*` / `features.*` /
`infra.*` / `adapters.*`），而插件重载的模块清理是按**插件目录名**
（`astrbot_plugin_n_guard`）做的 —— 清不掉这些名字，`sys.modules` 里
仍然留着旧的模块对象，于是 `from features.webui_views import build_groups`
拿到的还是旧函数。

> **结论：改完代码一律走 `2-重启N-Guard.bat`（整进程重启）。**
> 面板里的「重载插件」只适合改配置，不适合改代码。

---

## 五、Python 与依赖

* `requires-python = ">=3.12"`（`pyproject.toml`）
* 关键依赖：`aiohttp>=3.11.18`、`openai>=1.78.0`、`qq-botpy==1.2.1`、
  `sqlalchemy[asyncio]>=2.0.41`、`quart>=0.20.0`
* AstrBot 自己**给 qq-botpy 打了 FormData 补丁**以兼容新版 aiohttp
  （`_patch_qq_botpy_formdata`）—— 说明 qq-botpy 1.2.1 本身有兼容问题。

---

## 六、仍然待验证（需要真实凭据）

以下必须**在真实 QQ 机器人 + 真实群**里才能验证，源码级核对无法覆盖：

1. 附件 URL 的实际可下载性（QQ CDN 是否要求 Referer / 是否有时效外的额外限制）；
2. 机器人是否为群管理员（决定撤回/禁言能否生效）；
3. 全量模式（`GROUP_MESSAGE_CREATE`）在开放平台侧的开通流程；
4. 真实模型对"从严模式"提示词的反应。

前 3 项在**本机跑起 AstrBot + 填真实 AppID/Secret** 后即可验证；
第 4 项需要配一个真实 provider。
