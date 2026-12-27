"""面板各视图的数据构造。

从 ``features/webui_feature.py`` 拆出（那支超出行数预算）。
拆分边界按「**取数据**」与「**挂路由**」划：

* 本模块：纯函数，只读服务、组装 JSON 结构 —— 可以脱离框架单测；
* ``webui_feature.py``：响应信封、路由注册、装配。

这样"页面显示什么"和"页面怎么连上"互不干扰，各自演进。
"""

from __future__ import annotations

import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Mapping

from core import keys
from core import wordlist_norm as wn
from core.idcard import count_valid_id_cards
from core.policy import from_global
from core.wordlist_detectors import DETECTOR_ID_CARD_18, is_id_card_detector
from features.webui_groups_view import build_groups
#: 群标识 → 可读名（备注/平台群名）与 images / violations / ops 三个视图**共用同一份**
#: 取数（定义在 ``webui_view_common``），避免"同一个群在 A 页有名字、在 B 页是 openid"。
from features.webui_view_common import (
    group_display_name,
    group_name_maps,
    hex_prefix as _hex_prefix,
    service_of as _service,
    short_ref as _short,
)
from infra.storage_hashes import SCOPE_GLOBAL
from infra.storage_pairings import STATUS_BOUND
from infra.sqlite_read import ReadBudgetExceeded, ReadCancelled

#: 违规记录视图搬到了 :mod:`features.webui_violation_view`（加分页后本文件到 410 行、
#: 超出 400 行预算）。这里**再导出**，路由装配与既有引用的 import 路径不变。
from features.webui_violation_view import (  # noqa: F401  (再导出)
    MAX_VIOLATION_PAGE,
    build_violations,
)

#: ``build_groups`` 已整体搬到 :mod:`features.webui_groups_view`（本文件已达
#: 400 行兜底上限，新增「同群多条绑定」提示只能拆文件）。这里**再导出**，
#: 路由装配与既有测试的 ``from features.webui_views import build_groups`` 不变。

# ---------------------------------------------------------------------------
# 各视图的数据构造（纯函数，便于单测）
# ---------------------------------------------------------------------------


async def build_overview(services: Mapping[str, Any]) -> dict[str, Any]:
    """总览：有效审核覆盖、需要处理的事项与今日记录。

    仅组装首页要呈现的状态，诊断用的历史明细由对应页面按需读取。
    """
    #: 总览只保留可能需要诊断的「未完整送审」通知状态，不再为首页读取累计去重计数。
    stats: dict[str, Any] = {}
    for name in ("truncation_notice",):
        service = _service(services, name)
        getter = getattr(service, "stats", None)
        if callable(getter):
            try:
                stats[name] = dict(getter())
            except Exception:
                stats[name] = {"error": "stats_failed"}

    store = _service(services, "store")
    # 版本与"后端是什么时候加载的" —— 用户要判断"我在面板里刷新之后
    # 看到的到底是新版还是旧版"，这两个字段是唯一的依据：
    # 页面刷新会重新读取状态，代码版本以 AstrBot 插件加载日志为准。
    try:
        from core.version import __version__, loaded_at

        version, loaded = __version__, float(loaded_at())
    except Exception:
        version, loaded = "", 0.0
    #: 快照**只取一次**：字典字面量里调两次会拿到两份（本项目忌讳"两处各算一遍"）。
    snap = _startup_notes()
    #: 今日统计与首页今日违规列表共用这一份本地自然日窗口。
    day_start = _today_start()
    day_end = float(time.time())
    today: dict[str, Any] = {}
    getter = getattr(store, "overview_today", None)
    if callable(getter):
        try:
            today = dict(await getter(day_start=day_start, now=day_end) or {})
        except Exception as exc:  # noqa: BLE001 统计失败不许白屏
            today = {"error": type(exc).__name__}
    #: 方案 B（v0.68.4）新增：往 today 里**只加新键、不改老键**。
    #: 每个子块在 helper 内部独立 try/except；这里再兜一层，保证总览绝不整页失败。
    try:
        today.update(await _overview_today_extras(
            store, services, day_start=day_start, day_end=day_end
        ))
    except Exception:  # noqa: BLE001 新字段失败不许影响老字段
        pass
    overview: dict[str, Any] = {
        "plugin": "astrbot_plugin_n_guard",
        "version": version,
        "loaded_at": loaded,
        "today": today,
        "day_start": day_start,
        "day_end": day_end,
        "day_timezone": _today_timezone(),
        "services": sorted(services),
        "stats": stats,
        "store_ready": bool(getattr(store, "ready", False)),
        "raw_archive_enabled": _raw_archive_enabled(_service(services, "settings")),
        #: ★ **启动自检的告警**（2026-10-16 加）。
        #:
        #: 为什么必须暴露：在此之前它们**只进日志、从不进面板** ——
        #: 于是用户遇到"消息在 AstrBot 控制台看得到、N-Guard 什么都不做"时，
        #: 在面板上**完全无从知道**插件当时正处于一个自己的自检已经报了 ⚠️⚠️ 的
        #: 坏状态（例如"模块被加载了两份"，热重载造成）。他只能看到"没反应"。
        #: 本项目口径：**把不可见的变成可见**。
        #:
        #: ``startup_notes`` 是**字符串列表**（每项含换行，直接是自检原文，
        #: 前端**不许**自己编成因）；``startup_notes_at`` 是取样时刻 ——
        #: 要让人知道这是"启动那一刻"的快照，不是实时值（刻意**不复算**，
        #: 见 ``features/startup_checks.startup_notes`` 的说明）。
        #: 自检还没跑完 / 没发现问题时是空列表 ⇒ 前端**不渲染**那一块。
        "startup_notes": snap["notes"],
        "startup_notes_at": snap["taken_at"],
        #: ★ **问题**与**提示**分开两个字段（2026-10-16 用户报）。
        #: 原来它们混在一起，于是"群成员名录已开启""原始消息留痕已开启"这类
        #: **正常的功能状态**被当成"发现的问题"报出来 —— 用户原话：
        #: 「为什么要把这种正常的功能设为发现的问题呢？」
        #: 把信息当问题报，真正的问题就会被淹没。前端据此分两栏渲染。
        "startup_problems": snap["problems"],
    }
    #: 方案 B（v0.68.4）新增块：每块独立 try/except —— 任何一块失败只让它自己是
    #: None/空，**绝不让整页 overview 失败**（与 today 的既有纪律一致）。
    #: 字段口径见本文件下方 ``_overview_*`` helper 的注释。
    try:
        overview["status"] = await _overview_status(services)
    except Exception:  # noqa: BLE001
        overview["status"] = None
    try:
        overview["backfill"] = await _overview_backfill(store)
    except Exception:  # noqa: BLE001
        overview["backfill"] = {"queued": None, "oldest_ts": None}
    try:
        overview["join"] = await _overview_join(store)
    except Exception:  # noqa: BLE001
        overview["join"] = {"pending": None}
    try:
        from features.webui_ocr import build_ocr_readiness
        overview["ocr"] = build_ocr_readiness(services)
    except Exception:  # noqa: BLE001
        overview["ocr"] = {"known": False, "reason": "status_unavailable"}
    return overview


