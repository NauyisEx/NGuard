"""**原始消息留痕**的持久化（``raw_messages`` 表）。

用户 2026-10-05 明确要求：

> 「我要求你把原始消息一样落盘，数据要留的越多越好，
>   转发给管理员的邮件也要附上原始内容。」

为什么必须单独一张表，而不是塞进 ``violations``
------------------------------------------------
``violations`` 表只在**判定为违规**时才写 —— 于是"这条聊天记录里到底有什么"
在没被判定违规时**一个字都不留**。真机排查时的原话是
「甚至单层都难以获取完全」，而事后想复核只能翻被截断的渲染文本。

本表的设计取向与 ``violations`` **刻意相反**：

| | ``violations`` | ``raw_messages`` |
| :--- | :--- | :--- |
| 写什么 | 只有违规 | **进入审核的每一条** |
| 留多少 | 正文按 ``trace_text.TEXT_KEEP`` 截断 | **全文不截断**（只受单条体积上限保护） |
| 存多久 | ``storage_retention_days`` | 同上，另加条数上限 |

⚠️ **这是高敏感数据**（群聊原文 + 平台原始结构），因此：
* 有**独立开关**，关掉后本表一行不写、行为与改造前一致；
* 单条体积有上限（防一条超长消息撑爆磁盘）；
* 总条数有上限（防长期运行把盘写满）；
* 落盘行为会在**日志与启动自检**里明说 —— 不允许"悄悄存了聊天记录"。

存储格式
--------
``payload`` 存**平台原始结构**的 JSON（``message_obj.raw_message.raw_data``），
``rendered`` 存**送审全文**（``audit_text``，含聊天记录摊平结果），
``extra`` 存附件元信息等派生的 JSON。

为什么要同时存两份而不是只存一份：
* ``payload`` 回答"**平台发了什么**"（事后复核的唯一依据，也是用户点名要的）；
* ``rendered`` 回答"**我们当时看见的是什么**"（判定依据，与模型看到的逐字一致）。
两者不一致时，恰恰是最需要查的（说明采集环节丢了东西）。
"""

from __future__ import annotations

import asyncio
import json
import math
import time
from typing import Any, Mapping, Sequence

from core.log import get_logger
from infra.sqlite_page import page_id_query
from infra.sqlite_pagination_count import exact_page_count
from infra.storage_pagination_stats import count_unfiltered
from infra.sqlite_read import ReadBudgetExceeded, ReadCancelled, read_connection, read_snapshot

_log = get_logger()

#: 单条原始 payload 的**字符上限**（JSON 序列化后的长度）。
#:
#: 为什么是 512K：实测一条 30 段的聊天记录摊平后约 2K 字，
#: 原始结构（含 attachments 的 URL、ark_data）约 4–8 倍，即十万字符量级。
#: 512K 给了两个数量级的余量，同时保证"一条恶意超长消息"最多占 0.5MB 而不是无限。
#: 消息方向。**必须区分**（2026-10-06 加）：
#:
#: * ``in``  —— 机器人**收到**的（审核留痕的主体，也是「原始记录」页原本的内容）；
#: * ``out`` —— 机器人**自己发出**的（警告 / 命令回复 / 面板发送）。
#:
#: 为什么要落盘自己发的：用户要能**引用自己机器人的消息并撤回它**，
#: 而平台**不会**把机器人自己发的消息作为事件回推 —— 不主动记下来，
#: 那条消息就永远查不到 message_id，「引用撤回」对它无解。
#:
#: 为什么要区分：两者在统计口径上含义完全不同。混在一起会让
#: 「审核留痕」看起来比实际完整（自己发的消息被算成"审核过的消息"）。
DIRECTION_IN = "in"
DIRECTION_OUT = "out"
#: 出站消息在列表里的发送者显示名（机器人自己的 openid 在出站路径上拿不到）。
BOT_SENDER_NAME = "（机器人）"


def _norm_direction(value: object) -> str:
    """归一方向值。**只认已知的两种**，其余一律回落到 ``in``。

    不认识的取值回落而不是原样写入：这一列会被用来分口径统计，
    写进一个拼错的值就等于那条记录**两边的统计都漏掉**（静默消失）。
    """
    return DIRECTION_OUT if str(value or "").strip().lower() == DIRECTION_OUT else DIRECTION_IN


DEFAULT_MAX_PAYLOAD_CHARS = 512 * 1024

#: 表内最多保留多少条。超出时**从最旧删**（保留期之外的先删）。
#: 上限与保留天数共同约束原始消息，写入后通过分页计数器判断是否需要清理。
DEFAULT_MAX_ROWS = 100_000

#: ``extra`` 字段的字数上限（附件元信息，不该很大）。
_MAX_EXTRA_CHARS = 32 * 1024

#: 操作台「引用哪条消息」下拉里每项的摘要字数。
#: 够看清"是哪一条"（几十个字），又不会让一拍 20 行的响应变大。
_QUOTABLE_EXCERPT_CHARS = 60

#: 列表页「摘要」列取多少个字符（送审全文的前 N 字）。
#: 50 行 × 120 字 ≈ 6000 字，响应完全可控；而"一眼看清这条说了什么"
#: 正是用户要的（原话：「那这样我还得每个都得点开看，太麻烦了」）。
_RAW_EXCERPT_CHARS = 120


def _dumps(value: Any, max_chars: int) -> tuple[str, bool]:
    """把任意结构安全地序列化成 JSON。返回 ``(文本, 是否被截断)``。

    三个必须处理的情况（都会**如实返回**，不静默吞掉）：
    1. 结构里有非 JSON 类型（``datetime`` / 自定义对象）→ ``default=str`` 兜底；
    2. 结构里含循环引用 → ``ValueError`` 捕获后返回空串；
    3. 序列化后超长 → **截断并标记** ``truncated=True``。

    ⚠️ 截断后的字符串**不是合法 JSON**（尾部被切掉）。这是刻意的：
    与其让管理员以为拿到的是完整结构，不如让它明显是残缺的 ——
    同时 ``truncated`` 标记会一路传到日志与邮件里。
    """
    if value is None:
        return "", False
    try:
        text = json.dumps(value, ensure_ascii=False, default=str, sort_keys=False)
    except Exception as exc:
        # 循环引用 / 无法序列化 —— 留痕失败不能影响主流程，但必须说出来
        _log.warning("[N-Guard] 原始消息序列化失败（本条不落盘）：%s", type(exc).__name__)
        return "", False
    if max_chars > 0 and len(text) > max_chars:
        return text[:max_chars], True
    return text, False


