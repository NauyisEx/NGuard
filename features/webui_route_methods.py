"""面板路由的 **HTTP 方法登记表** —— 唯一来源，且**未登记就拒绝注册**。

为什么必须显式登记，而不是从路由名推断
--------------------------------------
``register_routes`` 原先用**路由名形状**决定方法::

    _add(route, handler, ["POST"] if route.endswith("/run") else ["GET"])

2026-10-15 真机事故：``ops/recover`` 是写操作（前端 ``app.js`` 用 ``apiPost``），
却不以 ``/run`` 结尾 ⇒ 被注册成 **GET** ⇒ 框架回「未找到该路由」。
**注册期没有任何报错**，只有用户点下去才失败 —— 典型的静默失效。

形状推断的"正确性"依赖「写操作一定叫 /run、/exempt、judge_test」这种
**没有任何东西保证**的约定：加一个 `ops/recover` 就破了。

所以改成显式登记：

* 两张表里都没有的路由 → :func:`method_of` 返回 ``None`` →
  :func:`add_all` **拒绝注册并打 ERROR**（宁可少一条路由，也不静默用错方法）；
* 新增路由忘了登记 → 注册期立刻可见，且被门禁拦下。

与前端的一致性由 ``_phash_lab/check_webui_routes.py`` 交叉核对：
它**真跑** ``register_routes`` 截获 ``(路由, 方法)``，再扫 ``pages/console/app.js``
里 ``call("apiGet"|"apiPost", "<route>"`` 的字面量调用，逐条比对。
"""

from __future__ import annotations

from typing import Any, Mapping

#: 只读路由（**GET**）。新增只读路由必须加到这里。
GET_ROUTES: frozenset[str] = frozenset(
    {
        # —— 词表页（只读的四条）——
        "words/lists",
        "words/list_entries",
        "words/list_preview",
        "words/export",
        # —— 原始记录（整体只读）——
        "raw/list",
        "raw/count",
        "raw/groups",
        "raw/detail",
        "raw/export",
        # —— 模型调用管理页面（只读快照与统计）——
        "relay/page",
        # —— 模型告警收件人：四层回落状态（只读）——
        "notify/judge_alert",
        # —— OCR 引擎状态（只读；安装/卸载在 POST）——
        "ocr/engines",
        # —— 数据清理：各类条数（只读枚举）——
        "purge/page",
        # —— 群成员名录（只读）——
        "members/list",
        # —— 操作台：可选群 + 操作清单 + 平台连接状态（只读）——
        "ops/page",
        # —— 操作台：某群的可引用消息候选（只读；供「引用」下拉按需刷新）——
        "ops/quotable",
        # —— 入群申请（只读：库里的申请 + 计数 + 开关状态）——
        "join/list",
        # —— 本群管理员名单（只读：本群 + 全局）——
        "group_admins/list",
        # —— 图片黑名单**分表**页（只读：表清单 / 条目分页 / 导出）——
        "imagelists/list",
        "imagelists/items",
        "imagelists/export",
        "regexlists/list",
        "regexlists/rules",
        "regexlists/preview",
        "builtinrules/list",
        "builtinrules/preview",
        "violations",
        "evidence/list",
        "violations/count",
        "violations/groups",
        "evidence/count",
        "admin-audit/page",
        "admin-audit/groups",
    }
)

#: 写路由（**POST**）。新增写路由必须加到这里。
POST_ROUTES: frozenset[str] = frozenset(
    {
        # —— 词表页（写）——
        "words/list_save",
        "words/list_delete",
        "words/entry_add",
        "words/entry_remove",
        "words/import_preview",
        "words/import_apply",
        # —— 图片黑名单**分表**页（写：表 / 条目 / 批量导入两步）——
        "imagelists/save",
        "imagelists/delete",
        "imagelists/item_remove",
        "imagelists/import_preview",
        "imagelists/import_apply",
        "regexlists/save",
        "regexlists/delete",
        "regexlists/rule_add",
        "regexlists/rule_update",
        "regexlists/rule_toggle",
        "regexlists/rule_remove",
        "regexlists/test",
        "regexlists/export",
        "regexlists/import_preview",
        "regexlists/import_apply",
        "builtinrules/save",
        # —— 写操作模块（features/webui_actions.py，整体是写）——
        "settings/save",
        # —— 设置页：用户文本资产（繁简补充表；v0.69.0）——
        "settings/user_asset",
        # —— OCR 引擎：安装/卸载（长任务，后台执行；面板轮询状态）——
        "ocr/install",
        "ocr/uninstall",
        "bindings/create",
        "bindings/revoke",
        "bindings/delete",
        "groups/config",
        "groups/info",
        "groups/template/save",
        "groups/reset",
        "cache/clear",
        "images/add",
        "images/remove",
        # —— 模型调用管理：模式、线路、测试与恢复（写）——
        "relay/policy_save",
        "relay/route_save",
        "relay/route_enable",
        "relay/route_delete",
        "relay/models",
        "relay/test",
        "relay/recover",
        # —— 模型告警：发送测试告警（写）——
        "notify/judge_test",
        # —— 数据清理：执行（破坏性）——
        "purge/run",
        # —— 群成员：批量设免审（写）——
        "members/exempt",
        # —— 操作台：执行操作 / 恢复模型（写）——
        "ops/run",
        "ops/recover",
        # —— 入群申请：拉平台 / 同意·拒绝 / 清理记录（写；**不**以 /run 结尾，全靠这张表）——
        "join/refresh",
        "join/decide",
        "join/purge",
        # —— 本群管理员：整份替换（写）——
        "group_admins/save",
        "ui/read/cancel",
    }
)


def method_of(route: str) -> list[str] | None:
    """路由 → 注册用的方法列表。**未登记返回 ``None``**（调用方必须拒绝注册）。

    刻意**不给默认值** —— 返回 ``["GET"]`` 当兜底就等于把"忘了登记"
    变成"静默用错方法"，正是这次事故的形态。
    """
    if route in GET_ROUTES:
        return ["GET"]
    if route in POST_ROUTES:
        return ["POST"]
    return None


def add_all(add: Any, handlers: Mapping[str, Any], log: Any) -> int:
    """批量注册一组路由，返回**真正注册成功**的条数。

    ``add`` 是 ``register_routes`` 里的闭包 ``add(route, handler, methods)``
    （它自己吞异常并计数，所以这里只负责"方法定不定得下来"）。

    未登记方法的路由：打 **ERROR** 并跳过。日志里写明后果与下一步，
    免得运维看到"少了一条路由"不知道去哪补。
    """
    added = 0
    for route, handler in handlers.items():
        methods = method_of(route)
        if methods is None:
            log.error(
                "[N-Guard] 面板路由 %s 未在 features/webui_route_methods.py 的 "
                "GET_ROUTES / POST_ROUTES 里登记，**已跳过注册**。"
                "用路由名形状猜方法会让前端拿到「未找到该路由」、且注册期无任何报错"
                "（2026-10-15 事故）。请到该文件补登记。",
                route,
            )
            continue
        add(route, handler, methods)
        added += 1
    return added


__all__ = ["GET_ROUTES", "POST_ROUTES", "method_of", "add_all"]