# ---------------------------------------------------------------------------
# 方案 B（v0.68.4）：总览新字段的组装 —— 全部**只加不改**，逐个降级
# ---------------------------------------------------------------------------
#
# 最终口径（与 `_scratch/overview-contract-v0684.md` 对应；代码是唯一事实）：
#
# * ``status.platform``          —— ``features.webui_ops_platform.platform_state``
#   的 ready/reason/hint（与操作台同一判据，避免两处各判一次）；
# * ``status.groups.configured`` —— 分群策略快照里建过配置的群数
#   （``GroupPolicy.stats()['groups']``，取不到退回 ``layer.groups`` 长度）；
# * ``status.groups.bound``      —— ``group_bindings`` 里 ``status='bound'`` 的
#   记录数（``bindings.list_records()``，与「群与绑定」页同源）；
# * ``status.dry_run``           —— 全局 ``dry_run`` 开关；
# * ``status.dry_run_groups``    —— 群配置**没有** ``dry_run`` 字段（该开关只有全局
#   一份，见 infra/groupfields.FIELD_SPECS），因此拿不到 ⇒ 恒为 ``None``；
#   前端按"未知"显示，不猜；
# * 定时暂停与审核关闭分开统计，普通违规仅记录按当前群策略统计。
# * ``status.model``             —— 配置与服务加载状态，不做网络探测：
#   ``global_provider``/``global_fallback`` 是插件级默认；``group_override_count`` /
#   ``group_provider_count`` / ``group_fallback_total`` / ``vision_override_count``
#   是各群覆盖的统计（每群可不同主模型 + 有序降级链 + 审图模型，见 infra/groupfields.FIELD_SPECS）；
#   ``last_used`` 只是"最近一次实际调用"，与配置分开显示；``ready`` 要求判定模型已配置、
#   llm 服务已装配，而且启用大模型审核的绑定群都能解析到判定模型；
# * ``model_usage``              —— 今天**真实调用**按实际模型（``judge_calls.used_provider_id``）
#   聚合的成功/失败次数（用户拍板 B）。``None`` 表示 store 未就绪/查询失败；
#   ``items`` 按调用次数降序，``unknown`` 是旧留痕没记模型名的次数；⚠️ 是**调用次数**，不是消息条数；
# * ``today.action_ok/failed``   —— ``action_evidence`` 按 ``action`` + ``ok`` 分组；
#   窗口=今天 00:00 起；失败给 ``{}``（不把"查不到"伪装成 0 次）；
# * ``today.judge_ok/failed``    —— ``judge_calls.ok`` 计数；⚠️ 是**调用次数**，
#   不是消息条数（一次消息可能重试 / 降级 / 补判多次）；
# * ``today.by_group``           —— ``violations`` 按群 Top N（降序、同数按 group_ref
#   升序保证稳定），再补同窗口同群的动作数 / 失败数；label 由本文件用
#   ``group_name_maps`` 补（与违规页 / 图片页同一口径，不在 SQL 里另取一份）；
# * ``backfill.queued/oldest_ts`` —— ``judge_backfill`` 里 ``state='pending'`` 的
#   行数与最旧 ``created_ts``（补判队列，见 infra/storage_backfill）；
# * ``join.pending``             —— ``join_requests`` 里 ``status='pending'`` 的总数
#   （不含 ``processing``：那表示已有流程领走、正在调平台，算进来会重复提示）；
# * ``storage.db_bytes``         —— ``n_guard.db`` 文件字节数；
#   ``retention_days``           —— 全局 ``advanced.storage_retention_days``。


async def _overview_today_extras(
    store: Any, services: Mapping[str, Any], *, day_start: float, day_end: float
) -> dict[str, Any]:
    """``today`` 的新增键（动作/判定/分群）。**永不抛** —— 单项失败给空/None。"""
    extra: dict[str, Any] = {
        "action_ok": None,
        "action_failed": None,
        "disposed_ok_messages": None,
        "disposed_failed_messages": None,
        "disposed_skipped_messages": None,
        "judge_ok": None,
        "judge_failed": None,
        "by_group": [],
    }
    if store is None:
        return extra

    getter = getattr(store, "overview_action_stats", None)
    if callable(getter):
        try:
            pair = await getter(day_start=day_start, now=day_end)
        except Exception:  # noqa: BLE001
            pair = None
        if isinstance(pair, (tuple, list)) and len(pair) == 2:
            extra["action_ok"] = dict(pair[0] or {})
            extra["action_failed"] = dict(pair[1] or {})

    getter = getattr(store, "overview_disposition_stats", None)
    if callable(getter):
        try:
            stats = await getter(day_start=day_start, now=day_end)
        except Exception:  # noqa: BLE001
            stats = None
        if isinstance(stats, Mapping):
            extra["disposed_ok_messages"] = int(stats.get("ok_messages") or 0)
            extra["disposed_failed_messages"] = int(stats.get("failed_messages") or 0)
            extra["disposed_skipped_messages"] = int(stats.get("skipped_messages") or 0)

    getter = getattr(store, "overview_judge_stats", None)
    if callable(getter):
        try:
            pair = await getter(day_start=day_start, now=day_end)
        except Exception:  # noqa: BLE001
            pair = None
        if isinstance(pair, (tuple, list)) and len(pair) == 2:
            extra["judge_ok"] = int(pair[0] or 0)
            extra["judge_failed"] = int(pair[1] or 0)

    getter = getattr(store, "overview_by_group", None)
    if callable(getter):
        try:
            rows = await getter(day_start=day_start, now=day_end, limit=5)
        except Exception:  # noqa: BLE001
            rows = None
        if isinstance(rows, list) and rows:
            #: label 用**面板统一映射**补（备注 > 平台群名 > 空串），拿不到就空串 ——
            #: 与违规页 / 图片页同源，避免"同一个群在 A 页有名、B 页是 openid"。
            try:
                labels, names = await group_name_maps(services)
            except Exception:  # noqa: BLE001
                labels, names = {}, {}
            enriched: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                item = dict(row)
                item["label"] = group_display_name(
                    item.get("group_ref"), labels, names
                )
                enriched.append(item)
            extra["by_group"] = enriched
    return extra


