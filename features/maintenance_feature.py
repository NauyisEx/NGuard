"""后台维护功能 —— 定期清理过期数据。

为什么需要它
------------
``advanced.storage_retention_days``（违规记录保留天数）从第一阶段起就写在
配置里，但**从来没有任何地方执行过清理** —— 这就是一个典型的
「面板上有、代码没接线」：用户以为数据会自动过期，实际上数据库只增不减。

这个功能把它接上，并顺带建立**后台任务的通用契约**（``on_background``）：
后续的报告投递、离线探测都会复用它，而不需要再改主干。

两条纪律
--------
* 循环体**只清理、不判断业务** —— 它不碰策略、不碰规则，避免变成一个隐形的主干；
* **必须让 ``CancelledError`` 冒泡**。吞掉它会导致插件卸载时任务无法取消，
  表现为"卸载后日志还在刷"。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Mapping

from core import keys
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger

_log = get_logger()

DEFAULT_INTERVAL_MINUTES = 60
#: 动作证据默认保留天数。与违规/原始消息的 90 天分开：审计证据通常需要留更久。
DEFAULT_EVIDENCE_RETENTION_DAYS = 180
DEFAULT_ADMIN_AUDIT_RETENTION_DAYS = 180

#: ★ 覆盖安装兼容：AstrBot 会在同一进程里加载新插件，而旧版 ``core.keys``
#: 可能是卸载前的缓存模块（没有新键）。模块级直接读 ``keys.ADV_*`` 会
#: 在导入阶段抛 AttributeError，整个安装失败。与 OCR 功能使用同一套 getattr 兜底。
_EVIDENCE_RETENTION_KEY = getattr(
    keys, "ADV_EVIDENCE_RETENTION_DAYS", "advanced.evidence_retention_days"
)

MAINTENANCE_CONFIG_KEYS: tuple[str, ...] = (
    keys.ADV_MAINTENANCE_INTERVAL_MINUTES,
    keys.ADV_STORAGE_RETENTION_DAYS,
    _EVIDENCE_RETENTION_KEY,
    keys.ADV_ADMIN_AUDIT_RETENTION_DAYS,
    keys.ADV_MEMBERS_MAX_ROWS,
)


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*MAINTENANCE_CONFIG_KEYS)
    ctx.on_background("maintenance", lambda: maintenance_loop(ctx.services))


def _interval_seconds(services: Mapping[str, Any]) -> float:
    settings = services.get("settings")
    if settings is None:
        return DEFAULT_INTERVAL_MINUTES * 60.0
    minutes = settings.get_int(
        keys.ADV_MAINTENANCE_INTERVAL_MINUTES,
        DEFAULT_INTERVAL_MINUTES,
        minimum=1,
    )
    return float(minutes) * 60.0


async def maintenance_loop(services: Mapping[str, Any]) -> None:
    """定期执行维护。**长驻任务**，由主干调度与取消。

    首次执行刻意**延后一个周期**而不是立刻跑：插件刚启动时正在装配、
    建库、加载，此时再压一次清理只会拖慢启动。清理不是紧急事务。
    """
    interval = _interval_seconds(services)
    _log.info("[N-Guard] 维护任务已启动，周期 %.0f 分钟", interval / 60.0)
    while True:
        try:
            await asyncio.sleep(interval)
            await run_maintenance(services)
        except asyncio.CancelledError:
            # **必须冒泡** —— 吞掉它会让卸载时任务无法结束
            _log.info("[N-Guard] 维护任务已停止")
            raise
        except Exception as exc:
            # 单次维护失败不能杀死循环，但必须留痕
            _log.warning("[N-Guard] 维护任务单次执行失败（继续下一周期）：%s", type(exc).__name__)


async def run_maintenance(services: Mapping[str, Any]) -> Mapping[str, int]:
    """执行一次维护，返回清理结果（供测试与诊断使用）。"""
    result: dict[str, int] = {}

    store = services.get("store")
    settings = services.get("settings")
    purge = getattr(store, "purge_by_retention", None)
    if callable(purge):
        try:
            result["purged_violations"] = int(await purge())
        except Exception as exc:
            _log.warning("[N-Guard] 清理过期违规记录失败：%s", type(exc).__name__)
            result["purged_violations"] = -1
    else:
        result["purged_violations"] = 0

    # 原始消息留痕：按**同一个**保留期清理。
    # 为什么必须在这里清（而不是靠 raw_archive_max_rows 兜底）：
    # 条数上限只保证"表不会无限大"，但**敏感数据留得越久风险越高** ——
    # 用户要的是"留得多"，不是"永久留"。保留期到了就该走。
    # 保留期由**存储层自己**决定（不在这里传值）：违规记录与原始消息共用
    # ``advanced.storage_retention_days``，只有一个来源才不会漂移。
    purge_raw = getattr(store, "purge_raw_messages", None)
    if callable(purge_raw):
        try:
            result["purged_raw_messages"] = int(await purge_raw())
        except Exception as exc:
            _log.warning("[N-Guard] 清理过期原始消息失败：%s", type(exc).__name__)
            result["purged_raw_messages"] = -1
    else:
        result["purged_raw_messages"] = 0

    # OCR 结果：保留期**跟随 raw**（用户 2026-11-04 定案，不单独设），
    # 清理必须写删除审计（否则“OCR 文本没了但没线索”会重演）。
    purge_ocr = getattr(store, "purge_ocr_results", None)
    if callable(purge_ocr):
        try:
            counter = getattr(store, "count_ocr_results", None)
            before = int(await counter()) if callable(counter) else None
            removed = int(await purge_ocr())
            after = int(await counter()) if callable(counter) else None
            result["purged_ocr_results"] = removed
            if removed:
                recorder = getattr(store, "record_deletion_audit", None)
                if callable(recorder):
                    try:
                        await recorder(
                            source="maintenance",
                            target="ocr_results",
                            scope="retention",
                            removed=removed,
                            before_count=before,
                            after_count=after,
                            detail={"retention_days": int(getattr(store, "_retention_days", 90) or 90)},
                        )
                    except Exception as exc:  # noqa: BLE001
                        _log.warning("[N-Guard] OCR 结果删除审计写入失败：%s", type(exc).__name__)
        except Exception as exc:
            _log.warning("[N-Guard] 清理过期 OCR 结果失败：%s", type(exc).__name__)
            result["purged_ocr_results"] = -1
    else:
        result["purged_ocr_results"] = 0

    # 动作证据：独立保留期（用户 2026-12-07 要求可在设置里配置）。
    # 证据页查询原先会因这张表/关联表过大而卡住；保留期是长期防复发的兜底。
    # 清理必须写删除审计 —— 动作证据是审计账，不能"悄悄少一段"。
    evidence_days = DEFAULT_EVIDENCE_RETENTION_DAYS
    if settings is not None:
        evidence_days = settings.get_int(
            _EVIDENCE_RETENTION_KEY,
            DEFAULT_EVIDENCE_RETENTION_DAYS,
            minimum=1,
        )
    purge_evidence = getattr(store, "purge_action_evidence", None)
    if callable(purge_evidence):
        try:
            result["purged_action_evidence"] = int(
                await purge_evidence(
                    before=time.time() - float(evidence_days) * 86400.0
                )
            )
        except Exception as exc:
            _log.warning("[N-Guard] 清理过期动作证据失败：%s", type(exc).__name__)
            result["purged_action_evidence"] = -1
    else:
        result["purged_action_evidence"] = 0

    admin_audit_days = DEFAULT_ADMIN_AUDIT_RETENTION_DAYS
    if settings is not None:
        admin_audit_days = settings.get_int(
            keys.ADV_ADMIN_AUDIT_RETENTION_DAYS,
            DEFAULT_ADMIN_AUDIT_RETENTION_DAYS,
            minimum=1,
        )
    purge_admin_audit = getattr(store, "purge_admin_audit", None)
    if callable(purge_admin_audit):
        try:
            result["purged_admin_audit"] = int(
                await purge_admin_audit(
                    before=time.time() - float(admin_audit_days) * 86400.0
                )
            )
        except Exception as exc:
            _log.warning("[N-Guard] 清理过期管理操作审计失败（%s）", type(exc).__name__)
            result["purged_admin_audit"] = -1
    else:
        result["purged_admin_audit"] = 0

    interrupt_audit = getattr(store, "interrupt_stale_admin_audit", None)
    if callable(interrupt_audit):
        try:
            result["interrupted_admin_audit"] = int(
                await interrupt_audit(before=time.time() - 15 * 60)
            )
        except Exception as exc:
            _log.warning("[N-Guard] 收尾未完成管理审计失败（%s）", type(exc).__name__)
            result["interrupted_admin_audit"] = -1
    else:
        result["interrupted_admin_audit"] = 0

    # 群成员名录：先把内存待刷落盘（否则清理看不见它们），再按保留期清 + 裁上限。
    #
    # ⚠️ 顺序不能反：**先刷盘再清理**。反过来的话，内存里攒的记录会在
    # 清理之后才落盘 —— 于是"刚清掉的老人又被写回来"，看起来像清除没生效。
    registry = services.get("members")
    if registry is not None:
        try:
            flushed = int(await registry.flush(force=True))
            if flushed:
                result["members_flushed"] = flushed
        except Exception as exc:
            _log.warning("[N-Guard] 群成员名录刷盘失败：%s", type(exc).__name__)
        purge_members = getattr(store, "purge_group_members", None)
        if callable(purge_members):
            try:
                result["purged_group_members"] = int(
                    await purge_members(before=time.time()
                                        - float(getattr(store, "_retention_days", 90) or 90) * 86400.0)
                )
            except Exception as exc:
                _log.warning("[N-Guard] 清理过期群成员记录失败：%s", type(exc).__name__)
                result["purged_group_members"] = -1
        trim_members = getattr(store, "trim_group_members", None)
        if callable(trim_members):
            try:
                cap = 100_000
                if settings is not None:
                    cap = settings.get_int(
                        keys.ADV_MEMBERS_MAX_ROWS, 100_000, minimum=100)
                result["trimmed_group_members"] = int(await trim_members(cap))
            except Exception as exc:
                _log.warning("[N-Guard] 裁剪群成员名录失败：%s", type(exc).__name__)

    # 历史发言缓存是内存结构，TTL 在写入时惰性淘汰；
    # 这里主动清一次，避免"长期没消息但内存不释放"。
    history = services.get("history")
    clear = getattr(history, "clear", None)
    stats = getattr(history, "stats", None)
    if callable(clear) and callable(stats):
        try:
            before = int((stats() or {}).get("senders", 0))
            max_senders = int(getattr(history, "max_senders", 0) or 0)
            # 只在接近容量上限时才主动清理，避免无谓地丢掉上下文
            if max_senders and before >= max_senders:
                result["cleared_history"] = int(clear())
        except Exception as exc:
            _log.warning("[N-Guard] 清理发言历史失败：%s", type(exc).__name__)

    # 复读/同图去重缓存**落盘**那一份：按各自的 TTL 清过期项。
    # 为什么必须在这里清（2026-10-09 缓存落盘时补上）：
    # 内存侧是"用到才判过期"，盘上那些**再也没被碰过**的条目不会自己走 ——
    # 它们受容量上限约束（不会无限涨），但"过期就该清"对它们不成立。
    # 保留期由**服务自己**决定（不在这里传天数）：文本与图片两套 TTL 不同，
    # 在这里各判一次必然漂移。
    dedup = services.get("dedup")
    prune_disk = getattr(dedup, "prune_disk", None)
    if callable(prune_disk):
        try:
            result["purged_dedup_cache"] = int(prune_disk())
        except Exception as exc:
            _log.warning("[N-Guard] 清理过期的去重缓存失败：%s", type(exc).__name__)
            result["purged_dedup_cache"] = -1

    # 删除审计：维护任务是定时删除的主要入口，但原实现只在“有删除”时打一行
    # 维护日志，且 `purged_violations` 混了 judge_calls。这里按目标分别落审计，
    # 下次再出现“数据被清理”时可以直接看到任务、对象、条数。
    relay = services.get("relay")
    if relay is not None:
        try:
            await relay.ensure_initialized()
            cutoff = time.time() - 7 * 86400.0
            result["purged_relay_metrics"] = int(
                await relay.clear_metrics(before_ts=cutoff)
            )
        except Exception as exc:
            _log.warning("[N-Guard] 清理过期中转站统计失败：%s", type(exc).__name__)
            result["purged_relay_metrics"] = -1

    store = services.get("store")
    record_audit = getattr(store, "record_deletion_audit", None)
    if callable(record_audit):
        audit_items = (
            ("violations", "purged_violations", "retention",
             {"includes": "judge_calls", "retention_days": _store_retention_days(store)}),
            ("raw_messages", "purged_raw_messages", "retention",
             {"retention_days": _store_retention_days(store)}),
            ("group_members", "purged_group_members", "retention",
             {"retention_days": _store_retention_days(store)}),
            ("group_members", "trimmed_group_members", "max_rows", {}),
            ("dedup_cache", "purged_dedup_cache", "ttl", {}),
            ("relay_metrics", "purged_relay_metrics", "retention",
             {"retention_days": 7}),
            ("action_evidence", "purged_action_evidence", "retention",
             {"retention_days": int(evidence_days)}),
            ("admin_audit", "purged_admin_audit", "retention",
             {"retention_days": int(admin_audit_days)}),
        )
        for target, key, scope, detail in audit_items:
            removed = result.get(key)
            if not isinstance(removed, int) or removed <= 0:
                continue
            try:
                await record_audit(
                    source="maintenance",
                    target=target,
                    scope=scope,
                    removed=removed,
                    detail=detail,
                )
            except Exception as exc:  # noqa: BLE001 - 审计失败不影响维护
                _log.warning("[N-Guard] 维护删除审计写入失败：%s", type(exc).__name__)

    if any(value > 0 for value in result.values()):
        _log.info("[N-Guard] 维护完成：%s", dict(result))
    return result


def _store_retention_days(store: Any) -> int:
    """读存储层生效的保留天数（只用于审计说明；读不到按 90）。"""
    try:
        return int(getattr(store, "_retention_days", 90) or 90)
    except Exception:
        return 90


MAINTENANCE_FEATURE = FeatureSpec(
    name="maintenance",
    install=install,
    description="后台维护：按保留期清理过期违规记录与内存缓存",
)


__all__ = [
    "MAINTENANCE_CONFIG_KEYS",
    "MAINTENANCE_FEATURE",
    "maintenance_loop",
    "run_maintenance",
]
