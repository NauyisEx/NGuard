"""面板「数据清理」页 —— 看清有什么、然后按范围清掉。

用户 2026-10-05 问的两件事
--------------------------
> 「违规记录你做了分页查看吗？如果没做的话会不会太长导致加载失败？」
> 「还有，我该怎么清除软件里的这些历史数据？」

第一问的答案在 :mod:`features.webui_violation_view`（已加真分页）；
**第二问就是本模块** —— 在此之前，"清历史数据"只有两条路：
等保留期到了由后台维护自动清，或者手工去改数据库文件。前者不可控，后者不该让用户做。

设计上的三条硬约束
------------------
1. **先看清，再动手**：页面先列出每一类数据**现在有多少条**，
   以及"按保留期清会删掉多少"。"删了才知道删了多少"是不可接受的。
2. **范围必须显式**：存储层的方法（``purge_violations`` / ``purge_raw_messages_all``）
   在**不给范围时什么都不删**；接口层再要求"清除全部"必须带确认词 ``DELETE``。
   两道都在，是因为"不小心清库"的代价不可逆。
3. **清除结果如实回报**：删了几条就报几条，**0 就是 0**。
   删 0 条有两种含义（本来就没有 / 没匹配上），返回体里带 ``removed`` 与
   清除前后的条数，让调用方分得清。

各类数据的**风险分级**（面板上按这个排序，先安全后危险）
------------------------------------------------------
| 类别 | 位置 | 清掉的后果 |
| :--- | :--- | :--- |
| 内存缓存（复读/历史/事件去重/最近图片） | 内存 | 无 —— 只影响性能与"引用拉黑"的临时反查 |
| 违规记录 | 数据库 | 丢掉审计流水，**累计违规次数归零**（禁言升级会重新开始计） |
| 原始消息 | 数据库 | 丢掉群聊原文，**不可恢复** |

最后一条是最重的：原始消息是"平台到底发了什么"的唯一记录，
删了之后**任何**手段都拿不回来（平台不提供反查接口）。
所以它在面板上单独一组，文案也最重。
"""

from __future__ import annotations

import math
import time
from threading import Event
from typing import Any, Mapping

from core.log import get_logger
from features.webui_view_common import group_name_maps
from infra.storage_purge_stats import read_purge_count, read_purge_snapshot

_log = get_logger()
from features.purge_targets import CONFIRM_WORD, SCOPES, TARGETS, _ORDER  # noqa: F401

DEFAULT_ADMIN_AUDIT_RETENTION_DAYS = 180
DEFAULT_RELAY_METRIC_RETENTION_DAYS = 7

def _service(services: Mapping[str, Any], name: str) -> Any:
    return services.get(name)


def _int(value: Any, default: int = 0) -> int:
    try:
        if isinstance(value, bool):
            return default
        return int(str(value).strip())
    except (TypeError, ValueError, AttributeError):
        return default


def _count_or_none(value: Any) -> int | None:
    count = _int(value, -1)
    return count if count >= 0 else None


def _retention_cutoff(services: Mapping[str, Any]) -> tuple[float, int]:
    """返回 ``(保留期截止时间戳, 保留天数)`` —— 与后台维护用**同一个口径**。"""
    days = 90
    settings = _service(services, "settings")
    if settings is not None:
        try:
            from core import keys

            candidate = settings.get_int(
                keys.ADV_STORAGE_RETENTION_DAYS, 90, minimum=1)
            if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 1:
                days = candidate
        except Exception:
            days = 90
    try:
        cutoff = time.time() - float(days) * 86400.0
    except (OverflowError, TypeError, ValueError):
        days = 90
        cutoff = time.time() - days * 86400.0
    if not math.isfinite(cutoff):
        days = 90
        cutoff = time.time() - days * 86400.0
    return cutoff, days