async def _overview_status(services: Mapping[str, Any]) -> dict[str, Any]:
    """``status`` 块。**永不抛** —— 每个子项各自降级为 None/默认值。"""
    status: dict[str, Any] = {
        "platform": {"ready": False, "reason": "", "hint": ""},
        "groups": {
            "configured": None, "bound": None, "review_enabled": None,
            "local_only": None, "llm_enabled": None, "review_disabled": None,
            "dry_run_groups": None, "record_only_groups": None,
            "review_scheduled_pause": None,
        },
        "dry_run": None,
        "dry_run_groups": None,
        "model": {},
    }
    # ① 平台连接状态：直接复用操作台那份判据（两处各写一份必然漂移）
    try:
        from features.webui_ops_platform import platform_state

        state = platform_state(services) or {}
        status["platform"] = {
            "ready": bool(state.get("ready")),
            "reason": str(state.get("reason") or ""),
            "hint": str(state.get("hint") or ""),
        }
    except Exception:  # noqa: BLE001
        pass

    settings = _service(services, "settings")
    policies = _service(services, "group_policies")

    # 已配置的群及其标识
    refs: tuple[str, ...] = ()
    try:
        layer = getattr(policies, "layer", None)
        raw_refs = getattr(layer, "groups", ()) if layer is not None else ()
        refs = tuple(str(ref) for ref in (raw_refs or ()) if str(ref))
    except Exception:  # noqa: BLE001
        refs = ()
    if policies is not None:
        try:
            stats_getter = getattr(policies, "stats", None)
            snap = stats_getter() if callable(stats_getter) else None
            if isinstance(snap, Mapping) and snap.get("groups") is not None:
                status["groups"]["configured"] = int(snap.get("groups"))
        except Exception:  # noqa: BLE001
            pass
    if status["groups"]["configured"] is None and refs:
        status["groups"]["configured"] = len(refs)

    # ③ 已绑定群数：与「群与绑定」页同源（group_bindings.status='bound'）
    bindings = _service(services, "bindings")
    list_records = getattr(bindings, "list_records", None)
    bound_refs: list[str] | None = None
    missing_llm_model_groups: int | None = None
    if callable(list_records):
        try:
            records = await list_records() or []
            bound_refs = []
            seen_refs: set[str] = set()
            for record in records:
                if not isinstance(record, Mapping):
                    continue
                if str(record.get("status") or "") != STATUS_BOUND:
                    continue
                ref = str(record.get("group_ref") or "").strip()
                if ref and ref not in seen_refs:
                    seen_refs.add(ref)
                    bound_refs.append(ref)
            status["groups"]["bound"] = len(bound_refs)
        except Exception:  # noqa: BLE001
            status["groups"]["bound"] = None

    # ④ 全局演练开关（群级没有该字段 ⇒ dry_run_groups 保持 None）
    if settings is not None:
        try:
            status["dry_run"] = bool(settings.get_bool(keys.DRY_RUN, False))
        except Exception:  # noqa: BLE001
            status["dry_run"] = None

    # Count the policy that the message pipeline would actually apply to each
    # bound group. A policy row alone does not mean review is enabled.
    if bound_refs is not None and settings is not None and policies is not None:
        layer = getattr(policies, "layer", None)
        apply_policy = getattr(layer, "apply", None)
        if callable(apply_policy):
            try:
                baseline = from_global(settings)
                counts = {
                    "review_enabled": 0,
                    "local_only": 0,
                    "llm_enabled": 0,
                    "llm_model_missing": 0,
                    "review_disabled": 0,
                    "dry_run_groups": 0,
                    "record_only_groups": 0,
                    "review_scheduled_pause": 0,
                }
                for ref in bound_refs:
                    effective = apply_policy(
                        baseline, SimpleNamespace(group_ref=ref), settings
                    )
                    available = bool(
                        getattr(effective, "enabled", False)
                        and getattr(effective, "group_configured", False)
                    )
                    if available and not getattr(effective, "review_schedule_active", True):
                        counts["review_scheduled_pause"] += 1
                        continue
                    if not available or not getattr(effective, "review_enabled", False):
                        counts["review_disabled"] += 1
                        continue
                    counts["review_enabled"] += 1
                    if bool(getattr(effective, "llm_enabled", False)):
                        counts["llm_enabled"] += 1
                        primary = str(getattr(effective, "judge_provider_id", "") or "").strip()
                        fallback = getattr(effective, "judge_fallback_providers", ()) or ()
                        if isinstance(fallback, str):
                            fallback = tuple(item for item in fallback.replace(",", " ").split() if item)
                        if not primary and not fallback:
                            counts["llm_model_missing"] += 1
                    else:
                        counts["local_only"] += 1
                    if bool(getattr(effective, "dry_run", False)):
                        counts["dry_run_groups"] += 1
                    if not getattr(effective, "actions", ()):
                        counts["record_only_groups"] += 1
                status["groups"].update(counts)
                status["dry_run_groups"] = counts["dry_run_groups"]
                missing_llm_model_groups = counts["llm_model_missing"]
            except Exception:  # noqa: BLE001 preserve unknown rather than report a false zero
                pass

    # The overview warning needs the model configuration facts the frontend
    # consumes. Keep this independently guarded so a model status failure does
    # not hide group coverage or break the rest of the overview.
    try:
        model = _overview_model(services, settings, policies, refs)
        model["service_ready"] = _service(services, "llm") is not None
        model["groups_missing_judge_model"] = missing_llm_model_groups
        model["ready"] = bool(
            model["service_ready"]
            and model["configured"]
            and missing_llm_model_groups == 0
        )
        status["model"] = model
    except Exception:  # noqa: BLE001 preserve unknown rather than report a false state
        status["model"] = {}

    return status


