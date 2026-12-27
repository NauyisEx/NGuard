"""面板后端 —— 给 ``pages/console/`` 提供 JSON 接口。

契约（照抄 AstrBot 官方实现，勿改）
------------------------------------
* 注册：``context.register_web_api("/<插件名>/<route>", handler, ["GET"|"POST"], "说明")``；
* 动态段用 AstrBot 语法 ``<name>``（**不是** ``{name}``），且以**关键字参数**注入 handler；
* 前端 bridge 调 ``apiGet("<route>")`` / ``apiPost("<route>", body)``
  —— **不带插件名前缀、不以 ``/`` 开头**；
* bridge **只有 apiGet/apiPost**（无 put/delete），所以写操作一律用 ``POST`` 别名；
* 一律 JSON；参数非法 **400** / 不存在 **404** / 依赖未就绪 **503**，**绝不 500**。

为什么需要它
------------
插件配置 schema 会被 AstrBot 渲染成**一长列从上往下滑**，无法分标签。
要做出"多标签页"的控制台，必须走 **Plugin Pages**（``pages/`` 目录 + 本模块的 JSON 接口）。

⚠️ 页面目录名必须是 ``pages/`` —— AstrBot 的页面发现用的是常量
``PLUGIN_PAGE_ROOT_DIR_NAME = "pages"``（写死）。写成 ``views/`` 会
**面板完全不出现且没有任何报错**（我踩过一次，见 README）。

⚠️ 两个必须避开的坑（都来自旧版实测）
------------------------------------
1. ``astrbot.api.web.json_response`` 的 ``status_code`` 是**关键字专属** ——
   位置传参会抛 ``TypeError`` 且被吞掉，导致 **HTTP 恒为 200、状态码丢失**。
   必须用关键字传参，并在异常时降级为 ``(payload, status)`` 元组保住状态码。
2. ``error_response`` 的信封形状是 ``{"status":"error","message":…,"data":None}`` ——
   前端的"判错"依赖这个形状。自己拼 ``{"error":…}`` 会让前端认不出来。

只读为主
--------
除词表 / 图片黑名单 / 解除绑定三处写操作外，其余 handler **只读**。
写操作都返回"是否真的改变了数据"，前端据此显示真实结果（禁止假成功）。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from features.command_catalog import build_commands
from features.webui_io import (
    json_body,
    json_err,
    json_ok,
    merge_payload,
    query_param,
)
from features.webui_notify import build_notify_status, send_test_mail
from features.webui_ocr import build_ocr_status
#: 各路由的说明（纯数据，搬到独立模块以免本文件超行数预算）。
from features.webui_route_docs import ROUTE_DESCRIPTIONS
from features.webui_route_methods import add_all as _add_module_routes
from features.webui_user_assets import build_user_assets, save_user_asset
from features.webui_violation_view import build_violations
from features.webui_pagination_routes import build_pagination_handlers
from features.webui_read_jobs import WebReadJobs
from features.webui_read_routes import build_read_cancel_handler
from features.webui_views import (
    build_groups,
    build_images,
    build_overview,
)

_log = get_logger()

ROUTE_PREFIX = "/astrbot_plugin_n_guard"


#: 路由的 HTTP 方法**只有一处来源**：:mod:`features.webui_route_methods`。
#:
#: ⚠️ 2026-10-15 真机事故：这里原先按**路由名形状**推断方法
#: （``["POST"] if route.endswith("/run") else ["GET"]``），于是写操作
#: ``ops/recover`` 被注册成 **GET**，而前端用 ``apiPost`` ⇒ 框架回
#: 「未找到该路由」。**注册期毫无报错**，只有用户点下去才失败。
#: 所以现在改成显式登记：**没登记就拒绝注册并打 ERROR**，宁可少一条也不猜。
#: 一致性由 ``_phash_lab/check_webui_routes.py`` 与前端交叉核对。


def _service(services: Mapping[str, Any], name: str) -> Any:
    return services.get(name)


def _missing(what: str, status: int = 503) -> Any:
    """依赖未就绪 —— 用 503 而不是 500。"""
    return json_err(f"{what} 不可用（可能未装配或存储未初始化）", status)


# ---------------------------------------------------------------------------
# 路由注册
# ---------------------------------------------------------------------------


def register_routes(context: Any, services: Mapping[str, Any]) -> int:
    """把全部路由挂到 AstrBot 上。返回注册条数。

    **不抛异常** —— 面板注册失败不该影响插件主体功能。

    ⚠️ 写新的 **GET** 路由时有一条硬规矩（2026-10-05 的真机事故换来的）：

    > **GET 路由的参数必须经 ``webui_io.pick_param``（或 ``query_param``）读取。**

    框架只把**路径参数**（``<name>``）注入 handler 的**关键字参数**，
    **查询串不在 kwargs 里** —— 而前端 ``apiGet`` 的参数正是在查询串里。
    只读 kwargs 的 handler 在真实环境里**永远取不到值**，
    表现是「选了就跳回未选择」这种完全猜不到原因的现象，且**毫无报错**。

    更麻烦的是：单测直接给 handler 传 kwargs，那条路一直是通的 ⇒
    **测试全绿、产品全坏**。所以 ``_raw_archive_2026-10-05/e2e_get_params.py``
    自带一个**伪造框架 request** 的替身，并**自动扫描全部 GET 路由**验证
    查询串参数能到达 —— 新增路由若漏读，那里会自动变红。
    """
    register = getattr(context, "register_web_api", None)
    if not callable(register):
        _log.info("[N-Guard] 当前 AstrBot 版本不支持 register_web_api，面板后端已跳过")
        return 0

    registered = 0
    read_jobs = WebReadJobs(max_active=2, max_pending=12)
    lifecycle = _service(services, "lifecycle")
    page_services = dict(services)
    page_services["webui_read_jobs"] = read_jobs

    def _add(route: str, handler: Any, methods: list[str]) -> None:
        nonlocal registered
        try:
            routed_handler = handler
            begin = getattr(lifecycle, "begin_external_request", None)
            end = getattr(lifecycle, "end_external_request", None)
            if callable(begin) and callable(end):
                async def tracked_handler(*args: Any, **kwargs: Any) -> Any:
                    if not begin():
                        return json_err("N-Guard 正在重载，请稍后重试。", 503)
                    try:
                        return await handler(*args, **kwargs)
                    finally:
                        end()

                routed_handler = tracked_handler
            # ⚠️ 同一 route 的 GET 与 POST 必须**分两次注册**
            register(
                f"{ROUTE_PREFIX}/{route}",
                routed_handler,
                methods,
                ROUTE_DESCRIPTIONS.get(route, ""),
            )
            registered += 1
        except Exception as exc:
            _log.warning("[N-Guard] 注册面板路由 %s 失败（已跳过）：%s", route, type(exc).__name__)

    async def overview(**_kw: Any) -> Any:
        try:
            return json_ok(await build_overview(services))
        except Exception as exc:
            return json_err(f"构造总览失败：{type(exc).__name__}")

    async def groups(**_kw: Any) -> Any:
        try:
            return json_ok(await build_groups(services))
        except Exception as exc:
            return json_err(f"构造群列表失败：{type(exc).__name__}")

    async def images(**_kw: Any) -> Any:
        try:
            return json_ok(await build_images(services))
        except Exception as exc:
            return json_err(f"读取图片黑名单失败：{type(exc).__name__}")

    async def commands_list(**_kw: Any) -> Any:
        """群内命令清单 —— 与群内管理员提示使用同一份命令注册表。"""
        try:
            return json_ok(await build_commands(services))
        except Exception as exc:
            return json_err(f"读取命令清单失败：{type(exc).__name__}")

    async def bindings(**_kw: Any) -> Any:
        service = _service(services, "bindings")
        if service is None:
            return _missing("群绑定")
        try:
            return json_ok(await build_groups(services))
        except Exception as exc:
            return json_err(f"读取绑定失败：{type(exc).__name__}")

    async def notify_status(**_kw: Any) -> Any:
        try:
            return json_ok(await build_notify_status(services))
        except Exception as exc:
            return json_err(f"读取通知配置失败：{type(exc).__name__}")

    async def notify_test(**kw: Any) -> Any:
        """**发一封测试邮件** —— 让"到底通不通"当场有答案。

        发送失败**不返回 HTTP 错误**：页面要显示的是"为什么失败"，
        而不是一个 4xx/5xx —— 那会让人以为是接口坏了。
        """
        data = merge_payload(await json_body(default={}), kw)
        try:
            return json_ok(await send_test_mail(services, str(data.get("to") or "")))
        except Exception as exc:
            return json_err(f"测试发信失败：{type(exc).__name__}")

    async def settings_page(**_kw: Any) -> Any:
        """设置页的**字段清单**：按主题分组，含当前值与"改了要不要重启"。

        字段清单来自内部设置 schema（**唯一来源**），面板不硬编码字段名。

        v0.69.0：额外带 ``user_assets``（目前是「繁简补充表」）—— **只加字段**，
        原有结构不动；旧前端读到多余字段会自然忽略。
        """
        try:
            from features.settings_schema import build_settings_page

            page = build_settings_page(_service(services, "settings"))
            payload = dict(page) if isinstance(page, Mapping) else {}
            #: 资产读取失败只让这一块为空 —— 设置页本身绝不能因此打不开。
            try:
                payload["user_assets"] = await build_user_assets(services)
            except Exception as exc:  # noqa: BLE001
                payload["user_assets"] = []
                _log.warning(
                    "[N-Guard] 读取用户文本资产失败（设置页按空处理）：%s",
                    type(exc).__name__,
                )
            try:
                payload["ocr_status"] = build_ocr_status(services)
            except Exception:
                payload["ocr_status"] = []
            return json_ok(payload)
        except Exception as exc:
            return json_err(f"读取设置失败：{type(exc).__name__}")
    async def settings_user_asset(**kw: Any) -> Any:
        """保存用户文本资产（v0.69.0，目前只有繁简补充表）：**逐行校验，非法不保存**。

        响应分两类（与 ``pages/console/app.js`` 的 ``buildUserAssetEditor`` 对齐）：
        * 成功 / 格式错误 ⇒ ``json_ok``，由 ``saved`` + ``errors`` 说明结果
          （格式错误要逐行展示，不能塞进一条 HTTP 错误里）；
        * 请求/依赖级失败（未知键 / 超体积 / 存储不可用）⇒ ``json_err``。
        """
        data = merge_payload(await json_body(default={}), kw)
        try:
            result = await save_user_asset(services, data)
        except Exception as exc:  # noqa: BLE001 写失败不许 500
            return json_err(f"保存用户资产失败：{type(exc).__name__}")
        if result.get("fatal"):
            return json_err(str(result.get("message") or "保存失败"))
        return json_ok(result)

    async def providers_list(**_kw: Any) -> Any:
        """AstrBot 里**已配置的模型**清单 —— 给"判定模型"做下拉。

        让用户手填 provider id 是不现实的：他记不住 id、也不知道自己配过哪些，
        结果就是"判定模型一直是空的"，语义判定压根不跑。
        """
        try:
            from features.webui_settings import list_providers

            return json_ok({"providers": list_providers(_service(services, "context"))})
        except Exception as exc:
            return json_err(f"读取模型清单失败：{type(exc).__name__}")

    _add("settings/page", settings_page, ["GET"])
    _add("settings/user_asset", settings_user_asset, ["POST"])
    from features.webui_ocr import build_ocr_handlers
    _add_module_routes(_add, build_ocr_handlers(services), _log)
    _add("providers/list", providers_list, ["GET"])
    _add("overview", overview, ["GET"])
    _add("groups", groups, ["GET"])
    _add_module_routes(_add, build_pagination_handlers(page_services), _log)
    _add("ui/read/cancel", build_read_cancel_handler(read_jobs), ["POST"])
    #: 词表页（新词表系统）：handler 拆到 webui_wordlists_routes.py
    #: （本文件贴着 400 行预算，按纪律拆模块而非抬预算）。注册权仍在这里。
    from features.webui_wordlists_routes import build_wordlist_handlers

    _add_module_routes(_add, build_wordlist_handlers(services), _log)
    #: 图片黑名单**分表**页（表 / 条目 / 批量导入 / 导出）：handler 拆到
    #: webui_imagelists_routes.py。与词表页**刻意同构**（用户要的就是"照着文字
    #: 黑名单重做一遍"），所以连注册位置都放在词表后面。
    from features.webui_imagelists_routes import build_imagelist_handlers

    _add_module_routes(_add, build_imagelist_handlers(services), _log)
    from features.webui_regexlists_routes import build_regexlist_handlers
    _add_module_routes(_add, build_regexlist_handlers(services), _log)
    from features.webui_builtin_rules_routes import build_builtin_rule_handlers
    _add_module_routes(_add, build_builtin_rule_handlers(services), _log)
    _add("images", images, ["GET"])
    _add("commands/list", commands_list, ["GET"])
    _add("bindings", bindings, ["GET"])
    _add("notify/status", notify_status, ["GET"])
    _add("notify/test", notify_test, ["POST"])

    # 模型告警收件人：四层回落状态 + 「发送测试告警」。
    # 拆到独立模块（本文件贴着 400 行预算；且"收件人怎么解析"是独立职责）。
    from features.judge_alert import build_judge_alert_handlers
    # 写操作全部集中在 features/webui_actions.py（见那里的说明）：
    # 它们对这个项目的纪律要求最严 —— 必须如实回报"是否真的改了"、
    # 必须给出**具体**失败原因。集中一处才好一起审。
    from features.webui_actions import build_write_handlers
    # 原始记录（只读，GET）—— handler 在 webui_raw_routes.py，
    # 拆出去的理由见那个模块开头（本文件当时贴着 400 行预算）。
    from features.webui_raw_routes import build_raw_handlers
    # 数据清理（只读 enumerating + 破坏性执行）—— 同样拆到独立模块
    from features.webui_purge_routes import build_purge_handlers
    # 群成员名录（读 + 批量设免审）—— 同上
    from features.webui_members_routes import build_member_handlers
    # 操作台（读清单 + 执行操作）—— 同上。
    # ⚠️ 这是面板上**唯一**会真正驱动平台写操作的入口（发消息 / 撤回 / 禁言）。
    # 高风险操作的二次确认在 webui_ops_view 里由**后端**校验，不只靠前端。
    from features.webui_ops_routes import build_ops_handlers
    # 入群申请 + 本群管理员（v0.67.0）：读库 / 拉平台 / 同意·拒绝 / 名单保存。
    # ⚠️ 这是面板上**唯一**会真的批人进群的地方 —— 幂等靠库里的 claim，不靠前端。
    from features.webui_join_routes import build_join_handlers
    from features.webui_admin_audit_routes import build_admin_audit_handlers
    from features.webui_relay import build_relay_handlers

    # ⚠️ 这些模块路由组**一律**经 ``_add_module_routes``：方法从显式登记表取，
    # 未登记就拒绝注册并打 ERROR。**不许**再写
    # ``["POST"] if route.endswith("/run") else ["GET"]`` —— 2026-10-15 的事故
    # 就是它把写操作 ``ops/recover`` 注册成了 GET，前端 apiPost 拿到「未找到该路由」。
    for _builder in (
        build_judge_alert_handlers,
        build_write_handlers,
        build_raw_handlers,
        build_purge_handlers,
        build_member_handlers,
        build_ops_handlers,
        build_join_handlers,
        build_admin_audit_handlers,
        build_relay_handlers,
    ):
        route_services = (
            page_services
            if _builder in (build_raw_handlers, build_admin_audit_handlers)
            else services
        )
        _add_module_routes(_add, _builder(route_services), _log)

    _log.info("[N-Guard] 面板后端已注册 %d 个路由（前缀 %s）", registered, ROUTE_PREFIX)
    return registered


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------


def install(ctx: FeatureContext) -> None:
    #: ⚠️ ``advanced.webui_enable`` 已于 v0.65.0 **移除**（用户 2026-10-14 判断：
    #: "万一在设置里把面板关了，不就再也难以进去了吗？这个选项留着没有用"）。
    #: 它是个**能把自己锁在门外**的开关：关掉后面板消失，而开回它的唯一入口
    #: **正是那个面板** —— 只剩手改配置文件一条路。
    #: ⇒ 面板后端现在**恒为启用**。旧配置里若还留着该键**会被忽略**；
    #: 启动时如实说明一次，免得用户以为它还有效（"配置看着生效、实际没有"是本项目头号敌人）。
    _log.info(
        "[N-Guard] 面板后端恒为启用（advanced.webui_enable 已移除；"
        "配置里若还留着该键会被忽略）"
    )

    context = ctx.service("context")
    if context is None:
        ctx.warn("框架上下文不可用，面板后端已跳过")
        return

    async def _startup(services: Mapping[str, Any]) -> None:
        try:
            register_routes(context, services)
        except Exception as exc:
            # 面板注册失败不该影响插件主体功能
            _log.warning("[N-Guard] 面板后端注册异常（已忽略）：%s", type(exc).__name__)

    ctx.on_startup("webui", _startup)


WEBUI_FEATURE = FeatureSpec(
    name="webui",
    provide=None,
    install=install,
    description="面板后端：为 pages/console 提供 JSON 接口（多标签控制台）",
)


__all__ = [
    "ROUTE_PREFIX",
    "WEBUI_FEATURE",
    "build_groups",
    "build_images",
    "build_overview",
    "build_violations",
    "install",
    "json_err",
    "json_ok",
    "register_routes",
]
