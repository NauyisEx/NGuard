"""面板「入群申请」的**数据构造**（视图层，不含路由）。

分层：``webui_groups_view`` 管群列表与本群管理员名单，``webui_join_routes``
只管参数校验与 HTTP 包装；**平台原始字段 → 库字段的映射**只在本模块 ——
它是唯一一处"要认平台字段名"的地方，集中一处才好在真机上改一次就全对。

三条硬规矩
----------
1. **失败不许伪装成"没有申请"**：拉取失败原样带出 ``code`` / ``detail``；
   空数组只表示"库里确实没有"。
2. **"只批一次"靠库**：``claim_join_request`` 抢不到就回 ``already_decided``，
   **绝不再调平台**（平台接口没有幂等键、前端按钮也挡不住重复提交）。
3. **开关关上不是"没有申请"**：``join/list`` 回 ``enabled:false`` + 人话。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping

from core import keys
from core.join_request_key import dedup_key_of
from core.ports import JOIN_OP_APPROVE, JOIN_OP_DECLINE
from features.webui_ops_platform import port_or_error
from features.webui_view_common import service_of

#: 状态 → 人话（面板不硬编码）；``JOIN_COUNT_STATUSES`` 是前端计数用的四类。
JOIN_STATUS_LABELS: Mapping[str, str] = {
    "pending": "待处理", "processing": "处理中",
    "approved": "已同意", "declined": "已拒绝", "failed": "未生效",
}
JOIN_COUNT_STATUSES: tuple[str, ...] = ("pending", "approved", "declined", "failed")

#: 平台可能用的字段名 → 我们的字段名。多个别名都试；认不出就留空，绝不编造。
_ITEM_ALIASES: Mapping[str, tuple[str, ...]] = {
    "join_request_id": ("join_request_id", "request_id", "id"),
    "member_ref": ("member_openid", "member_ref", "openid", "user_openid", "uin"),
    "username": ("username", "nickname", "nick", "member_name", "name"),
    "apply_at": ("apply_at", "apply_time", "create_time", "created_at", "timestamp"),
    "apply_source": ("apply_source", "source", "from"),
    "invited_by": ("invited_by", "inviter", "inviter_openid", "invite_by"),
    "risk_tips": ("risk_tips", "risk_tip", "risk"),
    "verify_text": ("verify_text", "verify_info", "verify", "verify_qa", "question"),
}


# ---------------------------------------------------------------------------
# 配置读取
# ---------------------------------------------------------------------------


def _num(
    services: Mapping[str, Any], key: str, default: float, *, minimum: float,
    maximum: float | None = None,
) -> float:
    settings = service_of(services, "settings")
    if settings is None:
        return default
    try:
        return float(settings.get_float(key, default, minimum=minimum, maximum=maximum))
    except Exception:
        return default


def enabled_of(services: Mapping[str, Any]) -> bool:
    """入群审批总开关。设置服务缺失时按**默认开**（见 ``core.keys`` 的 Q7）。"""
    settings = service_of(services, "settings")
    if settings is None:
        return True
    try:
        return bool(settings.get_bool(keys.ADV_JOIN_REQUEST_ENABLE, True))
    except Exception:
        return True


def page_size_of(services: Mapping[str, Any]) -> int:
    """平台允许 1–50（``core.ports`` 契约），这里同口径钳制。"""
    return int(_num(services, keys.ADV_JOIN_REQUEST_PAGE_SIZE, 20, minimum=1))


def keep_days_of(services: Mapping[str, Any]) -> int:
    return int(_num(services, keys.ADV_JOIN_REQUEST_KEEP_DAYS, 30, minimum=0))


def poll_seconds_of(services: Mapping[str, Any]) -> float:
    """``0`` = 只手动刷新（默认）。>0 时**只在面板打开期间**由前端定时刷新。"""
    return _num(
        services, keys.ADV_JOIN_REQUEST_POLL_SECONDS, 0.0, minimum=0.0)


# ---------------------------------------------------------------------------
# 平台原始字段 → 库字段
# ---------------------------------------------------------------------------


def _raw_value(raw: Mapping[str, Any], field_name: str) -> Any:
    for alias in _ITEM_ALIASES.get(field_name, (field_name,)):
        if raw.get(alias) not in (None, ""):
            return raw.get(alias)
    return ""


def _text(value: Any) -> str:
    """把任何平台值压成**可读的一行**（字典/列表按 ``k：v`` 摊平，不丢信息）。"""
    if value is None or value == "":
        return ""
    if isinstance(value, Mapping):
        return " / ".join(f"{k}：{_text(v)}" for k, v in value.items() if _text(v))
    if isinstance(value, (list, tuple)):
        return " / ".join(p for p in (_text(v) for v in value) if p)
    return str(value).strip()


def _timestamp(value: Any) -> float:
    """平台时间：epoch 秒 / 毫秒 / ISO 串都认；**认不出返回 0**（界面显示「—」）。"""
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        return number / 1000.0 if number > 1e11 else number
    text = str(value).strip()
    if text.isdigit():
        number = float(text)
        return number / 1000.0 if number > 1e11 else number
    try:
        return float(datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp())
    except Exception:
        return 0.0


def normalize_item(item: Mapping[str, Any]) -> dict[str, Any]:
    """一条平台申请 → 库字段。**只更新展示字段**，状态由存储层管。

    ★ ``dedup_key`` 在这里算（唯一能"认平台字段名"的地方）：平台令牌每次都变，
    去重必须靠 ``成员 + 申请时刻``；算不出来就是空串，存储层会跳过、刷新结果里计数。
    """
    raw = dict(item or {})
    member_ref = _text(_raw_value(raw, "member_ref"))
    apply_at = _timestamp(_raw_value(raw, "apply_at"))
    join_request_id = _text(_raw_value(raw, "join_request_id"))
    return {
        "dedup_key": dedup_key_of(member_ref, apply_at, join_request_id),
        "join_request_id": join_request_id,
        "member_ref": member_ref,
        "username": _text(_raw_value(raw, "username")),
        "apply_at": apply_at,
        "apply_source": _text(_raw_value(raw, "apply_source")),
        "invited_by": _text(_raw_value(raw, "invited_by")),
        "risk_tips": _text(_raw_value(raw, "risk_tips")),
        "verify_text": _text(_raw_value(raw, "verify_text")),
        "raw": raw,
    }


def source_label(row: Mapping[str, Any]) -> str:
    """「来源」的人话：自己申请 / 被谁邀请。认不出的原值照印，不猜。"""
    token = str(row.get("apply_source") or "").strip()
    invited_by = str(row.get("invited_by") or "").strip()
    lower = token.lower()
    if lower in ("self", "apply", "user", "auto", "0"):
        base = "自己申请"
    elif lower in ("invite", "invited", "invitation", "1"):
        base = "被邀请"
    elif token:
        base = token
    else:
        base = "被邀请" if invited_by else "自己申请"
    return base + (f"（邀请人：{invited_by}）" if invited_by else "")


def row_view(row: Mapping[str, Any]) -> dict[str, Any]:
    status = str(row.get("status") or "")
    return {
        **dict(row),
        #: ★ v0.67.1：前端**只用这个 id** 定位行（平台令牌每次都变，不能当行号）。
        "row_id": int(row.get("id") or 0),
        "status_label": JOIN_STATUS_LABELS.get(status, status or "未知"),
        "source_label": source_label(row),
        "can_decide": status == "pending",
    }


# ---------------------------------------------------------------------------
# 三个动作
# ---------------------------------------------------------------------------


async def build_join_page(services: Mapping[str, Any], *, group_ref: str) -> dict[str, Any]:
    """只读：库里的申请 + 计数 + 开关状态。

    ⚠️ 总开关关时返回 ``enabled:false`` + 一句人话，**不返回空数组冒充"没有申请"**。
    """
    store = service_of(services, "store")
    ready = bool(getattr(store, "ready", False))
    enabled = enabled_of(services)
    notice = ""
    rows: list[dict[str, Any]] = []
    counts = {status: 0 for status in JOIN_COUNT_STATUSES}
    if not ready:
        notice = "存储未就绪，读不到入群申请（这不代表「没有申请」）。"
    elif not enabled:
        notice = (
            "入群审批已在设置里关闭（advanced.join_request_enable）—— "
            "关掉期间不会拉取、也不能批。这里显示的不是「没有申请」。"
        )
    else:
        rows = [row_view(row) for row in await store.list_join_requests(
            group_ref=group_ref, limit=max(20, page_size_of(services))
        )]
        for status in JOIN_COUNT_STATUSES:
            counts[status] = int(await store.count_join_requests(group_ref, status))
    return {
        "ready": ready, "group_ref": group_ref, "rows": rows, "counts": counts,
        "enabled": enabled, "notice": notice,
        "poll_seconds": poll_seconds_of(services), "keep_days": keep_days_of(services),
    }


async def refresh_join(services: Mapping[str, Any], *, group_ref: str) -> dict[str, Any]:
    """拉平台 → 落库。**失败原样回 code/detail**，绝不说成"没有新申请"。"""
    if not enabled_of(services):
        return {
            "ok": False, "code": "not_enabled", "enabled": False, "pulled": 0,
            "detail": "入群审批已在设置里关闭，不会去平台拉取。",
        }
    store = service_of(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {
            "ok": False, "code": "not_ready", "enabled": True, "pulled": 0,
            "detail": "存储未就绪，拉到也无法保存，已跳过这次拉取。",
        }
    #: 先收回"卡在处理中"的行（进程被杀 / 平台无响应时留下的），再按保留期清理终态行。
    #: ⚠️ 没有这一步的话，一条 processing 永远回不到 pending：``claim`` 抢不到、
    #: 界面也点不动 —— 用户只能看着"处理中"干瞪眼。
    reclaimed = int(await store.reclaim_stale_join_requests(older_than_seconds=120.0) or 0)
    purged = int(await store.purge_join_requests(keep_days=keep_days_of(services)) or 0)
    port, error = await port_or_error(services, "join_refresh", group_ref=group_ref)
    if port is None:
        return {
            "ok": False, "enabled": True, "pulled": 0, "purged": purged, "reclaimed": reclaimed,
            "code": str((error or {}).get("code") or "not_supported"),
            "detail": str((error or {}).get("detail") or "平台端口不可用"),
        }
    page = await port.join_requests(group_ref, cursor="", limit=page_size_of(services))
    if not page.ok:
        return {
            "ok": False, "enabled": True, "pulled": 0, "purged": purged, "reclaimed": reclaimed,
            "code": str(page.code or "failed"),
            "detail": str(page.detail or "平台没有返回原因"),
        }
    rows = [normalize_item(item) for item in page.items]
    #: 算不出 `dedup_key` 的行（平台既没给成员标识、也没给令牌/时间）**不入库**，
    #: 但必须**计数报出去** —— 静默丢会让用户以为"平台只给了这么几条"。
    usable = [r for r in rows if r.get("dedup_key")]
    skipped = len(rows) - len(usable)
    written = int(await store.upsert_join_requests(group_ref, usable) or 0)
    detail = f"从平台拉到 {len(rows)} 条申请（写入 {written} 行）。"
    if skipped:
        detail += (
            f" ⚠️ 其中 {skipped} 条**缺少成员标识与申请时刻**，"
            "无法与已有记录对上号，已跳过入库（平台数据不完整，不是我们丢的）。"
        )
    return {
        "ok": True, "code": str(page.code or ""), "enabled": True,
        "pulled": len(rows), "written": written, "skipped": skipped,
        "purged": purged, "reclaimed": reclaimed,
        "next_cursor": str(page.next_cursor or ""),
        "detail": detail,
    }


async def decide_join(
    services: Mapping[str, Any], *, group_ref: str, row_id: int,
    op: str, reason: str = "", blacklist: bool = False,
) -> dict[str, Any]:
    """同意 / 拒绝。**先 ``claim`` 再调平台** —— 抢不到就说明已经有人处理了。

    ★ 定位用 **行 id**，平台令牌与成员标识**从库里取**（不信前端传的）：
    平台令牌每次拉取都变，前端手里的可能已经过期；而"这条申请是谁"必须以库为准，
    否则一次误传就可能批到另一个人的申请。
    """
    if op not in (JOIN_OP_APPROVE, JOIN_OP_DECLINE):
        return {
            "ok": False, "code": "bad_op",
            "detail": "op 只能是 approve（同意）或 decline（拒绝）。",
        }
    if not enabled_of(services):
        return {
            "ok": False, "code": "not_enabled", "enabled": False,
            "detail": "入群审批已在设置里关闭，不能执行同意/拒绝。",
        }
    store = service_of(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {
            "ok": False, "code": "not_ready",
            "detail": "存储未就绪，无法保证「只批一次」，已拒绝执行。",
        }
    row = await store.get_join_request(group_ref, row_id)
    if not row:
        return {
            "ok": False, "code": "not_found",
            "detail": "这条申请不在库里（可能已被清理）——请点「刷新列表」再看一次。",
        }
    join_request_id = str(row.get("join_request_id") or "").strip()
    member_ref = str(row.get("member_ref") or "").strip()
    if not join_request_id or not member_ref:
        #: 平台令牌缺失就**不发请求**：发了可能批到同一个人另一次申请（真机已发生过）。
        return {
            "ok": False, "code": "missing_platform_id",
            "detail": "这条申请缺少平台令牌或申请人标识，无法安全提交。"
                      "请先点「从平台刷新」把它补全再处理。",
        }
    #: ★ 幂等的唯一保证：抢到才是第一次。抢不到 ⇒ 已处理/正在处理 ⇒ **不调平台**。
    if not await store.claim_join_request(group_ref, row_id, by="panel"):
        return {
            "ok": False, "code": "already_decided",
            "detail": "这条申请已被处理或正在处理",
        }
    port, error = await port_or_error(services, "join_decide", group_ref=group_ref)
    if port is None:
        code = str((error or {}).get("code") or "not_supported")
        detail = str((error or {}).get("detail") or "平台端口不可用")
        #: 没调平台就失败 ⇒ 收尾成 failed（下次拉取会自动回到 pending，可重试）。
        await store.finish_join_request(
            group_ref, row_id, status="failed", code=code, detail=detail, by="panel"
        )
        return {"ok": False, "code": code, "detail": detail}

    action = await port.decide_join_request(
        group_ref, member_ref, op=op, join_request_id=join_request_id,
        reject_reason=str(reason or ""), blacklist=bool(blacklist),
    )
    ok = bool(getattr(action, "ok", False))
    code = str(getattr(action, "code", "") or "")
    detail = str(getattr(action, "detail", "") or "")
    status = ("approved" if op == JOIN_OP_APPROVE else "declined") if ok else "failed"
    await store.finish_join_request(
        group_ref, row_id, status=status, code=code, detail=detail, by="panel"
    )
    return {
        "ok": ok, "code": code, "detail": detail, "status": status, "op": op,
        "status_label": JOIN_STATUS_LABELS.get(status, status),
        "blacklist": bool(blacklist) and op == JOIN_OP_DECLINE,
    }


async def purge_join_history(
    services: Mapping[str, Any], *, group_ref: str, scope: str,
) -> dict[str, Any]:
    """清理**本群**的审批记录（用户主动点，不自动发生）。

    ``scope`` 两个取值，语义见 :meth:`infra.storage_join.JoinRequestMixin.purge_join_history`：

    * ``handled``：只删已处理（同意 / 拒绝 / 未生效）；**待处理与处理中一条不动**；
    * ``all``：本群全删（含待处理）。⚠️ 平台下次拉取会**重新写回来** —— 这是事实，
      返回值里带 ``note`` 让界面说清楚，别让用户以为"清掉了就不会再来"。
    """
    if scope not in ("handled", "all"):
        return {
            "ok": False, "code": "bad_scope",
            "detail": "scope 只能是 handled（只清已处理）或 all（全清）。",
        }
    store = service_of(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ok": False, "code": "not_ready", "detail": "存储未就绪，没法清理。"}
    try:
        result = await store.purge_join_history(group_ref, scope=scope)
    except Exception as exc:  # noqa: BLE001
        #: 清理失败**不许**回 "删了 0 条"（那会被读成"本来就没有"）。
        return {
            "ok": False, "code": "internal_error",
            "detail": f"清理失败：{type(exc).__name__}（数据未改动）",
        }
    deleted = int(result.get("deleted") or 0)
    kept_pending = int(result.get("kept_pending") or 0)
    kept_processing = int(result.get("kept_processing") or 0)
    if scope == "handled":
        detail = f"已删除 {deleted} 条已处理记录。"
        if kept_pending or kept_processing:
            detail += (
                f" 保留待处理 {kept_pending} 条"
                + (f"、处理中 {kept_processing} 条" if kept_processing else "")
                + " —— 这些还没做决定，不会被清理。"
            )
    else:
        detail = f"已删除 {deleted} 条记录（含待处理）。"
        detail += " ⚠️ 平台下次「从平台刷新」会把仍然有效的申请重新写回来 —— 想彻底不再出现，"
        detail += "要在平台的入群设置里处理，或把申请人同意/拒绝。"
    return {
        "ok": True, "scope": scope, "deleted": deleted,
        "kept_pending": kept_pending, "kept_processing": kept_processing,
        "detail": detail,
    }


__all__ = [
    "JOIN_COUNT_STATUSES", "JOIN_STATUS_LABELS", "build_join_page", "decide_join",
    "enabled_of", "keep_days_of", "normalize_item", "page_size_of", "poll_seconds_of",
    "purge_join_history", "refresh_join", "row_view", "source_label",
]