def _overview_model(
    services: Mapping[str, Any],
    settings: Any,
    policies: Any,
    refs: tuple[str, ...],
) -> dict[str, Any]:
    """``status.model``：**配置事实**（v0.69.1 A）。

    口径（为什么不是一个名字）：设计上**每个群**都可以配自己的主判定模型
    ``judge_provider_id``、有序降级链 ``judge_fallback_providers``、审图模型
    ``vision_provider_id``（见 ``infra/groupfields.FIELD_SPECS``），全局只是默认值。
    因此总览必须回答"全局默认是什么、多少群有覆盖、降级链/审图覆盖多少"，
    而不是从某个群里随便挑一个名字冒充"判定模型"。

    ``ready`` only describes local configuration and service assembly. It does not
    make an external model request or claim that a provider is reachable.

    Returns:
        ``{ready, configured, service_ready, global_provider, global_fallback,
        group_override_count, group_provider_count, group_fallback_total,
        vision_override_count, last_used}``。
    """
    global_provider = ""
    global_fallback: tuple[str, ...] = ()
    if settings is not None:
        try:
            global_provider = str(
                settings.get_str(keys.JUDGE_PROVIDER_ID, "") or ""
            ).strip()
        except Exception:  # noqa: BLE001
            global_provider = ""
        try:
            global_fallback = tuple(
                str(item)
                for item in settings.get_lines(keys.JUDGE_FALLBACK_PROVIDERS, ()) or ()
                if str(item)
            )
        except Exception:  # noqa: BLE001
            global_fallback = ()

    group_primary: list[str] = []
    group_override_count = 0
    group_fallback_total = 0
    vision_override_count = 0
    overrides_of = getattr(policies, "overrides", None) if policies is not None else None
    if callable(overrides_of):
        for ref in refs:
            try:
                overrides = overrides_of(ref) or {}
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(overrides, Mapping):
                continue
            primary = str(overrides.get("judge_provider_id") or "").strip()
            fallback_raw = overrides.get("judge_fallback_providers") or ()
            #: 存量值可能是 list/tuple，也可能是历史写成逗号串 —— 两种都数进去，不静默吞。
            if isinstance(fallback_raw, str):
                fallback_items = tuple(
                    item for item in fallback_raw.replace(",", " ").split() if item
                )
            else:
                fallback_items = tuple(str(item) for item in fallback_raw if str(item))
            vision = str(overrides.get("vision_provider_id") or "").strip()
            if primary:
                group_primary.append(primary)
            group_fallback_total += len(fallback_items)
            if vision:
                vision_override_count += 1
            if primary or fallback_items or vision:
                group_override_count += 1

    llm = _service(services, "llm")
    last_used = ""
    if llm is not None:
        try:
            last_used = str(getattr(llm, "last_used", "") or "").strip()
        except Exception:  # noqa: BLE001
            last_used = ""

    configured = bool(global_provider or global_fallback or group_primary or group_fallback_total)
    service_ready = llm is not None
    return {
        #: ``ready`` = LLM 服务已装配且存在判定模型配置；最近使用记录不能代替配置状态。
        "ready": bool(service_ready and configured),
        "service_ready": service_ready,
        "configured": configured,
        "global_provider": global_provider,
        "global_fallback": list(global_fallback),
        "group_override_count": group_override_count,
        "group_provider_count": len(set(group_primary)),
        "group_fallback_total": group_fallback_total,
        "vision_override_count": vision_override_count,
        "last_used": last_used,
    }


async def _overview_model_usage(
    store: Any, *, day_start: float, day_end: float | None = None
) -> dict[str, Any] | None:
    """``model_usage``：今天按实际模型聚合的调用次数（v0.69.1 B）。**永不抛**。"""
    if store is None or not getattr(store, "ready", False):
        return None
    getter = getattr(store, "overview_provider_usage", None)
    if not callable(getter):
        return None
    try:
        kwargs = {"day_start": day_start, "limit": 5}
        if day_end is not None:
            kwargs["now"] = day_end
        data = await getter(**kwargs)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, Mapping):
        return None
    items: list[dict[str, Any]] = []
    for row in data.get("items") or []:
        if not isinstance(row, Mapping):
            continue
        items.append(
            {
                "provider": str(row.get("provider") or ""),
                "ok": int(row.get("ok") or 0),
                "failed": int(row.get("failed") or 0),
                "total": int(row.get("total") or 0),
            }
        )
    total = data.get("total")
    if total is None:
        total = sum(item["total"] for item in items)
    return {
        "items": items,
        "total": int(total),
        "model_count": int(data.get("model_count") or 0),
        "unknown": int(data.get("unknown") or 0),
    }


async def _overview_backfill(store: Any) -> dict[str, Any]:
    """``backfill`` 块：补判队列待处理数 + 最旧入队时间。"""
    block: dict[str, Any] = {"queued": None, "oldest_ts": None}
    getter = getattr(store, "overview_backfill", None)
    if not callable(getter):
        return block
    try:
        data = await getter()
    except Exception:  # noqa: BLE001
        return block
    if not isinstance(data, Mapping):
        return block
    queued = data.get("queued")
    if isinstance(queued, int) and not isinstance(queued, bool):
        block["queued"] = queued
    oldest = data.get("oldest_ts")
    if isinstance(oldest, (int, float)) and not isinstance(oldest, bool):
        block["oldest_ts"] = float(oldest)
    return block


async def _overview_join(store: Any) -> dict[str, Any]:
    """``join`` 块：入群申请待处理数（``None`` = 读不到）。"""
    block: dict[str, Any] = {"pending": None}
    getter = getattr(store, "overview_join_pending", None)
    if not callable(getter):
        return block
    try:
        value = await getter()
    except Exception:  # noqa: BLE001
        return block
    if isinstance(value, int) and not isinstance(value, bool):
        block["pending"] = value
    return block


