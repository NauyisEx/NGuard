"""基础设施服务功能 —— 声明并初始化插件依赖的外部服务。

这个功能本身不挂任何扩展点，它只做一件事：**把"服务从哪来"从主干搬到功能里**。

在此之前，存储 / 通知 / 模型都由 ``main.py`` 手工创建，于是每加一个需要新服务的
功能都得改主干。现在主干只提供必要的框架入口（配置、框架上下文、数据目录与生命周期门），
其余服务由功能自带 —— 这正是"加功能不改主干"的前提。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, Mapping

from core import keys
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from core.trace_text import TEXT_KEEP
from infra.clock import SystemClock
from infra.llm import AstrBotLlm
from infra.llm_chain import DEFAULT_NOTIFY_INTERVAL_SECONDS, ChainLlm
from infra.model_breaker import (
    DEFAULT_COOLDOWN_SECONDS,
    DEFAULT_FAILURE_THRESHOLD,
    ModelBreaker,
)
from infra.model_pool import DEFAULT_WAIT_MS, ModelPool
from infra.notifier import SmtpNotifier
from infra.relay_router import SwitchableLlm
from infra.relay_runtime import RelayRuntime
from infra.relay_store import RelayStore
from infra.storage import SqliteStore

_log = get_logger()

DB_FILENAME = "n_guard.db"

SERVICES_CONFIG_KEYS: tuple[str, ...] = (
    keys.JUDGE_PROVIDER_ID,
    keys.LLM_RELAY_ENABLED,
    keys.ADV_RELAY_TOTAL_TIMEOUT_SECONDS,
    keys.NOTIFY_EMAIL_ENABLE,
    keys.NOTIFY_EMAIL_TO,
    keys.NOTIFY_SMTP_HOST,
    keys.NOTIFY_SMTP_PORT,
    keys.NOTIFY_SMTP_USER,
    keys.NOTIFY_SMTP_PASSWORD,
    keys.NOTIFY_SMTP_TLS,
    keys.NOTIFY_MAIL_FROM,
    keys.ADV_NOTIFY_SMTP_TIMEOUT,
    keys.ADV_API_TIMEOUT_SECONDS,
    keys.ADV_MUTE_HARD_CAP_SECONDS,
    keys.ADV_STORAGE_RETENTION_DAYS,
    # 模型自动降级的三个可配项（改完立刻生效 —— 见 _build_llm 里的 refresh）。
    keys.ADV_JUDGE_BREAKER_THRESHOLD,
    keys.ADV_JUDGE_BREAKER_COOLDOWN_SECONDS,
    keys.ADV_JUDGE_NOTIFY_INTERVAL_MINUTES,
    # 并发池的三个可配项（同样在 refresh 里热更新）。
    keys.ADV_JUDGE_PARALLEL_ENABLED,
    keys.ADV_JUDGE_MODEL_CONCURRENCY,
    keys.ADV_JUDGE_CONCURRENCY_WAIT_MS,
    # 模型告警的独立开关与专用收件人。
    keys.ADV_JUDGE_ALERT_ENABLE,
    keys.ADV_JUDGE_ALERT_EMAIL_TO,
    #: 是否允许模型告警回落到「各群收件人」。**默认关闭**（有过事故）。
    keys.ADV_JUDGE_ALERT_USE_GROUP_RECIPIENTS,
)


def provide(ctx: FeatureContext) -> None:
    """声明服务工厂。顺序即依赖顺序：clock 最先，其余按需读取。

    ⚠️ ``notifier`` **必须在 ``llm`` 之前**：模型降级链要借它发"某模型已停用 /
    所有候选都失败"的邮件（见 :func:`_build_llm` 的 ``services.get("notifier")``）。
    顺序反了不会报错 —— 只会变成"通知器未装配"的日志警告，
    即"模型坏了却没人收到邮件"，属于最难发现的那种静默失效。
    """
    ctx.provide("clock", lambda _s: SystemClock())
    ctx.provide("store", _build_store)
    ctx.provide("notifier", _build_notifier)
    ctx.provide("relay", _build_relay)
    ctx.provide("llm", _build_llm)


def _build_store(services: Mapping[str, Any]) -> SqliteStore:
    settings = services.get("settings")
    data_dir = services.get("data_dir")
    if settings is None or data_dir is None:
        raise KeyError("构造存储需要 settings 与 data_dir")
    return SqliteStore(
        data_dir / DB_FILENAME,
        retention_days=settings.get_int(
            keys.ADV_STORAGE_RETENTION_DAYS, 90, minimum=1
        ),
        #: violations.text 的截断长度：**不再跟随日志开关**（那个键已删除），
        #: 固定与日志同一口径，保持 v0.66.4 的既有行为不变。
        text_len=TEXT_KEEP,
    )


def _build_notifier(services: Mapping[str, Any]) -> SmtpNotifier:
    return SmtpNotifier(services.get("settings"))


def _build_relay(services: Mapping[str, Any]) -> RelayRuntime:
    settings = services.get("settings")
    data_dir = services.get("data_dir")
    if settings is None or data_dir is None:
        raise KeyError("构造模型调用管理需要 settings 与 data_dir")
    store = RelayStore(Path(data_dir) / DB_FILENAME)
    clock = services.get("clock")
    kwargs: dict[str, Any] = {}
    if clock is not None and callable(getattr(clock, "now", None)):
        kwargs["wall_now"] = clock.now
    return RelayRuntime(store=store, settings=settings, **kwargs)


def _build_llm(services: Mapping[str, Any]) -> Any:
    """构造判定模型端口 —— **外面包一层降级链**。

    返回类型是 :class:`ChainLlm` 而不是 :class:`AstrBotLlm`。
    两者都实现 :class:`core.ports.LlmPort`，调用方（判定层）无从区分；
    没配备用模型时链只有首选一个候选，行为与改造前**逐字相同**。

    为什么在这里包：本模块的职责就是"服务从哪来"，而"模型是一串还是一只"
    属于服务装配，不属于判定逻辑 —— 判定层不该知道降级链的存在。
    """
    settings = services.get("settings")
    context = services.get("context")
    if context is None:
        raise KeyError("构造 LLM 端口需要框架 context")

    def _provider_id() -> str:
        if settings is None:
            return ""
        return settings.get_str(keys.JUDGE_PROVIDER_ID, "")

    # settings 传**对象本身**：面板改配置走同一个实例的
    # replace_values，所以重试预算 / 闸门阈值每次读都是最新值。
    inner = AstrBotLlm(context, _provider_id, settings)
    breaker = ModelBreaker(
        threshold=_int_setting(settings, keys.ADV_JUDGE_BREAKER_THRESHOLD,
                               DEFAULT_FAILURE_THRESHOLD),
        cooldown_seconds=_int_setting(settings, keys.ADV_JUDGE_BREAKER_COOLDOWN_SECONDS,
                                      DEFAULT_COOLDOWN_SECONDS),
        clock=services.get("clock"),
    )

    def _known_ids() -> set[str] | None:
        """AstrBot 当前的模型 id 集合；**拿不到返回 None**（=这次不检查，而不是"全都匹配"）。

        为什么不在这里自己遍历 context：取清单的取值链（``provider_config["id"]``
        等几处兜底）在 :mod:`features.webui_settings` 里**只有一份** —— 另写一份必然漂移，
        而漂移的表现是"面板下拉里的 id 与这里算出来的 id 不是同一批"，于是把好配置误报成错。
        """
        try:
            from features.webui_settings import known_provider_ids

            return known_provider_ids(context)
        except Exception as exc:                 # noqa: BLE001 取不到清单不该影响审核
            _log.warning("[N-Guard] 取模型清单失败（本次不做并发额度匹配检查）：%s",
                         type(exc).__name__)
            return None

    # 并发池：**默认关闭** ⇒ 未配置时行为与改造前逐字相同（纯顺序降级）。
    pool = ModelPool(
        enabled=_bool_setting(settings, keys.ADV_JUDGE_PARALLEL_ENABLED, False),
        concurrency=_lines_setting(settings, keys.ADV_JUDGE_MODEL_CONCURRENCY),
        wait_ms=_int_setting(settings, keys.ADV_JUDGE_CONCURRENCY_WAIT_MS, DEFAULT_WAIT_MS),
        clock=services.get("clock"),
        known_providers=_known_ids(),
    )
    #: 上一次已经警告过的"没生效的额度项"。用来做到"**首次**出现才提醒" ——
    #: ``_refresh`` 在**每条判定前**都会跑，每条消息刷一行会把日志淹掉，
    #: 真正要看的时候反而找不到。问题消失后清空，下次再犯仍会警告（"改好了又改坏"也要能看见）。
    warned_gaps: set[str] = set()

    def _report_pool_gaps() -> None:
        """把"并发额度写了却没生效"如实说出来 —— 这是本项目最怕的那类**静默失效**。"""
        try:
            diag = pool.diagnostics()
        except Exception:                        # noqa: BLE001 诊断不该影响审核
            return
        unmatched = tuple(diag.get("unmatched") or ())
        conflicts = tuple(diag.get("conflicts") or ())
        gaps = unmatched + conflicts
        if not gaps:
            warned_gaps.clear()
            return
        if set(gaps) == warned_gaps:             # 同一批问题只提醒一次
            return
        warned_gaps.clear()
        warned_gaps.update(gaps)
        if unmatched:
            _log.warning(
                "[N-Guard] ⚠️ 有 %d 项并发额度**没匹配到任何已配置的模型**：%s。"
                "被跳过的额度等于**不限流**（用户以为限住了，1302 会照旧复发）。"
                "provider id **区分大小写**，请从面板的模型下拉框里直接复制。",
                len(unmatched), "、".join(unmatched),
            )
        for note in conflicts:
            _log.warning("[N-Guard] ⚠️ %s", note)

    def _notify_interval() -> int:
        return _int_setting(
            settings, keys.ADV_JUDGE_NOTIFY_INTERVAL_MINUTES,
            DEFAULT_NOTIFY_INTERVAL_SECONDS // 60,
        ) * 60

    def _refresh() -> None:
        """每次判定前把可配项刷到最新 —— 面板改完**不必重启**。

        ⚠️ 两处 `configure()` 都**不重置已有状态**：改阈值不该把"已经熔断的模型"
        悄悄放出来，改并发额度也不该把"正在跑的那些请求"的在途计数抹掉。
        """
        breaker.configure(
            threshold=_int_setting(settings, keys.ADV_JUDGE_BREAKER_THRESHOLD,
                                   DEFAULT_FAILURE_THRESHOLD),
            cooldown_seconds=_int_setting(settings, keys.ADV_JUDGE_BREAKER_COOLDOWN_SECONDS,
                                          DEFAULT_COOLDOWN_SECONDS),
        )
        chain.configure(notify_interval_seconds=_notify_interval())
        pool.configure(
            enabled=_bool_setting(settings, keys.ADV_JUDGE_PARALLEL_ENABLED, False),
            concurrency=_lines_setting(settings, keys.ADV_JUDGE_MODEL_CONCURRENCY),
            wait_ms=_int_setting(settings, keys.ADV_JUDGE_CONCURRENCY_WAIT_MS, DEFAULT_WAIT_MS),
            # 每次都重新核对"额度项还对不对得上模型"：模型可以在面板里增删改名，
            # 而这一项配错了是**静默不限流** —— 必须每轮判定都能发现。
            known_providers=_known_ids(),
        )
        _report_pool_gaps()

    def _recipients() -> str:
        """模型健康通知的收件人 —— 走 :func:`features.judge_alert.resolve_recipients` 的**四层回落**。

        为什么不走"插件级 notify_email_to 那一份"（这正是一次真实故障）：
        那个键**根本没配**（用户的收件人只填在分群里），于是收件人恒为空 ⇒
        熔断邮件一封都没发出去，而功能看起来"装好了"。
        现在的回落链：**专用收件人 → 全局收件人 → 各群收件人并集 → 空**，
        并且**每一层都能回答"是哪一层挡住的"**（``blocked_by``）。
        """
        try:
            from features.judge_alert import resolve_recipients

            resolved = resolve_recipients(services)
        except Exception as exc:                 # noqa: BLE001 收件人解析坏了不许影响审核
            _log.warning("[N-Guard] 模型告警收件人解析失败：%s", type(exc).__name__)
            return ""
        if resolved.get("blocked_by") == "disabled":
            # **不是错误**：用户主动关掉了模型告警。用 info 而不是 warning ——
            # 否则每次熔断都刷一条"没配收件人"，把日志里真正的问题淹掉（误报）。
            _log.info("[N-Guard] 模型告警开关（judge_alert_enable）关闭，本次不发邮件。")
            return ""
        if not resolved.get("recipients"):
            _log.warning("[N-Guard] 模型健康通知未发送：%s", resolved.get("detail"))
            return ""
        return str(resolved.get("raw") or "")

    chain = ChainLlm(
        inner,
        breaker=breaker,
        notifier=services.get("notifier"),
        recipients_getter=_recipients,
        notify_interval_seconds=_notify_interval(),
        clock=services.get("clock"),
        pool=pool,
    )
    # 刷新回调在 chain 建好之后装 —— 这样 `_refresh` 里引用 `chain` 时
    # 它必然已经存在，不必依赖"调用时它已赋值"这种隐式前提。
    chain.bind_refresh(_refresh)
    relay = services.get("relay")
    if relay is not None:
        async def _astrbot_fallback(**kwargs: Any) -> tuple[str, str]:
            return await inner.chat_once_ex(**kwargs)

        relay.bind_fallback_caller(_astrbot_fallback)
        return SwitchableLlm(relay, chain)
    return chain


def _int_setting(settings: Any, path: str, default: int) -> int:
    """读一个整数配置，读不到/读炸了都回默认值 —— 装配期不该因配置问题中断。"""
    if settings is None:
        return default
    try:
        return int(settings.get_int(path, default))
    except Exception:
        return default


def _bool_setting(settings: Any, path: str, default: bool) -> bool:
    """读一个开关配置，读不到/读炸了都回默认值。"""
    if settings is None:
        return default
    try:
        return bool(settings.get_bool(path, default))
    except Exception:
        return default


def _lines_setting(settings: Any, path: str) -> list[str]:
    """读一个**列表**配置（并发额度清单：一行一项）。

    刻意用 ``get_lines`` 而不是 ``get_items``：后者会按逗号/空格**再拆一次**，
    而并发额度项本身可能带 ``@`` 与 ``=``（拆错一项就整项解析失败）。
    """
    if settings is None:
        return []
    try:
        return [str(item) for item in settings.get_lines(path, ())]
    except Exception:
        return []


async def _load_plugin_settings(services: Mapping[str, Any]) -> None:
    """仅从 Web 面板设置库载入运行设置。

    AstrBot 插件配置页不再是 N-Guard 的设置来源。先清空 Settings 中可能残留的
    框架配置，再用 SQLite 中已由 Web 面板保存的值替换。同一个 Settings 实例会被
    多个服务持有，因此必须就地更新。
    """
    settings = services.get("settings")
    store = services.get("store")
    if settings is None or store is None:
        return

    from features.settings_schema import default_settings

    # 即使历史 AstrBot 配置文件仍残留旧字段，启动也不把它们作为回退来源。
    # 原生配置页清空后，由内部 schema 提供默认值，再叠加面板已保存项。
    defaults = default_settings()
    settings.replace_values(defaults)
    try:
        saved = await store.load_settings()
        if not isinstance(saved, Mapping):
            raise TypeError("设置库返回值不是映射")
        saved_values = dict(saved)
        settings.replace_values({**defaults, **saved_values})
        #: ⚠️ 存储对象在装配阶段已构造，`_retention_days` 是构造期字段；
        #: 必须用 DB 设置再同步一次，否则维护任务会继续用构造时的保留期。
        updater = getattr(store, "set_retention_days", None)
        if callable(updater):
            try:
                updater(settings.get_int(
                    keys.ADV_STORAGE_RETENTION_DAYS, 90, minimum=1
                ))
            except Exception as exc:  # noqa: BLE001
                _log.warning(
                    "[N-Guard] 同步存储保留期失败（维护任务可能仍用旧的保留天数）：%s",
                    type(exc).__name__,
                )
        _log.info(
            "[N-Guard] 已从面板设置库载入 %d 项设置（其余使用内部默认值）",
            len(saved_values),
        )
    except Exception as exc:
        settings.replace_values(defaults)
        _log.warning(
            "[N-Guard] 载入面板设置库失败（清空外部配置并使用内部默认值）：%s",
            type(exc).__name__,
        )


async def _initialize_store(services: Mapping[str, Any]) -> None:
    """建库建表。

    失败只记告警不阻断启动 —— 但**必须显式告警**，
    否则"记录功能坏了"会完全不可见（旧项目最惨的一课）。
    """
    store = services.get("store")
    initialize = getattr(store, "initialize", None)
    if not callable(initialize):
        return
    ok = await initialize()
    if not ok:
        _log.warning(
            "[N-Guard] ⚠️ 持久化不可用：违规记录不会落盘，递增禁言将退化为每次都从 1 次算起。"
        )


async def _initialize_relay(services: Mapping[str, Any]) -> None:
    relay = services.get("relay")
    if relay is None:
        return
    await relay.ensure_initialized()


async def _relay_metrics_loop(services: Mapping[str, Any]) -> None:
    """每五秒批量落盘中转站统计，卸载时补写并关闭独立连接。"""
    while True:
        try:
            await asyncio.sleep(5.0)
            relay = services.get("relay")
            if relay is not None:
                await relay.flush_metrics()
        except asyncio.CancelledError:
            relay = services.get("relay")
            if relay is not None:
                try:
                    await relay.flush_metrics()
                    await relay.store.close()
                except Exception:
                    pass
            raise
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 中转站统计落盘失败（下次继续）：%s", type(exc).__name__)


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*SERVICES_CONFIG_KEYS)
    ctx.on_startup("store", _initialize_store)
    ctx.on_startup("plugin_settings", _load_plugin_settings)
    ctx.on_startup("relay", _initialize_relay)
    ctx.on_background("relay_metrics", lambda: _relay_metrics_loop(ctx.services))


SERVICES_FEATURE = FeatureSpec(
    name="services",
    provide=provide,
    install=install,
    description="基础设施服务：时钟 / 存储 / 邮件 / 模型端口",
)