def _admin_audit_retention_cutoff(services: Mapping[str, Any]) -> tuple[float, int]:
    """Return the audit-specific expiry boundary used by storage maintenance."""
    days = DEFAULT_ADMIN_AUDIT_RETENTION_DAYS
    settings = _service(services, "settings")
    if settings is not None:
        try:
            from core import keys

            candidate = settings.get_int(
                keys.ADV_ADMIN_AUDIT_RETENTION_DAYS,
                DEFAULT_ADMIN_AUDIT_RETENTION_DAYS,
                minimum=1,
            )
            if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 1:
                days = candidate
        except Exception:
            days = DEFAULT_ADMIN_AUDIT_RETENTION_DAYS
    return time.time() - float(days) * 86400.0, days


def _relay_metric_retention_cutoff() -> tuple[float, int]:
    days = DEFAULT_RELAY_METRIC_RETENTION_DAYS
    return time.time() - days * 86400.0, days


async def _relay_metric_counts(
    services: Mapping[str, Any],
) -> dict[str, Any]:
    runtime = _service(services, "relay")
    if runtime is None:
        return {"total": None, "older": None}
    try:
        await runtime.ensure_initialized()
        cutoff, _days = _relay_metric_retention_cutoff()
        total = await runtime.store.count_metrics()
        older = await runtime.store.count_metrics(cutoff)
        return {
            "total": _count_or_none(total),
            "older": _count_or_none(older),
        }
    except Exception:
        return {"total": None, "older": None}