async def _overview_storage(store: Any, settings: Any) -> dict[str, Any]:
    """``storage`` 块：数据库文件字节数 + 违规记录保留天数。"""
    block: dict[str, Any] = {"db_bytes": None, "retention_days": None}
    getter = getattr(store, "overview_db_bytes", None)
    if callable(getter):
        try:
            value = await getter()
        except Exception:  # noqa: BLE001
            value = None
        if isinstance(value, int) and not isinstance(value, bool):
            block["db_bytes"] = value
    if settings is not None:
        try:
            block["retention_days"] = int(
                settings.get_int(keys.ADV_STORAGE_RETENTION_DAYS, 90, minimum=1)
            )
        except Exception:  # noqa: BLE001
            block["retention_days"] = None
    return block


def _today_start() -> float:
    """今天 00:00（**服务器本地时区**）的 epoch 秒。

    为什么不用"最近 24 小时"：用户问的是"今天出了什么事"，滚动窗口会把昨天的尾巴
    混进来；面板上会写明"今天 00:00 起"，口径必须与文案一致。
    """
    import datetime as _dt

    now = _dt.datetime.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return float(start.timestamp())


def _today_timezone() -> str:
    """Return the server timezone name used for the natural-day counters."""
    try:
        return datetime.now().astimezone().tzname() or "服务器本地时区"
    except Exception:
        return "服务器本地时区"


def _raw_archive_enabled(settings: Any) -> bool | None:
    if settings is None:
        return None
    try:
        return bool(settings.get_bool(keys.RAW_ARCHIVE_ENABLE, True))
    except Exception:
        return None


def _startup_notes() -> dict[str, Any]:
    """启动自检快照（问题 / 提示）。取不到一律返回空（面板不报错、也不画空壳）。

    ⚠️ 刻意**不接受 services**：这份快照来自 ``features.startup_checks`` 的
    模块内状态（启动钩子写、面板读），**只有一份**。让它看起来"依赖本次装配"
    会诱导后来的人以为可以从这里复算 —— 而复算会与日志不一致。
    """
    try:
        from features.startup_checks import startup_notes

        snap = startup_notes()

        def _clean(items: Any) -> list[str]:
            return [str(x) for x in (items or ()) if str(x).strip()]

        return {
            "problems": _clean(snap.get("problems")),
            "notes": _clean(snap.get("notes")),
            "taken_at": float(snap.get("taken_at") or 0.0),
        }
    except Exception:
        return {"problems": [], "notes": [], "taken_at": 0.0}


