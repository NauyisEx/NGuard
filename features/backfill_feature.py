"""断网补偿判定（**补判**）—— 后台 ticker + 补判执行器。

它是什么
--------
断网期间语义判定拿不到结论（``判定调用失败（network_down）`` / 超时 / 出错）。
那些消息**既不是违规也不是合规，只是没判** —— 这一层负责在网络恢复后把它们
**重新判一遍**，并按判定结果**照常处置**（撤回 / 群内警告 / 禁言 / 通知）。

与 :mod:`infra.llm_outage`（断网闸门）的分工
-------------------------------------------
闸门管"**发送当下**别空等"（秒级：立即返回 ``network_down``、冷却后放一条探针）；
本模块管"**当场没等到之后**怎么补"（分钟级：入队、等网络回来、重判一次）。
两者是先后两段，不是二选一。

四条"看起来接好、实际错"的坑（实现逐条绕开）
--------------------------------------------
1. **``wl_hits`` 必须进快照**：不带它，``mute_seconds_for_decision`` 只能走
   "按次数递增"那一档 —— 用户配的 1 秒会变成 600 秒（``core/decision.py`` 记着
   同一起真机事故）。⇒ :func:`_materials_of` 会把 ``wl_hits`` 原样放回材料。
2. **``context_entries`` 必须进快照**：不带它，连带撤回会因为拿不到 message_id
   **永久丢失**，而且表现为 ``skipped /「无需连带撤回」``（"无需"口径、**不报错**）。
   ⇒ 这里把它们重建回 :class:`core.models.HistoryEntry`，交给**真实的**
   ``ContextTargetStage`` 重新算目标。
3. **邮件不能变空壳**：``core/actions/notify`` 要读原始结构 / 未截断全文 /
   图片字节 / 上下文条目。快照带得起的都带（那两份文本、上下文条目）；
   带不起的（图片字节）**在邮件里明说**"本邮件不含图片附件"，绝不静默空壳。
4. **动作只能执行一次**：持久层几乎没有幂等（只有撤回有 ``recalled_at``，
   禁言没有）。⇒ 靠 ``claim_backfill``（原子领取）＋ ``reserve_backfill_actions``
   （**发请求之前**占位）＋"处置阶段失败标 ``unknown`` 且不重试"。

策略必须**重判**
----------------
补判可能发生在几十分钟之后，这期间群配置、实例白名单都可能变了。所以：
* 群已不在配置里 / 审核被关 / 成员被加进免审 ⇒ **标 dropped 并记原因**（不动手）；
* 演练模式下只判定和记录。本群关闭审核或当前处于定时暂停时直接跳过补判。

平台端口**如实取**
------------------
从 ``PlatformCache`` 取消息快照所属的机器人端口。目标实例还没收到群消息时，
保留 pending 等待下次重试，并记录未能取到端口的原因。

后台任务契约
------------
``while True`` + ``await asyncio.sleep(interval)`` + **让 ``CancelledError`` 冒泡**
（照抄 ``features/maintenance_feature.py`` 与 ``main.py`` 的取消契约：吞掉它会让
卸载后日志继续刷）。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Iterable, Mapping, Sequence

from adapters.platform_ids import QQ_OFFICIAL_PLATFORMS
from core import review_defaults as defaults
from core import keys
from core.context import (
    MATERIAL_RAW_PAYLOAD,
    MATERIAL_RAW_RENDERED,
    ReviewContext,
)
from core.decision import decide, table_hits
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from core.models import HistoryEntry, MessageEnvelope, Role, Verdict
from core.policy import PolicyResolver
from core.stages_builtin import backfill_reason_of, decision_config_from_policy
from core.stages_context import CONTEXT_ENTRIES_KEY, CONTEXT_TEXTS_KEY
from infra import llm_outage

_log = get_logger()

#: 与内部设置 schema 的默认值一致（读配置失败时按它们走，并留痕）。
DEFAULT_INTERVAL_SECONDS = 15
DEFAULT_TTL_MINUTES = 60
DEFAULT_MAX_ROWS = 500
DEFAULT_MAX_ATTEMPTS = 5

#: 本功能消费的配置键（契约测试会核对它们都在 schema 里存在）。
BACKFILL_CONFIG_KEYS: tuple[str, ...] = (
    keys.ADV_JUDGE_BACKFILL_ENABLE,
    keys.ADV_JUDGE_BACKFILL_TTL_MINUTES,
    keys.ADV_JUDGE_BACKFILL_MAX_ROWS,
    keys.ADV_JUDGE_BACKFILL_INTERVAL_SECONDS,
    keys.ADV_JUDGE_BACKFILL_MAX_ATTEMPTS,
)

#: 补判邮件里**必须**出现的那句披露（缺原文 / 缺附件不许静默）。
MAIL_DISCLOSURE_PREFIX = "【补判】"


# ---------------------------------------------------------------------------
# 配置读取（**任何异常都退回默认值并留痕**，不静默）
# ---------------------------------------------------------------------------


def _int_setting(
    settings: Any, key: str, default: int, *, minimum: int,
    maximum: int | None = None,
) -> int:
    if settings is None:
        return default
    try:
        return int(settings.get_int(key, default, minimum=minimum, maximum=maximum))
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "[N-Guard] 补判配置读取失败（%s，%s）—— 退回默认 %d",
            key,
            type(exc).__name__,
            default,
        )
        return default


def _bool_setting(settings: Any, key: str, default: bool) -> bool:
    if settings is None:
        return default
    try:
        return bool(settings.get_bool(key, default))
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "[N-Guard] 补判配置读取失败（%s，%s）—— 退回默认 %s",
            key,
            type(exc).__name__,
            default,
        )
        return default


def backfill_enabled(settings: Any) -> bool:
    return _bool_setting(settings, keys.ADV_JUDGE_BACKFILL_ENABLE, True)


def _interval_seconds(settings: Any) -> int:
    return _int_setting(
        settings, keys.ADV_JUDGE_BACKFILL_INTERVAL_SECONDS,
        DEFAULT_INTERVAL_SECONDS, minimum=5,
    )


def _ttl_minutes(settings: Any) -> int:
    return _int_setting(
        settings, keys.ADV_JUDGE_BACKFILL_TTL_MINUTES,
        DEFAULT_TTL_MINUTES, minimum=5,
    )


def _max_rows(settings: Any) -> int:
    return _int_setting(
        settings, keys.ADV_JUDGE_BACKFILL_MAX_ROWS,
        DEFAULT_MAX_ROWS, minimum=10,
    )


def _max_attempts(settings: Any) -> int:
    return _int_setting(
        settings, keys.ADV_JUDGE_BACKFILL_MAX_ATTEMPTS,
        DEFAULT_MAX_ATTEMPTS, minimum=1,
    )


# ---------------------------------------------------------------------------
# 后台任务
# ---------------------------------------------------------------------------


def install(ctx: FeatureContext) -> None:
    """挂后台补判任务。

    ⚠️ 交给任务的是 ``ctx.stages`` / ``ctx.policy_layers`` **列表对象本身**
    （不是 ``tuple(...)`` 快照）：这两个列表在装配期还会被后面的功能追加
    （例如 ``trace`` 阶段、分群策略层）。快照下来会让"后注册的东西"
    在补判里**永远不生效**，而且不报错。
    """
    ctx.declare_keys(*BACKFILL_CONFIG_KEYS)
    ctx.on_background(
        "judge_backfill",
        lambda: backfill_loop(ctx.services, stages=ctx.stages, layers=ctx.policy_layers),
    )


async def backfill_loop(
    services: Mapping[str, Any],
    *,
    stages: Sequence[Any] = (),
    layers: Sequence[Any] = (),
) -> None:
    """**长驻**补判任务。由主干调度与取消（见 ``main.py`` 的终止流程）。"""
    settings = services.get("settings")
    _log.info(
        "[N-Guard] 断网补判任务已启动（轮询 %d 秒；队列上限 %d 条；等待上限 %d 分钟）",
        _interval_seconds(settings),
        _max_rows(settings),
        _ttl_minutes(settings),
    )
    # 启动自检：上次运行若在处理中途被杀，留下的 ``judging`` 行**不许重试**
    # （可能已经动过手），只如实标 unknown。失败不阻止任务启动。
    try:
        recovered = await _recover(services.get("store"))
        if recovered:
            _log.warning(
                "[N-Guard] 断网补判：上次中断留下 %d 条「可能已执行、也可能没执行」的记录"
                "（状态 unknown，不会自动重试），请到面板/库里复核",
                recovered,
            )
    except Exception as exc:  # noqa: BLE001
        _log.warning("[N-Guard] 断网补判启动自检失败（已忽略）：%s", type(exc).__name__)

    while True:
        try:
            interval = _interval_seconds(services.get("settings"))
            await asyncio.sleep(interval)
            result = await run_backfill_tick(services, stages=stages, layers=layers)
            if (
                result.get("claimed")
                or result.get("expired")
                or result.get("dropped")
                or result.get("pruned")
            ):
                _log.info(
                    "[N-Guard] 断网补判一轮：%s",
                    {k: v for k, v in result.items() if v not in (0, "", None)},
                )
        except asyncio.CancelledError:
            # **必须冒泡** —— 吞掉它会让卸载后任务无法结束。
            _log.info("[N-Guard] 断网补判任务已停止")
            raise
        except Exception as exc:  # noqa: BLE001 - 单轮失败不许杀死循环
            _log.warning(
                "[N-Guard] 断网补判单轮失败（继续下一轮）：%s", type(exc).__name__
            )


async def _recover(store: Any) -> int:
    """启动自检：``judging`` 遗留 ⇒ ``unknown``（不重试）。"""
    recover = getattr(store, "recover_backfill_judging", None)
    if not callable(recover):
        return 0
    return int(
        await recover(
            reason="interrupted_while_judging：可能已执行、也可能没执行（不自动重试）"
        )
    )


# ---------------------------------------------------------------------------
# 一轮
# ---------------------------------------------------------------------------


async def run_backfill_tick(
    services: Mapping[str, Any],
    *,
    stages: Sequence[Any] = (),
    layers: Sequence[Any] = (),
    now: float | None = None,
) -> dict[str, Any]:
    """跑一轮：清理 → 领取 → 判定 → 处置 → 落状态。返回可打印的计数。

    顺序是刻意的（与任务规格一致）：
    1. 闸门开着 ⇒ **整轮跳过**（网络还没回来，claim 了也只能推后）；
    2. 先 ``expire_ttl`` / ``drop_oldest_over_limit`` **再** claim ——
       反过来会让"刚领走的行"因为超限被删掉（那是"动作做了、记录没了"）；
    3. 每轮**只领一条**：补判本身要调模型 + 调平台，批量跑会长时间占住端口，
       也会让"一条卡住"变成"整队不动"。剩下的下一轮继续。
    """
    settings = services.get("settings")
    store = services.get("store")
    if store is None:
        return {"skipped": "no_store"}
    if not backfill_enabled(settings):
        # 关掉时**不写诊断**（每轮一条会刷屏）；开着的证据在入队阶段那条
        # ``backfill:skipped:disabled`` 上。
        return {"skipped": "disabled"}
    if llm_outage.is_open(settings):
        # 网络还不可用：这一轮不做任何事（尤其**不要** claim —— 领了也只能推后，
        # 白白多算一次 attempts）。
        return {"skipped": "outage_open"}

    moment = float(time.time() if now is None else now)
    expired = 0
    expire = getattr(store, "expire_backfill_ttl", None)
    if callable(expire):
        expired = int(await expire(_ttl_minutes(settings), moment))
    dropped = 0
    drop = getattr(store, "drop_oldest_backfill", None)
    if callable(drop):
        dropped = int(await drop(_max_rows(settings)))
    #: 终态台账（done / dropped / unknown）只留最近一批 —— 与 `violations`
    #: 同一条纪律：长期运行的表必须有保留上限，不能只增不减。
    #: ⚠️ 单独一个计数（**不并进 dropped**）：``dropped`` 是「从待补判队列里
    #: 丢掉了 N 条消息」（真的少做了一次补判），而台账裁剪删的是**已经处理完**
    #: 的旧记录 —— 混在一起会让日志读起来像「又丢了 N 条」。
    pruned = 0
    prune = getattr(store, "prune_backfill_ledger", None)
    if callable(prune):
        pruned = int(await prune(max(500, _max_rows(settings) * 5)))

    # 删除审计：补判任务是定时清理 judge_backfill 的唯一入口。
    total_removed = expired + dropped + pruned
    if total_removed > 0:
        record_audit = getattr(store, "record_deletion_audit", None)
        if callable(record_audit):
            try:
                await record_audit(
                    source="backfill",
                    target="judge_backfill",
                    scope="expire/drop/prune",
                    removed=total_removed,
                    detail={
                        "expired": expired,
                        "dropped": dropped,
                        "pruned_ledger": pruned,
                    },
                )
            except Exception as exc:  # noqa: BLE001 - 审计失败不影响补判
                _log.warning("[N-Guard] 补判删除审计写入失败：%s", type(exc).__name__)

    claim = getattr(store, "claim_backfill", None)
    if not callable(claim):
        return {
            "skipped": "store_without_backfill",
            "expired": expired,
            "dropped": dropped,
            "pruned": pruned,
        }
    row = await claim(moment)
    if row is None:
        return {
            "claimed": 0,
            "expired": expired,
            "dropped": dropped,
            "pruned": pruned,
        }

    result = await _process_row(
        row,
        services,
        stages=tuple(stages),
        layers=tuple(layers),
        settings=settings,
        store=store,
        now=moment,
    )
    result.update(
        {"claimed": 1, "expired": expired, "dropped": dropped, "pruned": pruned}
    )
    return result


async def _process_row(
    row: Mapping[str, Any],
    services: Mapping[str, Any],
    *,
    stages: Sequence[Any],
    layers: Sequence[Any],
    settings: Any,
    store: Any,
    now: float,
) -> dict[str, Any]:
    """处理一条已领取的快照。**永不抛异常**（失败要落到状态列上）。"""
    row_id = int(row.get("id") or 0)
    group_hint = str(row.get("group_ref") or "")[:12]
    message_hint = str(row.get("message_id") or "")[:12]

    policy = PolicyResolver(layers).resolve(_envelope_of(row, now=now), settings)

    # ---- 策略重判（补判可能发生在几十分钟之后：配置早已可能变了）------------
    if not bool(getattr(policy, "enabled", True)):
        # 插件被关：既不处置、也不丢弃 —— 推后等用户改回来（TTL 是最后兜底）。
        state = await _postpone(store, row, settings, now, "plugin_disabled")
        return {"state": state, "reason": "plugin_disabled"}
    if not bool(getattr(policy, "group_configured", True)):
        await _mark_dropped(store, row_id, "group_not_configured")
        _log.info(
            "[N-Guard] 补判跳过：群 %s… 已不在配置里（未配置 / 已解绑），本条不处置",
            group_hint,
        )
        return {"state": "dropped", "reason": "group_not_configured"}
    if not bool(getattr(policy, "review_enabled", True)):
        if (
            bool(getattr(policy, "review_schedule_enabled", False))
            and not bool(getattr(policy, "review_schedule_active", True))
        ):
            reason = "group_review_schedule_inactive"
        else:
            reason = "group_review_disabled"
        await _mark_dropped(store, row_id, reason)
        return {"state": "dropped", "reason": reason}
    sender = str(row.get("sender_ref") or "")
    exempt = tuple(str(x) for x in (getattr(policy, "exempt_users", ()) or ()))
    if sender and sender in exempt:
        # 免审是按群的名单，可以离线重判；角色豁免（豁免群管）无法重判 ——
        # 快照里没有 role，见 _envelope_of 的说明。
        await _mark_dropped(store, row_id, "exempt_user")
        return {"state": "dropped", "reason": "exempt_user"}

    scope = _platform_scope(settings)
    if scope is not None and str(row.get("platform_id") or "") not in scope:
        reason = "platform_not_enabled" if scope else "platform_scope_empty"
        await _mark_dropped(store, row_id, reason)
        _log.info(
            "[N-Guard] 补判跳过：机器人实例 %s… 不在生效白名单（%s），本条不处置",
            str(row.get("platform_id") or "")[:12],
            reason,
        )
        return {"state": "dropped", "reason": reason}

    # ---- 平台端口（如实取，不猜）------------------------------------------
    port, port_reason = _platform_port(services, row)
    if port is None:
        state = await _postpone(store, row, settings, now, port_reason)
        _log.info(
            "[N-Guard] 补判暂缓：群 %s… 消息 %s… 暂时拿不到平台端口（%s）—— 保持待补判",
            group_hint,
            message_hint,
            port_reason,
        )
        return {"state": state, "reason": port_reason}

    # ---- 判定 -------------------------------------------------------------
    if services.get("llm") is None:
        # 没有模型端口就**判不了**：推后而不是标 done —— 标 done 等于把
        # 一条没判的消息记成「判过了、无违规」（静默少做）。
        state = await _postpone(store, row, settings, now, "no_llm_port")
        return {"state": state, "reason": "no_llm_port"}
    judge = _stage(stages, "judge")
    if judge is None:
        state = await _postpone(store, row, settings, now, "no_judge_stage")
        return {"state": state, "reason": "no_judge_stage"}

    context = _context_of(
        row,
        policy=policy,
        settings=settings,
        port=port,
        notifier=services.get("notifier"),
        services=services,
        now=now,
    )
    try:
        judged = await judge.run(context)
        context = getattr(judged, "context", context)
    except Exception as exc:  # noqa: BLE001 - 判定阶段自己会兜；这里兜第二层
        # 判定阶段整体炸了 ⇒ **还没有任何动作被发出** ⇒ 可以安全重试。
        state = await _postpone(
            store, row, settings, now, f"judge_failed:{type(exc).__name__}"
        )
        return {"state": state, "reason": "judge_failed"}

    # ★ 判完仍然失败（网络还没好透、闸门又还没打开）⇒ **推后重判**。
    # 这一条不写的话，一次失败补判会走到 ``decide`` 拿到空决定，然后把
    # 这条标成 done —— 那是把「没判」记成「判过、无违规」，静默少做。
    # 例外：词表已经给出**确定违规**（本地规则，与网络无关）⇒ 继续处置。
    still_failing = backfill_reason_of(
        context.rule_results, context.diagnostics
    )
    if still_failing and not any(
        getattr(r, "verdict", None) is Verdict.VIOLATION
        for r in context.rule_results
    ):
        state = await _postpone(
            store, row, settings, now, f"judge_still_failing:{still_failing}"
        )
        return {"state": state, "reason": "judge_still_failing"}

    # 连带撤回的目标由**真实**的 ContextTargetStage 重算（读快照里的
    # context_entries）—— 不在这里重写"挑哪几条"，那会是第二份判据。
    target_stage = _stage(stages, "context_targets")
    if target_stage is not None:
        try:
            targeted = await target_stage.run(context)
            context = getattr(targeted, "context", context)
        except Exception as exc:  # noqa: BLE001
            context = context.note(
                f"backfill:context_targets_failed:{type(exc).__name__}"
            )

    # ---- 决策（与主流水线同一个入口，不另写一份）----------------------------
    decision = decide(
        context.rule_results,
        config=decision_config_from_policy(context),
        strike_count=context.strike_count,
        #: ★ 与主流水线同一个入口（``table_hits``）：只读 ``wl_hits`` 会让
        #: 图片黑名单表在**补判**这条路径上整条失效 —— 而补判恰恰是
        #: "断网期间的消息事后补处置"，用户最看不见、也最容易漏的一条路。
        wordlist_hits=table_hits(context.materials),
    )
    context = context.evolve(decision=decision)
    context = context.note(
        "backfill:decided:violated=%d:actions=%s"
        % (
            int(bool(decision.violated)),
            "+".join(kind.value for kind in decision.actions) or "-",
        )
    )

    # ---- 处置（**只能一次**）----------------------------------------------
    acted: tuple[Any, ...] = ()
    act = _stage(stages, "act")
    if not decision.actions:
        context = context.note("backfill:not_acting:no_actions")
    elif not context.should_act:
        # dry_run / 观察模式：**只判定不处置**（如实记账，别假装做了）。
        reason = "dry_run" if context.policy.dry_run else "observe_only"
        context = context.note(f"backfill:not_acting:{reason}")
        _log.info(
            "[N-Guard] 补判只判定不处置（%s）：群 %s… 消息 %s…",
            reason,
            group_hint,
            message_hint,
        )
    elif act is None:
        context = context.note("backfill:not_acting:no_act_stage")
    else:
        reserve = getattr(store, "reserve_backfill_actions", None)
        if callable(reserve):
            reserved = bool(await reserve(row_id, decision.actions))
            if not reserved:
                # 这一行**已经有占位** ⇒ 上一次已经走到"要动手"这一步。
                # 绝不重放（撤回/禁言不是幂等操作）。
                await _mark_unknown(store, row_id, "reserved_actions_present")
                return {"state": "unknown", "reason": "reserved_actions_present"}
        try:
            acted_result = await act.run(context)
            acted_ctx = getattr(acted_result, "context", context)
            acted = tuple(getattr(acted_ctx, "action_results", ()) or ())
            context = acted_ctx
        except Exception as exc:  # noqa: BLE001
            # 占位已写 ⇒ 请求**可能已经发出去**并落地了。标 unknown、不重试。
            await _mark_unknown(
                store,
                row_id,
                f"act_failed:{type(exc).__name__}：可能已执行、也可能没执行（不重试）",
            )
            _log.warning(
                "[N-Guard] 补判处置阶段异常（%s）：群 %s… 消息 %s… 已标 unknown（不重试）",
                type(exc).__name__,
                group_hint,
                message_hint,
            )
            return {"state": "unknown", "reason": "act_failed"}

    # ---- 落记录 + 动作证据 -------------------------------------------------
    #: 动作证据由 ``ActStage._record_evidence`` 逐条落（那是全项目**唯一**的
    #: 落盘点，见那里的 docstring）；这里补的是"判定"那一本账。
    record = await _record_violation(store, context)
    if record != "not_recorded":
        context = context.note(f"backfill:record:{record}")

    summary = ",".join(f"{r.step}:{r.code}" for r in acted) or "no_action"
    await _mark_done(store, row_id, summary)
    _log.info(
        "[N-Guard] 断网补判完成：群 %s… 消息 %s… 违规=%s 动作=%s 记录=%s",
        group_hint,
        message_hint,
        "是" if context.violated else "否",
        summary,
        record,
    )
    return {"state": "done", "violated": bool(context.violated), "actions": summary}


# ---------------------------------------------------------------------------
# 快照 → 上下文（重建）
# ---------------------------------------------------------------------------


def _envelope_of(row: Mapping[str, Any], *, now: float) -> MessageEnvelope:
    """按快照重建入站信封。

    ⚠️ 三个字段是**补出来的默认值**，都在这里写明理由：
    * ``role``：快照没存（存了也只是当时那一刻的角色，几十分钟后早已无意义）。
      给 ``MEMBER`` 的含义是"**不再按角色做一次豁免判断**" —— 原消息当时走到了
      ``judge``，说明它当时没有被角色豁免；这里若给 ``UNKNOWN`` 反而会让
      ``exempt_group_admin`` 这类判据悄悄失效且看不出来。
    * ``timestamp``：用 ``message_ts``；缺失（老行）才退回"现在"。
      它只用来算 ``age_seconds`` 给平台参考 —— **本地不据此拦撤回**
      （见 ``core/ports.py`` 的 ``recall``：官方"2 分钟"经实测不成立）。
    * ``platform``：快照里带的是原始值；缺失时给 ``unknown``（如实，不冒充 qq）。
    """
    message_ts = float(row.get("message_ts") or 0.0)
    return MessageEnvelope(
        platform=str(row.get("platform") or "") or "unknown",
        platform_id=str(row.get("platform_id") or ""),
        group_ref=str(row.get("group_ref") or ""),
        sender_ref=str(row.get("sender_ref") or ""),
        sender_name=str(row.get("sender_name") or ""),
        message_id=str(row.get("message_id") or ""),
        text=str(row.get("text") or ""),
        timestamp=message_ts or float(now),
        role=Role.MEMBER,
    )


def _entries_of(row: Mapping[str, Any]) -> tuple[HistoryEntry, ...]:
    """快照里的上下文条目 → :class:`HistoryEntry`（连带撤回要用它们的 message_id）。"""
    out: list[HistoryEntry] = []
    for item in row.get("context_entries") or ():
        if not isinstance(item, Mapping):
            continue
        message_id = str(item.get("message_id") or "")
        if not message_id:
            # 没有 message_id 的历史条目**撤不了** —— 不假装它在。
            continue
        out.append(
            HistoryEntry(
                message_id=message_id,
                sender_name=str(item.get("sender_name") or ""),
                text=str(item.get("text") or ""),
                timestamp=float(item.get("timestamp") or 0.0),
            )
        )
    return tuple(out)


def _mail_header(row: Mapping[str, Any]) -> str:
    """补判邮件的**披露头**：缺什么就说什么，绝不静默空壳（坑 3）。"""
    parts = [
        f"{MAIL_DISCLOSURE_PREFIX}本条消息在断网期间没能判定，"
        "网络恢复后按当时保存的快照补判。"
    ]
    if not str(row.get("raw_rendered") or ""):
        parts.append("快照里没有未截断的原文副本，下面这段是当时保存的正文。")
    if [u for u in (row.get("image_urls") or ()) if u]:
        parts.append("原图没有随快照保存（只记了地址），**本邮件不含图片附件**。")
    if not str(row.get("raw_payload") or ""):
        parts.append("平台原始结构也未随快照保存。")
    return " ".join(parts)


def _materials_of(row: Mapping[str, Any], *, policy: Any) -> dict[str, Any]:
    """按快照重建 ``materials``。

    ★ 四个关键键的来龙去脉：
    * ``audit_text`` —— **判定输入**。优先用快照里的"未截断送审全文"（那正是
      采集阶段合成的那一份），再按 ``collect_max_audit_chars`` 截一次
      （与采集阶段同一个上限，避免补判把一坨超长文本塞进提示词）。
    * ``wl_hits`` —— 词表命中（坑 1：禁言秒数的来源）。
    * ``context_entries`` / ``context`` —— 连带撤回与告警邮件都要（坑 2）。
    * ``image_slots`` / ``image_disclosure`` —— 图片**字节**带不进来，
      只带地址；这一对键让邮件如实说出"有图，但本邮件不含图"。
    """
    text = str(row.get("text") or "")
    rendered = str(row.get("raw_rendered") or "")
    limit = int(getattr(policy, "collect_max_audit_chars", defaults.AUDIT_CHARS) or defaults.AUDIT_CHARS)
    audit_text = (rendered or text)[: max(256, limit)]

    entries = _entries_of(row)
    materials: dict[str, Any] = {
        "text": text,
        "audit_text": audit_text,
        CONTEXT_ENTRIES_KEY: entries,
        CONTEXT_TEXTS_KEY: tuple(e.text for e in entries if e.text.strip()),
        "wl_hits": list(row.get("wl_hits") or ()),
        MATERIAL_RAW_PAYLOAD: str(row.get("raw_payload") or ""),
    }
    header = _mail_header(row)
    if rendered:
        #: 只在**真有**那份完整副本时才写 ``MATERIAL_RAW_RENDERED``：
        #: notify 会据它宣称"以上为完整送审文本，未截断" —— 没有副本时
        #: 让那句话不出现（否则邮件里会出现一句**假话**）。
        materials[MATERIAL_RAW_RENDERED] = f"{header}\n{rendered}"
    urls = [u for u in (row.get("image_urls") or ()) if u]
    if urls:
        materials["image_slots"] = len(urls)
        materials["image_disclosure"] = (
            f"补判：这条消息原有 {len(urls)} 张图，图片字节没有随快照保存，"
            "本邮件不含图片附件；要看原图请到群里查看。"
        )
    return materials


def _context_of(
    row: Mapping[str, Any],
    *,
    policy: Any,
    settings: Any,
    port: Any,
    notifier: Any,
    services: Mapping[str, Any],
    now: float,
) -> ReviewContext:
    """重建**最小** ``ReviewContext``（字段来源逐条写明）。

    * ``plan="review"`` —— ``should_act`` 要求它必须是 ``"review"``，
      否则**静默不处置**（见 ``core/context.py``）；
    * ``strike_count=0`` —— 刻意不拿"现在"的违规次数给一条**很久以前**的消息
      升级处罚：递增禁言档位会随计数膨胀，而这条消息该不该升级是当时的事。
      词表自带的固定禁言时长不受影响（它走 ``wl_hits``）。
    * ``extra={"llm": ...}`` —— 语义判定规则从 ``RuleContext.extra`` 取端口
      （看 ``core/rules/llm.py::_llm_from``）。
    * ``platform`` / ``notifier`` —— 从上下文传（``ActStage`` 就是这么取的）。
    """
    return ReviewContext(
        envelope=_envelope_of(row, now=now),
        policy=policy,
        settings=settings,
        now=now,
        plan="review",
        strike_count=0,
        materials=_materials_of(row, policy=policy),
        extra={"llm": services.get("llm")},
        platform=port,
        notifier=notifier,
    )


# ---------------------------------------------------------------------------
# 端口 / 阶段 / 白名单
# ---------------------------------------------------------------------------


def _stage(stages: Iterable[Any], name: str) -> Any:
    for stage in stages or ():
        if str(getattr(stage, "name", "")) == name:
            return stage
    return None


def _platform_scope(settings: Any) -> tuple[str, ...] | None:
    """生效实例白名单。语义与 ``GuardPipeline._enabled_platform_ids`` 逐条一致。

    * ``None`` —— 配置里没有这一项（嵌入式 / 单测）：不做范围判断；
    * 空元组 —— 显式配成空 = **一个都不管**；
    * 读取失败 ⇒ **空元组**（fail-closed：宁可不动手，也不去管一个陌生实例）。
    """
    if settings is None:
        return None
    try:
        if not settings.has(keys.ENABLED_PLATFORM_IDS):
            return None
        return tuple(str(x) for x in settings.get_items(keys.ENABLED_PLATFORM_IDS, ()))
    except Exception as exc:  # noqa: BLE001
        _log.warning(
            "[N-Guard] 补判读取实例白名单失败（%s）—— 按「一个都不管」处理",
            type(exc).__name__,
        )
        return ()


def _platform_port(services: Mapping[str, Any], row: Mapping[str, Any]) -> tuple[Any, str]:
    """按消息快照的实例标识和适配器类型取端口。"""
    platforms = services.get("platforms")
    select = getattr(platforms, "select", None)
    latest = getattr(platforms, "latest", None)
    if not callable(select) and not callable(latest):
        return None, "no_platform_cache"
    want = str(row.get("platform_id") or "")
    platform_type = str(row.get("platform") or "")
    try:
        if callable(select):
            port = select(want, platform_type if platform_type in QQ_OFFICIAL_PLATFORMS else "")
        else:
            port = latest()
    except Exception as exc:  # noqa: BLE001
        _log.warning("[N-Guard] 补判取平台端口失败（%s）", type(exc).__name__)
        return None, "platform_port_error"
    if port is None:
        # 刚重启、还没收到任何事件 —— 这是**正常状态**，不是故障。
        return None, "no_platform_port"
    got = str(getattr(port, "platform_id", "") or "")
    if want and got != want:
        return None, "platform_port_mismatch"
    return port, ""


# ---------------------------------------------------------------------------
# 状态落地（**每条都留痕**：丢弃/暂停都要能回答"为什么"）
# ---------------------------------------------------------------------------


async def _postpone(
    store: Any, row: Mapping[str, Any], settings: Any, now: float, reason: str
) -> str:
    """放回 pending 并推后 ``next_try_at``；次数用完 ⇒ ``dropped``。

    只用于"**还没有任何动作被发出**"的场景（拿不到端口 / 插件被关 / 阶段缺失 /
    判定整体失败）。处置阶段失败走 ``unknown``，**不走这里**。
    """
    row_id = int(row.get("id") or 0)
    attempts = int(row.get("attempts") or 0)
    if attempts >= _max_attempts(settings):
        await _mark_dropped(store, row_id, f"{reason};max_attempts={attempts}")
        return "dropped"
    release = getattr(store, "release_backfill", None)
    if not callable(release):
        return "judging"
    await release(
        row_id,
        next_try_at=float(now) + float(_interval_seconds(settings)),
        reason=reason,
    )
    return "pending"


async def _mark_done(store: Any, row_id: int, detail: str) -> None:
    mark = getattr(store, "mark_backfill_done", None)
    if callable(mark):
        await mark(row_id, last_error=detail)


async def _mark_dropped(store: Any, row_id: int, reason: str) -> None:
    mark = getattr(store, "mark_backfill_dropped", None)
    if callable(mark):
        await mark(row_id, reason=reason)
    else:
        _log.warning("[N-Guard] 补判丢弃未落库（存储不支持）：%s", reason)


async def _mark_unknown(store: Any, row_id: int, reason: str) -> None:
    mark = getattr(store, "mark_backfill_unknown", None)
    if callable(mark):
        await mark(row_id, reason=reason)


async def _record_violation(store: Any, context: ReviewContext) -> str:
    """补判也要落**判定账**（与 ``RecordStage`` 同一口径、同一判据）。

    只观察模式仍然记录（``should_record`` 的语义），否则"演练跑了一天什么都没看到"。
    """
    if not context.should_record:
        return "not_recorded"
    decision = context.decision
    if decision is None:
        return "not_recorded"
    try:
        changed = await store.add_violation(
            envelope=context.envelope,
            severity=decision.severity,
            category=decision.category,
            reason=decision.reason,
            rule_names=decision.rule_names,
            dry_run=bool(context.policy.dry_run),
            timestamp=context.now,
        )
    except Exception as exc:  # noqa: BLE001
        return f"failed:{type(exc).__name__}"
    return "stored" if changed else "not_changed"


BACKFILL_FEATURE = FeatureSpec(
    name="judge_backfill",
    install=install,
    description="断网补偿判定：没判成的消息入队，网络恢复后补判并照常处置（动作只执行一次）",
)


__all__ = [
    "BACKFILL_CONFIG_KEYS",
    "BACKFILL_FEATURE",
    "DEFAULT_INTERVAL_SECONDS",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_ROWS",
    "DEFAULT_TTL_MINUTES",
    "MAIL_DISCLOSURE_PREFIX",
    "backfill_enabled",
    "backfill_loop",
    "install",
    "run_backfill_tick",
]
