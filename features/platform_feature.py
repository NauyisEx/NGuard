"""平台适配功能 —— 按事件提供 QQ 开放平台端口。

为什么端口必须"按次提供"而不是装配期固定
----------------------------------------
QQ 开放平台的客户端对象来自 ``event.bot``，**每次事件才拿得到**。
把它固定在装配期会让多机器人实例直接不可用。

因此这里的服务是一个 **cache**（而不是一个端口）：它按
``(platform, platform_id)`` 缓存端口对象，同一个实例的事件复用同一个端口
（保留 bot 上的连接状态），不同实例天然隔离。

缓存键包含实例 id 这一点是刻意的 —— 旧项目踩过"两个 QQ 账号对同一条违规
各撤回一次"的坑，根因就是没做实例隔离。
"""

from __future__ import annotations

import asyncio
from typing import Any, Mapping

from adapters.qq_official import PlatformCache
from adapters.platform_ids import QQ_OFFICIAL_PLATFORMS
from core import keys
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from features.platform_instances import list_platform_instances, single_instance_id
from infra.event_dedup import (
    DEFAULT_MAX_ENTRIES,
    DEFAULT_TTL_SECONDS,
    EventDedup,
)

_log = get_logger()

#: 等平台实例出现的最长时间（秒）。QQ 官方适配器在 AstrBot 启动阶段注册实例，
#: 30 秒用于覆盖初始化延迟；再久没出现就说明没有活动实例，不该无限等下去。
WAIT_PLATFORM_READY_SECONDS = 30

#: 迁移完成后的巡检间隔（秒）。只做"内存检查 + 必要时一次计数查询"，开销极小。
PATROL_INTERVAL_SECONDS = 300

PLATFORM_CONFIG_KEYS: tuple[str, ...] = (
    keys.ADV_API_TIMEOUT_SECONDS,
    #: ⚠️ 这里**曾经**有 ``ADV_RECALL_WINDOW_SECONDS``（撤回前的年龄预检阈值）。
    #:    v0.47.0 连同适配器里那道预检一起删掉了：真机实测表明官方文档写的
    #:    "2 分钟撤回时限"**平台根本没执行**（150 / 300 / 600 秒的首次撤回、
    #:    5702 秒的撤回全部 ``ok``），那道预检**只可能**拦掉平台允许的撤回。
    #:    详见 ``features/moderation_common.RECALL_WINDOW_SECONDS`` 上方的实测表。
    keys.ADV_MUTE_HARD_CAP_SECONDS,
    keys.ADV_EVENT_DEDUP_TTL_SECONDS,
    keys.ADV_EVENT_DEDUP_MAX_ENTRIES,
)

#: 本插件支持的平台。改这里即可扩展（新增平台时同时加一个适配器）。
SUPPORTED_PLATFORMS: tuple[str, ...] = QQ_OFFICIAL_PLATFORMS


def provide(ctx: FeatureContext) -> None:
    ctx.provide("platforms", _build_platforms)
    ctx.provide("event_dedup", _build_event_dedup)


def _build_event_dedup(services: Mapping[str, Any]) -> EventDedup:
    """事件去重服务。

    存在的理由是一手事实：QQ 开放平台官方文档明确写着
    「相同 msg_id 可能重复推送」。没有它，一条违规被推两次就会
    **违规计数 +2、禁言提前升档**，而且不报任何错。
    """
    settings = services.get("settings")
    if settings is None:
        return EventDedup(enabled=False)
    return EventDedup(
        enabled=True,
        ttl_seconds=settings.get_int(
            keys.ADV_EVENT_DEDUP_TTL_SECONDS,
            DEFAULT_TTL_SECONDS,
            minimum=30,
        ),
        max_entries=settings.get_int(
            keys.ADV_EVENT_DEDUP_MAX_ENTRIES,
            DEFAULT_MAX_ENTRIES,
            minimum=100,
        ),
        clock=services.get("clock"),
    )