def _counters(services: Mapping[str, Any]) -> dict[str, int]:
    """取跳过计数快照。取不到一律返回空表（面板显示"暂无数据"，不报错）。

    ``counters`` 由 ``main.py`` 注入（是一个可调用对象而不是 dict）——
    这样面板每次请求都拿到**当时**的值，而不是启动那一刻的拷贝。
    """
    getter = _service(services, "counters")
    if not callable(getter):
        return {}
    try:
        raw = getter()
    except Exception:
        return {}
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, int] = {}
    for key, value in raw.items():
        try:
            out[str(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return out


#: ``match_level`` 里"跟随全局默认"的哨兵值（与数据层同一口径）。
FOLLOW_GLOBAL_LEVEL = -1


def _default_match_level(services: Mapping[str, Any]) -> int:
    """全局默认档位（``advanced.wordlist_match_level``，非法值折回默认）。

    优先问已装配的匹配层（它已把配置读成合法档位），拿不到再直接读设置；
    都没有 ⇒ ``core.wordlist_norm.DEFAULT_LEVEL``。
    """
    matcher = _service(services, "wordlist")
    getter = getattr(matcher, "level", None)
    if callable(getter):
        try:
            return int(getter())
        except Exception:
            pass
    settings = _service(services, "settings")
    getter = getattr(settings, "get_int", None)
    if callable(getter):
        try:
            raw = getter(keys.ADV_WORDLIST_MATCH_LEVEL, wn.DEFAULT_LEVEL)
            return wn.level_of(raw, wn.DEFAULT_LEVEL)
        except Exception:
            pass
    return wn.DEFAULT_LEVEL


def _level_fields(raw: Any, default_level: int) -> dict[str, Any]:
    """一行词表的三个档位字段：库值 / 实际生效 / 一句人话。

    ``match_level`` 为 ``-1``（或缺列）⇒ 跟随全局。**不许**写成 ``int(raw or -1)``：
    严格档 ``0`` 会被 ``or`` 当假值吞掉（``core/wordlist_norm`` 里也有同一条告诫）。
    """
    try:
        stored = int(raw)
    except (TypeError, ValueError):
        stored = FOLLOW_GLOBAL_LEVEL
    if stored < 0:
        effective = int(default_level)
        note = f"跟随全局（{effective}）"
    else:
        effective = wn.level_of(stored)
        #: 短名从 ``LABELS`` 切出来（"2 去噪 + 繁简归一：…" ⇒ "2 去噪 + 繁简归一"）——
        #: 档位中文文案**只有** ``core.wordlist_norm`` 一份，这里不另抄。
        note = f"自定义（{wn.LABELS[effective].split('：', 1)[0]}）"
    return {"match_level": stored, "effective_level": effective, "level_note": note}


def _level_options(default_level: int) -> list[dict[str, Any]]:
    """下拉选项：``-1`` 跟随全局 + 0..3 四档（文案逐字取自 ``LABELS``）。"""
    options: list[dict[str, Any]] = [{
        "value": FOLLOW_GLOBAL_LEVEL,
        "label": f"跟随全局（当前 {int(default_level)}）",
    }]
    options.extend(
        {"value": index, "label": label} for index, label in enumerate(wn.LABELS)
    )
    return options


async def configured_groups(services: Mapping[str, Any]) -> list[dict[str, str]]:
    """面板「选定群」多选用的群清单（**唯一实现**）。

    词表页与图片黑名单页都调它 —— 两页如果各写一遍，迟早出现
    "同一个群在 A 页有名字、在 B 页还是一串 openid"。

    只收 ``can_configure`` 的群（不能在面板配置的群，选了也没处改它的策略）。
    取不到群清单**不抛**：只影响多选框的可选项，页面照常打开。
    """
    groups: list[dict[str, str]] = []
    try:
        built = await build_groups(services)
        for row in built.get("groups", []):
            ref = str(row.get("group_ref") or "")
            if ref and row.get("can_configure"):
                #: label = 备注、name = 平台群名 —— 与 ``build_groups`` 同一形态一并转发。
                groups.append({
                    "group_ref": ref,
                    "label": str(row.get("label") or ""),
                    "name": str(row.get("name") or ""),
                })
    except Exception:  # noqa: BLE001
        groups = []
    return groups


async def build_words_lists(services: Mapping[str, Any]) -> dict[str, Any]:
    """**全部词表定义**（列表页）—— 新词表系统的唯一列表来源。

    每份表带 ``targets`` / ``entry_count``（由数据层 ``list_defs`` 挂好），
    面板据此渲染「名字 / 词条数 / 生效范围 / 后果摘要 / 强制 / 开关」。

    ★ 未就绪 ⇒ ``ready:false`` + ``message``，**绝不**返回空数组冒充"没有"。

    同时带上 ``groups``（已配置群，供「选定群」多选）—— 前端不自己算群清单。
    """
    store = _service(services, "store")
    #: 档位下拉与"跟随全局"的当前值**不依赖**词表数据 —— 未就绪也照样给，
    #: 这样前端拿到的响应形状恒定（不用为"失败时没有 level_options"另写分支）。
    default_level = _default_match_level(services)
    level_meta = {
        "default_level": int(default_level),
        "level_options": _level_options(default_level),
    }
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "lists": [], "groups": [], "message": "存储未就绪", **level_meta}
    lister = getattr(store, "list_defs", None)
    if not callable(lister):
        return {
            "ready": False, "lists": [], "groups": [],
            "message": "存储不支持词表定义（版本过旧？）", **level_meta,
        }
    try:
        lists = [dict(item) for item in await lister()]
    except Exception as exc:
        return {
            "ready": False,
            "lists": [],
            "groups": [],
            "message": f"读取词表失败：{type(exc).__name__}",
            **level_meta,
        }

    #: 每行补「库里的档位 / 实际生效档位 / 一句人话」—— 前端据此让用户一眼看出
    #: "这张表是不是自己设了档位"。已有字段一个不动（别的测试与前端在吃）。
    for item in lists:
        item.update(_level_fields(item.get("match_level", FOLLOW_GLOBAL_LEVEL), default_level))

    #: 群清单一处实现（`configured_groups`），图片黑名单页调的是同一个。
    #: 取不到时它返回 []：只影响"选定群"的可选项，页面照常打开。
    groups = await configured_groups(services)
    return {
        "ready": True, "lists": lists, "groups": groups, "message": "",
        #: ★ 档位下拉的唯一来源（含"跟随全局"）。文案由 ``core.wordlist_norm.LABELS``
        #: 生成，前端拿到就用；拿不到时才用短文案兜底。
        **level_meta,
    }



async def build_images(services: Mapping[str, Any], *, limit: int = 100) -> dict[str, Any]:
    blacklist = _service(services, "image_blacklist")
    if blacklist is None:
        return {"rows": [], "count": 0}
    #: ★ 优先用 `panel_entries`：它内部按**当前模型**（分表 / 旧表）取条目，
    #: 判据与匹配层同源。直接用 `entries` 的话，迁移后新加的条目**永远不出现在
    #: 面板上**（它读的是旧表），用户既看不到也删不掉 —— 而匹配其实在拦，
    #: 于是表现成"我拉黑了，列表里没有"。
    getter = getattr(blacklist, "panel_entries", None)
    if not callable(getter):
        getter = getattr(blacklist, "entries", None)
    if not callable(getter):
        return {"rows": [], "count": 0}
    try:
        rows = list(await getter())[: max(1, min(500, int(limit)))]
    except Exception:
        return {"rows": [], "count": 0}
    #: 作用域/来源里的群标识 → 可读名（**只取一次**，整页共用）。
    labels, names = await group_name_maps(services)
    out: list[dict[str, Any]] = []
    for row in rows:
        scope = str(row.get("scope") or "")
        if scope == SCOPE_GLOBAL:
            scope_kind, scope_label = "global", ""
        else:
            #: 分群作用域：能翻出「群名或备注」才算 group，否则是 unknown
            #: （历史群 / 已解绑群 —— 界面要如实显示「（未知群）」而不是假装认识）。
            resolved = group_display_name(scope, labels, names)
            scope_kind = "group" if resolved else "unknown"
            scope_label = resolved
        out.append(
            {
                # hash_short 是**给人看的**：中间省略，一眼能认出是哪一条。
                "hash_short": _short(str(row.get("hash") or "")),
                # hash_prefix 是**给接口用的**：纯十六进制，能直接拿去删除。
                #
                # 为什么必须分成两个字段：一开始只有 hash_short，它为了让界面好看
                # 把中间省略成 "…"。面板上「移除」按钮把 hash_short 递给后端时，
                # 后端按十六进制前缀去匹配 —— 带省略号的字符串永远匹配不到，
                # 于是"按钮点了没反应"。这类"展示了但不能用"的字段是最典型的陷阱，
                # 所以显示用的与操作用的必须是两个字段。
                "hash_prefix": _hex_prefix(str(row.get("hash") or "")),
                "hash_len": len(str(row.get("hash") or "")),
                #: 这条**有没有**可用于相似比对的感知指纹 —— 面板据此显示"可跨转码命中/仅精确"。
                #: 只回布尔，不回指纹原文：它对使用者没有意义，
                #: 而"这条为什么换账号发还是能过"才是他真正要判断的事。
                "has_phash": bool(row.get("phash")),
                "scope": scope,
                #: 前端据此选文案：「全局」/ ``scope_label`` / 「（未知群）」。
                "scope_kind": scope_kind,
                "scope_label": scope_label,
                #: 来源群（哪条路把它拉黑的）—— ⚠️ **可选列**：数据层可能还没加
                #: ``source_ref``。这里**防御式读取**，缺列时给空串，绝不因此崩；
                #: 空串 = 没记来源（旧数据 / 全局拉黑），界面要**如实说**，不假装有值。
                "source_label": group_display_name(row.get("source_ref"), labels, names),
                "note": str(row.get("note") or ""),
            }
        )
    return {"rows": out, "count": len(out)}


async def build_list_entries_page(
    services: Mapping[str, Any],
    *,
    list_id: int,
    offset: int = 0,
    limit: int = 100,
    query: str = "",
) -> dict[str, Any]:
    """某份词表的**词条分页浏览 + 搜索**（按 ``list_id``，新模型没有 ``kind``）。

    为什么必须分页：词表可能几十万条，一次全量返回会把浏览器与事件循环一起拖死。
    分页与搜索都在 SQL 里做（``storage_wordlists.list_entries``）。
    """
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "entries": [], "total": 0, "message": "存储未就绪"}
    getter = getattr(store, "list_entries", None)
    if not callable(getter):
        return {"ready": False, "entries": [], "total": 0, "message": "存储不支持词条读取"}
    safe_limit = max(1, min(500, int(limit)))
    safe_offset = max(0, int(offset))
    try:
        rows, total = await getter(
            int(list_id), offset=safe_offset, limit=safe_limit, query=query
        )
    except Exception as exc:
        return {
            "ready": False,
            "entries": [],
            "total": 0,
            "message": f"读取失败：{type(exc).__name__}",
        }
    return {
        "ready": True,
        "list_id": int(list_id),
        "query": query,
        "offset": safe_offset,
        "limit": safe_limit,
        "entries": [dict(row) for row in rows],
        "total": int(total),
    }