def _cache_counts(services: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for target, service_name in (
        ("dedup", "dedup"),
        ("history", "history"),
        ("event_dedup", "event_dedup"),
        ("recent_images", "recent_images"),
    ):
        service = _service(services, service_name)
        total: Any = None
        if service is not None:
            stats = getattr(service, "stats", None)
            if callable(stats):
                try:
                    result = stats()
                    total = _count_or_none(result.get("entries")) if isinstance(result, Mapping) else None
                except Exception:
                    total = None
        out[target] = {"total": total, "older": None}
    return out


async def _counts(services: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """每一类数据**现在有多少条** + 按保留期清会删多少。

    任何一项取不到都回 ``None``（而不是 0）—— **0 与"取不到"必须分开**：
    前者是"真没有"，后者是"我没看到"。面板上显示 0 会让人放心地以为库是空的。
    """
    out: dict[str, dict[str, Any]] = {}
    cutoff, days = _retention_cutoff(services)
    admin_audit_cutoff, admin_audit_days = _admin_audit_retention_cutoff(services)
    store = _service(services, "store")

    # -- 内存缓存 -----------------------------------------------------------
    out.update(_cache_counts(services))

    # -- 违规记录 -----------------------------------------------------------
    vtotal: Any = None
    volder: Any = None
    if store is not None and getattr(store, "ready", False):
        counter = getattr(store, "count_violations_filtered", None)
        if callable(counter):
            try:
                vtotal = await counter()
            except Exception:
                vtotal = None
            try:
                volder = await counter(until=cutoff)
            except Exception:
                volder = None
        # 演练记录单独数一份：它不算真实违规，但确实占着库
        vdry: Any = None
        if callable(counter):
            try:
                vdry = await counter(dry_run=True)
            except Exception:
                vdry = None
        out["violations"] = {"total": vtotal, "older": volder, "dry_run": vdry}
    else:
        out["violations"] = {"total": None, "older": None, "dry_run": None}

    # -- 原始消息 -----------------------------------------------------------
    rtotal: Any = None
    rolder: Any = None
    if store is not None and getattr(store, "ready", False):
        rcounter = getattr(store, "count_raw_messages", None)
        if callable(rcounter):
            try:
                rtotal = await rcounter()
            except Exception:
                rtotal = None
            try:
                rolder = await rcounter(until=cutoff)
            except Exception:
                rolder = None
    out["raw_messages"] = {"total": rtotal, "older": rolder}

    # -- 群成员名录 ---------------------------------------------------------
    mtotal: Any = None
    folder_m: Any = None
    if store is not None and getattr(store, "ready", False):
        mcounter = getattr(store, "count_group_members", None)
        if callable(mcounter):
            try:
                mtotal = await mcounter()
            except Exception:
                mtotal = None
            try:
                # "保留期外"= 最久没出现早于截止时间的那些人。
                # 判据必须与存储层的清除条件**逐字一致**（都是 last_seen < cutoff），
                # 否则面板说的数和实际清掉的数会对不上。
                folder_m = await mcounter(until=cutoff)
            except Exception:
                folder_m = None
    out["group_members"] = {"total": mtotal, "older": folder_m}

    audit_total: Any = None
    audit_older: Any = None
    if store is not None and getattr(store, "ready", False):
        audit_counter = getattr(store, "count_admin_audit", None)
        if callable(audit_counter):
            try:
                audit_total = await audit_counter()
            except Exception:
                audit_total = None
            try:
                audit_older = await audit_counter(until=admin_audit_cutoff)
            except Exception:
                audit_older = None
    out["admin_audit"] = {"total": audit_total, "older": audit_older}

    out["relay_metrics"] = await _relay_metric_counts(services)

    for target in out:
        if target == "admin_audit":
            out[target]["retention_days"] = admin_audit_days
        elif target == "relay_metrics":
            out[target]["retention_days"] = DEFAULT_RELAY_METRIC_RETENTION_DAYS
        else:
            out[target]["retention_days"] = days
    return out


async def _record_purge_audit(
    services: Mapping[str, Any],
    *,
    target: str,
    scope: str,
    removed: int,
    before_count: int | None,
    after_count: int | None,
    group_ref: str = "",
) -> None:
    """把一次面板数据清理写进删除审计；审计失败不影响清理结果。"""
    store = _service(services, "store")
    recorder = getattr(store, "record_deletion_audit", None) if store is not None else None
    if not callable(recorder):
        return
    try:
        await recorder(
            source="panel",
            target=str(target),
            scope=str(scope),
            removed=int(removed),
            before_count=before_count,
            after_count=after_count,
            group_ref=str(group_ref or ""),
            detail="面板「数据清理」",
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不影响清理
        _log.warning("[N-Guard] 面板删除审计写入失败：%s", type(exc).__name__)


async def build_purge_page(
    services: Mapping[str, Any],
    *,
    details: bool = True,
    cancel_event: Event | None = None,
) -> dict[str, Any]:
    """Read cleanup totals; ``details=False`` defers exact retention estimates."""
    if not isinstance(details, bool):
        raise ValueError("details must be a boolean")
    store = _service(services, "store")
    ready = bool(store is not None and getattr(store, "ready", False))
    cutoff, days = _retention_cutoff(services)
    admin_audit_cutoff, admin_audit_days = _admin_audit_retention_cutoff(services)
    counts = _cache_counts(services)
    recent_deletions: list[dict[str, Any]] = []
    deletion_audit_total: int | None = None
    groups: list[dict[str, Any]] = []
    details_ready = False

    has_snapshot = bool(
        ready
        and getattr(store, "_conn", None) is not None
        and getattr(store, "_lock", None) is not None
    )
    if has_snapshot:
        snapshot = await read_purge_snapshot(
            store, cutoff, admin_audit_cutoff=admin_audit_cutoff,
            include_details=details, cancel_event=cancel_event
        )
        counts.update(snapshot["counts"])
        groups = await _group_options_from_rows(
            services,
            snapshot["violation_groups"],
            snapshot["raw_groups"],
            labels=snapshot["labels"],
            names=snapshot["names"],
        )
        recent_deletions = snapshot["recent_deletions"]
        deletion_audit_total = snapshot["deletion_audit_total"]
        details_ready = snapshot["details_ready"]
    else:
        counts.update(await _counts(services))
        if ready:
            lister = getattr(store, "list_deletion_audit", None)
            if callable(lister):
                try:
                    recent_deletions, deletion_audit_total = await lister(limit=20, offset=0)
                except Exception:
                    recent_deletions, deletion_audit_total = [], None
        groups = await _group_options(services)
        details_ready = True

    counts["relay_metrics"] = await _relay_metric_counts(services)

    items: list[dict[str, Any]] = []
    for target in _ORDER:
        meta = TARGETS[target]
        row = counts.get(target, {})
        items.append(
            {
                "target": target,
                "label": meta["label"],
                "where": meta["where"],
                "risk": meta["risk"],
                "desc": meta["desc"],
                "total": row.get("total"),
                "older": row.get("older"),
                "retention_days": (
                    admin_audit_days if target == "admin_audit"
                    else DEFAULT_RELAY_METRIC_RETENTION_DAYS if target == "relay_metrics"
                    else days
                ),
                "dry_run": row.get("dry_run"),
                #: 该类别支持哪些范围 —— **读显式声明**，不从 ``where`` 推断
                #: （2026-10-09：缓存落盘后 where 一改，三个口径全跟着漂）。
                "scopes": list(meta["scopes"]),
                #: 该类别的「清除全部」是否需要确认词。**由后端定义**，
                #: 前端据此显示/校验 —— 两边各判一次必然漂移，
                #: 而漂移的表现是"前端放行、后端拒绝"（用户看到莫名失败）。
                "need_confirm_for_all": bool(meta["confirm_all"]),
            }
        )

    return {
        "ready": ready,
        "items": items,
        "groups": groups,
        "retention_days": days,
        "details_ready": details_ready,
        "confirm_word": CONFIRM_WORD,
        #: 最近删除审计：新增于 2026-11-02，专门查“谁在什么时候删了什么”。
        "recent_deletions": recent_deletions,
        "deletion_audit_total": deletion_audit_total,
        "notice": (
            "清除是**不可恢复**的。标注为「数据库」的那些（违规记录 / 原始消息）"
            "删掉之后没有任何办法找回 —— 平台不提供按消息 id 反查的接口。"
            "建议先用「原始记录」页的导出把需要的部分存下来。"
            "⚠️ 「复读去重缓存」自 2026-10-09 起**内存与数据库各存一份**"
            "（只存不可逆指纹，没有原文）：清它会连磁盘上那份一起清掉 ——"
            "这不是数据丢失，但那些内容会**重新送审**。"
        ),
    }


async def _group_options(services: Mapping[str, Any]) -> list[dict[str, Any]]:
    """有数据的群（供"只清某个群"用）。两个来源合并去重。"""
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return []
    found: dict[str, int] = {}
    for method in ("violation_groups", "raw_message_groups"):
        fn = getattr(store, method, None)
        if not callable(fn):
            continue
        try:
            for row in await fn():
                if not isinstance(row, Mapping):
                    continue
                ref = row.get("group_ref")
                if isinstance(ref, str) and ref and len(ref) <= 512:
                    count = _int(row.get("count"), -1)
                    if count >= 0:
                        found[ref] = found.get(ref, 0) + count
        except Exception:
            continue
    #: 群标识 → （备注, 平台群名）—— 与 raw / violations / members / ops 共用同一份取数，
    #: 不另写一套（见 group_name_maps 的说明）。前端下拉按 label → name → 标识 显示。
    return await _format_group_options(services, found)


async def _group_options_from_rows(
    services: Mapping[str, Any],
    violation_rows: Any,
    raw_rows: Any,
    *,
    labels: Mapping[str, str] | None = None,
    names: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    found: dict[str, int] = {}
    for rows in (violation_rows, raw_rows):
        if not isinstance(rows, (list, tuple)):
            continue
        for row in rows:
            if not isinstance(row, Mapping):
                continue
            ref = row.get("group_ref")
            count = row.get("count")
            if (
                isinstance(ref, str)
                and 0 < len(ref) <= 512
                and isinstance(count, int)
                and not isinstance(count, bool)
                and count >= 0
            ):
                found[ref] = found.get(ref, 0) + count
    return await _format_group_options(services, found, labels=labels, names=names)


async def _format_group_options(
    services: Mapping[str, Any],
    found: Mapping[str, int],
    *,
    labels: Mapping[str, str] | None = None,
    names: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    if labels is None or names is None:
        labels, names = await group_name_maps(services)
    labels = labels if isinstance(labels, Mapping) else {}
    names = names if isinstance(names, Mapping) else {}
    return [
        # 完整群标识（2026-10-05）：面板上的标识是用来**复制**的，不再截断。
        {
            "group_ref": ref,
            "count": count,
            "label": _bounded_label(labels.get(ref, "")),
            "name": _bounded_label(names.get(ref, "")),
        }
        for ref, count in sorted(found.items(), key=lambda kv: -kv[1])
    ]


def _bounded_label(value: Any) -> str:
    return value[:2048] if isinstance(value, str) else ""


async def _target_count(services: Mapping[str, Any], target: str) -> int | None:
    """Read only the target being cleared; avoid rescanning unrelated tables."""
    if target in {"dedup", "history", "event_dedup", "recent_images"}:
        service = _service(services, target)
        stats = getattr(service, "stats", None) if service is not None else None
        if not callable(stats):
            return None
        try:
            result = stats()
            return _count_or_none(result.get("entries")) if isinstance(result, Mapping) else None
        except Exception:
            return None

    if target == "relay_metrics":
        runtime = _service(services, "relay")
        if runtime is None:
            return None
        try:
            await runtime.ensure_initialized()
            return _count_or_none(await runtime.store.count_metrics())
        except Exception:
            return None

    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return None
    if getattr(store, "_conn", None) is not None and getattr(store, "_lock", None) is not None:
        try:
            return await read_purge_count(store, target)
        except Exception:
            return None

    method_name = {
        "violations": "count_violations_filtered",
        "raw_messages": "count_raw_messages",
        "group_members": "count_group_members",
        "admin_audit": "count_admin_audit",
    }.get(target)
    counter = getattr(store, method_name, None) if method_name else None
    if not callable(counter):
        return None
    try:
        value = await counter()
        return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 执行清除
# ---------------------------------------------------------------------------


def _in_memory_clearer(services: Mapping[str, Any], target: str) -> Any:
    """取内存缓存的清除函数。返回 ``callable`` 或 ``None``。"""
    return getattr(_service(services, target), "clear", None)


async def run_purge(
    services: Mapping[str, Any],
    *,
    target: str,
    scope: str = "all",
    group_ref: str = "",
    confirm: str = "",
) -> dict[str, Any]:
    """执行一次清除。**如实回报删了几条**，绝不假成功。

    返回 ``{"ok": bool, "removed": int|None, "before": int|None, "after": int|None,
    "target": …, "scope": …, "error": str, "hint": str}``。

    ``removed is None`` 表示"没执行"（参数不合法或服务不可用），
    与 ``removed == 0``（执行了但没匹配到）**必须分开** ——
    前者是"我没做"，后者是"做完了、什么都没有"。糊成一个数就是假成功。
    """
    target = str(target or "").strip()
    scope = str(scope or "all").strip().lower()
    group_ref = str(group_ref or "").strip()

    if target not in TARGETS:
        return {
            "ok": False, "removed": None, "target": target, "scope": scope,
            "error": f"未知的清除目标：{target!r}",
            "hint": "可用目标：" + "、".join(_ORDER),
        }
    if scope not in SCOPES:
        return {
            "ok": False, "removed": None, "target": target, "scope": scope,
            "error": f"未知的范围：{scope!r}", "hint": "可用范围：all / older / group",
        }
    meta = TARGETS[target]
    # 范围支持与否**读显式声明**（原先是从 ``where`` 这个展示串推断的）。
    # 报错时把"它到底支持哪些"一并说出来 —— 只说"不支持"等于让用户猜。
    if scope not in meta["scopes"]:
        return {
            "ok": False, "removed": None, "target": target, "scope": scope,
            "error": f"「{meta['label']}」不支持这个清除范围",
            "hint": "它支持：" + "、".join(
                SCOPES[s] for s in meta["scopes"] if s in SCOPES
            ) + ("。缓存类没有「保留期」概念 —— 它按自己的 TTL 淘汰，"
                 "要清只能整体清或按群清。" if scope == "older" else "。"),
        }
    if scope == "group" and not group_ref:
        return {
            "ok": False, "removed": None, "target": target, "scope": scope,
            "error": "scope=group 时必须提供 group_ref",
            "hint": "请先选择要清除的群。",
        }
    # 确认词的**强度与风险匹配**（2026-10-05 调整过一次）
    #
    # 最初写成"只要 scope=all 就要确认词"，跑验证时发现那让
    # "清一下复读缓存"（改完提示词后的日常动作）也得输 DELETE ——
    # 而缓存**删了会自动重建（或重新送审）**，不是数据丢失。
    # 过严的确认有一个确定的坏处：用户会嫌麻烦而绕过它，
    # 于是这道关卡在真正需要的地方也失效了。
    #
    # 判据因此是「**删了会不会真的丢数据**」，而**不是**"数据存在哪儿"：
    # 2026-10-09 缓存开始落盘后，若还按"存数据库就要确认"来判，
    # 清缓存就会突然要确认词 —— 而它删的仍然只是缓存。
    # ⇒ 现在读 ``confirm_all`` 这个显式声明。
    needs_confirm = scope == "all" and bool(meta["confirm_all"])
    if needs_confirm and str(confirm or "").strip() != CONFIRM_WORD:
        return {
            "ok": False, "removed": None, "target": target, "scope": scope,
            "error": f"清除全部需要确认词 {CONFIRM_WORD}",
            "hint": f"请在确认框里输入 {CONFIRM_WORD}（区分大小写）。这是唯一能"
                    "防止误操作的关卡，而且它是**后端**在查，不只是前端弹窗。"
                    "（内存缓存不需要确认词 —— 删了会自动重建，没有损失。）",
        }

    before_count = await _target_count(services, target)

    # ---- 缓存类（走服务实现）----------------------------------------------
    if meta["backend"] == "cache":
        clearer = _in_memory_clearer(services, target)
        if not callable(clearer):
            return {
                "ok": False, "removed": None, "target": target, "scope": scope,
                "error": "该缓存服务未装配", "hint": "插件未启用对应功能，无需清理。",
            }
        try:
            # 这些 clear 都支持 group_ref（空 = 全部），见各自的实现
            removed = int(clearer(group_ref) if scope == "group" else clearer())
        except Exception as exc:
            return {
                "ok": False, "removed": None, "target": target, "scope": scope,
                "error": f"清除失败：{type(exc).__name__}",
            }
        after_count = await _target_count(services, target)
        await _record_purge_audit(
            services, target=target, scope=scope, removed=removed,
            before_count=before_count, after_count=after_count, group_ref=group_ref,
        )
        return {
            "ok": True, "removed": removed, "before": before_count,
            "after": after_count,
            "target": target, "scope": scope, "group_ref": group_ref,
        }

    if target == "relay_metrics":
        runtime = _service(services, "relay")
        if runtime is None:
            return {
                "ok": False, "removed": None, "target": target, "scope": scope,
                "error": "模型调用管理服务未装配",
            }
        try:
            await runtime.ensure_initialized()
            if scope == "all":
                removed = await runtime.clear_metrics()
            else:
                cutoff, _days = _relay_metric_retention_cutoff()
                removed = await runtime.purge_metrics(cutoff)
        except Exception as exc:
            return {
                "ok": False, "removed": None, "target": target, "scope": scope,
                "error": f"清除失败：{type(exc).__name__}",
            }
        after_count = await _target_count(services, target)
        await _record_purge_audit(
            services, target=target, scope=scope, removed=int(removed),
            before_count=before_count, after_count=after_count,
        )
        return {
            "ok": True, "removed": int(removed), "before": before_count,
            "after": after_count, "target": target, "scope": scope,
        }

    # ---- 数据库 -----------------------------------------------------------
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {
            "ok": False, "removed": None, "target": target, "scope": scope,
            "error": "存储未就绪", "hint": "没有数据库就无法清理（也没有数据要清）。",
        }

    if target == "admin_audit":
        if scope == "all":
            purger = getattr(store, "clear_admin_audit", None)
            if not callable(purger):
                return {
                    "ok": False, "removed": None, "target": target, "scope": scope,
                    "error": "当前存储层不支持清空管理操作审计",
                }
            try:
                removed = int(await purger())
            except Exception as exc:
                return {
                    "ok": False, "removed": None, "target": target, "scope": scope,
                    "error": f"清除失败：{type(exc).__name__}",
                }
        else:
            purger = getattr(store, "purge_admin_audit", None)
            if not callable(purger):
                return {
                    "ok": False, "removed": None, "target": target, "scope": scope,
                    "error": "当前存储层不支持按保留期清理管理操作审计",
                }
            audit_cutoff, _audit_days = _admin_audit_retention_cutoff(services)
            try:
                removed = int(await purger(before=audit_cutoff))
            except Exception as exc:
                return {
                    "ok": False, "removed": None, "target": target, "scope": scope,
                    "error": f"清除失败：{type(exc).__name__}",
                }
    elif target == "violations":
        purger = getattr(store, "purge_violations", None)
        if not callable(purger):
            return {
                "ok": False, "removed": None, "target": target, "scope": scope,
                "error": "当前存储层不支持按范围清理违规记录",
            }
        cutoff, _days = _retention_cutoff(services)
        kwargs: dict[str, Any] = {"all": scope == "all"}
        if scope == "older":
            kwargs["before"] = cutoff
        if scope == "group":
            kwargs["group_ref"] = group_ref
        try:
            removed = int(await purger(**kwargs))
        except Exception as exc:
            return {
                "ok": False, "removed": None, "target": target, "scope": scope,
                "error": f"清除失败：{type(exc).__name__}",
            }
    elif target == "group_members":
        purger = getattr(store, "purge_group_members", None)
        if not callable(purger):
            return {
                "ok": False, "removed": None, "target": target, "scope": scope,
                "error": "当前存储层不支持按范围清理群成员名录",
            }
        cutoff, _days = _retention_cutoff(services)
        kwargs = {"all": scope == "all"}
        if scope == "older":
            kwargs["before"] = cutoff
        if scope == "group":
            kwargs["group_ref"] = group_ref
        try:
            removed = int(await purger(**kwargs))
        except Exception as exc:
            return {
                "ok": False, "removed": None, "target": target, "scope": scope,
                "error": f"清除失败：{type(exc).__name__}",
            }
        # ⚠️ **必须同时清内存里的待刷**，否则"清完又被刷回来"：
        # 名录是"内存聚合 + 批量刷盘"的，库里删了但内存还挂着待刷记录，
        # 下一次刷盘就会把它们写回去 —— 用户看到的是"清除没生效"。
        purged_pending = 0
        registry = _service(services, "members")
        if registry is not None:
            try:
                purged_pending = int(
                    registry.clear("" if scope == "all" else group_ref)
                )
            except Exception as exc:
                _log.warning("[N-Guard] 清空名录待刷失败（库里已清）：%s", type(exc).__name__)
        if purged_pending:
            _log.info(
                "[N-Guard] 群成员名录：库内清除 %d 条，同时丢弃内存待刷 %d 条记录",
                removed, purged_pending,
            )

    else:  # raw_messages
        purger = getattr(store, "purge_raw_messages_all", None)
        if not callable(purger):
            return {
                "ok": False, "removed": None, "target": target, "scope": scope,
                "error": "当前存储层不支持按范围清理原始消息",
            }
        cutoff, _days = _retention_cutoff(services)
        kwargs = {"all": scope == "all"}
        if scope == "older":
            kwargs["before"] = cutoff
        if scope == "group":
            kwargs["group_ref"] = group_ref
        try:
            removed = int(await purger(**kwargs))
        except Exception as exc:
            return {
                "ok": False, "removed": None, "target": target, "scope": scope,
                "error": f"清除失败：{type(exc).__name__}",
            }

    after_count = await _target_count(services, target)
    result: dict[str, Any] = {
        "ok": True, "removed": removed, "before": before_count, "after": after_count,
        "target": target, "scope": scope,
    }
    if group_ref:
        result["group_ref"] = group_ref
    await _record_purge_audit(
        services, target=target, scope=scope, removed=removed,
        before_count=before_count, after_count=after_count, group_ref=group_ref,
    )
    if removed == 0:
        # 0 条要解释清楚，否则用户以为"点了没反应"
        result["hint"] = (
            "这次没有删除任何记录 —— 该范围内本来就没有数据"
            "（不是失败，也不是没生效）。"
        )
    return result


__all__ = [
    "CONFIRM_WORD",
    "SCOPES",
    "TARGETS",
    "build_purge_page",
    "run_purge",
]