class RawMessageMixin:
    """``raw_messages`` 表的读写。"""

    #: 由 ``SqliteStore`` 提供。
    _conn: Any
    _lock: Any

    @property
    def ready(self) -> bool:  # pragma: no cover - 由宿主覆盖
        raise NotImplementedError

    async def add_raw_message(
        self,
        *,
        group_ref: str = "",
        platform: str = "",
        platform_id: str = "",
        sender_ref: str = "",
        sender_name: str = "",
        message_id: str = "",
        #: 本条消息自己的「可引用 ID」（``REFIDX_…``）—— 单独一列，因为它**不是**
        #: ``message_id`` 的别名（两者用途不同，见 core/models.py 的说明），
        #: 而面板要能按它给出「引用回复」入口，落在列上才查得动、也才不用
        #: 每次把 1KB 的 payload 拉出来解析。
        quote_ref: str = "",
        message_type: int = 0,
        message_ts: float = 0.0,
        payload: Any = None,
        rendered: str = "",
        extra: Any = None,
        max_payload_chars: int = DEFAULT_MAX_PAYLOAD_CHARS,
        #: None = **不裁剪**。生产调用必须显式传配置值；忘记传时宁可表变大，
        #: 也不要用硬编码默认值误删历史（2026-11-03 出站 20k 事故的根因之一）。
        max_rows: int | None = None,
        now: float | None = None,
        #: 方向（``DIRECTION_IN`` / ``DIRECTION_OUT``）。默认「收到」——
        #: 与改造前逐字相同（老调用点不传也仍是对的）。
        direction: str = DIRECTION_IN,
        #: 触发本次落盘的路径（``inbound`` / ``outbound`` / ``skip_archive`` 等）——
        #: 只用于裁剪审计，方便回答“这次 20k 裁剪是谁触发的”。默认空串。
        trim_source: str = "",
    ) -> dict[str, Any]:
        """落盘一条原始消息。**返回如实的结果**（绝不影响主流程，也绝不谎报）。

        返回 ``{"stored": bool, "truncated": bool, "bytes": int, "reason": str}``。
        ``stored=False`` 时 ``reason`` 说明为什么（存储未就绪 / 序列化失败 / 上限为 0）。
        """
        if not self.ready:
            return {"stored": False, "truncated": False, "bytes": 0, "reason": "not_ready"}

        payload_text, truncated = _dumps(payload, max(0, int(max_payload_chars)))
        extra_text, _ = _dumps(extra, _MAX_EXTRA_CHARS)
        body = str(rendered or "")
        if not payload_text and not body:
            # 既没有原始结构也没有正文 —— 落一条空记录没有意义，如实说不存
            return {"stored": False, "truncated": False, "bytes": 0, "reason": "empty"}

        stamp = float(now) if now is not None else time.time()
        try:
            await asyncio.to_thread(
                self._insert_raw,
                str(group_ref or ""),
                str(platform or ""),
                str(platform_id or ""),
                str(sender_ref or ""),
                str(sender_name or ""),
                str(message_id or ""),
                int(message_type or 0),
                float(message_ts or 0.0),
                payload_text,
                body,
                extra_text,
                1 if truncated else 0,
                stamp,
                str(quote_ref or ""),
                _norm_direction(direction),
            )
        except Exception as exc:
            _log.warning("[N-Guard] 原始消息落盘失败：%s", type(exc).__name__)
            return {"stored": False, "truncated": truncated, "bytes": 0, "reason": "error"}

        removed = 0
        if max_rows is not None:
            try:
                removed = int(
                    await asyncio.to_thread(self._trim_raw, max(1, int(max_rows))) or 0
                )
            except Exception as exc:
                # 清理失败只影响"表会变大"，不该让本条落盘算失败
                _log.warning("[N-Guard] 原始消息表清理失败（表会继续增长）：%s", type(exc).__name__)
        if removed:
            # 这是**唯一不写维护日志**的 raw 删除路径；必须留下可追溯审计。
            # 逐条滚动裁剪按“来源|对象|范围|日期”合并成一行，避免审计表自己膨胀。
            # v0.70.3：补上 before/after 与触发路径 —— 单看 max_rows=20000
            # 无法区分是“用户真设了 2 万”还是“某条代码路径用了默认值”。
            after_count = None
            try:
                after_count = int(await self.count_raw_messages())
            except Exception:
                pass
            before_count = (after_count + removed) if after_count is not None else None
            detail: dict[str, Any] = {"max_rows": int(max_rows)}
            if trim_source:
                detail["via"] = str(trim_source)
            await self.record_deletion_audit(
                source="raw_trim",
                target="raw_messages",
                scope="max_rows",
                removed=removed,
                before_count=before_count,
                after_count=after_count,
                detail=detail,
                event_key=(
                    "raw_trim|raw_messages|max_rows|"
                    + time.strftime("%Y-%m-%d", time.localtime())
                ),
            )
            # 逐条滚动裁剪通常只删 1 条；批量裁剪（如上限被调小）必须留运行日志。
            # 单条滚动仍可在「数据清理 → 最近删除审计」按日合并看到。
            if removed >= 2:
                _log.info(
                    "[N-Guard] 原始记录条数裁剪：max_rows=%s removed=%s（已写删除审计）",
                    int(max_rows), removed,
                )

        return {
            "stored": True,
            "truncated": truncated,
            "bytes": len(payload_text.encode("utf-8", errors="replace")),
            "reason": "",
        }

    def _insert_raw(
        self,
        group_ref: str,
        platform: str,
        platform_id: str,
        sender_ref: str,
        sender_name: str,
        message_id: str,
        message_type: int,
        message_ts: float,
        payload: str,
        rendered: str,
        extra: str,
        truncated: int,
        stamp: float,
        quote_ref: str = "",
        direction: str = DIRECTION_IN,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO raw_messages ("
                " ts, message_ts, platform, platform_id, group_ref, sender_ref,"
                " sender_name, message_id, message_type, payload, rendered, extra, truncated,"
                " quote_ref, direction"
                ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    stamp, message_ts, platform, platform_id, group_ref, sender_ref,
                    sender_name, message_id, message_type, payload, rendered, extra, truncated,
                    quote_ref, direction,
                ),
            )
            self._conn.commit()

    def _trim_raw(self, max_rows: int) -> int:
        """保留最近 ``max_rows`` 条，多余的从最旧删；返回删除条数。

        为什么按条数而不是按天数：保留期（``storage_retention_days``）由
        ``maintenance`` 统一清，但**消息量与群活跃度成正比，无法预估** ——
        一个热闹的群一天能顶一个清净群一个月。条数上限是最后一道兜底。

        Returns:
            本次删除的条数（0 = 未触发上限，什么都没删）。
        """
        with self._lock:
            total = count_unfiltered(self._conn, "raw_messages")
            if total <= max_rows:
                return 0
            cut = total - max_rows
            self._conn.execute(
                "DELETE FROM raw_messages WHERE id IN ("
                " SELECT id FROM raw_messages ORDER BY id ASC LIMIT ?"
                ")",
                (cut,),
            )
            self._conn.commit()
            return int(cut)

    # ------------------------------------------------------------------
    # 查询（面板浏览用）
    # ------------------------------------------------------------------

    #: 列表页的列。**不含 payload / rendered 全文**（一拍 50 行 × 每行几万字
    #: 会把响应撑爆 —— 正文按条走 ``raw/detail``）。
    #:
    #: ⚠️ 2026-10-09 新增三项投影，供「类型」与「摘要」两列用：
    #:
    #: * ``json_extract(payload,'$.content')`` —— 平台正文。
    #:   判"这条到底有没有文字"**必须看它**，不能看 ``message_type``：
    #:   带图消息的平台类型同样是 0（文本），于是整页都显示成"文本"
    #:   （用户报的正是这个 bug）。
    #: * 附件类型列表 —— 判图片 / 视频 / 语音 / 文件。
    #: * ``substr(rendered, 1, N)`` —— **摘要**。用户明确要求"列表里直接看到原文"，
    #:   否则每条都要点开看。SQLite 的 ``substr`` 是字符级，中文不会被切断。
    #:
    #: ``json_valid`` 是刻意的护栏：库里存在 ``payload=''`` 的早期记录
    #: （27 条），JSON 函数遇到非法输入在部分 SQLite 版本上会**直接报错**，
    #: 那会让整页打不开 —— 一条坏记录不该毁掉整页。
    _LIST_COLS = (
        "id, ts, message_ts, platform, platform_id, group_ref, sender_ref,"
        " sender_name, message_id, message_type, quote_ref,"
        " LENGTH(payload), LENGTH(rendered), truncated, direction,"
        " CASE WHEN json_valid(payload)"
        "      THEN json_extract(payload, '$.content') END,"
        " CASE WHEN json_valid(payload) THEN ("
        "   SELECT group_concat(json_extract(value, '$.content_type'), '|')"
        "     FROM json_each(raw_messages.payload, '$.attachments')"
        " ) END,"
        " substr(rendered, 1, {n})"
    )

    #: 「可引用消息」候选的列。**只取摘要**（``substr``），不拉正文 ——
    #: 这个列表要显示在操作台的下拉框里，一拍 20 行 × 每行几万字会把响应撑爆
    #: （本项目在「原始记录」页已经为此把正文挪到单独接口）。SQLite 的
    #: ``substr`` 是字符级（不是字节），中文不会被切断。
    _QUOTABLE_COLS = (
        "id, sender_name, message_ts, ts, quote_ref, message_id, message_type,"
        " substr(rendered, 1, {n}), direction"
    )

    async def list_quotable(
        self, *, group_ref: str = "", limit: int = 20
    ) -> list[dict[str, Any]]:
        """列出该群**最近的可引用消息**，供操作台的「引用哪条消息」下拉用。

        为什么要有它（2026-10-05 用户连报三次"没有引用"）
        ------------------------------------------------
        要引用一条消息，得填一个 135 字符、含 ``+`` ``/`` 的「可引用 ID」——
        **让用户手工填是不可能的**：抄不对、抄错了平台还不报错（只是没有引用效果）。
        「原始记录」页那个一键按钮只是把这一步搬了个地方；**真正的解法是
        让他在操作台当场就能挑一条**，一个字符都不用碰。

        只返回**有可引用 ID 的**行：没有那个值的记录（v0.45.0 之前落盘的）
        根本无法被引用，列出来只会让人白试一次。
        """
        if not self.ready:
            return []
        ref = str(group_ref or "").strip()
        if not ref:
            # 不给群就不知道怎么筛 —— 返回空而不是"全部群的混在一起"。
            return []
        try:
            return await asyncio.to_thread(self._list_quotable, ref,
                                           max(1, min(50, int(limit))))
        except Exception as exc:
            _log.warning("[N-Guard] 列出可引用消息失败：%s", type(exc).__name__)
            return []

    def _list_quotable(self, group_ref: str, limit: int) -> list[dict[str, Any]]:
        cols = self._QUOTABLE_COLS.format(n=_QUOTABLE_EXCERPT_CHARS)
        sql = (
            f"SELECT {cols} FROM raw_messages"
            " WHERE group_ref = ? AND quote_ref <> ''"
            " ORDER BY id DESC LIMIT ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, (group_ref, limit)).fetchall()
        return [
            {
                "row_id": r[0],
                "sender_name": str(r[1] or ""),
                #: 消息**发生**的时刻（与列表页同口径）；缺失时回落落盘时间。
                "at": float(r[2] or 0) or float(r[3] or 0),
                "quote_ref": str(r[4] or ""),
                "message_id": str(r[5] or ""),
                "message_type": int(r[6] or 0),
                "excerpt": str(r[7] or ""),
                #: 供面板区分「机器人自己发的」—— 自己发的也能被引用撤回，
                #: 但显示上要说清来源，否则用户会以为那是群里某个人说的。
                "direction": str(r[8] or DIRECTION_IN),
            }
            for r in rows
        ]

    async def add_outbound_message(
        self,
        *,
        group_ref: str = "",
        text: str = "",
        message_id: str = "",
        quote_ref: str = "",
        platform: str = "",
        platform_id: str = "",
        sender_name: str = BOT_SENDER_NAME,
        #: None = 不裁剪（调用方应显式传当前配置；漏传不再静默按 20,000 裁剪）。
        max_rows: int | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        """落盘一条**机器人自己发出**的消息。返回同 :meth:`add_raw_message`。

        ⚠️ 为什么必须落盘自己发的（2026-10-06，用户报「没法撤回自己的消息」）
        --------------------------------------------------------------------
        平台的**引用元素**里带的是被引用消息的 ``REFIDX_…``（可引用 ID），
        而**撤回**要的是 ``ROBOT1.0_…``（消息 ID）。两者不通用，平台也没有
        "按可引用 ID 撤回"的接口 —— 本插件的做法是**本地反查**
        （``find_quoted_message``）。

        而机器人**自己发的**消息**不会**作为事件回推（平台行为），
        所以它不进 ``raw_messages`` ⇒ 反查不到 ⇒ 用户想撤回自己机器人的
        一条警告/回复时，得到的是"我没有记录"。
        ⇒ 发出去的那一刻就把 ``message_id`` 与 ``ref_idx`` 记下来
        （两者都在**发消息响应**里，``_call_capture`` 已经解析出来了）。

        Args:
            quote_ref: 平台在发消息响应里给的 ``ext_info.ref_idx`` ——
                它就是这条**自己发的**消息的可引用 ID。客户端引用时通常可用它
                反查；平台下发的引用令牌并非保证逐字相同，调用方在未命中时还应按
                被引用正文或图片文件名做有界精确回查。
        """
        return await self.add_raw_message(
            group_ref=group_ref,
            platform=platform,
            platform_id=platform_id,
            #: 机器人自己的标识**填不出来**（出站路径拿不到自己的 openid），
            #: 留空并在 ``sender_name`` 上标明身份 —— 宁可明确标出"这是机器人"，
            #: 也不编一个看起来像 openid 的假值（那会让面板与统计都错）。
            sender_ref="",
            sender_name=str(sender_name or BOT_SENDER_NAME),
            message_id=message_id,
            quote_ref=quote_ref,
            payload={
                "direction": DIRECTION_OUT,
                "message_id": str(message_id or ""),
                "ref_idx": str(quote_ref or ""),
            },
            rendered=str(text or ""),
            extra={"direction": DIRECTION_OUT},
            max_rows=max_rows,
            now=now,
            direction=DIRECTION_OUT,
            trim_source="outbound",
        )

    async def find_quoted_message(
        self, *, group_ref: str = "", quote_ref: str = ""
    ) -> Mapping[str, Any] | None:
        """按「可引用 ID」反查**那条消息自己**（撤回命令用）。取不到返回 ``None``。

        ⚠️ 为什么必须走本地反查（2026-10-06 查证，用户要「引用某条消息 + 群守卫撤回」）
        -----------------------------------------------------------------------------
        引用元素里能拿到的标识是 ``REFIDX_…``（可引用 ID）——
        它是**给"引用"用的**（填进 ``message_reference.message_id``）。
        而**撤回**要的是另一个东西：平台下发的 ``ROBOT1.0_…`` 消息 ID。
        **两者不通用**，平台也没有"按可引用 ID 撤回"的接口。

        好在落盘时这两列都在（``quote_ref`` 与 ``message_id`` 同属一行），
        所以可以**在本地把它们对上**：拿引用里的 ``REFIDX_…`` 查到那一行，
        取出它的 ``message_id`` 去撤回。

        能力边界（**必须如实告知，不许假装成功**）：
        只能反查到**本机器人见过并落盘过**的消息。若引用的是一条很旧的、
        或本机器人当时不在场时发的消息，就查不到 —— 此时由调用方如实说明。

        ``group_ref`` 一并匹配是刻意的：``quote_ref`` 是否跨群唯一**平台没有承诺**，
        不限定群就可能撤到另一个群里的同 ID 消息（那就是"撤错了"）。
        """
        ref = str(group_ref or "").strip()
        token = str(quote_ref or "").strip()
        if not ref or not token:
            # 不给群就不知道去哪儿找 —— 返回 None 而不是"全局第一条"（那可能撤错群）。
            return None
        if not self.ready:
            return None
        try:
            return await asyncio.to_thread(self._find_quoted, ref, token)
        except Exception as exc:
            _log.warning("[N-Guard] 按可引用 ID 反查消息失败：%s", type(exc).__name__)
            return None

    #: 按内容反查时的**候选上限**（撤回不可逆 ⇒ 只认唯一命中，取一批在内存里比对）。
    CONTENT_LOOKUP_LIMIT = 60

    async def find_quoted_message_by_content(
        self,
        *,
        group_ref: str = "",
        text: str = "",
        not_after: float = 0.0,
        include_recalled: bool = False,
    ) -> list[Mapping[str, Any]]:
        """按「**被引用那条消息的正文**」反查**候选**（拿不到可反查标识时的退路）。

        ★ 为什么需要它（2026-10-12 用户实测 + 提议）：
        平台对"本身是引用消息"的那些消息只给临时标识 ``TMP_…``（实测 104/109 例），
        本地**永远查不到**。而报文里**带着被引用那条的正文**（``envelope.quoted`` 的渲染段），
        于是可以用「正文」去本地反查 —— 实测唯一命中率 **74%**（见下面纪律）。

        ⚠️ **纪律（撤回不可逆，撤错比撤不了严重得多）**：
        本方法**只返回候选、不做任何判断**。调用方必须满足「**唯一命中**」才动手；
        0 条或多条都必须**如实拒绝**并说清下一步。**绝不猜"大概是最近那条"。**
        ``not_after`` 只作为上界（被引用那条必然早于当前这条），**不当键**
        —— 实测报文里的 ``timestamp`` 是**本条消息**的时间，不是被引用那条的（242/242 例）。

        ``recalled_at = 0``（v0.62.3）：**已经撤回过的消息不进候选**。
        理由见 :meth:`mark_recalled` —— 撤过的那条内容一字不差，
        不排除它就会让"多条"永远散不开。
        """
        ref = str(group_ref or "").strip()
        needle = str(text or "").strip()
        if not ref or not needle or not self.ready:
            return []
        try:
            return await asyncio.to_thread(
                self._find_by_content, ref, needle, float(not_after or 0.0),
                bool(include_recalled),
            )
        except Exception as exc:
            _log.warning("[N-Guard] 按内容反查消息失败：%s", type(exc).__name__)
            return []

    async def find_quoted_message_candidates(
        self,
        *,
        group_ref: str = "",
        text: str = "",
        since: float = 0.0,
        until: float = 0.0,
        limit: int = 1000,
        include_recalled: bool = False,
    ) -> Mapping[str, Any]:
        """在时间与消息数双上限内，按正文粗筛被引用消息候选。

        ``limit`` 限制的是**实际参与检查的最近消息条数**，不是最终命中条数：
        子查询先按群、有效消息时间倒序取最近 N 条，再在结果内做 ``instr`` 粗筛。
        这样即使数据库很大，查询成本也有明确上界。是否触及上限通过
        ``truncated`` 返回，调用方不能把“上限内唯一”误当成全库唯一。
        """
        ref = str(group_ref or "").strip()
        needle = str(text or "").strip()
        if not ref or not needle or not self.ready:
            return {"rows": [], "truncated": False, "reason": "invalid_or_not_ready"}
        try:
            since_value = max(0.0, float(since or 0.0))
            until_value = float(until or 0.0)
            count = max(1, int(limit))
        except (TypeError, ValueError):
            return {"rows": [], "truncated": False, "reason": "invalid_arguments"}
        if until_value <= 0:
            until_value = time.time()
        if since_value > until_value:
            return {"rows": [], "truncated": False, "reason": "invalid_range"}
        try:
            return await asyncio.to_thread(
                self._find_candidates_window,
                ref, needle, since_value, until_value, count, bool(include_recalled),
            )
        except Exception as exc:
            _log.warning("[N-Guard] 有界引用回查失败：%s", type(exc).__name__)
            return {"rows": [], "truncated": False, "reason": "error"}

    def _find_candidates_window(
        self,
        group_ref: str,
        needle: str,
        since: float,
        until: float,
        limit: int,
        include_recalled: bool,
    ) -> dict[str, Any]:
        effective = "COALESCE(NULLIF(message_ts, 0), ts)"
        recalled_clause = "" if include_recalled else " AND recalled_at = 0"
        base_where = (
            "WHERE group_ref = ? AND message_id <> ''"
            + recalled_clause
            + f" AND {effective} >= ? AND {effective} <= ?"
        )
        order = f" ORDER BY {effective} DESC, id DESC"
        window_sql = (
            "SELECT id, sender_ref, sender_name, quote_ref, message_id, message_type, rendered,"
            f" direction, recalled_at, {effective} AS effective_ts"
            " FROM raw_messages " + base_where + order + " LIMIT ?"
        )
        checked_sql = (
            "checked AS (SELECT id, sender_ref, sender_name, effective_ts, quote_ref, message_id,"
            " message_type, rendered, direction, recalled_at FROM recent"
            " ORDER BY effective_ts DESC, id DESC LIMIT ?)"
        )
        sql = (
            "WITH recent AS (" + window_sql + "), " + checked_sql
            + " SELECT id, sender_ref, sender_name, effective_ts, quote_ref, message_id,"
            " message_type, rendered, direction, recalled_at,"
            " (SELECT COUNT(*) FROM recent) AS window_count"
            " FROM checked WHERE instr(rendered, ?) > 0"
            " ORDER BY effective_ts DESC, id DESC"
        )
        with self._lock:
            rows = self._conn.execute(
                sql, (group_ref, since, until, limit + 1, limit, needle)
            ).fetchall()
            truncated = bool(rows and int(rows[0][10] or 0) > limit)
            if not rows:
                ids = self._conn.execute(
                    "SELECT id FROM raw_messages " + base_where + order + " LIMIT ?",
                    (group_ref, since, until, limit + 1),
                ).fetchall()
                truncated = len(ids) > limit
        out: list[dict[str, Any]] = []
        for row in rows:
            out.append({
                "row_id": row[0],
                "sender_ref": str(row[1] or ""),
                "sender_name": str(row[2] or ""),
                "at": float(row[3] or 0.0),
                "quote_ref": str(row[4] or ""),
                "message_id": str(row[5] or ""),
                "message_type": int(row[6] or 0),
                "rendered": str(row[7] or ""),
                "direction": str(row[8] or DIRECTION_IN),
                "recalled_at": float(row[9] or 0.0),
            })
        return {"rows": out[:limit], "truncated": truncated, "reason": ""}

    def _find_by_content(
        self,
        group_ref: str,
        needle: str,
        not_after: float,
        include_recalled: bool = False,
    ) -> list[dict[str, Any]]:
        #: ⚠️ 用 ``instr`` 而不是 ``LIKE``：正文里可能有 ``%`` / ``_``，
        #: 拼 LIKE 就得转义，转义写错会**静默少匹配**（本项目最忌讳的那种错）。
        #: 取**完整** rendered（不是摘录）—— 归一化要按 ``[引用内容]`` 标记切尾，
        #: 摘录被截断时会切不掉，导致比较永远失败。
        #:
        #: ★ ``recalled_at = 0`` 是 v0.62.3 加的（用户实测反馈）：**已经撤回过的消息
        #: 不许再进候选**。不留这条过滤时，撤过的那条仍在库里、内容一字不差 ⇒
        #: 下次反查照样命中它，于是一条**已经撤掉的消息**让"多条"永远散不开：
        #: 用户看到的是"我按提示确认了，它又说匹配到多条"。
        #: 这里排除它，是因为它**已经不是可选目标**了（撤回过的东西再撤一次只会被平台拒）。
        recalled_clause = "" if include_recalled else " AND recalled_at = 0"
        sql = (
            "SELECT id, sender_name, message_ts, ts, quote_ref, message_id, message_type,"
            " rendered, direction, recalled_at FROM raw_messages"
            " WHERE group_ref = ? AND message_ts <= ? AND message_id <> ''"
            + recalled_clause
            + " AND instr(rendered, ?) > 0"
            " ORDER BY message_ts DESC, id DESC LIMIT ?"
        )
        with self._lock:
            rows = self._conn.execute(
                sql, (group_ref, not_after, needle, int(self.CONTENT_LOOKUP_LIMIT))
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            out.append({
                "row_id": row[0],
                "sender_name": str(row[1] or ""),
                "at": float(row[2] or 0) or float(row[3] or 0),
                "quote_ref": str(row[4] or ""),
                "message_id": str(row[5] or ""),
                "message_type": int(row[6] or 0),
                "rendered": str(row[7] or ""),
                "direction": str(row[8] or DIRECTION_IN),
                "recalled_at": float(row[9] or 0.0),
            })
        return out

    async def mark_recalled(self, *, group_ref: str = "", message_id: str = "") -> int:
        """把「这次撤回**被平台接受**」写进本地留痕；返回**确实被新标记**的行数。

        ★ 为什么必须有它（2026-10-13 用户实测反馈）
        ------------------------------------------
        「按被引用那条的正文反查」上线后，用户发现**撤过的那条还会被匹配到**：
        撤回只发生在平台侧，本地这一行毫无变化 —— 正文一字不差、``message_id`` 还在
        ⇒ 下次反查照样命中它 ⇒ "多条"永远散不开。用户原话：
        「撤回了之后在数据库内没有标记，导致实际上会匹配到多条」。

        ⚠️ 口径（沿用本模块的纪律，不许简化）
        ------------------------------------
        写进去的是**平台接受请求的时刻**，**不代表**消息一定从群里消失了。
        所以列名是"时刻"而不是"是否成功"，播报文案也从不写"已删除"。
        本方法**不**替平台做任何判断，只记事实。

        ⚠️ 定位只用 ``(群, message_id)``
        --------------------------------
        两条入口（群命令 / 操作台按钮）手里都只有 ``message_id``，没有行号。
        同一 ``message_id`` 若因重发 / 补落存在多行，它们本来就是**同一条消息**，
        一起标记才是对的。

        ``recalled_at = 0`` 让本方法**幂等**：第二次标记不改写时刻，返回值如实为 0
        （"这次没改动任何行"）—— 不谎报"我标上了"。
        """
        ref = str(group_ref or "").strip()
        mid = str(message_id or "").strip()
        if not ref or not mid or not self.ready:
            return 0
        try:
            return await asyncio.to_thread(self._mark_recalled, ref, mid)
        except Exception as exc:
            #: 不许静默：写失败**不改**撤回本身的结论（平台已经接受了），
            #: 但它会让"按正文反查"重新开始匹配已撤回的消息 ⇒ 必须留下痕迹。
            _log.warning("[N-Guard] 撤回留痕写入失败：%s", type(exc).__name__)
            return 0

    def _mark_recalled(self, group_ref: str, message_id: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE raw_messages SET recalled_at = ?"
                " WHERE group_ref = ? AND message_id = ? AND message_id <> ''"
                " AND recalled_at = 0",
                (time.time(), group_ref, message_id),
            )
            marked = int(cursor.rowcount or 0)
            self._conn.commit()
        return marked

    #: 一次 ``IN`` 查询最多带几个 message_id（超出就分片）。
    #: SQLite 的变量上限是 999（老版本）—— 留足余量，且分片比"超限直接报错"稳。
    RECALLED_LOOKUP_CHUNK = 200

    async def recalled_message_ids(
        self, *, group_ref: str = "", message_ids: Sequence[str] = ()
    ) -> set[str] | None:
        """这批 message_id 里，**哪些是我们已经撤回过**的（见 ``recalled_at``）。

        ★ 返回值是**三态，不许退化成两态**：

        * ``set()``  —— 查过了，一条都没撤过；
        * ``{…}``    —— 查过了，这些撤过；
        * ``None``   —— **查不出来**（存储未就绪 / 查询失败 / 没给群）。

        按本项目铁律「**查不到 ≠ 没有**」：失败时**绝不返回空集冒充"没有"**
        —— 那会让调用方以为"都没撤过"，于是照旧重复发请求，
        正是这次要修的问题（而且会伪装成"功能已生效"）。

        为什么要**批量**：一次连带撤回要问好几条，逐条查会把 DB 往返乘上去。
        为什么要 ``to_thread``：与同文件其它方法一致，不阻塞事件循环。
        """
        ref = str(group_ref or "").strip()
        ids = [str(item).strip() for item in (message_ids or ())]
        ids = [item for item in ids if item]
        if not ref or not ids or not self.ready:
            return None
        try:
            return await asyncio.to_thread(self._recalled_ids, ref, ids)
        except Exception as exc:
            _log.warning("[N-Guard] 撤回留痕查询失败：%s", type(exc).__name__)
            return None

    def _recalled_ids(self, group_ref: str, message_ids: list[str]) -> set[str]:
        #: 去重后再查：同一条可能因重发/补落出现多行，也可能被调用方重复传入。
        uniq = list(dict.fromkeys(message_ids))
        found: set[str] = set()
        chunk = max(1, int(self.RECALLED_LOOKUP_CHUNK))
        with self._lock:
            for start in range(0, len(uniq), chunk):
                part = uniq[start:start + chunk]
                marks = ",".join("?" * len(part))
                sql = (
                    "SELECT message_id FROM raw_messages"
                    " WHERE group_ref = ? AND message_id <> '' AND recalled_at > 0"
                    f" AND message_id IN ({marks})"
                )
                rows = self._conn.execute(sql, (group_ref, *part)).fetchall()
                found.update(str(row[0]) for row in rows if row and row[0])
        return found

    def _find_quoted(self, group_ref: str, quote_ref: str) -> Mapping[str, Any] | None:
        cols = self._QUOTABLE_COLS.format(n=_QUOTABLE_EXCERPT_CHARS)
        sql = (
            f"SELECT {cols} FROM raw_messages"
            " WHERE group_ref = ? AND quote_ref <> '' AND quote_ref = ?"
            # 同一条消息理论上可能有多次落盘（重发/补落）；取最近一次即可。
            " ORDER BY id DESC LIMIT 1"
        )
        with self._lock:
            row = self._conn.execute(sql, (group_ref, quote_ref)).fetchone()
        if row is None:
            return None
        return {
            "row_id": row[0],
            "sender_name": str(row[1] or ""),
            "at": float(row[2] or 0) or float(row[3] or 0),
            "quote_ref": str(row[4] or ""),
            "message_id": str(row[5] or ""),
            "message_type": int(row[6] or 0),
            "excerpt": str(row[7] or ""),
            "direction": str(row[8] or DIRECTION_IN),
        }

    @staticmethod
    def _where(
        group_ref: str,
        since: float | None,
        until: float | None,
        query: str,
        snapshot_id: int | None = None,
        before_id: int | None = None,
        after_id: int | None = None,
    ):
        """拼 WHERE 子句与参数。**全部走参数绑定**（不拼字符串，无注入面）。

        ``query`` 是模糊搜索：同时搜 ``rendered``（送审全文）与 ``payload``
        （平台原始结构）—— 搜"某个词出现在哪条消息里"是最常见的用法，
        只搜其中一个会让人以为"没搜到"。
        """
        if since is not None and until is not None and since > until:
            raise ValueError("起始时间不能晚于结束时间")
        clauses: list[str] = []
        params: list[Any] = []
        if snapshot_id is not None:
            clauses.append("id <= ?")
            params.append(snapshot_id)
        if before_id is not None:
            clauses.append("id < ?")
            params.append(before_id)
        if after_id is not None:
            clauses.append("id > ?")
            params.append(after_id)
        if group_ref:
            clauses.append("group_ref = ?")
            params.append(group_ref)
        # ⚠️ 时间筛选用的是**消息时间**（``message_ts``），不是落盘时间（``ts``）。
        #
        # 表里这两个是不同的东西，刻意分开存：
        #   * ``ts``          = 我们**记录**这条消息的时刻（运维视角：留痕有没有延迟）；
        #   * ``message_ts``  = 消息**发生**的时刻（用户视角：当时聊了什么）。
        #
        # 用户说"按时间翻看这些原始记录"，指的是**消息时间** ——
        # 他要对着群聊时间线找东西。若按落盘时间筛，两者（例如积压补记）
        # 就会错位，表现为"明明那个时段有消息，筛出来却是空的"。
        #
        # ``message_ts`` 为 0（平台没给时间戳）时回落到 ``ts``，
        # 否则这些记录会在**任何**时间窗里都被筛掉 —— 那等于凭空丢了数据。
        _when = "COALESCE(NULLIF(message_ts, 0), ts)"
        if since is not None:
            clauses.append(f"{_when} >= ?")
            params.append(float(since))
        if until is not None:
            clauses.append(f"{_when} <= ?")
            params.append(float(until))
        token = str(query or "").strip()
        if token:
            clauses.append("(rendered LIKE ? OR payload LIKE ?)")
            like = f"%{token}%"
            params.extend([like, like])
        sql = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return sql, tuple(params)

    async def list_raw_messages(
        self,
        *,
        group_ref: str = "",
        limit: int = 50,
        offset: int = 0,
        since: float | None = None,
        until: float | None = None,
        query: str = "",
        cancel_event: Any = None,
        strict: bool = False,
    ) -> list[dict[str, Any]]:
        """按时间倒序列出原始消息（**不含 payload 正文**，避免面板一次拉爆）。"""
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(
                self._list_raw,
                self._validated_group_ref(group_ref),
                self._bounded_int(limit, default=50, minimum=1, maximum=500),
                self._bounded_int(offset, default=0, minimum=0, maximum=9_007_199_254_740_991),
                self._validated_timestamp(since),
                self._validated_timestamp(until),
                self._validated_query(query),
                cancel_event,
            )
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 列出原始消息失败：%s", type(exc).__name__)
            if strict:
                raise
            return []

    def _list_raw(
        self,
        group_ref: str,
        limit: int,
        offset: int,
        since: float | None = None,
        until: float | None = None,
        query: str = "",
        cancel_event: Any = None,
    ) -> list[dict[str, Any]]:
        page = self._list_raw_page(
            group_ref=group_ref, limit=limit, offset=offset, since=since,
            until=until, query=query, cancel_event=cancel_event,
        )
        return page["rows"]

    async def list_raw_page(
        self,
        *,
        group_ref: str = "",
        limit: int = 50,
        offset: int = 0,
        since: float | None = None,
        until: float | None = None,
        query: str = "",
        snapshot_id: Any = None,
        before_id: Any = None,
        after_id: Any = None,
        known_count: Any = None,
        cancel_event: Any = None,
        strict: bool = False,
    ) -> dict[str, Any]:
        """Read a raw page and its insertion high-water mark in one snapshot."""
        if not self.ready:
            if strict:
                raise RuntimeError("storage is not ready for a raw page read")
            return {"rows": [], "snapshot_id": 0}
        try:
            before = self._parse_cursor_id(before_id)
            after = self._parse_cursor_id(after_id)
            if before is not None and after is not None:
                raise ValueError("before_id 和 after_id 不能同时使用")
            normalized_offset = self._bounded_int(
                offset, default=0, minimum=0, maximum=9_007_199_254_740_991
            )
            if (before is not None or after is not None) and normalized_offset:
                raise ValueError("游标翻页不能同时使用 offset")
            return await asyncio.to_thread(
                self._list_raw_page,
                group_ref=self._validated_group_ref(group_ref),
                limit=self._bounded_int(limit, default=50, minimum=1, maximum=500),
                offset=normalized_offset,
                since=self._validated_timestamp(since),
                until=self._validated_timestamp(until),
                query=self._validated_query(query),
                snapshot_id=self._parse_snapshot_id(snapshot_id),
                before_id=before,
                after_id=after,
                known_count=known_count,
                cancel_event=cancel_event,
            )
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 列出原始消息页面失败：%s", type(exc).__name__)
            if strict:
                raise
            return {"rows": [], "snapshot_id": None}

    def _list_raw_page(
        self,
        *,
        group_ref: str,
        limit: int,
        offset: int,
        since: float | None,
        until: float | None,
        query: str,
        snapshot_id: int | None = None,
        before_id: int | None = None,
        after_id: int | None = None,
        known_count: Any = None,
        cancel_event: Any = None,
    ) -> dict[str, Any]:
        # One read transaction freezes the insertion boundary and selected rows.
        # Later page/count requests reuse this id so newly arriving messages do
        # not shift OFFSET positions or change the total while browsing.
        with read_connection(self, cancel_event=cancel_event) as conn:
            had_outer_transaction = bool(conn.in_transaction)
            try:
                if had_outer_transaction:
                    conn.execute("SAVEPOINT n_guard_raw_page_read")
                else:
                    conn.execute("BEGIN")
                if snapshot_id is None:
                    row = conn.execute(
                        "SELECT COALESCE(MAX(id), 0) FROM raw_messages"
                    ).fetchone()
                    snapshot_id = max(0, int(row[0] if row else 0))
                where, params = self._where(
                    group_ref, since, until, query, snapshot_id=snapshot_id,
                    before_id=before_id, after_id=after_id,
                )
                cols = self._LIST_COLS.format(n=_RAW_EXCERPT_CHARS)
                order = "ASC" if after_id is not None else "DESC"
                def accurate_count():
                    return exact_page_count(
                        self, conn, table="raw_messages", where=where, params=params,
                        group_ref=group_ref, snapshot_id=snapshot_id,
                        unfiltered=since is None and until is None and not query,
                        cancel_event=cancel_event,
                    )
                ids, located_older, located_newer = page_id_query(
                    conn, table="raw_messages", where=where, params=params,
                    limit=limit, offset=offset, order=order,
                    known_count=known_count if before_id is None and after_id is None else None,
                    count=accurate_count,
                )
                if ids:
                    marks = ",".join("?" for _ in ids)
                    fetched = conn.execute(
                        f"SELECT {cols} FROM raw_messages WHERE id IN ({marks})", tuple(ids)
                    ).fetchall()
                    by_id = {int(row[0]): row for row in fetched}
                    rows = [by_id[row_id] for row_id in ids]
                else:
                    rows = []
            finally:
                # For disk-backed connections close() ends the transaction. The
                # in-memory compatibility path shares the host connection, so
                # explicitly release only the transaction/savepoint we created.
                if had_outer_transaction:
                    conn.execute("ROLLBACK TO SAVEPOINT n_guard_raw_page_read")
                    conn.execute("RELEASE SAVEPOINT n_guard_raw_page_read")
                elif conn.in_transaction:
                    conn.rollback()
        has_extra = located_older
        page_rows = rows[:limit]
        if after_id is not None:
            page_rows.reverse()
        if before_id is not None:
            has_newer = bool(page_rows)
            has_older = has_extra
        elif after_id is not None:
            has_newer = has_extra
            has_older = bool(page_rows)
        else:
            has_newer = located_newer
            has_older = located_older
        return {
            "rows": self._raw_rows_to_dicts(page_rows),
            "snapshot_id": snapshot_id,
            "has_older": has_older,
            "has_newer": has_newer,
            "has_more": has_older,
        }

    @staticmethod
    def _raw_rows_to_dicts(rows: Sequence[Any]) -> list[dict[str, Any]]:
        return [
            {
                "id": r[0], "ts": r[1], "message_ts": r[2], "platform": r[3],
                "platform_id": r[4], "group_ref": r[5], "sender_ref": r[6],
                "sender_name": r[7], "message_id": r[8], "message_type": r[9],
                "quote_ref": r[10], "payload_len": r[11], "rendered_len": r[12],
                "truncated": bool(r[13]), "direction": str(r[14] or DIRECTION_IN),
                "content": r[15], "attach_types": r[16], "excerpt": str(r[17] or ""),
            }
            for r in rows
        ]

    @staticmethod
    def _parse_snapshot_id(value: Any) -> int | None:
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            raise ValueError("snapshot_id 必须是非负整数")
        token = str(value).strip()
        if not token.isdecimal():
            raise ValueError("snapshot_id 必须是非负整数")
        number = int(token)
        if number > 9_223_372_036_854_775_807:
            raise ValueError("snapshot_id 超出 SQLite 整数范围")
        return number

    @staticmethod
    def _parse_cursor_id(value: Any) -> int | None:
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            raise ValueError("分页游标必须是正整数")
        token = str(value).strip()
        if not token.isdecimal():
            raise ValueError("分页游标必须是正整数")
        number = int(token)
        if not 1 <= number <= 9_223_372_036_854_775_807:
            raise ValueError("分页游标超出支持范围")
        return number

    async def list_raw_texts(
        self, *, group_ref: str = "", limit: int = 500, direction: str = DIRECTION_IN
    ) -> list[str]:
        """取该群最近 N 条的**完整**送审文本（按时间倒序）。**只读**。

        与 :meth:`list_raw_messages` 的区别，以及为什么必须另有一个方法：

        * ``list_raw_messages`` 是**列表页**用的，它把正文截成 120 字摘要
          （``substr(rendered, 1, 120)``）—— 页面一屏几十行，正文会把响应撑爆；
        * 本方法返回**完整送审文本**，供"危险词开闸试算"这类**一次性只读计算**
          使用。试算的全部价值就是把真实命中面摆出来；用 120 字摘要会把
          "第 121 字才出现的危险词"静默漏掉，给出**假信心**（用户以为"没事"）。

        ⚠️ **不要拿它去喂列表接口** —— 它是为"有 ``limit`` 上限的一次性计算"
        准备的，进列表页会把响应撑爆（那正是 ``list_raw_messages`` 裁剪的原因）。

        Args:
            group_ref: 群标识；空串 = 全部群。
            limit: 条数上限（钳 1..500，与其它 raw 列表一致）。
            direction: 只看某一方向；默认 ``DIRECTION_IN``（入站）。空串 = 不限。

        Returns:
            文本列表（时间倒序）。存储未就绪 / 读失败一律返回空列表
            （与 ``list_raw_messages`` 同一约定：读失败由本层记告警，不抛）。
        """
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(
                self._list_raw_texts,
                str(group_ref or ""),
                max(1, min(500, int(limit))),
                str(direction or ""),
            )
        except Exception as exc:
            _log.warning("[N-Guard] 读取原始消息正文失败：%s", type(exc).__name__)
            return []

    def _list_raw_texts(self, group_ref: str, limit: int, direction: str) -> list[str]:
        where: list[str] = []
        params: list[Any] = []
        if group_ref:
            where.append("group_ref = ?")
            params.append(group_ref)
        if direction:
            where.append("direction = ?")
            params.append(direction)
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._lock:
            rows = self._conn.execute(
                f"SELECT rendered FROM raw_messages{clause} ORDER BY id DESC LIMIT ?",
                params + [limit],
            ).fetchall()
        return [str(row[0]) for row in rows]

    async def count_raw_messages(
        self,
        *,
        group_ref: str = "",
        since: float | None = None,
        until: float | None = None,
        query: str = "",
        cancel_event: Any = None,
        strict: bool = False,
        snapshot_id: Any = None,
    ) -> int:
        """按筛选条件计数（面板分页要显示"共 N 条"）。"""
        if not self.ready:
            if strict:
                raise RuntimeError("storage is not ready for a raw count")
            return 0
        try:
            return await asyncio.to_thread(
                self._count_raw,
                self._validated_group_ref(group_ref),
                self._validated_timestamp(since), self._validated_timestamp(until),
                self._validated_query(query), cancel_event,
                self._parse_snapshot_id(snapshot_id),
            )
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 统计原始消息失败：%s", type(exc).__name__)
            if strict:
                raise
            return 0

    def _count_raw(
        self,
        group_ref: str = "",
        since: float | None = None,
        until: float | None = None,
        query: str = "",
        cancel_event: Any = None,
        snapshot_id: int | None = None,
    ) -> int:
        # 存储接口也可能被测试工具或内部调用直接使用，不能只依赖 Web API
        # 的参数校验。拒绝无效时间，避免扩大筛选或让 NaN/∞ 穿过 SQL 比较。
        since = self._validated_timestamp(since)
        until = self._validated_timestamp(until)
        group_ref = self._validated_group_ref(group_ref)
        query = self._validated_query(query)
        where, params = self._where(
            group_ref, since, until, query, snapshot_id=snapshot_id
        )
        with read_snapshot(self, cancel_event=cancel_event) as conn:
            return exact_page_count(
                self, conn, table="raw_messages", where=where, params=params,
                group_ref=group_ref, snapshot_id=snapshot_id,
                unfiltered=since is None and until is None and not query,
                cancel_event=cancel_event,
            )

    @staticmethod
    def _finite_timestamp(value: Any) -> float | None:
        if value is None or isinstance(value, bool):
            return None
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            return None
        return number if math.isfinite(number) else None

    @staticmethod
    def _validated_timestamp(value: Any) -> float | None:
        if value is None or value == "":
            return None
        number = RawMessageMixin._finite_timestamp(value)
        if number is None:
            raise ValueError("time bound must be a finite numeric timestamp")
        return number

    @staticmethod
    def _validated_query(value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("query must be text")
        query = value.strip()
        if len(query) > 256:
            raise ValueError("query exceeds 256 characters")
        return query

    @staticmethod
    def _validated_group_ref(value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("group_ref must be text")
        group_ref = value.strip()
        if len(group_ref) > 512:
            raise ValueError("group_ref exceeds 512 characters")
        return group_ref

    @staticmethod
    def _bounded_int(value: Any, *, default: int, minimum: int, maximum: int) -> int:
        if isinstance(value, bool):
            return default
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError, OverflowError):
            return default
        return max(minimum, min(maximum, number))

    async def raw_message_groups(self) -> list[dict[str, Any]]:
        """有哪些群**确实有**原始记录，附条数与最近时间。

        为什么不复用 ``group_policies`` 的群列表：那份是"配置过的群"，
        而这里要的是"**存过记录的群**"—— 两者可能不一致（例如群被清空配置后
        记录仍在）。让筛选下拉只列真有数据的群，避免点进去一片空白。
        """
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._raw_groups)
        except Exception as exc:
            _log.warning("[N-Guard] 列出原始消息的群失败：%s", type(exc).__name__)
            return []

    def _raw_groups(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT group_ref, COUNT(*), MAX(ts), MIN(ts) FROM raw_messages"
                " GROUP BY group_ref ORDER BY MAX(ts) DESC LIMIT 500"
            ).fetchall()
        return [
            {"group_ref": r[0], "count": int(r[1]), "last_ts": r[2], "first_ts": r[3]}
            for r in rows
        ]

    async def raw_message_group_refs(
        self, *, cancel_event: Any = None, strict: bool = False
    ) -> list[dict[str, str]]:
        """只取原始记录涉及的群标识，供面板筛选下拉使用。

        不做 COUNT / MAX / MIN 聚合。下拉只需要群标识，扫描复合群索引取去重值，
        避免为了显示每群条数而在共享 SQLite 连接上全表分组统计。
        """
        if not self.ready:
            return []
        try:
            return await asyncio.to_thread(self._raw_group_refs, cancel_event)
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception as exc:
            _log.warning("[N-Guard] 列出原始消息群标识失败：%s", type(exc).__name__)
            if strict:
                raise
            return []

    def _raw_group_refs(self, cancel_event: Any = None) -> list[dict[str, str]]:
        with read_connection(self, cancel_event=cancel_event) as conn:
            rows = conn.execute(
                "SELECT group_ref FROM raw_messages"
                " GROUP BY group_ref ORDER BY group_ref LIMIT 500"
            ).fetchall()
        return [{"group_ref": str(row[0] or "")} for row in rows]

    async def export_raw_messages(
        self,
        *,
        group_ref: str = "",
        since: float | None = None,
        until: float | None = None,
        query: str = "",
        limit: int = 2000,
        offset: int = 0,
    ) -> tuple[list[Mapping[str, Any]], bool]:
        """导出用：取**完整**记录（含 payload / rendered）。返回 ``(行, 是否被上限截断)``。

        为什么单独一个方法而不是复用 ``list_raw_messages``：
        列表刻意不返回正文（怕把面板拉爆），而导出**必须**有正文 ——
        两者混用一个方法，早晚会有人在列表路径上不小心把几万字的正文带上。

        ``truncated=True`` 表示"还有更多没导出"，调用方**必须**把这件事告诉用户 ——
        否则他会以为导出的是全部（这在本项目是明确禁止的静默失效）。
        """
        if not self.ready:
            return [], False
        cap = max(1, min(20000, int(limit)))
        try:
            rows, more = await asyncio.to_thread(
                self._export_raw, str(group_ref or ""), since, until, str(query or ""),
                cap, max(0, int(offset)),
            )
            return rows, more
        except Exception as exc:
            _log.warning("[N-Guard] 导出原始消息失败：%s", type(exc).__name__)
            return [], False

    def _export_raw(
        self,
        group_ref: str,
        since: float | None,
        until: float | None,
        query: str,
        limit: int,
        offset: int,
    ) -> tuple[list[Mapping[str, Any]], bool]:
        where, params = self._where(group_ref, since, until, query)
        # 多取一条用来判断"还有没有更多"，比再发一次 COUNT 省事且不会错位
        sql = (
            "SELECT id, ts, message_ts, platform, platform_id, group_ref, sender_ref,"
            " sender_name, message_id, message_type, quote_ref,"
            " payload, rendered, extra, truncated"
            f" FROM raw_messages{where} ORDER BY id DESC LIMIT ? OFFSET ?"
        )
        with self._lock:
            rows = self._conn.execute(sql, params + (limit + 1, offset)).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        out = [
            {
                "id": r[0], "ts": r[1], "message_ts": r[2], "platform": r[3],
                "platform_id": r[4], "group_ref": r[5], "sender_ref": r[6],
                "sender_name": r[7], "message_id": r[8], "message_type": r[9],
                "quote_ref": r[10],
                "payload": r[11], "rendered": r[12], "extra": r[13],
                "truncated": bool(r[14]),
            }
            for r in rows
        ]
        return out, more

    # ------------------------------------------------------------------
    # 单条
    # ------------------------------------------------------------------

    async def get_raw_message(self, row_id: int) -> Mapping[str, Any] | None:
        """取**单条完整内容**（含 payload 与 rendered 全文）。"""
        if not self.ready:
            return None
        try:
            return await asyncio.to_thread(self._get_raw, int(row_id))
        except Exception as exc:
            _log.warning("[N-Guard] 读取原始消息失败：%s", type(exc).__name__)
            return None

    def _get_raw(self, row_id: int) -> Mapping[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, ts, message_ts, platform, platform_id, group_ref, sender_ref,"
                " sender_name, message_id, message_type, quote_ref,"
                " payload, rendered, extra, truncated, recalled_at, direction"
                " FROM raw_messages WHERE id = ?",
                (row_id,),
            ).fetchone()
        if row is None:
            return None
        return {
            "id": row[0], "ts": row[1], "message_ts": row[2], "platform": row[3],
            "platform_id": row[4], "group_ref": row[5], "sender_ref": row[6],
            "sender_name": row[7], "message_id": row[8], "message_type": row[9],
            "quote_ref": row[10],
            "payload": row[11], "rendered": row[12], "extra": row[13],
            "truncated": bool(row[14]), "recalled_at": float(row[15] or 0.0),
            "direction": str(row[16] or "in"),
        }

    async def purge_raw_messages(self, *, before: float | None = None) -> int:
        """删除过期记录，返回删除条数（供维护任务调用）。

        ``before=None`` 时用**宿主自己的保留期**（``_retention_days``，
        即 ``advanced.storage_retention_days``）—— 与违规记录**共用同一个口径**。

        为什么让存储层自己算，而不是让调用方传：调用方（维护任务）拿不到
        settings 时只能猜一个默认值，于是"违规记录留 30 天、原始消息留 90 天"
        这种不一致就会静默出现 —— 而用户根本无从发现。
        口径只有一个来源，才不会漂移。
        """
        if not self.ready:
            return 0
        if before is None:
            days = float(getattr(self, "_retention_days", 90) or 90)
            before = time.time() - days * 86400.0
        try:
            return await asyncio.to_thread(self._purge_raw, float(before))
        except Exception as exc:
            _log.warning("[N-Guard] 清理原始消息失败：%s", type(exc).__name__)
            return 0

    def _purge_raw(self, before: float) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM raw_messages WHERE ts < ?", (before,)
            )
            removed = int(cursor.rowcount or 0)
            self._conn.commit()
        return removed

    async def purge_raw_messages_all(
        self, *, all: bool = False, before: float | None = None, group_ref: str = ""
    ) -> int:
        """删除原始消息，返回删除条数。**默认什么都不删**（与违规记录同一条纪律）。

        三种范围必须**显式指定其一**：``all=True`` / ``before=<时间戳>`` /
        ``group_ref=<群标识>``。一个都没给 → 返回 0 且不动数据。

        为什么和 :meth:`purge_raw_messages` 并存而不合并：
        后者是**维护任务**用的（按保留期自动跑，``before=None`` 时自己算保留期），
        语义是"该过期的就过期"。本方法是**人工入口**用的 ——
        人要的是"我现在就要删掉这些"，而且必须自己说清删哪些。
        两者的"默认行为"正好相反（一个会删、一个绝不删），混成一个方法迟早出事。
        """
        if not self.ready:
            return 0
        if not all and before is None and not group_ref:
            _log.warning(
                "[N-Guard] 拒绝清理原始消息：未指定范围"
                "（需要 all=True / before=时间戳 / group_ref=群标识 之一）"
            )
            return 0
        try:
            return await asyncio.to_thread(
                self._purge_raw_scoped, bool(all), before, str(group_ref or "")
            )
        except Exception as exc:
            _log.warning("[N-Guard] 清理原始消息失败：%s", type(exc).__name__)
            return 0

    def _purge_raw_scoped(self, all_records: bool, before: float | None, group_ref: str) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if before is not None:
            # 与列表筛选口径一致：按**消息时间**判断"新旧"（缺则回落落盘时间）
            clauses.append("COALESCE(NULLIF(message_ts, 0), ts) < ?")
            params.append(float(before))
        if group_ref:
            clauses.append("group_ref = ?")
            params.append(group_ref)
        if all_records and not clauses:
            sql = "DELETE FROM raw_messages"
        else:
            sql = "DELETE FROM raw_messages WHERE " + " AND ".join(clauses)
        with self._lock:
            cursor = self._conn.execute(sql, tuple(params))
            removed = int(cursor.rowcount or 0)
            self._conn.commit()
        return removed


__all__ = [
    "BOT_SENDER_NAME",
    "DEFAULT_MAX_PAYLOAD_CHARS",
    "DEFAULT_MAX_ROWS",
    "DIRECTION_IN",
    "DIRECTION_OUT",
    "RawMessageMixin",
]
