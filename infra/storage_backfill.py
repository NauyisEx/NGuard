"""**断网补偿判定队列**（``judge_backfill`` 表）的持久化。

它解决什么问题
--------------
用户 2026-10-17：「我部署的机器上就是可能偶尔有**几秒到数十秒网络断开**，然后
再自动连接。」断网期间语义判定拿不到结论（``判定调用失败（network_down）``），
而那些消息**不能就这么算了** —— 它们既没被判违规、也没被判合规，
只是"没判"。网络恢复后必须**补判**，并且按补判结果**照常处置**。

三条硬约束（每条都对应一个会"看起来接好、实际错"的坑）
------------------------------------------------------
1. **快照必须自包含**，不能只存外键：``raw_messages`` 有保留期（默认 90 天）
   与条数上限，补判可能发生在清理之后 —— 那时按 message_id 回查只会查到空，
   而空上下文会让连带撤回**永久丢失**且不报错（返回 ``skipped/「无需」``）。
   所以本表自带文本 / 上下文条目 / 词表命中 / 原始结构。
2. **领取必须原子**：``claim_one`` 用"条件 UPDATE + rowcount 校验"领取，
   配合同一把锁。同一条只能被一个 ticker 拿走 —— 这是"动作只执行一次"的第一道
   （也是唯一可靠的）保证。
3. **清理必须记账**：``expire_ttl`` / ``drop_oldest_over_limit`` 都**返回删改条数**，
   调用方负责写进可见诊断。静默丢消息是本项目点名的红线。

线程模型
--------
与其它 ``infra/storage_*.py`` 完全一致：``sqlite3`` 是同步的，所有操作经
:func:`asyncio.to_thread` 丢到线程池，用宿主那把锁串行化。
``ready`` 为假时**读返回空、写返回 False**（禁止假成功）。

表结构为什么不在本文件
----------------------
DDL 住在 ``infra/storage.py`` 的 ``_SCHEMA`` 里 —— 那是**唯一**建表处
（``initialize()`` 每次都 ``executescript``，于是老库自动补表，见那里的注释）。
本文件只放读写逻辑，避免两份 DDL 各自漂移。

命名为什么带 ``backfill`` 前缀
------------------------------
``SqliteStore`` 是**多继承宿主**，方法名重了就是"后定义者赢"的静默覆盖
（``count_violations`` 那次事故的成因，见 ``infra/storage.py`` 的
``count_violations_filtered`` docstring）。所以这里所有方法都带领域前缀，
``mark_done`` / ``claim_one`` 这种通用名刻意**不用**。
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Iterable, Mapping, Sequence

from core.log import get_logger

_log = get_logger()

# ---------------------------------------------------------------------------
# 状态机
# ---------------------------------------------------------------------------

#: 等待补判（``next_try_at`` 到点才能被领走）。
STATE_PENDING = "pending"
#: 已被某个 ticker 领走，正在判定 / 处置。**进程中途被杀 ⇒ 永远是 judging**，
#: 由启动自检（:meth:`BackfillMixin.recover_backfill_judging`）标成 ``unknown``。
STATE_JUDGING = "judging"
#: 补判完成（判定 + 处置都已走完，动作是否成功见 ``action_evidence``）。
STATE_DONE = "done"
#: 主动丢弃（TTL 到期 / 超时未判断 / 群配置已删 / 群不在实例白名单 …）。
#: ``last_error`` 里必须写明**为什么**。
STATE_DROPPED = "dropped"
#: **可能已处置、也可能没处置** —— 处理到一半进程被杀（``judging`` 遗留）。
#: 刻意**不重试**：撤回/禁言都不是幂等操作，"再试一次"等于把"可能做过一次"
#: 变成"确定做了两次"。如实记下来交给人工看。
STATE_UNKNOWN = "unknown"

#: 全部合法状态。写入前校验，避免拼错的状态名变成一个查不出来的孤行。
STATES: tuple[str, ...] = (
    STATE_PENDING,
    STATE_JUDGING,
    STATE_DONE,
    STATE_DROPPED,
    STATE_UNKNOWN,
)

#: 单列快照的字符上限（**不是**行为参数，是防一条超长消息撑爆磁盘）。
#:
#: 为什么是 512K：``advanced.raw_archive_mail_max_kb`` 的面板上限是 4096（4MB），
#: 而那是"一封邮件"的预算；队列里可能堆 200 条（``judge_backfill_max_rows``），
#: 照抄 4MB 就是 800MB 的库。512K 远大于任何一条正常群消息（实测最长 15149 字），
#: 超了截断并在 ``judge_reason`` 里留痕（截断必须有信号）。
MAX_SNAPSHOT_CHARS = 512 * 1024

#: 行字典里的列顺序 —— **只有这一处定义**（读路径按它 zip，抄两份必然漂移）。
_COLS: tuple[str, ...] = (
    "id",
    "created_ts",
    "state",
    "attempts",
    "next_try_at",
    "platform",
    "platform_id",
    "group_ref",
    "message_id",
    "sender_ref",
    "sender_name",
    "message_ts",
    "text",
    "image_urls",
    "context_entries",
    "wl_hits",
    "raw_payload",
    "raw_rendered",
    "judge_reason",
    "last_error",
    "reserved_actions",
)


def _clip(text: Any) -> str:
    """把快照文本截到 :data:`MAX_SNAPSHOT_CHARS`；截断**留下可见标记**。"""
    value = "" if text is None else str(text)
    if len(value) <= MAX_SNAPSHOT_CHARS:
        return value
    return value[:MAX_SNAPSHOT_CHARS] + "\n…（补判快照已截断）"


def _json_list(value: Any) -> str:
    """把可序列化的序列写成 JSON 文本；不可序列化 ⇒ ``'[]'``（并留痕由调用方做）。"""
    items = list(value or ())
    if not items:
        return "[]"
    try:
        return json.dumps(items, ensure_ascii=False, default=str)
    except Exception as exc:  # noqa: BLE001 - 序列化失败不许炸流水线
        _log.warning("[N-Guard] 补判快照序列化失败（%s），该项按空处理", type(exc).__name__)
        return "[]"


def _decode_list(raw: Any) -> list[Any]:
    """读回 JSON 列表。坏数据 ⇒ 空列表（**不抛**：一条坏行不该让整轮补判停摆）。"""
    text = str(raw or "").strip()
    if not text:
        return []
    try:
        value = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        _log.warning("[N-Guard] 补判快照 JSON 解析失败（%s），按空列表处理", type(exc).__name__)
        return []
    return value if isinstance(value, list) else []


class BackfillMixin:
    """``judge_backfill`` 表的读写（由 :class:`infra.storage.SqliteStore` 继承）。"""

    #: 由 ``SqliteStore`` 提供。
    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    # -- 写入 ---------------------------------------------------------------

    async def enqueue_backfill(
        self,
        *,
        platform: str,
        platform_id: str,
        group_ref: str,
        message_id: str,
        sender_ref: str = "",
        sender_name: str = "",
        message_ts: float = 0.0,
        text: str = "",
        image_urls: Sequence[Any] = (),
        context_entries: Sequence[Any] = (),
        wl_hits: Sequence[Mapping[str, Any]] = (),
        raw_payload: str = "",
        raw_rendered: str = "",
        judge_reason: str = "",
        now: float | None = None,
    ) -> bool:
        """把一条"没能判定"的消息放进补判队列。**幂等**。

        Returns:
            ``True`` = 这次**真的新入队**；``False`` = 已经有同一条了
            （``UNIQUE(platform_id, group_ref, message_id)`` 挡住）或没写成。
            调用方据此记「重复」而不是「入队」。

        ⚠️ 幂等键与 :mod:`infra.event_dedup` 同一口径（``platform_id`` + 平台消息
        标识；平台可能重复推送同一条消息），并加上 ``group_ref``：本表还要按群
        读取，且"同一个 message_id 出现在两个群"在补判里必须能被分别处置。
        """
        if not self.ready:
            return False
        if not str(message_id or "") or not str(platform_id or ""):
            # 没有消息标识就**补判不了也撤不了** —— 如实拒绝，而不是插一行废数据。
            _log.warning(
                "[N-Guard] 补判入队被拒绝：缺少 platform_id / message_id"
                "（group=%s）",
                str(group_ref or "")[:12],
            )
            return False
        moment = float(time.time() if now is None else now)
        row = (
            moment,
            STATE_PENDING,
            0,
            moment,
            str(platform or ""),
            str(platform_id or ""),
            str(group_ref or ""),
            str(message_id or ""),
            str(sender_ref or ""),
            str(sender_name or ""),
            float(message_ts or 0.0),
            _clip(text),
            _json_list(image_urls),
            _json_list(context_entries),
            _json_list(wl_hits),
            _clip(raw_payload),
            _clip(raw_rendered),
            str(judge_reason or "")[:128],
            "",
            "",
        )
        try:
            inserted = await asyncio.to_thread(self._insert_backfill, row)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 补判入队失败：%s", type(exc).__name__)
            return False
        return bool(inserted)

    def _insert_backfill(self, row: tuple) -> bool:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO judge_backfill ("
                " created_ts, state, attempts, next_try_at, platform, platform_id,"
                " group_ref, message_id, sender_ref, sender_name, message_ts, text,"
                " image_urls, context_entries, wl_hits, raw_payload, raw_rendered,"
                " judge_reason, last_error, reserved_actions"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                row,
            )
            inserted = int(cursor.rowcount or 0) > 0
            self._conn.commit()
        return inserted

    async def claim_backfill(self, now: float | None = None) -> dict[str, Any] | None:
        """**原子**领取一条待补判的消息（FIFO：``id`` 最小者优先）。

        原子性由两层保证：
        * 全程持宿主的锁（本进程内所有写都过它）；
        * ``UPDATE ... WHERE id=? AND state='pending'`` 再校验 ``rowcount``
          —— 即便将来有第二个连接/进程，条件更新也只会有一个赢家。

        领到就把状态改成 ``judging`` 且 ``attempts + 1``：**在动手之前**落库，
        于是"领了但进程被杀"能被启动自检认出来（见 ``recover_backfill_judging``）。

        Returns:
            行字典（``image_urls`` / ``context_entries`` / ``wl_hits`` 已解码成 list），
            没有可领的返回 ``None``。
        """
        if not self.ready:
            return None
        moment = float(time.time() if now is None else now)
        try:
            return await asyncio.to_thread(self._claim_backfill, moment)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 补判领取失败：%s", type(exc).__name__)
            return None

    def _claim_backfill(self, moment: float) -> dict[str, Any] | None:
        assert self._conn is not None
        with self._lock:
            picked = self._conn.execute(
                "SELECT id FROM judge_backfill"
                " WHERE state = ? AND next_try_at <= ?"
                " ORDER BY id ASC LIMIT 1",
                (STATE_PENDING, moment),
            ).fetchone()
            if picked is None:
                return None
            row_id = int(picked[0])
            updated = self._conn.execute(
                "UPDATE judge_backfill SET state = ?, attempts = attempts + 1"
                " WHERE id = ? AND state = ?",
                (STATE_JUDGING, row_id, STATE_PENDING),
            )
            self._conn.commit()
            if int(updated.rowcount or 0) != 1:
                # 被别的写者抢走了（当前架构下不会发生，留着是为了"原子"名副其实）。
                return None
            row = self._conn.execute(
                f"SELECT {', '.join(_COLS)} FROM judge_backfill WHERE id = ?",
                (row_id,),
            ).fetchone()
        return _row_dict(row) if row is not None else None

    async def mark_backfill_done(
        self, row_id: int, *, last_error: str = ""
    ) -> bool:
        """标 ``done``。**动作是否成功不在这里判断** —— 去 ``action_evidence`` 看。"""
        return await self._set_state(row_id, STATE_DONE, last_error)

    async def mark_backfill_dropped(self, row_id: int, *, reason: str = "") -> bool:
        """标 ``dropped``（主动放弃）。``reason`` 必须写清为什么，否则等于静默丢消息。"""
        return await self._set_state(row_id, STATE_DROPPED, reason)

    async def mark_backfill_unknown(self, row_id: int, *, reason: str = "") -> bool:
        """标 ``unknown``：**可能已处置、也可能没处置**。

        只用于"处置阶段中途断了"这种场景。刻意不重试 —— 见
        :data:`STATE_UNKNOWN` 的说明。
        """
        return await self._set_state(row_id, STATE_UNKNOWN, reason)

    async def release_backfill(
        self, row_id: int, *, next_try_at: float, reason: str = ""
    ) -> bool:
        """把刚领走的行**放回 pending**，并把 ``next_try_at`` 推后。

        用途只有一类：**这一步还轮不到处置，但也不该丢** ——
        例如"机器人刚重启、还没收到任何事件 ⇒ 拿不到平台端口"
        （``no_platform_port``）。这时既不动作、也不丢弃，只是晚点再看。
        """
        if not self.ready:
            return False
        try:
            return await asyncio.to_thread(
                self._release_backfill, int(row_id), float(next_try_at), str(reason or "")[:256]
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 补判回退失败：%s", type(exc).__name__)
            return False

    def _release_backfill(self, row_id: int, next_try_at: float, reason: str) -> bool:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE judge_backfill SET state = ?, next_try_at = ?, last_error = ?"
                " WHERE id = ? AND state = ?",
                (STATE_PENDING, next_try_at, reason, row_id, STATE_JUDGING),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0) == 1

    async def reserve_backfill_actions(
        self, row_id: int, actions: Iterable[Any]
    ) -> bool:
        """**发请求之前先占位**：把本次准备执行的动作名写进 ``reserved_actions``。

        ★ 为什么占位必须早于执行（而不是事后记账）：
        ``ActStage`` 之后仍可能有**在途**的平台请求（动作超时被外层掐断，但请求
        已经发出去了）。如果只在"结束之后"写 ``done``/证据，进程在这个缝隙里
        被杀，事后就**完全看不出**"可能已经撤过/禁过"。占位的作用是把那个缝隙
        缩到"还没发出任何请求"之前。

        Returns:
            ``True`` = 占位成功；``False`` = 这一行**已经有占位**（本次不覆盖，
            说明它被处理过，调用方应转 ``unknown``）或没写成。
        """
        if not self.ready:
            return False
        names = ",".join(
            sorted({str(getattr(a, "value", a) or "") for a in actions} - {""})
        )
        if not names:
            # 没有动作要执行 ⇒ 不需要占位（也不该写一条空占位掩盖"没动作"这件事）。
            return True
        try:
            return await asyncio.to_thread(self._reserve_backfill, int(row_id), names)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 补判动作占位失败：%s", type(exc).__name__)
            return False

    def _reserve_backfill(self, row_id: int, names: str) -> bool:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE judge_backfill SET reserved_actions = ?"
                " WHERE id = ? AND reserved_actions = ''",
                (names, row_id),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0) == 1

    async def _set_state(self, row_id: int, state: str, detail: str) -> bool:
        if not self.ready:
            return False
        if state not in STATES:
            # 拼错的状态名会让行永远停在"不可见"的取值上（禁止静默）。
            _log.warning("[N-Guard] 补判状态取值非法：%r", state)
            return False
        try:
            return await asyncio.to_thread(
                self._set_backfill_state, int(row_id), state, str(detail or "")[:256]
            )
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 补判状态写入失败：%s", type(exc).__name__)
            return False

    def _set_backfill_state(self, row_id: int, state: str, detail: str) -> bool:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE judge_backfill SET state = ?, last_error = ? WHERE id = ?",
                (state, detail, row_id),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0) == 1

    # -- 维护（**全部返回条数**：清理必须记账）-------------------------------

    async def expire_backfill_ttl(
        self, ttl_minutes: int, now: float | None = None
    ) -> int:
        """把超过 TTL 还**没轮上**的 pending 行标成 ``dropped``，返回条数。

        为什么要有：断网可能持续很久，而队列里的消息越来越旧 ——
        撤一条 3 天前的消息既无意义也可能打扰群，必须有个上限。
        **到期的行不会被删除**，而是留下 ``ttl_expired`` 的记录（可查、可复盘）。

        ⚠️ 只动 ``pending``：``judging`` 归启动自检管（它可能已经动过手）。
        """
        if not self.ready:
            return 0
        minutes = max(0, int(ttl_minutes))
        moment = float(time.time() if now is None else now)
        cutoff = moment - minutes * 60.0
        try:
            return await asyncio.to_thread(self._expire_backfill, cutoff, moment)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 补判 TTL 清理失败：%s", type(exc).__name__)
            return 0

    def _expire_backfill(self, cutoff: float, moment: float) -> int:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE judge_backfill SET state = ?, last_error = ?"
                " WHERE state = ? AND created_ts < ?",
                (STATE_DROPPED, "ttl_expired", STATE_PENDING, cutoff),
            )
            expired = int(cursor.rowcount or 0)
            self._conn.commit()
        if expired:
            # 记账：丢了 N 条必须看得见（`moment` 只是让它与其它日志同源可读）。
            _log.warning(
                "[N-Guard] 补判队列有 %d 条超过保留期（截止 %.0f），已标记为 dropped"
                "（不会补判、也不会处置）",
                expired,
                cutoff,
            )
        return expired

    async def drop_oldest_backfill(self, max_rows: int) -> int:
        """队列超过 ``max_rows`` 时从**最旧**的开始删，返回删除条数。

        ⚠️ 两条边界：
        * 只删 ``pending`` —— ``judging`` 是"正在动的手"，删了它等于放弃已发出的
          请求的证据；``done``/``unknown`` 是台账，也不该被容量策略悄悄抹掉；
        * 返回的是**真实删除条数**，调用方必须记进诊断（静默丢消息是红线）。

        ★ 为什么这里可以**真删**而 TTL 只标 dropped：容量上限到了还留着垃圾行，
        下一次入队照样会撞上限 —— 那不是"保留证据"，只是把问题滚下去。
        """
        if not self.ready:
            return 0
        cap = max(1, int(max_rows))
        try:
            return await asyncio.to_thread(self._drop_oldest_backfill, cap)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 补判队列裁剪失败：%s", type(exc).__name__)
            return 0

    def _drop_oldest_backfill(self, cap: int) -> int:
        assert self._conn is not None
        with self._lock:
            pending = int(
                self._conn.execute(
                    "SELECT COUNT(*) FROM judge_backfill WHERE state = ?",
                    (STATE_PENDING,),
                ).fetchone()[0]
            )
            if pending <= cap:
                return 0
            excess = pending - cap
            ids = [
                int(row[0])
                for row in self._conn.execute(
                    "SELECT id FROM judge_backfill WHERE state = ?"
                    " ORDER BY id ASC LIMIT ?",
                    (STATE_PENDING, excess),
                ).fetchall()
            ]
            if not ids:
                return 0
            placeholders = ",".join("?" for _ in ids)
            cursor = self._conn.execute(
                f"DELETE FROM judge_backfill WHERE id IN ({placeholders})", tuple(ids)
            )
            removed = int(cursor.rowcount or 0)
            self._conn.commit()
        if removed:
            _log.warning(
                "[N-Guard] 补判队列超过上限 %d 条，已丢弃最旧的 %d 条（不会补判）",
                cap,
                removed,
            )
        return removed

    async def recover_backfill_judging(self, *, reason: str = "") -> int:
        """**启动自检**：把遗留的 ``judging`` 行标成 ``unknown``，返回条数。

        ★ 为什么不能"重新排队再判一次"：``judging`` 意味着**可能已经执行过**
        撤回/禁言（请求可能已经发出去、只是结果没来得及落库）。重试 = 可能重复
        禁言/重复撤回；而不重试最坏只是"这条没被判"，**两种错误不对等**。
        所以：标 ``unknown``、写明"可能已执行、也可能没执行"，交给人看。
        """
        if not self.ready:
            return 0
        detail = str(reason or "interrupted_while_judging").strip() or "interrupted_while_judging"
        try:
            return await asyncio.to_thread(self._recover_judging, detail)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 补判启动自检失败：%s", type(exc).__name__)
            return 0

    def _recover_judging(self, detail: str) -> int:
        assert self._conn is not None
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE judge_backfill SET state = ?, last_error = ? WHERE state = ?",
                (STATE_UNKNOWN, detail, STATE_JUDGING),
            )
            recovered = int(cursor.rowcount or 0)
            self._conn.commit()
        if recovered:
            _log.warning(
                "[N-Guard] 补判队列有 %d 条在上次运行中**处理到一半就中断**，"
                "已标记 unknown：它们**可能已执行、也可能没执行**（不会自动重试）",
                recovered,
            )
        return recovered

    async def prune_backfill_ledger(self, keep_rows: int = 2000) -> int:
        """裁剪**终态台账**（done / dropped / unknown），只留最近 N 条。

        为什么需要它：这三档是「处理完了」的记录，**只增不减** —— 与
        ``violations`` 同一个问题（本项目专门给那边做了保留期清理）。
        每次断网留几条，长期运行会让 ``judge_backfill`` 慢慢长大；
        而它**不是**审计账（审计看 ``action_evidence``），留最近的就够复盘。

        ``pending`` / ``judging`` 一律不动：前者还在队列里，后者是「正在动的手」。
        返回真实删除条数（清理必须记账）。
        """
        if not self.ready:
            return 0
        cap = max(1, int(keep_rows))
        try:
            return await asyncio.to_thread(self._prune_backfill_ledger, cap)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 补判台账裁剪失败：%s", type(exc).__name__)
            return 0

    def _prune_backfill_ledger(self, cap: int) -> int:
        assert self._conn is not None
        terminal = (STATE_DONE, STATE_DROPPED, STATE_UNKNOWN)
        placeholders = ",".join("?" for _ in terminal)
        with self._lock:
            total = int(
                self._conn.execute(
                    f"SELECT COUNT(*) FROM judge_backfill WHERE state IN ({placeholders})",
                    terminal,
                ).fetchone()[0]
            )
            if total <= cap:
                return 0
            rows = self._conn.execute(
                "SELECT id FROM judge_backfill"
                f" WHERE state IN ({placeholders})"
                " ORDER BY id ASC LIMIT ?",
                terminal + (total - cap,),
            ).fetchall()
            ids = [int(row[0]) for row in rows]
            if not ids:
                return 0
            marks = ",".join("?" for _ in ids)
            cursor = self._conn.execute(
                f"DELETE FROM judge_backfill WHERE id IN ({marks})", tuple(ids)
            )
            removed = int(cursor.rowcount or 0)
            self._conn.commit()
        if removed:
            _log.info(
                "[N-Guard] 补判台账超过 %d 条，已裁剪最旧的 %d 条"
                "（只留终态记录，待补判的不动）",
                cap,
                removed,
            )
        return removed

    # -- 读取 ---------------------------------------------------------------

    async def count_backfill_pending(self) -> int:
        """还有多少条等着补判（诊断 / 面板用）。"""
        if not self.ready:
            return 0
        try:
            return await asyncio.to_thread(self._count_backfill, STATE_PENDING)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 统计补判队列失败：%s", type(exc).__name__)
            return 0

    def _count_backfill(self, state: str) -> int:
        assert self._conn is not None
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM judge_backfill WHERE state = ?", (state,)
            ).fetchone()
        return int(row[0]) if row else 0

    async def list_backfill_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        """最近入队的若干条（诊断用；**不含**动作结果，动作看 ``action_evidence``）。"""
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._list_backfill, max(1, min(500, int(limit))))
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取补判队列失败：%s", type(exc).__name__)
            return []

    def _list_backfill(self, limit: int) -> list[dict[str, Any]]:
        assert self._conn is not None
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {', '.join(_COLS)} FROM judge_backfill"
                " ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [_row_dict(row) for row in rows]


def _row_dict(row: Sequence[Any]) -> dict[str, Any]:
    """一行 → 字典，并把三个 JSON 列解码成 list。"""
    data = dict(zip(_COLS, row))
    data["image_urls"] = _decode_list(data.get("image_urls"))
    data["context_entries"] = _decode_list(data.get("context_entries"))
    data["wl_hits"] = _decode_list(data.get("wl_hits"))
    data["reserved_actions"] = tuple(
        item for item in str(data.get("reserved_actions") or "").split(",") if item
    )
    data["attempts"] = int(data.get("attempts") or 0)
    data["id"] = int(data.get("id") or 0)
    data["created_ts"] = float(data.get("created_ts") or 0.0)
    data["next_try_at"] = float(data.get("next_try_at") or 0.0)
    data["message_ts"] = float(data.get("message_ts") or 0.0)
    return data


__all__ = [
    "BackfillMixin",
    "MAX_SNAPSHOT_CHARS",
    "STATES",
    "STATE_DONE",
    "STATE_DROPPED",
    "STATE_JUDGING",
    "STATE_PENDING",
    "STATE_UNKNOWN",
]
