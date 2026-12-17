"""总览页「今天怎么样」的聚合查询 —— 独立 mixin（宿主只登记一行）。

为什么单独一个文件：`infra/storage.py` 已远超行数预算，按项目纪律拆模块。
为什么是"今天"而不是"最近 24 小时"：用户看总览时问的是"今天出了什么事"，
滚动 24 小时会把昨天的尾巴混进来；日界由调用方（features 层）算好传进来，
**本模块不碰时区**（那是展示层的决定，且要能写进界面文案）。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from core.log import get_logger
from core.models import ActionKind

from .storage_backfill import STATE_PENDING

_log = get_logger()

#: 动作种类全集（与 :class:`core.models.ActionKind` 同序，用它当唯一来源）。
#: 用于给「今天动作成功/失败」补零值：动作种类增减时这里自动跟上，
#: 不会出现"面板少一个键"的静默漂移。
_ACTION_KEYS: tuple[str, ...] = tuple(kind.value for kind in ActionKind)

#: 这些 code 在旧证据行里表示“跳过/未执行”，**不是失败**。
_SKIPPED_RESULT_CODES: tuple[str, ...] = (
    "skipped", "suppressed_recent", "dry_run", "disabled", "not_enabled",
)


class OverviewStatsMixin:
    """``overview_*``：总览页要用的聚合查询（一次查完、只读、不抛）。"""

    async def overview_today(self, *, day_start: float, now: float | None = None) -> dict[str, Any]:
        """返回 ``{received, judged, blocked, actions{...}}``。

        ⚠️ 任何一项查不到都返回 ``{"error": "..."}`` 而**不抛** —— 总览页不该因为
        一个统计查询失败就整页空白（那时用户连"为什么"都看不到）。
        """
        if not getattr(self, "ready", False):
            return {"error": "store_not_ready"}
        end = float(now if now is not None else time.time())
        start = float(day_start)
        try:
            return await asyncio.to_thread(self._overview_today, start, end)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 总览今日统计失败：%s", type(exc).__name__)
            return {"error": type(exc).__name__}

    def _overview_today(self, start: float, end: float) -> dict[str, Any]:
        out: dict[str, Any] = {"received": 0, "judged": 0, "blocked": 0}
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM raw_messages"
                " WHERE direction = 'in' AND ts >= ? AND ts < ?",
                (start, end),
            ).fetchone()
            out["received"] = int((row or (0,))[0] or 0)

            row = self._conn.execute(
                "SELECT COUNT(*) FROM judge_calls WHERE ok = 1 AND ts >= ? AND ts < ?",
                (start, end),
            ).fetchone()
            out["judged"] = int((row or (0,))[0] or 0)

            row = self._conn.execute(
                "SELECT COUNT(*) FROM violations WHERE ts >= ? AND ts < ?",
                (start, end),
            ).fetchone()
            out["blocked"] = int((row or (0,))[0] or 0)

        return out

    # -- 方案 B（v0.68.4）：总览新字段的聚合 -------------------------------
    #
    # 口径（与 ``_scratch/overview-contract-v0684.md`` 对应）：
    #
    # * 窗口恒为 ``[day_start, now)`` —— 与 ``overview_today`` **同一口径**
    #   （"今天 00:00 起"），不另算滚动 24 小时；
    # * 全部**只读**、持同一把锁；任何查询失败返回 ``None``（由 features 层
    #   降级成 None/空值），**绝不抛** —— 总览不许因一个统计失败而整页空白；
    # * ``action_evidence`` **不筛 dry_run**：动作阶段在演练 / 只上报时本就不会
    #   执行平台动作，表里的行都是真实执行结果；筛掉反而会把「只上报」的
    #   邮件通知漏计（那种行的 dry_run 可能为 0 也可能为 1，语义已由动作自己
    #   在结果里说明）。

    async def overview_action_stats(
        self, *, day_start: float, now: float | None = None
    ) -> tuple[dict[str, int], dict[str, int]] | None:
        """返回 ``(ok_map, failed_map)``（键=动作名，补零到全集）。

        失败/未就绪返回 ``None``；调用方据此给空表（不把"查不到"伪装成 0 次）。
        """
        if not getattr(self, "ready", False):
            return None
        try:
            return await asyncio.to_thread(
                self._overview_action_stats,
                float(day_start),
                float(now if now is not None else time.time()),
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 总览动作统计失败：%s", type(exc).__name__)
            return None

    def _overview_action_stats(
        self, start: float, end: float
    ) -> tuple[dict[str, int], dict[str, int]]:
        ok = {name: 0 for name in _ACTION_KEYS}
        failed = {name: 0 for name in _ACTION_KEYS}
        with self._lock:
            rows = self._conn.execute(
                "SELECT action, ok, status, COUNT(*) FROM action_evidence"
                " WHERE ts >= ? AND ts < ? GROUP BY action, ok, status",
                (start, end),
            ).fetchall()
        for action, flag, status, count in rows:
            key = str(action or "")
            status_text = str(status or "").strip().lower()
            if status_text == "skipped":
                continue
            if status_text == "failed":
                bucket = failed
            else:
                bucket = ok if int(flag or 0) == 1 else failed
            # 未知动作名（旧库 / 未来新增但枚举没登记）不进面板表，避免出现
            # 前端不认识的键；数量仍可从「动作证据」页逐条看到。
            if key in bucket:
                bucket[key] += int(count or 0)
        return ok, failed

    async def overview_disposition_stats(
        self, *, day_start: float, now: float | None = None
    ) -> dict[str, int] | None:
        """今天按**消息**聚合处置结果（用户 2026-11-02 要求）。

        口径：
        * **失败** = 该消息至少有一个真实失败动作；
        * **成功** = 该消息有真实成功动作且没有任何真实失败动作（跳过不算失败，也不冒充成功）；
        * **只有跳过** = 两者都不计，单独给 ``skipped_messages``。
        * 同一消息多个动作只算一条消息，不再按动作次数重复计数。
        """
        if not getattr(self, "ready", False):
            return None
        try:
            return await asyncio.to_thread(
                self._overview_disposition_stats,
                float(day_start),
                float(now if now is not None else time.time()),
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 总览处置消息统计失败：%s", type(exc).__name__)
            return None

    def _overview_disposition_stats(self, start: float, end: float) -> dict[str, int]:
        skipped_codes = ("skipped", "suppressed_recent", "dry_run", "disabled", "not_enabled")
        placeholders = ",".join("?" for _ in skipped_codes)
        with self._lock:
            rows = self._conn.execute(
                "SELECT group_ref,"
                " CASE WHEN message_id <> '' THEN message_id ELSE 'evidence:' || id END AS mid,"
                " SUM(CASE WHEN status = 'failed' OR"
                "   (status = '' AND ok = 0 AND code NOT IN (" + placeholders + "))"
                "   THEN 1 ELSE 0 END) AS failed_n,"
                " SUM(CASE WHEN status = 'ok' OR (status = '' AND ok = 1)"
                "   THEN 1 ELSE 0 END) AS ok_n"
                " FROM action_evidence WHERE ts >= ? AND ts < ?"
                " GROUP BY group_ref, mid",
                (*skipped_codes, start, end),
            ).fetchall()
        ok_messages = failed_messages = skipped_messages = 0
        for _group, _mid, failed_n, ok_n in rows:
            failed = int(failed_n or 0)
            ok = int(ok_n or 0)
            if failed:
                failed_messages += 1
            elif ok:
                ok_messages += 1
            else:
                skipped_messages += 1
        return {
            "ok_messages": ok_messages,
            "failed_messages": failed_messages,
            "skipped_messages": skipped_messages,
            "messages": ok_messages + failed_messages + skipped_messages,
        }

    async def overview_judge_stats(
        self, *, day_start: float, now: float | None = None
    ) -> tuple[int, int] | None:
        """返回 ``(ok, failed)``：今天**真实发生的判定调用**成功/失败次数。

        ⚠️ 这是**调用次数**，不是消息条数（一次消息可能重试/降级/补判多次）。

        ⚠️ 必须剔除"没调用模型"的留痕行，否则会把"没判"说成"判定失败"：
        * ``source='short_circuit'`` —— 未判定的短路留痕（pipeline 写入，ok=0）；
        * ``reason LIKE 'llm_not_called:%'`` —— 规则/词表短路，压根没调模型
          （见 features/judge_trace_feature.py 的 ``_skip_reason_of``）；
        * ``reason='not_judged'`` —— 判定阶段没跑到（更早的短路）。
        """
        if not getattr(self, "ready", False):
            return None
        try:
            return await asyncio.to_thread(
                self._overview_judge_stats,
                float(day_start),
                float(now if now is not None else time.time()),
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 总览判定统计失败：%s", type(exc).__name__)
            return None

    def _overview_judge_stats(self, start: float, end: float) -> tuple[int, int]:
        ok = failed = 0
        with self._lock:
            rows = self._conn.execute(
                "SELECT ok, COUNT(*) FROM judge_calls"
                " WHERE ts >= ? AND ts < ?"
                " AND COALESCE(source, '') != 'short_circuit'"
                " AND reason NOT LIKE 'llm_not_called:%'"
                " AND reason != 'not_judged'"
                " GROUP BY ok",
                (start, end),
            ).fetchall()
        for flag, count in rows:
            if int(flag or 0) == 1:
                ok += int(count or 0)
            else:
                failed += int(count or 0)
        return ok, failed

    async def overview_provider_usage(
        self, *, day_start: float, now: float | None = None, limit: int = 5
    ) -> dict[str, Any] | None:
        """今天**按实际模型**聚合的判定调用次数（v0.69.1 用户拍板 B）。

        为什么：每群可配不同主模型/降级链，总览只显示一个"代表模型"会误导；
        必须回答"今天到底哪些模型被真实调用了、各成功/失败多少次"。

        Returns:
            ``{"items":[{"provider","ok","failed","total"}], "total", "model_count",
            "unknown"}``；``items`` 按调用次数降序、同数按模型名升序（稳定），最多 ``limit`` 项。
            ``provider=""`` 表示旧留痕没记 ``used_provider_id`` —— 计入 ``unknown``，
            不冒充某个模型。store 未就绪时返回 ``None``（不把"查不到"伪装成 0 次）。

        ⚠️ 与 :meth:`overview_judge_stats` **同一套过滤**：剔除
        ``source='short_circuit'`` / ``reason LIKE 'llm_not_called:%'`` / ``reason='not_judged'``
        这些"压根没调模型"的留痕行；是**调用次数**，不是消息条数（一次消息可能重试/降级/补判多次）。
        """
        if not getattr(self, "ready", False):
            return None
        try:
            return await asyncio.to_thread(
                self._overview_provider_usage,
                float(day_start),
                float(now if now is not None else time.time()),
                max(1, int(limit)),
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 总览模型使用统计失败：%s", type(exc).__name__)
            return None

    def _overview_provider_usage(
        self, start: float, end: float, limit: int
    ) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT COALESCE(used_provider_id, '') AS provider, ok, COUNT(*)"
                " FROM judge_calls"
                " WHERE ts >= ? AND ts < ?"
                " AND COALESCE(source, '') != 'short_circuit'"
                " AND reason NOT LIKE 'llm_not_called:%'"
                " AND reason != 'not_judged'"
                " GROUP BY provider, ok",
                (start, end),
            ).fetchall()
        aggregate: dict[str, dict[str, Any]] = {}
        unknown = 0
        for provider, ok, count in rows:
            name = str(provider or "")
            n = int(count or 0)
            if not name:
                unknown += n
                continue
            item = aggregate.setdefault(
                name, {"provider": name, "ok": 0, "failed": 0, "total": 0}
            )
            if int(ok or 0) == 1:
                item["ok"] += n
            else:
                item["failed"] += n
            item["total"] += n
        items = sorted(
            aggregate.values(),
            key=lambda item: (-int(item["total"]), str(item["provider"])),
        )[:limit]
        total = sum(int(item["total"]) for item in aggregate.values()) + unknown
        return {
            "items": [dict(item) for item in items],
            "total": total,
            "model_count": len(aggregate),
            "unknown": unknown,
        }

    async def overview_by_group(
        self, *, day_start: float, now: float | None = None, limit: int = 5
    ) -> list[dict[str, Any]] | None:
        """违规 Top N 群 + 同窗口同群的动作数 / 失败数。

        返回 ``[{group_ref, violations, actions, failed}]``，**不含 label**
        —— label 由 features 层用面板统一的「备注 > 群名 > 空串」映射补
        （与违规页/图片页同源，不在 SQL 里另取一份）。失败返回 ``None``。
        """
        if not getattr(self, "ready", False):
            return None
        try:
            return await asyncio.to_thread(
                self._overview_by_group,
                float(day_start),
                float(now if now is not None else time.time()),
                int(limit),
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 总览分群统计失败：%s", type(exc).__name__)
            return None

    def _overview_by_group(
        self, start: float, end: float, limit: int
    ) -> list[dict[str, Any]]:
        top = max(1, int(limit or 1))
        with self._lock:
            rows = self._conn.execute(
                "SELECT group_ref, COUNT(*) AS n FROM violations"
                " WHERE ts >= ? AND ts < ? GROUP BY group_ref"
                " ORDER BY n DESC, group_ref ASC LIMIT ?",
                (start, end, top),
            ).fetchall()
            if not rows:
                return []
            counts = [(str(r[0] or ""), int(r[1] or 0)) for r in rows]
            marks = ",".join("?" for _ in counts)
            known = ",".join("?" for _ in _ACTION_KEYS)
            skip_marks = ",".join("?" for _ in _SKIPPED_RESULT_CODES)
            acts = self._conn.execute(
                "SELECT group_ref, COUNT(*),"
                " SUM(CASE WHEN status = 'failed' OR"
                "   (status = '' AND ok = 0 AND code NOT IN (" + skip_marks + "))"
                "   THEN 1 ELSE 0 END)"
                " FROM action_evidence"
                f" WHERE ts >= ? AND ts < ? AND group_ref IN ({marks})"
                #: 只数**已知动作名** —— 与上面两张 map 的口径一致（未知动作名不进面板表）。
                f" AND action IN ({known})"
                " GROUP BY group_ref",
                (*(_SKIPPED_RESULT_CODES), start, end, *(ref for ref, _n in counts), *_ACTION_KEYS),
            ).fetchall()
        action_map = {
            str(r[0] or ""): (int(r[1] or 0), int(r[2] or 0)) for r in acts
        }
        out: list[dict[str, Any]] = []
        for ref, violations in counts:
            actions, failed = action_map.get(ref, (0, 0))
            out.append(
                {
                    "group_ref": ref,
                    "violations": violations,
                    "actions": actions,
                    "failed": failed,
                }
            )
        return out

    async def overview_backfill(self) -> dict[str, Any] | None:
        """断网补判队列待处理数 + 最旧入队时间（``None`` = 读不到）。"""
        if not getattr(self, "ready", False):
            return None
        try:
            return await asyncio.to_thread(self._overview_backfill)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 总览补判队列统计失败：%s", type(exc).__name__)
            return None

    def _overview_backfill(self) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*), MIN(created_ts) FROM judge_backfill"
                " WHERE state = ?",
                (STATE_PENDING,),
            ).fetchone()
        count = int((row or (0,))[0] or 0)
        oldest = (row or (0, None))[1]
        return {
            "queued": count,
            "oldest_ts": float(oldest) if oldest is not None else None,
        }

    async def overview_join_pending(self) -> int | None:
        """入群申请里 ``status='pending'`` 的总数（不含正在处理的 ``processing``）。

        为什么只算 pending：``processing`` 表示已有审批流程领走了它、正在调平台，
        把它算进"待办"会造成同一个申请被提示两次。
        """
        if not getattr(self, "ready", False):
            return None
        try:
            return await asyncio.to_thread(self._overview_join_pending)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 总览入群申请统计失败：%s", type(exc).__name__)
            return None

    def _overview_join_pending(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM join_requests WHERE status = 'pending'"
            ).fetchone()
        return int((row or (0,))[0] or 0)

    async def overview_db_bytes(self) -> int | None:
        """``n_guard.db`` 文件字节数（读不到返回 ``None``，不抛）。"""
        path = getattr(self, "_path", None)
        if path is None:
            return None
        try:
            return await asyncio.to_thread(self._overview_db_bytes, path)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 总览数据库体积读取失败：%s", type(exc).__name__)
            return None

    def _overview_db_bytes(self, path: Any) -> int:
        with self._lock:
            return int(path.stat().st_size)


__all__ = ["OverviewStatsMixin"]