#: 单份词表试算**最多扫多少条历史消息**（与 ``matcher.preview_hits`` 默认一致）。
LIST_PREVIEW_MAX_TEXTS = 500


async def build_list_preview(
    services: Mapping[str, Any], *, list_id: int, max_texts: int = LIST_PREVIEW_MAX_TEXTS
) -> dict[str, Any]:
    """单份词表的**纯只读**试算：生效条数 + 近若干条历史的预计命中。

    ★ 不许写库、不许触发任何动作。未就绪 ⇒ ``ready:false`` + ``message``，
    **绝不**返回看起来像"0 条"的假数据。

    历史正文取自只读的 ``store.list_raw_texts``（**完整送审文本**，不是 120 字摘要
    —— 摘要会漏掉第 121 字之后的命中，给出假信心）。命中判定走
    ``matcher.preview_hits``（与真实命中**同源**）。
    """
    matcher = _service(services, "wordlist")
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "message": "存储未就绪，无法预计算"}
    definition = None
    getter = getattr(store, "get_def", None)
    if callable(getter):
        try:
            definition = await getter(int(list_id))
        except Exception:
            definition = None
    if isinstance(definition, Mapping) and is_id_card_detector(definition):
        lister = getattr(store, "list_raw_texts", None)
        if not callable(lister):
            return {"ready": False, "message": "存储不支持读取历史消息正文，无法预计算"}
        cap = max(1, min(LIST_PREVIEW_MAX_TEXTS, int(max_texts)))
        try:
            raw_texts = list(await lister(group_ref="", limit=cap, direction="in"))
            counter = getattr(store, "count_raw_messages", None)
            total = int(await counter(group_ref="")) if callable(counter) else len(raw_texts)
        except Exception as exc:
            return {"ready": False, "message": f"读取历史消息失败：{type(exc).__name__}"}
        texts = [str(text).strip() for text in raw_texts if str(text).strip()]
        hit_messages = sum(1 for text in texts if count_valid_id_cards(text) > 0)
        return {
            "ready": True,
            "list_id": int(list_id),
            "detector_type": DETECTOR_ID_CARD_18,
            "level": 0,
            "level_label": "内置规则",
            "channels": {"strict": 0, "cjk": 0, "numeric": 0},
            "effective_count": 1,
            "truncated": False,
            "scanned": len(texts),
            "capped": total > cap,
            "hit_messages": int(hit_messages),
            "hit_words": {},
            "message": "",
        }
    if matcher is None or not getattr(matcher, "ready", False):
        return {"ready": False, "message": "词表服务未就绪，无法预计算"}
    lister = getattr(store, "list_raw_texts", None)
    if not callable(lister):
        return {"ready": False, "message": "存储不支持读取历史消息正文，无法预计算"}

    cap = max(1, min(LIST_PREVIEW_MAX_TEXTS, int(max_texts)))
    try:
        raw_texts = list(await lister(group_ref="", limit=cap, direction="in"))
        counter = getattr(store, "count_raw_messages", None)
        total = int(await counter(group_ref="")) if callable(counter) else len(raw_texts)
    except Exception as exc:
        return {"ready": False, "message": f"读取历史消息失败：{type(exc).__name__}"}

    texts = [str(text).strip() for text in raw_texts]
    texts = [text for text in texts if text]
    try:
        preview = await matcher.preview_hits(int(list_id), texts=texts, max_texts=cap)
        effective, truncated = await matcher.effective_count(int(list_id))
    except Exception as exc:
        return {"ready": False, "message": f"预计算失败：{type(exc).__name__}"}

    return {
        "ready": True,
        "list_id": int(list_id),
        #: ★ 试算用的**档位**必须一起交出来：不然"命中 0 条"到底是没配词还是档位不对，
        #: 用户无从判断（同一个判据、不同档位，结果可以完全不同）。
        "level": int(preview.get("level") or 0),
        "level_label": str(preview.get("level_label") or ""),
        "channels": dict(preview.get("channels") or {}),
        "effective_count": int(effective),
        "truncated": bool(truncated),
        "scanned": int(preview.get("scanned") or 0),
        #: 历史总条数超过本次扫描上限就如实报截断（不许静默少算）。
        "capped": bool(preview.get("capped")) or total > cap,
        "hit_messages": int(preview.get("hit_messages") or 0),
        "hit_words": dict(preview.get("hit_words") or {}),
        "message": "",
    }



