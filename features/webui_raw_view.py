"""面板「原始记录」页的**数据构造** —— 按群 / 时间翻看与导出原始消息。

用户 2026-10-05 的要求：

> 「加一个面板入口，能直接按群/时间翻看和导出这些原始记录」

从 ``features/webui_views.py`` 单独拆一支，理由与既有的拆分一致：
``webui_views.py`` 已贴着 400 行预算，再塞三个视图会超。拆分边界按
「**原始消息**」划 —— 本模块只碰 ``raw_messages`` 相关的读操作，不碰词表与黑名单。

⚠️ **本页会原样显示群聊内容**，因此三件事必须做到：

1. **明确告知**：响应里带 ``notice`` 字段，面板据此显示"这是群聊原文、敏感"的横幅 ——
   不让用户在毫无提示的情况下把一屏聊天记录当成普通日志看；
2. **列表不返回正文**：一拍显示几十行，每行几万字会把响应撑到几十兆。
   正文只在「展开单条」时按 ``id`` 单独取；
3. **导出必须如实说明是否截断**：导出有条数上限，被截时必须回 ``truncated=True``，
   参数也会写进返回体（``filters``）—— 让"这份导出是什么口径"可复现、不含糊。

时间筛选接受**两种**输入，因为前端控件与手工调用给的东西不一样：

* 数字时间戳（前端 ``datetime-local`` 转过来的秒）；
* ``"YYYY-MM-DD HH:MM"`` / ``"YYYY-MM-DD"``（人手工写、或别的脚本调用）。

列表和计数共用严格筛选校验。明确传入的非法时间、倒置时间范围与超长
搜索词均返回参数错误，防止筛选条件被静默放宽或截断。
"""

from __future__ import annotations

import json
import inspect
import re
import time
from typing import Any, Mapping, Sequence

from core.log import get_logger
from features.webui_filter import as_ts, int_param
from features.webui_raw_export import MAX_EXPORT, build_raw_export
from infra.sqlite_read import ReadCancelled
#: 群标识 → （备注, 平台群名）—— 与 violations / members / images / ops 四个视图
#: **共用同一份**取数（定义在 ``webui_view_common``），避免"同一个群在 A 页有名字、
#: 在 B 页是 openid"。群筛选下拉只列裸标识就是缺了这一步（见 build_raw_page）。
from features.webui_view_common import group_name_maps
from features.raw_kind import TYPE_LABELS, content_kind, platform_tag

_log = get_logger()

#: 一页最多多少条（面板分页）。
MAX_PAGE = 200
MAX_OFFSET = 9_007_199_254_740_991
MAX_QUERY_CHARS = 256

#: ⚠️ ``MAX_EXPORT`` **只从 :mod:`features.webui_raw_export` import**，
#: 本文件**不要**再赋值一份。
#:
#: 2026-10-13 实测：这里原先又写了一份 ``MAX_EXPORT = 5000``（注释是完整的一份
#: "为什么是 5000"），**后定义者赢** ⇒ 从本模块 import 到的是那份复制品。
#: 两份取值今天恰好相同所以看不出问题，一旦分叉，"调用方拿到哪个"就取决于
#: **从哪儿 import** —— 这种"看着一致、实际两份"的重复是静默失效的温床。
#: 取值依据与理由留在原定义处（单一来源）；本项由静态检查 A2 守着。

#: 单条详情里正文的**显示**上限（字符）。导出不受此限制。
#: 为什么要有：一条超长消息的 payload 可能 50 万字符，直接塞进浏览器会卡死页面。
#: 被截时会带 ``payload_clipped=True``，面板必须显示"已截断，完整内容请导出"。
MAX_DETAIL_CHARS = 200_000


def _service(services: Mapping[str, Any], name: str) -> Any:
    return services.get(name)