def _build_platforms(services: Mapping[str, Any]) -> PlatformCache:
    """构造平台端口缓存 —— 顺手装上**出站消息登记**回调。

    ⚠️ 出站登记为什么必须装在这里（2026-10-06，用户报「没法撤回自己的消息」）
    ---------------------------------------------------------------------
    机器人**自己发的**消息不会作为事件回推（平台行为），所以它不进
    ``raw_messages`` ⇒ 「引用撤回」按引用反查时查不到 ⇒ 用户撤不了自己
    机器人的消息。唯一可靠的登记时机是**发送成功的那一刻**
    （响应里带 message_id 与 ref_idx），而端口正是在这条构造路径上建的。
    挂在这里可以覆盖**全部四个发送点**（警告 / 命令回复 / 面板主动 / 面板被动），
    不必逐处加代码 —— 逐处加迟早漏一处，而漏掉的表现是"这条我撤不了"。
    """
    from features.outbound_archive import build_outbound_sink

    on_sent = build_outbound_sink(services)

    settings = services.get("settings")
    if settings is None:
        return PlatformCache(on_sent=on_sent)
    return PlatformCache(
        api_timeout=settings.get_float(
            keys.ADV_API_TIMEOUT_SECONDS, 10.0, minimum=1.0),
        mute_hard_cap_seconds=settings.get_int(
            keys.ADV_MUTE_HARD_CAP_SECONDS, 2_592_000, minimum=60),
        on_sent=on_sent,
    )


async def _migrate_platform_scope(services: Mapping[str, Any]) -> None:
    """升级迁移：把「多机器人实例」相关的历史数据补齐。

    两件事，都**只在当前恰好只有一个 QQ 官方机器人适配器实例**时做：

    1. **旧绑定回填**：``platform_id=''`` 的历史记录回填成那个唯一实例。
       理由：现在只有一条实例时，这个推断是**可靠的**（历史记录只可能来自它）。
       有多条时**不回填** —— 宁可让它显示「未知（历史记录）」，也**不许猜错**。
    2. **白名单自动启用**：``enabled_platform_ids`` 为空时自动启用那个唯一实例。
       理由：不这么做，老用户升级后插件会**整个哑掉**（空列表 = 一个都不管），
       而他们并没有做错什么。多实例时**不自动启用**，只发一条可操作的告警。

    ⚠️ 取舍（必须写清楚）：第 2 条意味着"单实例 + 手动清空白名单"在重启后会被
    再次自动启用。这是刻意的 —— "老用户升级后静默失效"比"清空后在单实例下被
    重新启用"严重得多；要彻底停用请用总开关 ``enabled``，那才是它的语义。
    """
    settings = services.get("settings")
    context = services.get("context")
    store = services.get("store")
    instances = list_platform_instances(context)
    only = single_instance_id(instances)

    if len(instances) > 1:
        _log.warning(
            "[N-Guard] 检测到 %d 个 QQ 开放平台机器人实例 —— 插件只处理"
            "「生效的机器人」白名单里的实例。若某个机器人没反应，请到控制台"
            "「群与绑定」→「生效的机器人」勾选它。",
            len(instances),
        )
        return

    if not only:
        # 没有实例（未初始化 / 测试环境）或多实例：都不做迁移，也不猜。
        return

    # (1) 旧绑定回填
    if store is not None:
        try:
            pending = await store.count_bindings_without_platform()
            if pending:
                changed = await store.backfill_binding_platform(only)
                if changed:
                    _log.info(
                        "[N-Guard] 升级迁移：已把 %d 条历史绑定归到唯一机器人实例 %s",
                        changed,
                        only,
                    )
        except Exception as exc:
            _log.warning("[N-Guard] 回填历史绑定的实例标识失败：%s", type(exc).__name__)

    # (2) 白名单为空 → 自动启用唯一实例
    if settings is None:
        return
    try:
        current = [str(x) for x in settings.get_items(keys.ENABLED_PLATFORM_IDS, ()) if x]
    except Exception as exc:
        _log.warning("[N-Guard] 读取生效机器人白名单失败：%s", type(exc).__name__)
        return
    # 白名单**在本机生效**吗？
    #
    # 只判"非空就返回"是不够的（2026-10-04 真机教训）：把插件目录连同 data/
    # 一起搬到另一台机器后，白名单里是**旧机器**的实例 id —— 对这台机器而言它
    # 等于"一个都不启用"，而平台范围门（priority=12）**排在命令门(20)之前**，
    # 于是连绑定命令都进不来，表现成"机器人完全不响应"。
    # 用户只会以为插件坏了 —— 因为原因码只出现在**每条消息**的留痕里，
    # 没人会想到去看"生效的机器人"白名单。
    # 所以：判成"在本机一个都对不上"时，走与"白名单为空"**完全相同**的处理。
    known = {
        str(item.get("id") or "") for item in instances if str(item.get("id") or "")
    }
    effective = [item for item in current if item in known]
    if effective:
        return
    if current:
        _log.warning(
            "[N-Guard] 「生效的机器人」白名单里的 %d 个实例（%s）**在本机都不存在**"
            " —— 它等于把插件整个关掉：平台范围门排在命令门之前，会拦下包括"
            "绑定命令在内的所有消息。"
            "最常见的原因是**把插件目录连同 data/ 一起搬到了另一台机器**，"
            "而白名单里是旧机器的实例标识。"
            "现按「白名单为空」处理，自动启用本机唯一实例 %s。",
            len(current),
            "、".join(current[:3]),
            only,
        )

    settings.replace_values(
        {**settings.as_dict(), keys.ENABLED_PLATFORM_IDS: [only]}
    )
    persisted = False
    if store is not None:
        try:
            persisted = bool(await store.save_settings({keys.ENABLED_PLATFORM_IDS: [only]}))
        except Exception as exc:
            _log.warning("[N-Guard] 保存生效机器人白名单失败：%s", type(exc).__name__)
    _log.info(
        "[N-Guard] 升级迁移：当前只有一个机器人实例，已自动启用 %s%s",
        only,
        "" if persisted else "（仅本次生效 —— 存储未就绪，重启后请到面板确认）",
    )


