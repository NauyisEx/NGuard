"""面板路由的**说明文字**（框架的接口列表里显示）。

为什么单独一个模块
--------------------
`features/webui_feature.py` 贴着 **400 行预算**（本项目纪律：超了就拆模块，
不许抬预算）。这份字典是**纯数据**、与注册逻辑无关，放这里最省事也最安全：
搬走它不动任何控制流。

新增路由时：说明写这里，**方法**写 `features/webui_route_methods.py`，
handler 写在对应的 `webui_*_routes.py`。三处都要，缺一处就是「注册不上」或
「注册上了但方法错」。
"""

from __future__ import annotations

from typing import Mapping

#: 各路由的说明（会显示在框架的接口列表里）。
ROUTE_DESCRIPTIONS: Mapping[str, str] = {
    "overview": "总览：装配状态与运行计数",
    "settings/page": "设置页：全部配置项（按主题分组）",
    "providers/list": "AstrBot 里已配置的模型清单（供下拉选择）",
    "groups": "群列表：绑定信息与群配置状态",
    "violations": "违规记录（分页）",
    "violations/count": "违规记录：按当前筛选精确统计总量（异步读取）",
    "violations/groups": "违规记录：筛选用群清单（独立加载）",
    "evidence/count": "动作证据：按当前群精确统计总量（异步读取）",
    "words/lists": "词表：全部词表（名字/词条数/生效范围/命中动作）",
    "regexlists/list": "自定义正则：规则组列表、群清单和引擎状态",
    "regexlists/rules": "自定义正则：规则组分页规则",
    "regexlists/preview": "自定义正则：近期历史只读试算",
    "regexlists/save": "自定义正则：新建或编辑规则组",
    "regexlists/delete": "自定义正则：删除规则组及其规则",
    "regexlists/rule_add": "自定义正则：批量添加并校验规则",
    "regexlists/rule_update": "自定义正则：原位修改一条规则",
    "regexlists/rule_toggle": "自定义正则：启用或停用一条规则",
    "regexlists/rule_remove": "自定义正则：删除一条规则",
    "regexlists/test": "自定义正则：用示例文本测试规则组",
    "regexlists/export": "自定义正则：独立导出 JSON 或 CSV",
    "regexlists/import_preview": "自定义正则：导入预演",
    "regexlists/import_apply": "自定义正则：导入落库",
    "builtinrules/list": "系统内置规则：代码规则与用户配置",
    "builtinrules/save": "系统内置规则：保存范围、动作和开关",
    "builtinrules/preview": "系统内置规则：近期历史只读试算",
    "imagelists/list": "图片黑名单：全部表（名字/条目数/生效范围/后果/pHash 阈值）",
    "imagelists/items": "图片黑名单：某张表的条目（分页）",
    "imagelists/export": "图片黑名单：导出某张表（json / csv）",
    "imagelists/save": "图片黑名单：新建或保存一张表（后果/生效范围）",
    "imagelists/delete": "图片黑名单：删除一张表（内置表拒删）",
    "imagelists/item_remove": "图片黑名单：在某张表里按前缀删条目",
    "imagelists/import_preview": "图片黑名单：批量导入预演（上传图片→算哈希→判重复/超限，不写库）",
    "imagelists/import_apply": "图片黑名单：批量导入落库（按预演给出的哈希写）",
    "words/list_entries": "词表：某份词表的词条（分页 + 搜索）",
    "words/list_preview": "词表：某份词表的只读试算（生效条数 + 近期历史预计命中）",
    "words/export": "词表：导出为 json / csv（含口径与截断说明）",
    "words/list_save": "词表：新建 / 编辑一份词表（含生效范围与后果）",
    "words/list_delete": "词表：删除一份词表（连同词条；返回被删条数）",
    "words/entry_add": "词表：往某份词表加一条词",
    "words/entry_remove": "词表：从某份词表删一条词",
    "words/import_preview": "词表：导入预演（纯只读：将新建/并入几份、新增/重复/非法条数、预计命中）",
    "words/import_apply": "词表：导入落库（默认只并入不删除；replace=true 才替换）",
    "evidence/list": "动作证据：每次处置动作的执行结果（撤回/禁言等；按时间倒序分页，首屏先返回记录）",
    "admin-audit/page": "使用审计，群内命令与控制台操作按时间范围和条件筛选并使用游标分页",
    "admin-audit/groups": "使用审计，按历史记录列出或搜索群筛选候选",
    "notify": "通知：SMTP 状态与测试发信",
    "images": "图片哈希黑名单：列表 / 面板上传 / 移除",
    "commands/list": "群内命令：命令清单、触发方式与权限口径（数据来自命令注册表）",
    "bindings": "群绑定：生成绑定码 / 撤销",
    "groups/config": "群配置：保存某个群的审核配置（提示词/模型/处置/收件人）",
    "groups/template/save": "群配置：保存「新群默认模板」（只影响没单独设过该项的群）",
    "groups/reset": "群配置：清空某个群（或全部群）的覆盖 —— 让它们回到「新群默认模板」",
    "groups/info": "群资料：取群名称 / 机器人接收设置（平台白名单未开时如实说明）",
    "images/add": "图片黑名单：面板直接上传一张图片 / 表情",
    "images/remove": "图片黑名单：按哈希前缀移除",
    "bindings/delete": "群绑定：移除一条已失效的记录（清理面板上的死行）",
    "cache/clear": "缓存：清除复读去重缓存（清掉后这些内容会重新送审）",
    "settings/save": "设置：保存面板上提交的配置项（校验 → 写库；标「改后需重启」的项需重启后生效）",
    "settings/user_asset": "设置：保存用户文本资产（目前是繁简补充表；逐行校验，非法不保存并指到行）",
    "ocr/engines": "OCR 引擎：三个引擎的安装/可用状态（含安装失败日志路径）",
    "ocr/install": "OCR 引擎：后台安装指定引擎（仅接受固定引擎名）",
    "ocr/uninstall": "OCR 引擎：卸载指定引擎（删除隔离目录，省空间）",
    "raw/list": "原始记录：按群 / 时间翻看（列表不含正文，正文按条取）",
    "raw/count": "原始记录：按当前筛选精确统计总量（异步读取）",
    "raw/groups": "原始记录：读取群筛选项（独立加载，不阻塞当前页）",
    "raw/detail": "原始记录：取单条完整内容（平台原始结构 + 送审全文）",
    "raw/export": "原始记录：导出为 json / jsonl / txt（含筛选口径与截断说明）",
    "ui/read/cancel": "控制台：取消已离开页面的只读请求",
    "purge/page": "数据清理：列出各类数据现有条数（只读）",
    "purge/run": "数据清理：按范围清除（破坏性；清除全部需确认词）",
    "members/list": "群成员：按群列出「见过的成员」（不是全部成员，见页面说明）",
    "members/exempt": "群成员：批量把选中的人加入/移出本群免审名单",
    "ops/page": "操作台：可选群 + 操作清单 + 平台连接状态（只读）",
    "ops/run": "操作台：以机器人身份执行操作（发消息 / Markdown 消息 / 撤回 / 禁言 / 查群状态）；旧「重新送审」请求会被拒发并指路「测试」页",
    "relay/page": "模型调用管理：模式、线路、聚合统计与兜底配置（只读）",
    "relay/policy_save": "模型调用管理：保存模式、等待策略与兜底模型",
    "relay/route_save": "模型调用管理：新增或修改线路（密钥不回显）",
    "relay/route_enable": "模型调用管理：启用或停用一条线路",
    "relay/route_delete": "模型调用管理：删除线路并可选删除历史统计",
    "relay/models": "模型调用管理：向上游 OpenAI 兼容接口查询可用模型列表，不保存配置",
    "relay/test": "模型调用管理：用合成审核样例测试协议与返回格式",
    "relay/recover": "模型调用管理：清除线路冷却或恢复探测状态",
    "join/list": "入群申请：本群库里的申请 + 四类计数 + 开关状态（只读）",
    "join/refresh": "入群申请：从平台拉一页并落库（失败原样回报 code/detail）",
    "join/decide": "入群申请：同意 / 拒绝（先抢占再调平台，保证只批一次）",
    "join/purge": "入群申请：清理本群记录（handled=只清已处理 / all=全清，需 confirm=purge）",
    "group_admins/list": "本群管理员：本群名单 + 全局名单（只读）",
    "group_admins/save": "本群管理员：整份替换（可并入 / 清空全局名单）",
}

__all__ = ["ROUTE_DESCRIPTIONS"]