def _raw_filter_inputs(
    *, group_ref: Any, since: Any, until: Any, query: Any,
) -> tuple[str, float | None, float | None, str, list[str]]:
    """Validate and normalize the exact same filters for reads and counts."""
    warnings: list[str] = []
    def parse_bound(value: Any, label: str) -> float | None:
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            raise ValueError(f"{label}必须是有效日期或时间戳")
        try:
            result = as_ts(value)
        except Exception as exc:
            raise ValueError(f"{label}格式无效") from exc
        if result is None:
            raise ValueError(f"{label}格式无效")
        return result

    since_ts = parse_bound(since, "起始时间")
    until_ts = parse_bound(until, "结束时间")
    if since_ts is not None and until_ts is not None and since_ts > until_ts:
        raise ValueError("起始时间不能晚于结束时间")

    if not isinstance(group_ref, str):
        raise ValueError("群标识必须是文本")
    group = group_ref.strip()
    # 不截断过长群标识，否则错误筛选可能意外变成另一个真实群。
    if len(group) > 512:
        raise ValueError("群标识超过 512 字符上限")
    if not isinstance(query, str):
        raise ValueError("搜索内容必须是文本")
    keyword = query.strip()
    if len(keyword) > MAX_QUERY_CHARS:
        raise ValueError(f"搜索内容不能超过 {MAX_QUERY_CHARS} 字")
    return group, since_ts, until_ts, keyword, warnings


