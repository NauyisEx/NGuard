"""N-Guard 插件入口 —— **只做装配，不含业务逻辑**。

这是本项目最重要的一条纪律。旧项目的 ``main.py`` 从"装配层"一路长到
10325 行 / 258 个方法，成了整个代码库最乱的地方，所有功能都往里塞。

因此本文件被刻意限制在三件事：

1. **装配**：把配置、存储、通知、模型、平台适配组装成一条流水线；
2. **单一入口**：把 AstrBot 事件交给 ``GuardPipeline.handle``；
3. **副作用落地**：把流水线产出的"要回复什么"发出去（这是唯一允许碰框架的地方）。

**任何"往 main.py 里加一个 if"的冲动，都应该先问：这是一个分发器，还是一个阶段？**
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import os
import sys
from pathlib import Path
from typing import Any

from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.star import Context, Star, register

# NGuard 当前统一使用顶层导入。AstrBot 重载会删除 main 所在的插件命名空间，
# 但不会删除这些顶层模块。按文件路径清理 NGuard 自己的模块，确保新 main 会
# 从更新后的文件重新导入，同时不清理其他插件碰巧使用的同名包。
_PLUGIN_DIR = Path(__file__).resolve().parent
_PLUGIN_IMPORT_ROOTS = {"adapters", "core", "features", "infra"}


def _purge_cached_plugin_modules(plugin_dir: Path) -> tuple[str, ...]:
    removed: list[str] = []
    for module_name, module in tuple(sys.modules.items()):
        if module_name.partition(".")[0] not in _PLUGIN_IMPORT_ROOTS:
            continue
        module_file = getattr(module, "__file__", None)
        if not module_file:
            continue
        try:
            Path(module_file).resolve().relative_to(plugin_dir)
        except (OSError, ValueError):
            continue
        removed.append(module_name)

    for module_name in removed:
        sys.modules.pop(module_name, None)
    return tuple(removed)


_PURGED_MODULES = _purge_cached_plugin_modules(_PLUGIN_DIR)
importlib.invalidate_caches()
if _PURGED_MODULES:
    # 更新后新 main 的插件 logger 尚未初始化，先交给标准日志系统。
    logging.getLogger("N-Guard").info(
        "插件重载前清理旧模块缓存：%s%s",
        ", ".join(_PURGED_MODULES[:8]),
        " …" if len(_PURGED_MODULES) > 8 else "",
    )

_PLUGIN_DIR_TEXT = str(_PLUGIN_DIR)
if _PLUGIN_DIR_TEXT in sys.path:
    sys.path.remove(_PLUGIN_DIR_TEXT)
sys.path.insert(0, _PLUGIN_DIR_TEXT)

from adapters.qq_official import event_to_raw
from core import keys
from core.commands import common_command_prefix, is_admin, looks_like_command
from core.config import Settings
from core.dispatch import DispatchChain
from core.assembly import FeatureRegistry
from core.log import get_logger
from core.pipeline import GuardPipeline
from core.policy import PolicyResolver
from core.stages import StagePipeline
from core.version import __version__, mark_loaded, stamp
from features import BUILTIN_FEATURES, SUPPORTED_PLATFORMS
from features import command_hint
from infra.clock import SystemClock
from infra.data_location import ensure_data_dir
from infra.reply import send_command_reply

PLUGIN_NAME = "astrbot_plugin_n_guard"
#: 框架注册用的版本号 —— **取自 core.version 单一来源**。
#: 曾经这里写死 "v0.1.0"，于是 AstrBot 的插件列表显示 v0.1.0、我们面板显示 v0.12.0，
#: 用户根本分不清哪个是真的（这正是"每次更新都要写版本号"要解决的问题）。
PLUGIN_VERSION = __version__
PLUGIN_DESC = (
    "N-Guard 群聊安全守卫（QQ 开放平台）：LLM 语义判定为主的群聊内容审核，"
    "命中后按配置执行 撤回 / 警告 / 禁言 / 邮件通知。全部参数可在面板修改。"
)
PLUGIN_AUTHOR = "Nauyis"

_log = get_logger()


def _resolve_data_dir() -> tuple[Path, dict[str, Any]]:
    """解析持久数据目录（v0.69.0：外置到 AstrBot plugin_data，旧位置一次性迁移）。

    优先级：``N_GUARD_DATA_DIR`` 环境变量 → AstrBot 官方 ``data/plugin_data/<插件名>``
    → 旧布局 ``<plugin>/data``（脱离 AstrBot / 旧框架 / 单测时的回退）。

    Returns:
        ``(数据目录, 迁移报告)``。迁移失败时回退旧目录（插件照常启动），原因在报告里。
    """
    legacy_dir = Path(__file__).resolve().parent / "data"
    astrbot_plugin_data_path = None
    try:
        #: 延迟导入：脱离 AstrBot 的单测/工具环境里没有这个模块，不能因此启动失败。
        from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

        astrbot_plugin_data_path = get_astrbot_plugin_data_path()
    except Exception:  # noqa: BLE001 - 没有 AstrBot 环境属正常回退
        astrbot_plugin_data_path = None
    try:
        return ensure_data_dir(
            plugin_dir=legacy_dir,
            astrbot_plugin_data_path=astrbot_plugin_data_path,
            env_value=os.environ.get("N_GUARD_DATA_DIR"),
        )
    except Exception as exc:  # noqa: BLE001 - 目录解析失败不能拖垮插件
        _log.warning("[N-Guard] 数据目录解析失败，回退旧插件目录：%s", exc)
        return legacy_dir, {"migrated": False, "reason": "exception",
                            "copied": [], "skipped_backups": [], "verified": False,
                            "error": f"{type(exc).__name__}: {exc}"}


@register(PLUGIN_NAME, PLUGIN_AUTHOR, PLUGIN_DESC, PLUGIN_VERSION, "")
class NGuardPlugin(Star):
    """N-Guard 插件主体（装配 + 单入口）。"""

    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context, config)
        self.context = context
        #: v0.69.0：持久数据外置到 AstrBot plugin_data（升级不再随插件目录被删）；
        #: 首次启动把旧插件目录里的运行文件复制过去（只复制、不删，失败回退旧目录）。
        self.data_dir, self._data_dir_report = _resolve_data_dir()
        _log.info("[N-Guard] 持久数据目录：%s", self.data_dir)
        if self._data_dir_report.get("error"):
            _log.warning(
                "[N-Guard] 数据目录外置未完成（继续用旧目录）：%s（%s）",
                self._data_dir_report.get("reason", ""),
                self._data_dir_report.get("error", ""),
            )

        self._settings: Settings | None = None
        self._assembled: Any = None
        self._store: Any = None
        self._notifier: Any = None
        self._llm: Any = None
        self._platforms: Any = None
        self._pipeline: GuardPipeline | None = None
        #: 「流水线未就绪」的告警只打一次（见 ``_handle``）—— 这条状态不会自己恢复。
        self._not_ready_logged = False
        self._counters: dict[str, int] = {}
        self._background: list[asyncio.Task] = []
        self._active_requests = 0
        self._deferred_cleanup: asyncio.Task | None = None
        self._draining = False
        self._resources_closing = False
        self._terminated = False
        #: 「打错命令」提示的节流表（同群同人 N 秒内只提示一次）。
        #: 为什么必须有：管理员也会连打错几次，每次都回一屏清单就是刷屏。
        self._hint_throttle = command_hint.HintThrottle()

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        """插件加载后调用：装配整条流水线。**永不抛异常。**"""
        self._terminated = False
        self._draining = False
        self._resources_closing = False
        try:
            await self._assemble()
        except Exception as exc:
            _log.error("[N-Guard] 装配失败，插件将以禁用状态运行：%s", exc)

    async def terminate(self) -> None:
        """插件卸载时调用。停止新请求并安全收尾消息和控制台请求。"""
        if self._terminated:
            return
        self._terminated = True
        self._draining = True

        # AstrBot 重载插件时会先调用 terminate。图片下载、OCR、模型请求可能仍在途，
        # 先排空它们，避免旧流水线在数据库关闭后继续写入。
        deadline = asyncio.get_running_loop().time() + 10.0
        while self._active_requests and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        if self._active_requests:
            _log.warning(
                "[N-Guard] 重载时仍有 %d 条请求处理中。AstrBot 会继续重载，旧请求完成后再关闭旧存储。",
                self._active_requests,
            )

        for task in self._background:
            task.cancel()
        if self._background:
            await asyncio.gather(*self._background, return_exceptions=True)
            self._background.clear()

        if self._active_requests:
            self._deferred_cleanup = asyncio.create_task(
                self._finish_cleanup_after_requests(),
                name="nguard-deferred-unload-cleanup",
            )
            return

        await self._close_resources()

    async def _finish_cleanup_after_requests(self) -> None:
        """保留旧实例依赖，直到超时后仍在运行的请求结束。"""
        while self._active_requests:
            await asyncio.sleep(0.05)
        await self._close_resources()

    async def _close_resources(self) -> None:
        self._resources_closing = True
        self._pipeline = None
        try:
            if self._store is not None:
                await self._store.close()
        except Exception as exc:
            _log.debug("[N-Guard] 关闭存储时出错（已忽略）：%s", exc)
        self._store = None
        self._assembled = None
        self._settings = None
        self._notifier = None
        self._llm = None
        self._platforms = None
        _log.info("[N-Guard] 已卸载")

    def _begin_request(self) -> bool:
        """登记一条真实入站消息，插件收尾期间拒绝新请求。"""
        if self._terminated or self._draining or self._pipeline is None:
            return False
        self._active_requests += 1
        return True

    def _end_request(self) -> None:
        self._active_requests = max(0, self._active_requests - 1)

    def begin_external_request(self) -> bool:
        """登记一条控制台请求，重载收尾期间返回维护提示。"""
        if self._terminated or self._draining:
            return False
        self._active_requests += 1
        return True

    def end_external_request(self) -> None:
        self._end_request()

    def begin_child_request(self) -> bool:
        """Track short-lived writes spawned by a request already in progress."""
        if self._resources_closing:
            return False
        if self._draining and not self._active_requests:
            return False
        self._active_requests += 1
        return True

    async def _assemble(self) -> None:
        from features.settings_schema import default_settings

        settings = Settings(default_settings(), on_warn=self._on_config_warn)
        self._settings = settings
        self.data_dir.mkdir(parents=True, exist_ok=True)

        # ---- 两阶段装配 ---------------------------------------------------
        # 主干只提供必要的框架入口：配置、框架上下文、数据目录与生命周期门。
        # 其余服务（存储 / 邮件 / 模型 / 去重…）全部由功能自带 ——
        # 因此**加一个需要新服务的功能不需要改这个文件**。
        assembled = FeatureRegistry(BUILTIN_FEATURES).build(
            {
                "settings": settings,
                "context": self.context,
                "data_dir": self.data_dir,
                "lifecycle": self,
            }
        )
        self._assembled = assembled
        services = assembled.services
        services["lifecycle"] = self
        # 「消息到底去哪了」的计数（``note_skip`` 的落点）交给面板 ——
        # 这是「禁止静默」的**可见**落点：以前它只在内存里，于是
        # "用户发了命令毫无反应"这种问题只能靠翻日志猜。见 features.webui_views。
        services["counters"] = self.counters
        self._store = services.get("store")
        self._notifier = services.get("notifier")
        self._llm = services.get("llm")
        self._platforms = services.get("platforms")

        for warning in assembled.warnings:
            _log.warning("[N-Guard] 装配告警：%s", warning)

        # ---- 启动钩子（建库建表等）----------------------------------------
        for name, hook in assembled.startup:
            try:
                await hook(services)
            except Exception as exc:
                _log.warning("[N-Guard] 启动钩子 %s 失败：%s", name, type(exc).__name__)

        # ---- 后台任务（功能自带，主干只负责调度与取消）--------------------
        self._start_background(assembled)

        # ---- 组装流水线 ---------------------------------------------------
        self._pipeline = GuardPipeline(
            settings=settings,
            chain=DispatchChain(assembled.dispatchers),
            stages=StagePipeline(assembled.stages, on_skip=self._count),
            commands=assembled.commands,
            # 策略层由功能提供（分群覆盖、时段策略等），主干只负责把它接上。
            # 空元组等价于"只用全局配置"，因此这里无条件传是安全的。
            policy_resolver=PolicyResolver(assembled.policy_layers),
            supported_platforms=SUPPORTED_PLATFORMS,
            services=services,
            clock=SystemClock(),
            on_skip=self._count,
        )
        # 「测试面板」要拿流水线跑试算。注入**可调用对象**而不是实例：
        # 面板路由是在启动钩子里注册的，那一刻 pipeline 还没建（见本方法的顺序）。
        services["pipeline"] = lambda: self._pipeline

        self._log_startup_report(settings, assembled)

    def _start_background(self, assembled: Any) -> None:
        """调度功能自带的后台任务。

        单个任务创建失败不影响其它任务，也不影响插件启动 ——
        后台任务都是"锦上添花"，不该成为启动失败的理由。
        """
        for name, factory in assembled.background:
            try:
                self._background.append(
                    asyncio.create_task(factory(), name=f"nguard-{name}")
                )
            except Exception as exc:
                _log.warning(
                    "[N-Guard] 后台任务 %s 启动失败（已跳过）：%s", name, type(exc).__name__
                )

    def _log_startup_report(self, settings: Settings, assembled: Any) -> None:
        """启动自检。

        这里刻意**显式告警**而不是静默降级：旧项目最惨的一课是
        「读失败静默降级为默认值」，把「配置没生效」伪装成「没配置」。
        """
        # 打点"插件是什么时候加载的" —— 面板要用它回答
        # "我在面板里刷新之后看到的到底是新版还是旧版"（刷新只更新前端）。
        mark_loaded()
        _log.info("[N-Guard] 版本 %s（加载于 %s）", __version__, stamp())
        _log.info(
            "[N-Guard] 启动完成：功能=%s，规则=%s，阶段=%s，命令=%s",
            ",".join(assembled.features),
            ",".join(assembled.rules.names()),
            ",".join(assembled.stages and [s.name for s in assembled.stages] or []),
            len(assembled.commands),
        )
        # 被配置关闭的功能必须**单独报出来** —— 混在"已装配功能"里会让人以为它在生效
        if assembled.disabled:
            _log.info(
                "[N-Guard] 已按配置关闭：%s",
                "，".join(f"{name}（{reason}）" for name, reason in assembled.disabled),
            )

        # 配置自检（“这套配置到底会不会拦截到东西”）由 features/startup_checks.py
        # 通过 ctx.on_startup 挂上来 —— 主干**不许**知道有这么一个功能，
        # 否则“加功能不改主干”这条地基就没了（契约测试盯着这一点）。
        if not self._store or not self._store.ready:
            _log.warning("[N-Guard] ⚠️ 持久化不可用，违规记录不会落盘（禁言升级将失效）。")

        self._log_platform_prerequisites()
        for warning in settings.warnings():
            _log.warning("[N-Guard] 配置告警：%s", warning)

    def _log_platform_prerequisites(self) -> None:
        _log.info(
            "[N-Guard] 普通违规按群设置处置，黑名单按表处置。撤回和禁言需要对应的平台权限。"
        )
        _log.info(
            "[N-Guard] 另需在 QQ 开放平台开启「接收所有消息」（GROUP_MESSAGE_CREATE），"
            "否则机器人只能收到 @ 自己的消息，群聊审核将名存实亡。"
        )

    def _on_config_warn(self, message: str) -> None:
        _log.warning("[N-Guard] 配置告警：%s", message)

    # ------------------------------------------------------------------
    # 唯一入口
    # ------------------------------------------------------------------

    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def on_group_message(self, event: AstrMessageEvent) -> None:
        """群消息入口。异常绝不外泄，重载收尾期间不接收新消息。"""
        if not self._begin_request():
            self._count("not_ready")
            return
        try:
            await self._handle(event)
        except Exception as exc:
            self._count("handler_error")
            _log.warning("[N-Guard] 群消息处理异常（已忽略）：%s", type(exc).__name__)
        finally:
            self._end_request()
    async def _handle(self, event: AstrMessageEvent) -> None:
        if self._pipeline is None:
            self._count("not_ready")
            #: ★ **必须说出来**（2026-10-16 加）：原先这里只计一条计数器就返回，
            #:   于是"插件装配没完成 ⇒ 每条群消息都被丢弃"在日志里**一个字都没有**，
            #:   面板上也没有任何记录 —— 用户只能得出"插件坏了"。
            #:   计数器是给面板看的，日志是给排查看的，**两者都要有**。
            #:   只打一次：这条状态不会自己恢复，重复打只会刷屏。
            if not self._not_ready_logged:
                self._not_ready_logged = True
                _log.warning(
                    "[N-Guard] 群消息到了，但**流水线尚未装配完成**，本条及后续消息都会被丢弃"
                    "（只记「未就绪」计数）。常见原因：插件刚加载完、或装配阶段有功能报错 ——"
                    "请查看启动日志里 `启动完成：功能=…` 那一行是否完整，必要时重启 AstrBot。"
                )
            return

        raw = event_to_raw(event)
        port = self._platforms.for_event(event)
        outcome = await self._pipeline.handle(raw, platform=port)

        if outcome.command_reply:
            # 回复链路整体交给 infra.reply：它把**每一条静默路径**都留了痕
            # （端口取不到 / 回复为空 / 平台拒绝 / 成功），返回结果码供这里计数。
            code = await send_command_reply(port, raw, outcome.command_reply)
            self._count(f"reply_{code}")
            if outcome.command_audit_id:
                store = self._assembled.services.get("store") if self._assembled else None
                updater = getattr(store, "set_admin_audit_reply", None)
                if callable(updater):
                    await updater(outcome.command_audit_id, str(code)[:160])
        else:
            if outcome.command_audit_id:
                store = self._assembled.services.get("store") if self._assembled else None
                updater = getattr(store, "set_admin_audit_reply", None)
                if callable(updater):
                    reply_code = "not_sent_by_policy" if outcome.unauthorized_recall else "empty"
                    await updater(outcome.command_audit_id, reply_code)
            #: ★ 打错命令时的提示（2026-10-11 用户要求："给管理员提示，并列出可用命令"）。
            #: ⚠️ 它**只在这里**发生 —— 不走命令通道（那会让消息跳过审查，
            #: 等于把 v0.59.0 刚堵上的绕过通道重新打开）。此时消息已经照常送去审查了。
            hint = self._command_hint(outcome)
            if hint:
                code = await send_command_reply(port, raw, hint)
                self._count(f"hint_{code}")

        self._suppress_default_llm(event, outcome)

    def _command_hint(self, outcome: Any) -> str:
        """像命令但没识别到 ⇒ 给管理员/超级管理员一句提示 + 可用命令清单。

        判断逻辑**全部在** ``features.command_hint.decide_hint``（纯函数、可离线单测）——
        这里只负责取依赖。**为什么不在 main.py 里写逻辑**：本文件依赖 AstrBot，
        离线导入不了 ⇒ 写在里面的逻辑没法测（全树导入冒烟里 main.py 是被跳过的）。
        """
        if self._assembled is None:
            return ""
        try:
            catalog = self._assembled.services.get("command_catalog")
        except Exception:
            catalog = None
        return command_hint.decide_hint(
            envelope=getattr(outcome, "envelope", None),
            plan=str(getattr(outcome, "plan", "") or ""),
            registry=getattr(self._assembled, "commands", None),
            catalog=catalog,
            settings=self._settings,
            throttle=self._hint_throttle,
        )

    def _suppress_default_llm(self, event: Any, outcome: Any) -> None:
        """只在**本插件确实处置了这条消息**时，才阻止默认对话。

        极性注意：``should_call_llm(True)`` 才是"不要调用默认 LLM"
        （旧项目 REG-07 极性铁律，写 False 完全无效）。

        只在处置时调用，是为了不干扰其它插件 —— 每条消息都拦会把
        同群其它插件的正常功能一起掐掉。
        """
        if not getattr(outcome, "violated", False):
            return
        try:
            should = getattr(event, "should_call_llm", None)
            if callable(should):
                should(True)
                self._count("blocked_default_llm")
        except Exception as exc:
            _log.debug("[N-Guard] 阻止默认对话失败（已忽略）：%s", exc)

    # ------------------------------------------------------------------
    # 计数（"禁止静默"的落点）
    # ------------------------------------------------------------------

    def _count(self, reason: str) -> None:
        """记录一次事件计数。

        所有"跳过 / 未审 / 失败"的路径都会走到这里。**这是强制的** ——
        没有计数的跳过等于静默失效，事后无法判断功能到底有没有工作。
        """
        if not isinstance(reason, str) or not reason:
            return
        self._counters[reason] = self._counters.get(reason, 0) + 1

    def counters(self) -> dict[str, int]:
        """计数快照（供面板与诊断使用）。"""
        return dict(self._counters)