async def _wait_for_platform(
    context: Any, *, timeout_seconds: float, poll_seconds: float = 2.0
) -> list[dict[str, str]]:
    """等到实例出现，或超时。返回**最后一次**看到的实例清单（可能为空）。

    抽成独立函数是为了**可测**：真机那段是长驻循环，测试里没法跑完；
    而"等多久、什么时候放弃"正是最该被钉住的部分（它决定迁移跑不跑）。
    """
    waited = 0.0
    while True:
        instances = list_platform_instances(context)
        if instances or waited >= max(0.0, float(timeout_seconds)):
            return instances
        await asyncio.sleep(poll_seconds)
        waited += poll_seconds


async def _platform_scope_watchdog(services: Mapping[str, Any]) -> None:
    """等平台就绪后做一次迁移；之后低频巡检。**长驻，不自己结束。**

    为什么必须"等"（**真机踩出来的，这是本函数的全部理由**）
    ------------------------------------------------------
    AstrBot 的启动顺序是**先加载插件、再初始化平台适配器**：

    * ``core_lifecycle.py`` 里 ``plugin_manager.reload()``（→ 插件的启动钩子）
      **早于** ``platform_manager.initialize()``（→ 平台实例被 append 进 ``platform_insts``）。

    所以启动钩子跑的那一刻，``platform_insts`` **必然是空的** ——
    「只有一个实例就自动启用 + 回填历史绑定」这条迁移在真机上**从未执行过**，
    而且**重启多少次都一样**（顺序是固定的）。

    本任务补上这一环：等实例出现再迁移。

    全程见不到实例时**明确留痕**（不静默）—— 那通常意味着机器人在 AstrBot 里
    是停用状态（``enable=false``）。**那是合理配置**，所以只说事实、不发告警。
    """
    context = services.get("context")
    try:
        instances = await _wait_for_platform(
            context, timeout_seconds=WAIT_PLATFORM_READY_SECONDS
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _log.warning("[N-Guard] 等待平台就绪时出错：%s", type(exc).__name__)
        instances = []
    if instances:
        await _migrate_platform_scope(services)
    else:
        _log.warning(
            "[N-Guard] 启动后 %d 秒内没有见到任何 QQ 开放平台机器人实例 ——"
            "「自动启用唯一实例 + 回填历史绑定」这一步没有执行。"
            "若你在 AstrBot 里停用了机器人，这是**预期**的；"
            "启用它并重启 AstrBot 后本步骤会自动完成。",
            WAIT_PLATFORM_READY_SECONDS,
        )

    # 迁移之后仍长驻：低频巡检，覆盖"用户清空白名单 / 之后才启用平台"等情况。
    # 幂等，且开销极小（一次内存检查，必要时一次计数查询）。
    while True:
        await asyncio.sleep(PATROL_INTERVAL_SECONDS)
        try:
            await _migrate_platform_scope(services)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 平台范围巡检失败：%s", type(exc).__name__)


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*PLATFORM_CONFIG_KEYS)
    # 迁移要读已加载的分群/绑定库与框架实例清单，因此必须排在 services 之后。
    ctx.on_startup("platform_scope_migrate", _migrate_platform_scope)
    # ★ 真机修正：**启动钩子在平台初始化之前**，那时读不到任何实例 ——
    #   见 _platform_scope_watchdog 的说明。这个长驻任务负责"等平台就绪再迁移"。
    ctx.on_background(
        "platform_scope_watchdog", lambda: _platform_scope_watchdog(ctx.services)
    )


PLATFORM_FEATURE = FeatureSpec(
    name="platform",
    provide=provide,
    install=install,
    description="QQ 开放平台适配：按事件提供端口，按实例隔离",
)