def _supported_kwargs(callable_obj: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Pass only supported optional arguments to older storage test doubles."""
    try:
        params = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return kwargs
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return kwargs
    return {name: value for name, value in kwargs.items() if name in params}


def _snapshot_param(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("快照编号必须是非负整数")
    token = str(value).strip()
    if not token.isdecimal():
        raise ValueError("快照编号必须是非负整数")
    number = int(token)
    if number > 9_223_372_036_854_775_807:
        raise ValueError("快照编号超出支持范围")
    return number


def _page_int(
    value: Any, *, default: int, minimum: int, maximum: int,
    label: str, warnings: list[str],
) -> int:
    if value is None or value == "":
        return default
    try:
        if isinstance(value, bool):
            raise ValueError
        parsed = int(str(value).strip())
    except (TypeError, ValueError, OverflowError):
        warnings.append(f"{label}格式无效，已使用默认值 {default}。")
        return default
    normalized = max(minimum, min(maximum, parsed))
    if normalized != parsed:
        warnings.append(f"{label}超出支持范围，已限制为 {normalized}。")
    return normalized


# 注：这里曾有一个本地 ``_short()``（标识截断），与 ``webui_notify._short``、
# ``webui_view_common.short_ref`` 是**三份重复实现**。2026-10-05 起本页不再
# 截断标识（用户要复制完整值），本地那份随之删除 —— 同一件事有三份实现时，
# 改动必然会漏掉一两处（这次就差点只改了一份）。


# ---------------------------------------------------------------------------
# 视图
# ---------------------------------------------------------------------------


#: 已知跳过原因 → 一句**确定**的解释。键必须在 `core/raw_sink.py` 的清单里有出处，
#: 否则就是"文案里造了一个平台/我们自己都产不出来的原因"。
_SKIP_NOTES: dict[str, str] = {
    "image_dedup_hit": (
        "这条是**图片复读命中**：同一张图（或极相似的图）在该群已经发过，"
        "按设计**直接跳过模型调用**（省一次判定），所以没有判定记录。**这不是故障。**"
    ),
    "dedup_hit": (
        "这条是**文本复读命中**：同一段话在该群已经发过，按设计**跳过模型调用**，"
        "所以没有判定记录。**这不是故障。**"
    ),
    "unauthorized_command": (
        "这条看起来像命令、但不是**授权管理员**发的 —— 按设计**不送审**，"
        "所以没有判定记录。（管理员名单在「设置 → 生效范围与豁免」。）"
    ),
    #: ★ 2026-10-19 补：这些是**分发门**给出的跳过码。它们以前根本没有留痕，
    #: 所以永远落到最后那句"没存下原因"上 —— 用户看到的就是"升级了还是没有"。
    #: 现在每条都写进 `judge_calls.reason`（稳定码，不带指纹），这里逐个给确定解释。
    "exempt_user": (
        "这条的发送者在**免审名单**里（或本群群主 / 管理员），按设计**不送审**，"
        "所以没有判定记录。（名单在「设置 → 生效范围与豁免」。）"
    ),
    "exempt_group_admin": (
        "这条的发送者是**本群群主 / 管理员**，按设计**不送审**，所以没有判定记录。"
    ),
    "command": (
        "这是一条**群命令**：命令走命令通道执行，不送模型判定，所以没有判定记录。"
    ),
    "command_fallback": (
        "这是一条**群命令**（由命令兜底识别）：走命令通道执行，不送模型判定。"
    ),
    "group_review_disabled": (
        "本群审核已关闭，消息未进入本地黑名单和大模型审核。"
    ),
    "group_review_schedule_inactive": (
        "这条消息到达时**不在本群每日定时审核时段内**，所以没有进入审核。"
        "本地记录仍然保留（撤回要用）。"
    ),
    "duplicate_event": (
        "平台把**同一条消息重复推送**了多次，第一次已经处理过，这次按设计跳过。"
    ),
}


def _judge_note_for(extra: Any) -> str:
    """没有判定留痕时，给**确定**的原因（拿不到原因就如实说拿不到）。

    2026-10-19 之前这里是"可能是历史记录 / 开关关着 / 测试模式"三选一 ——
    用户实测发现复读消息里显示的就是这段猜测，**三条都不对**（真实原因是复读短路）。
    """
    reason = ""
    if isinstance(extra, Mapping):
        reason = str(extra.get("skip_reason") or "").strip()
    if reason in _SKIP_NOTES:
        return _SKIP_NOTES[reason]
    if reason:
        return (
            f"这条消息**没有调用大模型**（跳过原因：`{reason}`），所以没有判定留痕。"
            "这是设计内的跳过，不是故障。"
        )
    return (
        "这条记录里**没有存下跳过原因** —— 它是**升级前**写入的旧记录"
        "（当时的版本不记录这个字段），所以无法确定那时为什么没判定。"
        "升级之后**新进来的消息**都会带上原因；如果你刚升级就看到了这句，"
        "说明这一条是旧数据，换一条新消息点开就能看到。"
    )


async def build_raw_page(
    services: Mapping[str, Any],
    *,
    group_ref: Any = "",
    since: Any = None,
    until: Any = None,
    query: Any = "",
    offset: int = 0,
    limit: int = 50,
    cancel_event: Any = None,
    snapshot_id: Any = None,
    before_id: Any = None,
    after_id: Any = None,
    known_count: Any = None,
) -> dict[str, Any]:
    """原始记录列表（**不含正文**）+ 筛选项 + 可选的群清单。"""
    store = _service(services, "store")
    ready = bool(store is not None and getattr(store, "ready", False))
    if not ready:
        return {
            "ready": False,
            "rows": [],
            "count": None,
            "count_status": "unavailable",
            "filters": {},
            "groups": [],
            "notice": NOTICE,
        }

    group, since_ts, until_ts, keyword, warnings = _raw_filter_inputs(
        group_ref=group_ref, since=since, until=until, query=query
    )

    page_limit = _page_int(
        limit, default=50, minimum=1, maximum=MAX_PAGE,
        label="每页条数", warnings=warnings,
    )
    raw_offset = _page_int(
        offset, default=0, minimum=0, maximum=10**18,
        label="分页位置", warnings=warnings,
    )
    page_offset = max(0, min(MAX_OFFSET, raw_offset))
    if page_offset != raw_offset:
        warnings.append(f"分页位置超出支持范围，已限制在 0 到 {MAX_OFFSET}。")
    # 多取一条判断是否还有下一页，避免每次翻页都扫描全表 COUNT(*)。
    page_lister = getattr(store, "list_raw_page", None)
    lister = getattr(store, "list_raw_messages", None)
    if not callable(page_lister) and not callable(lister):
        return {
            "ready": False, "rows": [], "count": None, "count_status": "unsupported",
            "filters": {"warnings": warnings}, "groups": [], "notice": NOTICE,
        }
    page_snapshot: int | None = None
    if callable(page_lister):
        page_kwargs = _supported_kwargs(page_lister, {
            "cancel_event": cancel_event, "strict": True, "snapshot_id": snapshot_id,
            "before_id": before_id, "after_id": after_id, "known_count": known_count,
        })
        page_result = await page_lister(
            group_ref=group, limit=page_limit, offset=page_offset,
            since=since_ts, until=until_ts, query=keyword, **page_kwargs,
        )
        if not isinstance(page_result, Mapping):
            raise TypeError("原始记录存储层返回了非法页面结果")
        fetched = page_result.get("rows")
        page_snapshot = page_result.get("snapshot_id")
        if isinstance(page_snapshot, bool) or not isinstance(page_snapshot, int) or page_snapshot < 0:
            raise TypeError("原始记录存储层返回了非法快照编号")
        has_older = page_result.get("has_older", page_result.get("has_more", False))
        has_newer = page_result.get("has_newer", False)
        if not isinstance(has_older, bool) or not isinstance(has_newer, bool):
            raise TypeError("原始记录存储层返回了非法翻页状态")
    else:
        if (snapshot_id not in (None, "") or before_id not in (None, "")
                or after_id not in (None, "")):
            return {
                "ready": False, "rows": [], "count": None,
                "count_status": "unsupported", "filters": {"warnings": warnings},
                "groups": [], "notice": NOTICE,
            }
        list_kwargs = _supported_kwargs(
            lister, {"cancel_event": cancel_event, "strict": True}
        )
        fetched = await lister(
            group_ref=group, limit=page_limit + 1, offset=page_offset,
            since=since_ts, until=until_ts, query=keyword, **list_kwargs,
        )
        has_older = len(fetched) > page_limit
        has_newer = page_offset > 0
    if not isinstance(fetched, Sequence) or isinstance(fetched, (str, bytes)):
        raise TypeError("原始记录存储层返回了非法列表")
    if any(not isinstance(row, Mapping) for row in fetched):
        raise TypeError("原始记录存储层返回了非法记录")
    has_more = has_older
    rows = fetched[:page_limit]
    # 群列表与名称映射由 raw/groups 在首屏显示后单独加载。
    groups: list[dict[str, Any]] = []

    return {
        "ready": True,
        "rows": [
            {
                "id": r.get("id"),
                #: 落盘时间（我们记录它的时刻）—— 运维视角，详情里给出来
                "ts": r.get("ts"),
                #: 消息时间（消息发生的时刻）—— **面板主时间列用这个**，
                #: 也是时间筛选的依据（见 infra/storage_raw._where 的说明）
                "message_ts": r.get("message_ts"),
                "when": r.get("message_ts") or r.get("ts"),
                # 群标识与成员标识**完整给出**（2026-10-05 用户要求）：
                # 面板是私有管理员界面，而这两个值正是要**复制出去用**的
                # （填进管理员名单 / 免审名单 / 排查"这条到底属于哪个群"）。
                # 早前只给前 10 / 前 8 位的理由写的是"与日志口径一致" ——
                # 那是把**日志的脱敏纪律**错用到了面板上：
                # 日志会被贴到群里所以必须脱敏，面板不是。截断的标识在面板里
                # 等于"看得到、复制不了、用不上"。日志侧仍保持截断（见
                # core/trace_summary.REF_KEEP 的说明），两边职责不同。
                "group_ref": str(r.get("group_ref") or ""),
                "sender_name": str(r.get("sender_name") or ""),
                "sender_ref": str(r.get("sender_ref") or ""),
                "message_id": str(r.get("message_id") or ""),
                #: 「可引用 ID」——与上面的 message_id **不是一回事**：
                #: 前者用来引用这条消息（``REFIDX_…``），后者用来被动回复（``ROBOT1.0_…``）。
                #: 面板据它渲染「引用回复」按钮，用户不必复制。
                "quote_ref": str(r.get("quote_ref") or ""),
                "message_type": r.get("message_type"),
                #: 方向（2026-10-06）：in = 机器人收到的（审核留痕）／
                #: out = 机器人**自己发的**。面板据此加标记 ——
                #: 不标的话用户会以为那条是群里某个人说的。
                "direction": str(r.get("direction") or "in"),
                #: **内容类别**（文本 / 图片 / 文本+图片 / 表情 / …）。
                #: 2026-10-09 修：此前直接用平台的 ``message_type``，而带图消息
                #: 的平台类型同样是 0 ⇒ 整页都显示"文本"（用户报的 bug）。
                "kind_label": content_kind(
                    content=r.get("content"),
                    attach_types=r.get("attach_types"),
                    rendered_head=r.get("excerpt"),
                    message_type=r.get("message_type"),
                ),
                #: 副标签（引用消息）。与内容类别是**正交**的两件事。
                "platform_tag": platform_tag(r.get("message_type")),
                #: 平台类型的人话（保留给"其他类别"等需要细看的地方）
                "type_label": TYPE_LABELS.get(int(r.get("message_type") or 0), "其他"),
                #: 摘要 = 送审全文的前 N 字。**不必点开就能看到这条说了什么**
                #: （用户原话：「那这样我还得每个都得点开看，太麻烦了」）。
                "excerpt": str(r.get("excerpt") or ""),
                #: 摘要是否被截断 —— 截断必须有可见信号（本项目纪律）。
                "excerpt_clipped": int(r.get("rendered_len") or 0) > len(
                    str(r.get("excerpt") or "")
                ),
                "payload_len": r.get("payload_len") or 0,
                "rendered_len": r.get("rendered_len") or 0,
                "truncated": bool(r.get("truncated")),
            }
            for r in rows
        ],
        # 兼容旧客户端字段。None 表示本响应没有统计全量总数。
        "count": None,
        "count_status": "pending",
        "snapshot_id": page_snapshot,
        "has_more": has_more,
        "has_older": has_older,
        "has_newer": has_newer,
        "offset": page_offset,
        "limit": page_limit,
        "groups": groups,
        "filters": {
            "group_ref": group, "since": since_ts, "until": until_ts, "query": keyword,
            "warnings": warnings,
        },
        "notice": NOTICE,
    }


async def build_raw_count(
    services: Mapping[str, Any],
    *,
    group_ref: Any = "",
    since: Any = None,
    until: Any = None,
    query: Any = "",
    cancel_event: Any = None,
    snapshot_id: Any = None,
) -> dict[str, Any]:
    """精确总量接口。由列表页先显示当前页，再独立加载此结果。"""
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "status": "unavailable", "count": None}
    counter = getattr(store, "count_raw_messages", None)
    if not callable(counter):
        return {"ready": False, "status": "unsupported", "count": None}

    group, since_ts, until_ts, keyword, warnings = _raw_filter_inputs(
        group_ref=group_ref, since=since, until=until, query=query
    )
    snapshot_id = _snapshot_param(snapshot_id)
    optional = _supported_kwargs(counter, {
        "cancel_event": cancel_event, "strict": True, "snapshot_id": snapshot_id,
    })
    # A store that cannot report errors or observe cancellation must not return a
    # plausible-looking but untrustworthy zero for a page total.
    if (
        "strict" not in optional
        or (cancel_event is not None and "cancel_event" not in optional)
        or (snapshot_id not in (None, "") and "snapshot_id" not in optional)
    ):
        return {
            "ready": False, "status": "unsupported", "count": None,
            "filters": {"group_ref": group, "since": since_ts, "until": until_ts,
                        "query": keyword, "warnings": warnings},
        }
    total = await counter(
        group_ref=group, since=since_ts, until=until_ts, query=keyword, **optional
    )
    if isinstance(total, bool) or not isinstance(total, int):
        raise TypeError("存储层返回了非法的原始记录总量")
    if total < 0:
        raise ValueError("存储层返回了负数原始记录总量")
    return {
        "ready": True, "status": "ready", "count": total,
        "snapshot_id": snapshot_id,
        "filters": {"group_ref": group, "since": since_ts, "until": until_ts,
                    "query": keyword, "warnings": warnings},
    }


async def build_raw_groups(
    services: Mapping[str, Any], *, cancel_event: Any = None
) -> dict[str, Any]:
    """为原始记录页单独读取群筛选项，避免群汇总阻塞首屏记录。"""
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "groups": []}
    lister = getattr(store, "raw_message_group_refs", None)
    if callable(lister):
        list_kwargs = _supported_kwargs(
            lister, {"cancel_event": cancel_event, "strict": True}
        )
        if cancel_event is not None and "cancel_event" not in list_kwargs:
            return {"ready": False, "status": "unsupported", "groups": []}
        groups = await lister(**list_kwargs)
    else:
        if cancel_event is not None:
            return {"ready": False, "status": "unsupported", "groups": []}
        # 老版本服务替身兼容。正式 SQLiteStore 使用不做计数聚合的新方法。
        legacy_lister = getattr(store, "raw_message_groups", None)
        if not callable(legacy_lister):
            return {"ready": False, "status": "unsupported", "groups": []}
        groups = await legacy_lister()
    if cancel_event is not None and cancel_event.is_set():
        raise ReadCancelled("raw groups read cancelled")
    if not isinstance(groups, Sequence) or isinstance(groups, (str, bytes)):
        raise TypeError("原始记录群清单格式无效")
    if any(not isinstance(group, Mapping) for group in groups):
        raise TypeError("原始记录群清单包含非法记录")
    labels, names = await group_name_maps(services)
    if cancel_event is not None and cancel_event.is_set():
        raise ReadCancelled("raw groups read cancelled")
    return {
        "ready": True,
        "groups": [
            {
                "group_ref": str(g.get("group_ref") or ""),
                "count": g.get("count"),
                "last_ts": g.get("last_ts"),
                "label": labels.get(str(g.get("group_ref") or ""), ""),
                "name": names.get(str(g.get("group_ref") or ""), ""),
            }
            for g in groups
        ],
    }


async def build_raw_detail(services: Mapping[str, Any], *, row_id: Any) -> dict[str, Any]:
    """单条完整内容（含正文，但受显示上限保护）。

    ``row_id`` 非数字时返回 ``found: False`` —— **不抛异常**：
    面板上一个坏 id 不该让整页白屏。
    """
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "found": False, "notice": NOTICE}
    try:
        target = int(str(row_id).strip())
    except (TypeError, ValueError):
        return {"ready": True, "found": False, "notice": NOTICE, "error": "id 不是整数"}

    row = await store.get_raw_message(target)
    if row is None:
        return {"ready": True, "found": False, "notice": NOTICE}

    payload = str(row.get("payload") or "")
    rendered = str(row.get("rendered") or "")
    payload_clipped = len(payload) > MAX_DETAIL_CHARS
    rendered_clipped = len(rendered) > MAX_DETAIL_CHARS
    extra = row.get("extra") or ""
    try:
        extra_obj: Any = json.loads(extra) if extra else {}
    except Exception:
        # 存进去时就是合法 JSON；解析不出来说明数据被外部改过 —— 如实回原文
        extra_obj = {"_raw": extra}

    #: ★ 判定留痕（2026-10-18）：按 **K1** 只认 `message_id` 精确关联。
    #: 空标识 / 查不到时**如实说明** —— 绝不退回"最近 N 条"那种看起来像命中的东西。
    judge: dict[str, Any] = {"calls": [], "note": ""}
    mid = str(row.get("message_id") or "").strip()
    lister = getattr(store, "list_judge_calls", None)
    if not mid:
        judge["note"] = (
            "这条记录没有消息标识，判定留痕无法关联（按设计不按时间猜 —— "
            "把 A 消息的判定挂到 B 头上比不显示更糟）。"
        )
    elif not callable(lister):
        judge["note"] = "当前存储未提供判定留痕读取（老版本 / 测试替身）。"
    else:
        judge["calls"] = list(
            await lister(
                platform_id=str(row.get("platform_id") or ""),
                group_ref=str(row.get("group_ref") or ""),
                message_id=mid,
            )
            or ()
        )
        if not judge["calls"]:
            judge["note"] = _judge_note_for(extra_obj)
        else:
            #: ★ v0.66.7：**"没判"的那些行也要有解释**。
            #: 这一版起，被跳过的消息会在 `judge_calls` 里留一行 `ok=0` +
            #: 稳定原因码（`dedup_hit` / `image_dedup_hit` / `command` …）。
            #: 如果只看"有没有 calls"就跳过文案，用户看到的就是一行
            #: `ok=false reason=dedup_hit` —— **等于把码丢给人自己猜**，
            #: 而上个版本用户抱怨的正是"没有解释"。
            #: 判据：**所有**行都不是 `ok`（真的一次模型调用都没有）才补文案；
            #: 只要有一条真判过，就说明"这条判了"，不需要"为什么没判"的解释。
            skipped = [call for call in judge["calls"] if not call.get("ok")]
            if len(skipped) == len(judge["calls"]):
                note = _judge_note_for(extra_obj)
                if "没有存下跳过原因" in note:
                    #: 老记录没有 `extra.skip_reason`，但留痕行里可能有原因码 ——
                    #: 用它；连它也没有就保留那句"没存下"的如实说明。
                    code = str(skipped[0].get("reason") or "").strip()
                    if code:
                        note = _judge_note_for({"skip_reason": code})
                judge["note"] = note

    #: ★ v0.71.0：OCR 结果按消息 id 关联；空 id / 旧存储如实说明，不猜。
    ocr: dict[str, Any] = {"results": [], "note": ""}
    ocr_getter = getattr(store, "get_ocr_results_for_message", None)
    if not mid:
        ocr["note"] = "这条记录没有消息标识，OCR 结果无法关联。"
    elif not callable(ocr_getter):
        ocr["note"] = "当前存储未提供 OCR 结果读取（老版本 / 测试替身）。"
    else:
        try:
            ocr["results"] = list(
                await ocr_getter(mid, group_ref=str(row.get("group_ref") or "")) or ()
            )
        except Exception as exc:  # noqa: BLE001
            ocr["note"] = f"读取 OCR 结果失败：{type(exc).__name__}"
        if not ocr["results"]:
            ocr["note"] = "这条消息没有 OCR 结果（未勾选 OCR 文字词表 / 图片未取到 / OCR 引擎未运行）。"

    return {
        "ready": True,
        "found": True,
        "id": row.get("id"),
        "judge": judge,
        "ocr": ocr,
        "ts": row.get("ts"),
        "message_ts": row.get("message_ts"),
        "when": row.get("message_ts") or row.get("ts"),
        "platform": row.get("platform"),
        "group_ref": row.get("group_ref"),
        "sender_ref": row.get("sender_ref"),
        "sender_name": row.get("sender_name"),
        "message_id": row.get("message_id"),
        "quote_ref": str(row.get("quote_ref") or ""),
        "message_type": row.get("message_type"),
        "type_label": TYPE_LABELS.get(int(row.get("message_type") or 0), "其他"),
        "truncated": bool(row.get("truncated")),
        # payload 保持**字符串**（原样），不在这里 json.loads：
        # 它可能因为单条体积上限被截断，那就**不是合法 JSON**，
        # 解析会抛异常；交给前端当文本显示最诚实。
        "payload": payload[:MAX_DETAIL_CHARS],
        "payload_clipped": payload_clipped,
        "rendered": rendered[:MAX_DETAIL_CHARS],
        "rendered_clipped": rendered_clipped,
        "extra": extra_obj,
        "notice": NOTICE,
    }


#: 面板顶部横幅。**必须显示** —— 这一页会把群聊原文摊在屏幕上。
NOTICE = (
    "本页显示的是**群聊原文**（平台原始结构 + 送审全文），属敏感数据。"
    "请勿在他人可见的环境下长时间打开，导出文件同样按敏感数据处理。"
)

async def build_raw_export_for(
    services: Mapping[str, Any],
    *,
    group_ref: str = "",
    since: Any = None,
    until: Any = None,
    query: str = "",
    fmt: str = "json",
    limit: int = MAX_EXPORT,
) -> dict[str, Any]:
    """读库 → 渲染导出文本（路由层直接调这个）。"""
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "error": "存储未就绪"}

    since_ts, until_ts = as_ts(since), as_ts(until)
    group = str(group_ref or "").strip()
    keyword = str(query or "").strip()
    rows, more = await store.export_raw_messages(
        group_ref=group, since=since_ts, until=until_ts, query=keyword,
        limit=int_param(limit, MAX_EXPORT, minimum=1, maximum=MAX_EXPORT),
    )
    if not rows:
        return {"ready": True, "empty": True, "count": 0}

    out = build_raw_export(
        services, rows=rows, truncated=more,
        filters={
            "group_ref": group, "since": since_ts, "until": until_ts, "query": keyword,
            "since_input": since, "until_input": until, "limit": limit,
        },
        fmt=fmt,
    )
    out["ready"] = True
    out["empty"] = False
    #: 条数上限的**人话解释**（面板直接显示，不自己编）
    if more:
        out["truncated_hint"] = (
            f"结果超过单次导出的上限（{MAX_EXPORT} 条），本次只导出了最新的 {len(rows)} 条。"
            "请缩小时间范围或指定群后再导出。"
        )
    return out

__all__ = [
    "MAX_DETAIL_CHARS",
    "MAX_EXPORT",
    "MAX_PAGE",
    "NOTICE",
    "TYPE_LABELS",
    "build_raw_detail",
    "build_raw_count",
    "build_raw_export_for",
    "build_raw_groups",
    "build_raw_page",
]
