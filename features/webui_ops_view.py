"""面板「操作台」的**入口与调度** —— 页面构造、单发、批量。

用户 2026-10-05 的要求：

> 「我现在还缺一个东西，就是机器人本来是能发言，管理权限是独立的，
>   我现在缺一个直接的Web管理面板，方便我直接操控机器人进行支持的所有操作。」

背景：这些能力**早就实现并接通平台了**（``core/ports.PlatformPort`` 的
``send_group`` / ``recall`` / ``mute`` / ``remove_member`` / ``group_profile``，``CAPABILITIES`` 全为 True），
但触发它们只有两条路 —— **群内命令**与**自动处置**。面板上 12 个页签
全是"配置 + 查看"，**0 个操作入口**。本模块补的就是那一层。

三层分工（按行数预算拆的，见各模块文档）
----------------------------------------
* :mod:`features.webui_ops_catalog` —— **有哪些操作**（声明式单一来源）；
* :mod:`features.webui_ops_platform` —— 连接状态 / 参数校验 / 结果包装；
* :mod:`features.webui_ops_actions` —— 每个操作具体做什么；
* **本模块** —— 面板入口与调度（页面、单发、批量、审计）。

⚠️ 两条必须守住的纪律

1. **批量绝不汇总成一句"完成"**：10 个群成功 6 个失败 4 个，
   用户必须看到是哪 4 个、为什么 —— 汇总恰好会把这 4 个藏起来；
2. **审计如实**：面板**没有独立身份**（沿用 AstrBot 控制台登录），
   所以日志里只能记"什么时候做了什么"，**查不到"是谁点的"** ——
   页面上原话说明这一点，不假装有审计身份。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Mapping, Sequence

from core.log import get_logger
from core.models import CODE_FAILED, CODE_NOT_SUPPORTED, CODE_SKIPPED
#: 群标识 → 可读名（备注/平台群名）。**与 members / images / violations 共用同一份
#: 取数**（定义在 webui_view_common）—— 各页各写一遍必然漂移。
from features.webui_view_common import group_name_maps
from features.webui_ops_actions import AUDIT_TARGET_KEY, DISPATCH, query_profile
from features.webui_ops_catalog import (
    OP_BY_ID,
    OP_GROUPS,
    UNAVAILABLE,
    Operation,
    operations_as_dicts,
)
from features.webui_ops_health import model_health
from features.webui_ops_mention import mentionable_members
from features.webui_ops_quote import quotable_messages
from features.webui_ops_platform import (
    CONFIRM_YES,
    MAX_TEXT_CHARS,
    clean_ref,
    params_of,
    platform_state,
    result,
    service_of,
    validate,
)

_log = get_logger()

#: 一次批量最多操作多少个群。**不是拍脑袋**：平台限频 60 条/分钟（机器人维度），
#: 配上 :data:`BATCH_INTERVAL_SECONDS` 的节流，20 个群约 22 秒 ——
#: 既在限频之内，也不会让 HTTP 请求等到超时。
BATCH_MAX = 20
#: 群与群之间的等待秒数。60 qpm ⇒ 理论最小 1.0s，留一点余量。
BATCH_INTERVAL_SECONDS = 1.1


# ---------------------------------------------------------------------------
# 审计
# ---------------------------------------------------------------------------


def audit(op_id: str, group_ref: str, out: Mapping[str, Any]) -> None:
    """每次操作写一条日志。无论成败都写，且带结果码。

    使用审计数据库记录操作名、群和结果码。本日志补充短目标标识与失败说明，
    便于需要时从插件日志追查具体目标。面板没有独立身份，因此数据库和日志
    都无法说明具体是哪位控制台用户点击了操作。
    """
    ok = bool(out.get("ok"))
    detail = str(out.get("detail") or "")[:120]
    #: ★ 成功分支追加**本次操作的目标**（``目标=<前 8 位>…``）。
    #:
    #: 为什么必须有（2026-10-17 只读核查）：原先成功时日志只有"结果=成功"，
    #: **不留目标标识** ⇒ 事后完全无法复核"这次撤的是哪一条" ——
    #: 那是本项目列为缺陷的"成功路径没留证据"。
    #: 取不到目标时**整段省略**（不打印 ``目标=None`` 这类噪声），
    #: 因此既有输出**逐字不变**。
    label = _target_label(out) if ok else ""
    target = f" 目标={label}" if label else ""
    _log.info(
        "[N-Guard] 面板操作台：%s 群=%s 结果=%s%s%s",
        op_id,
        group_ref or "（未指定）",
        "成功" if ok else "失败",
        target,
        f" 码={out.get('code')} 说明={detail}" if not ok else "",
    )


def _target_label(out: Mapping[str, Any]) -> str:
    """结果体里的**目标标识** → 日志用的短形态（``<前 8 位>…``）。

    ⚠️ **只印前 8 位** —— 与全仓隐私口径一致（``core.trace_summary.SENDER_KEEP``
    也是 8，日志里标识一律短前缀 + …）。
    取不到 / 为空 → 返回空串，调用方据此**整段省略**（不打印 ``目标=None``）。
    """
    text = str(out.get(AUDIT_TARGET_KEY) or "").strip()
    return f"{text[:8]}…" if text else ""


# ---------------------------------------------------------------------------
# 页面
# ---------------------------------------------------------------------------


async def build_ops_page(
    services: Mapping[str, Any], *, group_ref: str = ""
) -> dict[str, Any]:
    """操作台页面所需的一切：可选群、操作清单、平台状态、做不到的事。"""
    body: dict[str, Any] = {
        "ready": True,
        "groups": await selectable_groups(services),
        "group_ref": clean_ref(group_ref),
        "operations": operations_as_dicts(),
        "op_groups": list(OP_GROUPS),
        "unavailable": [dict(item) for item in UNAVAILABLE],
        "platform": platform_state(services),
        "batch_max": BATCH_MAX,
        "max_text_chars": MAX_TEXT_CHARS,
        # 「模型健康」：哪个判定模型被暂时停用了、还剩多久、怎么手动恢复。
        # 与"能不能操控平台"无关（它读的是本进程的内存状态），所以**不**受
        # 平台连接预检影响 —— 平台断了也要能看模型状态。
        "model_health": model_health(services, group_ref=clean_ref(group_ref)),
        #: ⚠️ 如实说明：面板没有独立身份，审计里查不到"是谁点的"。
        "audit_notice": (
            "操作结果会写入「使用审计」并记入插件日志。"
            "面板**没有独立登录身份**，所以无法区分具体是哪位控制台用户点击了操作。"
        ),
    }
    target = body["group_ref"]
    if target:
        body["profile"] = await query_profile(services, target)
        # 「引用哪条消息」的候选：**直接送到操作台**，用户点开下拉挑一条即可，
        # 不必去「原始记录」页、更不必手抄那 135 个字符（见 webui_ops_quote 的说明）。
        body["quotable"] = await quotable_messages(services, group_ref=target)
        # 「＠某人」的候选：同样**直接送到操作台**，下拉挑一个即可。
        # ⚠️ 它**只是名录里见过的成员**（平台没有"列全量群成员"的接口）——
        # 这条边界写在参数 hint 与 limits 里，不许让用户以为这是全群名单。
        body["mentionable"] = await mentionable_members(services, group_ref=target)
        # 移除群成员复用同一份已见成员名录。前端用独立字段，避免把「@ 人」
        # 的候选含义误读成全量群成员列表。
        body["removable_members"] = list(body["mentionable"])
    return body


async def selectable_groups(services: Mapping[str, Any]) -> list[dict[str, Any]]:
    """可操作的群：**已绑定**的那些。

    为什么只列已绑定的：绑定记录是"这个群确实配过、机器人也在里面"的唯一凭据。
    列一个没绑过的群，用户点了只会收到平台错误 —— 那属于自己给自己制造失败。
    """
    bindings = service_of(services, "bindings")
    lister = getattr(bindings, "list_records", None) if bindings is not None else None
    if not callable(lister):
        return []
    try:
        rows = list(await lister())
    except Exception as exc:
        _log.warning("[N-Guard] 操作台读取群列表失败：%s", type(exc).__name__)
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    #: ⚠️ 实测（2026-10-16）：绑定记录的 ``list_bindings`` SELECT **不含 name 列**
    #: ⇒ 原先那句 ``row.get("name")`` **恒为空**，是个"看起来有、其实永远没有"
    #: 的字段（本项目最忌讳的一类）。群名只存在于 ``group_meta``，
    #: 与其它视图共用同一份取数。
    _, names = await group_name_maps(services)
    for row in rows:
        if str(row.get("status") or "") != "bound":
            continue
        ref = clean_ref(row.get("group_ref"))
        if not ref or ref in seen:
            continue
        seen.add(ref)
        out.append({
            "group_ref": ref,
            "label": str(row.get("label") or "") or "（未命名）",
            "name": names.get(ref, ""),
        })
    return out


# ---------------------------------------------------------------------------
# 单发
# ---------------------------------------------------------------------------


async def run_op(
    services: Mapping[str, Any],
    *,
    op_id: Any,
    group_ref: Any = "",
    params: Mapping[str, Any] | None = None,
    confirm: Any = "",
    confirm_text: Any = "",
) -> dict[str, Any]:
    """执行一个操作。**永不抛异常**（面板接口不该 500）。"""
    raw_op_id = str(op_id or "")
    op = OP_BY_ID.get(raw_op_id)
    group = clean_ref(group_ref)
    store = service_of(services, "store")
    begin = getattr(store, "begin_admin_audit", None)
    audit_id = 0
    if callable(begin):
        try:
            audit_id = int(await begin(
                source="console_operation",
                action_key=op.op_id if op is not None else raw_op_id or "unknown",
                group_ref=group,
            ) or 0)
        except Exception as exc:
            _log.warning("[N-Guard] 操作台审计开始失败（%s）", type(exc).__name__)

    async def finish(out: dict[str, Any], operation: str) -> dict[str, Any]:
        out["group_ref"] = group
        audit(operation, group, out)
        if audit_id:
            finalizer = getattr(store, "finish_admin_audit", None)
            if callable(finalizer):
                code = str(out.get("code") or "unknown")[:120]
                status = "completed" if bool(out.get("ok")) else (
                    "skipped" if code == CODE_SKIPPED else "failed"
                )
                try:
                    target = str(out.get(AUDIT_TARGET_KEY) or "").strip()
                    audit_details: dict[str, Any] = {"ok": bool(out.get("ok"))}
                    if target:
                        audit_details["target_ref"] = target[:128]
                    await finalizer(
                        audit_id, status=status, result_code=code,
                        details=audit_details,
                    )
                except Exception as exc:
                    _log.warning("[N-Guard] 操作台审计结果失败（%s）", type(exc).__name__)
        out.pop(AUDIT_TARGET_KEY, None)
        return out

    if op is None:
        return await finish(
            result(raw_op_id, ok=False, code=CODE_NOT_SUPPORTED,
                   detail=f"未知操作 {op_id!r}"),
            raw_op_id or "unknown",
        )

    values = params_of(op, dict(params or {}))
    bad = validate(op, values)
    if bad:
        return await finish(result(op.op_id, ok=False, code=CODE_FAILED, detail=bad), op.op_id)

    if op.op_id != "recheck_text" and not group:
        return await finish(
            result(op.op_id, ok=False, code=CODE_FAILED,
                   detail="缺少或非法的群标识（只能填平台下发的群 openid）"),
            op.op_id,
        )

    guard = _confirm_guard(op, confirm, confirm_text=confirm_text, group=group, values=values)
    if guard is not None:
        return await finish(guard, op.op_id)

    out = await _execute(services, op, group, values)
    return await finish(out, op.op_id)


def _remove_confirmation_phrase(group: str, member: str) -> str:
    """生成移除操作的精确确认短语。

    短语包含群标识和成员标识，防止用户切换群或成员后沿用旧确认文本。
    这段规则同时由前端展示提示，后端仍以这里的结果为唯一判定依据。
    """
    return f"确认移除群成员：{group}：{member}"


def _confirm_guard(
    op: Operation,
    confirm: Any,
    *,
    confirm_text: Any = "",
    group: str = "",
    values: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """高风险操作的二次确认 —— **后端校验**，不只靠前端。

    前端也做两步按钮，但那是**体验**；这里是**防线**。
    只靠前端的话，绕过页面直接打接口就没有任何保护了。

    判据是"能不能撤销"（见 catalog 里的说明），不是"看起来危不危险"：
    发到群里的消息收不回、禁言影响他人 ⇒ 要确认；
    查资料 / 重新判定不改任何状态 ⇒ 不要确认（过严会让人绕过它）。
    """
    if not op.need_confirm:
        return None
    if str(confirm or "").strip().lower() != CONFIRM_YES:
        return result(
            op.op_id, ok=False, code=CODE_SKIPPED,
            detail=f"「{op.title}」是群内公开、不可撤销的操作，需要在页面上再确认一次",
            extra={"need_confirm": True, "risk": op.risk},
        )
    if op.confirm_mode == "target":
        member = clean_ref((values or {}).get("member_ref"))
        expected = _remove_confirmation_phrase(group, member)
        if not member or str(confirm_text or "").strip() != expected:
            return result(
                op.op_id, ok=False, code=CODE_SKIPPED,
                detail=("严格确认未通过。请先选择成员，然后在确认框中完整输入："
                        f"{expected}"),
                extra={
                    "need_confirm": True, "risk": op.risk,
                    "confirm_mode": op.confirm_mode,
                    "confirm_expected": expected,
                },
            )
    return None


async def _execute(
    services: Mapping[str, Any], op: Operation, group: str, values: Mapping[str, Any]
) -> dict[str, Any]:
    """分派到具体实现。**实现表在 actions 里**（新增操作只改那两处）。"""
    handler = DISPATCH.get(op.op_id)
    if handler is None:
        return result(op.op_id, ok=False, code=CODE_NOT_SUPPORTED,
                      detail=f"操作 {op.op_id} 尚未接线")
    try:
        return await handler(services, op.op_id, group, values)
    except Exception as exc:                    # 兜底：接口不 500
        _log.warning("[N-Guard] 操作台执行 %s 异常：%s", op.op_id, type(exc).__name__)
        return result(op.op_id, ok=False, code=CODE_FAILED,
                      detail=f"执行出错：{type(exc).__name__}")


# ---------------------------------------------------------------------------
# 批量
# ---------------------------------------------------------------------------


async def run_batch(
    services: Mapping[str, Any],
    *,
    op_id: Any,
    group_refs: Any = (),
    params: Mapping[str, Any] | None = None,
    confirm: Any = "",
    confirm_text: Any = "",
) -> dict[str, Any]:
    """对多个群执行同一个操作，**逐个群如实回报**。

    设计要点（每一条都对应一次真实的坑）：

    * **绝不汇总成一句"完成"**：成功 6 个失败 4 个，必须看到哪 4 个、为什么；
    * **逐个执行 + 群之间等待**：平台限频 60 条/分钟（机器人维度）、
      20 条/分钟（单群）。并发打过去的结果是**集体失败**，
      而失败原因会显示成"限频"，让人以为是自己的问题；
    * **数量上限** :data:`BATCH_MAX`：既为限频，也为不让 HTTP 请求等到超时；
    * 每个子任务**复用** :func:`run_op` —— 校验、确认、审计、结果包装完全一致，
      批量与单发不会出现两套行为（那正是"改了一处漏一处"的来源）。
    """
    op = OP_BY_ID.get(str(op_id or ""))
    if op is None:
        return {"ok": False, "code": CODE_NOT_SUPPORTED,
                "error": f"未知操作：{op_id!r}", "results": []}
    if not op.batchable:
        return {"ok": False, "code": CODE_NOT_SUPPORTED,
                "error": f"「{op.title}」不支持批量执行（它针对的是单条内容）",
                "results": []}

    if isinstance(group_refs, (str, bytes)) or not isinstance(group_refs, Sequence):
        group_refs = [group_refs]
    targets: list[str] = []
    for item in group_refs:
        ref = clean_ref(item)
        if ref and ref not in targets:
            targets.append(ref)
    if not targets:
        return {"ok": False, "code": CODE_FAILED, "error": "没有选中任何群", "results": []}
    if len(targets) > BATCH_MAX:
        # **不静默截断** —— 说清上限并让人自己分批（截断会让人以为全发了）
        return {
            "ok": False, "code": CODE_FAILED, "results": [],
            "error": f"一次最多对 {BATCH_MAX} 个群执行（本次 {len(targets)} 个）",
            "hint": "请分批操作。平台限频是 60 条/分钟（机器人维度），"
                    "一次打太多群会集体失败。",
            "batch_max": BATCH_MAX,
        }

    results: list[dict[str, Any]] = []
    for index, ref in enumerate(targets):
        if index:
            await asyncio.sleep(BATCH_INTERVAL_SECONDS)
        out = await run_op(
            services, op_id=op.op_id, group_ref=ref, params=params,
            confirm=confirm, confirm_text=confirm_text,
        )
        out.pop("op_id", None)
        results.append(out)

    ok_count = sum(1 for item in results if item.get("ok"))
    return {
        "ok": bool(results) and ok_count == len(results),
        "op_id": op.op_id,
        "title": op.title,
        "total": len(results),
        "ok_count": ok_count,
        "fail_count": len(results) - ok_count,
        "results": results,
        "at": time.time(),
    }


__all__ = [
    "BATCH_INTERVAL_SECONDS", "BATCH_MAX",
    "audit", "build_ops_page", "run_batch", "run_op", "selectable_groups",
]