async def build_evidence_list(
    services: Mapping[str, Any], *, group_ref: str = "", limit: int = 50,
    offset: int = 0, snapshot_id: Any = None, before_id: Any = None,
    after_id: Any = None, cancel_event: Any = None, known_count: Any = None
) -> dict[str, Any]:
    """动作执行证据（分页）。**只读**。

    存储未就绪 / 不支持 ⇒ ``ready:false`` + ``message``（**不**返回空数组冒充"没有"）。

    当前页先返回；精确总数由 :func:`build_evidence_count` 独立取得。两个查询
    使用相同群条件，但只读连接彼此分离。读取被取消或超过预算时不能伪装成空页。
    """
    if not isinstance(services, Mapping):
        return {"ready": False, "rows": [], "has_more": False, "message": "服务参数无效"}
    if group_ref is None:
        group = ""
    elif isinstance(group_ref, str):
        group = group_ref.strip()
    else:
        return {"ready": False, "rows": [], "has_more": False, "message": "群标识格式无效"}
    if len(group) > 512:
        return {"ready": False, "rows": [], "has_more": False, "message": "群标识过长"}
    try:
        if isinstance(limit, bool) or isinstance(offset, bool):
            raise ValueError("boolean pagination parameter")
        parsed_limit = int(str(limit).strip())
        parsed_offset = int(str(offset).strip())
    except (TypeError, ValueError, AttributeError):
        return {"ready": False, "rows": [], "has_more": False, "message": "分页参数无效"}
    effective_limit = max(1, min(500, parsed_limit))
    effective_offset = max(0, min(9_007_199_254_740_991, parsed_offset))
    try:
        frozen_snapshot = _evidence_snapshot_param(snapshot_id)
        older_cursor = _evidence_snapshot_param(before_id)
        newer_cursor = _evidence_snapshot_param(after_id)
    except ValueError:
        return {"ready": False, "rows": [], "has_more": False, "message": "数据快照标识无效"}
    if older_cursor == 0 or newer_cursor == 0:
        return {"ready": False, "rows": [], "has_more": False, "message": "分页游标无效"}
    if older_cursor is not None and newer_cursor is not None:
        return {"ready": False, "rows": [], "has_more": False, "message": "分页游标不能同时指定"}
    if (older_cursor is not None or newer_cursor is not None) and effective_offset != 0:
        return {"ready": False, "rows": [], "has_more": False, "message": "游标翻页不能同时使用偏移量"}
    warnings: list[str] = []
    if effective_limit != parsed_limit:
        warnings.append("每页条数已限制在 1 到 500。")
    if effective_offset != parsed_offset:
        warnings.append("页码偏移已限制在支持范围内。")

    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "rows": [], "has_more": False, "message": "存储未就绪"}
    getter = getattr(store, "list_action_evidence_snapshot", None)
    has_snapshot_reader = callable(getter)
    if not has_snapshot_reader:
        getter = getattr(store, "list_action_evidence", None)
    if not callable(getter):
        return {"ready": False, "rows": [], "has_more": False, "message": "存储不支持动作证据"}
    try:
        kwargs = {
            "group_ref": group, "limit": effective_limit, "offset": effective_offset,
            "cancel_event": cancel_event,
        }
        if has_snapshot_reader:
            kwargs["snapshot_id"] = frozen_snapshot
            kwargs["before_id"] = older_cursor
            kwargs["after_id"] = newer_cursor
            kwargs["known_count"] = known_count
        result = await getter(**kwargs)
        expected_items = 4 if has_snapshot_reader else 2
        if not isinstance(result, tuple) or len(result) != expected_items:
            raise TypeError("storage returned an invalid evidence page")
        if has_snapshot_reader:
            rows, has_older, result_snapshot, has_newer = result
            result_snapshot = _evidence_snapshot_param(result_snapshot)
            if result_snapshot is None or not isinstance(has_older, bool) or not isinstance(has_newer, bool):
                raise TypeError("storage returned no snapshot id")
            has_more = has_older
        else:
            rows, has_more = result
            result_snapshot = frozen_snapshot
            has_older = has_more
            has_newer = effective_offset > 0
        if rows is None:
            return {
                "ready": False, "rows": [], "has_more": False,
                "message": "读取动作证据失败，请稍后重试。",
            }
        if not isinstance(rows, (list, tuple)) or not isinstance(has_more, bool):
            raise TypeError("storage returned invalid page values")
        if any(not isinstance(row, Mapping) for row in rows):
            raise TypeError("storage returned a malformed evidence row")
        safe_rows = [dict(row) for row in rows]
    except (ReadCancelled, ReadBudgetExceeded):
        raise
    except Exception as exc:
        return {
            "ready": False,
            "rows": [],
            "has_more": False,
            "message": f"读取失败：{type(exc).__name__}",
        }
    return {
        "ready": True,
        "rows": safe_rows,
        "has_more": has_more,
        "has_older": has_older,
        "has_newer": has_newer,
        "limit": effective_limit,
        "offset": effective_offset,
        "snapshot_id": result_snapshot,
        "warnings": warnings,
    }


async def build_evidence_count(
    services: Mapping[str, Any], *, group_ref: str = "", snapshot_id: Any = None,
    cancel_event: Any = None
) -> dict[str, Any]:
    """精确统计动作证据条数。错误和空结果使用不同响应，避免假零值。"""
    if not isinstance(services, Mapping):
        return {"ready": False, "count": None, "message": "服务参数无效"}
    if group_ref is None:
        group = ""
    elif isinstance(group_ref, str):
        group = group_ref.strip()
    else:
        return {"ready": False, "count": None, "message": "群标识格式无效"}
    if len(group) > 512:
        return {"ready": False, "count": None, "message": "群标识过长"}
    try:
        frozen_snapshot = _evidence_snapshot_param(snapshot_id)
    except ValueError:
        return {"ready": False, "count": None, "message": "数据快照标识无效"}
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "count": None, "message": "存储未就绪"}
    counter = getattr(store, "count_action_evidence", None)
    if not callable(counter):
        return {"ready": False, "count": None, "message": "存储不支持动作证据统计"}
    try:
        count = await counter(
            group_ref=group, snapshot_id=frozen_snapshot, cancel_event=cancel_event
        )
    except (ReadCancelled, ReadBudgetExceeded):
        raise
    except Exception as exc:
        return {"ready": False, "count": None, "message": f"统计失败：{type(exc).__name__}"}
    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
        return {"ready": False, "count": None, "message": "统计结果无效"}
    return {
        "ready": True, "status": "ready", "count": count, "group_ref": group,
        "snapshot_id": frozen_snapshot,
    }


def _evidence_snapshot_param(value: Any) -> int | None:
    """Validate the opaque SQLite row-id boundary carried between page requests."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("snapshot id must be an integer")
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("snapshot id must be an integer") from exc
    if parsed < 0 or parsed > 9_223_372_036_854_775_807:
        raise ValueError("snapshot id outside SQLite integer range")
    return parsed


__all__ = [
    "build_evidence_list",
    "build_evidence_count",
    "build_groups",
    "build_images",
    "build_list_entries_page",
    "build_list_preview",
    "build_overview",
    "build_violations",
    "build_words_lists",
]
