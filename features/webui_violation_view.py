"""面板「违规记录」页的数据构造 —— **分页** + 按群 / 时间 / 关键词筛选。

从 ``features/webui_views.py`` 拆出：那支加完分页后到 410 行、**超出了 400 行预算**。
拆分边界按「**违规记录**」划 —— 本模块只碰 ``violations`` 相关的读操作。

为什么要加分页（2026-10-05 用户问出来的）
-----------------------------------------
用户问：「违规记录你做了分页查看吗？如果没做的话会不会太长导致加载失败？」
查证结论有两半，**两半都要说清楚**：

* **不会加载失败**：面板固定只要 50 条，存储层还有 ``min(limit, 1000)`` 的钳制 ——
  表再大也不会把前端拖死。原来这一点是安全的，用户的担心在这一半上不成立；
* **但看不到第 51 条以前**：没有任何翻页入口。跑了几个月的群，
  最早的记录在界面上**无处可查** —— 这是真实缺口。

所以现在给真分页（``offset``）+ 与原始记录页**同一套**筛选口径
（时间解析共用 ``features/webui_filter``，不再各写一份）。
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from core.log import get_logger
from features.webui_filter import as_ts as _as_ts, int_param as _int_param
from infra.sqlite_read import ReadBudgetExceeded, ReadCancelled
#: ``_service`` 复用 :mod:`features.webui_view_common` —— 面板各页对"服务怎么取"
#: 必须**同一套口径**，各写一份必然漂移。
#:
#: 注：本模块原也 import ``short_ref`` 用于截断群标识；2026-10-05 用户要求
#: 面板上的标识**完整显示**（要能复制），故不再截断，那个 import 随之移除。
#:
#: ``group_name_maps``：群标识 → 可读名（备注/平台群名），与 members / images / ops
#: 四个视图共用**同一份**取数。
from features.webui_view_common import group_name_maps, service_of as _service

_log = get_logger()

#: 违规记录一页最多多少条（面板分页）。
MAX_VIOLATION_PAGE = 200
MAX_VIOLATION_OFFSET = 9_007_199_254_740_991
MAX_VIOLATION_QUERY_CHARS = 256
MAX_VIOLATION_GROUP_CHARS = 512

#: 一条记录的「说明」在列表里最多显示多少字。
#: 为什么截断：这一列可能是模型写的长理由（几百字），几十行一起显示会把表格撑得没法看。
#: 被截时**不**加省略号以外的东西 —— 需要全文的走「详情」接口。
_REASON_KEEP = 200

#: 「违规原文」在列表里最多保留多少字。**刻意比 ``_REASON_KEEP`` 宽得多** ——
#: 两者语义不同：
#:   * ``reason`` 是**给管理员看的摘要**（模型的判定理由），短一点刚好；
#:   * ``text`` 是**证据本身**（用户原话："找不到违规原文，还要自己去原始记录找"）。
#:     200 字做不到这件事 —— 一条长消息被砍掉一半，等于还是得去翻原始记录。
#: 代价是列表最多 50 行 × 800 字（约 40KB）：面板是**私有管理员界面**，值这个钱。
#: 若日后嫌大，再加"按需取详情"的接口（现在不做）。
_TEXT_KEEP = 800


async def build_violations(
    services: Mapping[str, Any],
    *,
    limit: int = 50,
    offset: int = 0,
    group_ref: str = "",
    since: Any = None,
    until: Any = None,
    query: str = "",
    snapshot_id: Any = None,
    before_id: Any = None,
    after_id: Any = None,
    known_count: Any = None,
    include_count: bool = True,
    include_groups: bool = True,
    cancel_event: Any = None,
) -> dict[str, Any]:
    """违规记录：**分页** + 按群 / 时间 / 关键词筛选。

    为什么要改成分页（2026-10-05 用户问出来的）
    -------------------------------------------
    用户问：「违规记录你做了分页查看吗？如果没做的话会不会太长导致加载失败？」
    查证结论有两半，两半都要说清楚：

    * **不会加载失败**：面板固定只要 50 条，存储层还有 ``min(limit, 1000)`` 的钳制，
      所以表再大也不会把前端拖死。这一点原来的实现是安全的。
    * **但看不到第 51 条以前**：没有任何翻页入口 —— 这是真实缺口。
      一个跑了几个月的群，最早的记录在界面上**无处可查**。

    所以现在给真分页（``offset``）+ 与原始记录页一致的筛选，
    当前列表先取有限行。面板 API 可将 count 和 group 下拉改为独立请求，
    避免精确统计或群聚合拖住首屏；默认仍附带它们，供旧调用方平滑升级。
    """
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {
            "rows": [], "count": None, "count_ready": False,
            "ready": False, "filters": {}, "groups": [],
        }

    lister = getattr(store, "list_violations", None)
    page_lister = getattr(store, "list_violations_page", None)
    counter = getattr(store, "count_violations_filtered", None)
    if not callable(page_lister) and not callable(lister):
        # 老存储层没有分页方法 —— 如实降级到 "最近 N 条"，并把这件事说出来，
        # 而不是假装分页可用（那会让"翻到第 2 页还是同一批"变成一个谜）。
        recent = getattr(store, "recent", None)
        if not callable(recent):
            return {
                "rows": [], "count": None, "count_ready": False,
                "ready": False, "filters": {}, "groups": [],
            }
        try:
            page_limit = _int_param(limit, 50, minimum=1, maximum=MAX_VIOLATION_PAGE)
            rows = list(await recent(limit=page_limit + 1))
        except Exception:
            return {
                "rows": [], "count": None, "count_ready": False,
                "ready": False, "filters": {}, "groups": [],
            }
        return {
            "rows": _violation_rows(rows[:page_limit]),
            "count": None,
            "count_ready": False,
            "has_more": len(rows) > page_limit,
            "offset": 0,
            "limit": page_limit,
            "ready": True,
            "paged": False,
            "filters": {},
            "groups": [],
            "warning": "当前存储层不支持分页，这里只显示最近若干条。",
        }

    group, since_ts, until_ts, keyword, warnings = _normalize_violation_filters(
        group_ref=group_ref, since=since, until=until, query=query
    )
    page_limit = _int_param(limit, 50, minimum=1, maximum=MAX_VIOLATION_PAGE)
    page_offset, offset_warning = _normalize_offset(offset)
    if offset_warning:
        warnings.append(offset_warning)

    page_has_older: bool | None = None
    page_has_newer: bool | None = None
    try:
        kwargs = {
            "limit": page_limit, "offset": page_offset, "group_ref": group,
            "since": since_ts, "until": until_ts, "query": keyword,
        }
        normalized_snapshot = _normalize_snapshot_id(snapshot_id)
        if snapshot_id not in (None, "") and normalized_snapshot is None:
            raise ValueError("分页快照编号无效，请重新读取当前页")
        if normalized_snapshot is not None:
            kwargs["snapshot_id"] = normalized_snapshot
        normalized_before = _normalize_snapshot_id(before_id)
        normalized_after = _normalize_snapshot_id(after_id)
        if before_id not in (None, "") and normalized_before is None:
            raise ValueError("较旧记录定位编号无效")
        if after_id not in (None, "") and normalized_after is None:
            raise ValueError("较新记录定位编号无效")
        if normalized_before == 0 or normalized_after == 0:
            raise ValueError("记录定位编号必须为正整数")
        if normalized_before is not None and normalized_after is not None:
            raise ValueError("较新与较旧的记录定位不能同时使用")
        if (normalized_before is not None or normalized_after is not None) and page_offset:
            raise ValueError("游标翻页不能同时使用偏移量")
        if normalized_before is not None:
            kwargs["before_id"] = normalized_before
        if normalized_after is not None:
            kwargs["after_id"] = normalized_after
        if known_count is not None:
            normalized_count = _normalize_snapshot_id(known_count)
            if normalized_count is None or normalized_count > MAX_VIOLATION_OFFSET:
                raise ValueError("已知总量必须为浏览器可精确表示的非负整数")
            kwargs["known_count"] = normalized_count
        if cancel_event is not None:
            kwargs["cancel_event"] = cancel_event
        if callable(page_lister):
            page_data = await page_lister(**kwargs)
            if not isinstance(page_data, Mapping) or page_data.get("error"):
                reason = page_data.get("error") if isinstance(page_data, Mapping) else "invalid_response"
                raise RuntimeError(f"读取违规分页失败（{reason}）。")
            fetched_raw = page_data.get("rows")
            if not isinstance(fetched_raw, (list, tuple)):
                raise ValueError("分页存储接口返回的 rows 不是列表")
            fetched = list(fetched_raw)
            effective_snapshot = _normalize_snapshot_id(page_data.get("snapshot_id"))
            if effective_snapshot is None:
                raise ValueError("分页存储接口未返回有效快照编号")
            if isinstance(page_data.get("has_older"), bool):
                page_has_older = page_data["has_older"]
            if isinstance(page_data.get("has_newer"), bool):
                page_has_newer = page_data["has_newer"]
        else:
            # 旧存储适配器不一定理解新快照和游标参数，保持兼容但不声称其支持快照。
            kwargs["limit"] = page_limit + 1
            kwargs.pop("snapshot_id", None)
            kwargs.pop("before_id", None)
            kwargs.pop("after_id", None)
            kwargs.pop("known_count", None)
            kwargs.pop("cancel_event", None)
            fetched = list(await lister(**kwargs))
            snapshot_getter = getattr(store, "current_violation_snapshot", None)
            if normalized_snapshot is not None:
                effective_snapshot = normalized_snapshot
            elif callable(snapshot_getter):
                snap_kwargs = {"cancel_event": cancel_event} if cancel_event is not None else {}
                effective_snapshot = _normalize_snapshot_id(await snapshot_getter(**snap_kwargs))
            else:
                effective_snapshot = None
            page_has_older = len(fetched) > page_limit
            page_has_newer = page_offset > 0 and bool(fetched)
        rows = fetched[:page_limit]
    except (ReadCancelled, ReadBudgetExceeded):
        raise
    except Exception as exc:
        _log.warning("[N-Guard] 构造违规列表失败：%s", type(exc).__name__)
        return {
            "rows": [], "count": None, "count_ready": False,
            "ready": False, "error": type(exc).__name__,
            "filters": {"warnings": warnings}, "groups": [],
        }

    total: int | None = None
    count_ready = False
    count_error = ""
    if include_count and callable(counter):
        try:
            count_kwargs = {
                "group_ref": group, "since": since_ts, "until": until_ts,
                "query": keyword,
            }
            if effective_snapshot is not None:
                count_kwargs["snapshot_id"] = effective_snapshot
            if cancel_event is not None:
                count_kwargs["cancel_event"] = cancel_event
            counted = await counter(**count_kwargs)
            if isinstance(counted, bool) or not isinstance(counted, int) or counted < 0:
                raise ValueError("统计接口未返回有效的非负整数")
            total = counted
            count_ready = True
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception:
            # 统计失败时 count 保持 None，绝不伪装成 0 或本页条数。
            count_error = "统计总数失败，请重试。"
            warnings.append(count_error)

    groups: list[dict[str, Any]] = []
    group_lister = getattr(store, "violation_groups", None)
    if include_groups and callable(group_lister):
        try:
            groups_data = await build_violation_groups(services, cancel_event=cancel_event)
            groups = list(groups_data.get("groups") or [])
        except (ReadCancelled, ReadBudgetExceeded):
            raise
        except Exception:
            groups = []

    return {
        "rows": _violation_rows(rows),
        "count": total,
        "count_ready": count_ready,
        "count_error": count_error,
        "has_more": bool(page_has_older) if page_has_older is not None else (page_offset + len(rows) < total if count_ready else False),
        "has_older": bool(page_has_older) if page_has_older is not None else (page_offset + len(rows) < total if count_ready else False),
        "has_newer": bool(page_has_newer) if page_has_newer is not None else page_offset > 0,
        "offset": page_offset,
        "limit": page_limit,
        "snapshot_id": effective_snapshot,
        "ready": True,
        "paged": True,
        "groups": groups,
        "filters": {
            "group_ref": group, "since": since_ts, "until": until_ts,
            "query": keyword, "warnings": warnings,
        },
    }


def _normalize_violation_filters(
    *, group_ref: Any, since: Any, until: Any, query: Any
) -> tuple[str, float | None, float | None, str, list[str]]:
    """对 Web 输入再次归一，列表、计数和群缓存键必须使用同一口径。"""
    warnings: list[str] = []
    if group_ref is not None and not isinstance(group_ref, str):
        raise ValueError("群标识必须是文本")
    group = str(group_ref or "").strip()
    if len(group) > MAX_VIOLATION_GROUP_CHARS:
        raise ValueError(f"群标识不能超过 {MAX_VIOLATION_GROUP_CHARS} 字")

    since_ts, until_ts = _as_ts(since), _as_ts(until)
    if since not in (None, "") and since_ts is None:
        raise ValueError("起始时间无法识别，请修正后重试")
    if until not in (None, "") and until_ts is None:
        raise ValueError("结束时间无法识别，请修正后重试")
    if since_ts is not None and until_ts is not None and since_ts > until_ts:
        raise ValueError("起始时间不能晚于结束时间")

    if query is not None and not isinstance(query, str):
        raise ValueError("搜索内容必须是文本")
    token = str(query or "").strip()
    if len(token) > MAX_VIOLATION_QUERY_CHARS:
        raise ValueError(f"搜索词不能超过 {MAX_VIOLATION_QUERY_CHARS} 字")
    return group, since_ts, until_ts, token, warnings


async def build_violation_count(
    services: Mapping[str, Any],
    *,
    group_ref: Any = "",
    since: Any = None,
    until: Any = None,
    query: Any = "",
    snapshot_id: Any = None,
    cancel_event: Any = None,
) -> dict[str, Any]:
    """独立计算筛选总量。错误、取消和真正的零条必须由调用层区分。"""
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "status": "error", "count": None, "message": "存储未就绪。"}
    counter = getattr(store, "count_violations_filtered", None)
    if not callable(counter):
        return {"ready": False, "status": "error", "count": None, "message": "当前存储层不支持精确计数。"}

    group, since_ts, until_ts, keyword, warnings = _normalize_violation_filters(
        group_ref=group_ref, since=since, until=until, query=query
    )
    effective_snapshot = _normalize_snapshot_id(snapshot_id)
    if snapshot_id not in (None, "") and effective_snapshot is None:
        return {
            "ready": True, "status": "error", "count": None,
            "message": "分页快照编号无效，请重新读取当前页。",
        }
    kwargs = {
        "group_ref": group, "since": since_ts, "until": until_ts, "query": keyword,
    }
    if effective_snapshot is None:
        snapshot_getter = getattr(store, "current_violation_snapshot", None)
        if callable(snapshot_getter):
            snap_kwargs = {"cancel_event": cancel_event} if cancel_event is not None else {}
            try:
                effective_snapshot = _normalize_snapshot_id(await snapshot_getter(**snap_kwargs))
            except (ReadCancelled, ReadBudgetExceeded):
                raise
            except Exception as exc:
                return {
                    "ready": True, "status": "error", "count": None,
                    "message": f"读取分页快照失败（{type(exc).__name__}）。",
                }
    if effective_snapshot is not None:
        kwargs["snapshot_id"] = effective_snapshot
    if cancel_event is not None:
        kwargs["cancel_event"] = cancel_event
    try:
        total = await counter(**kwargs)
        if isinstance(total, bool) or not isinstance(total, int) or total < 0:
            raise ValueError("统计接口未返回有效的非负整数")
    except (ReadCancelled, ReadBudgetExceeded):
        raise
    except Exception as exc:
        return {
            "ready": True, "status": "error", "count": None,
            "message": f"统计违规记录失败（{type(exc).__name__}）。",
            "filters": {"group_ref": group, "since": since_ts, "until": until_ts,
                        "query": keyword, "warnings": warnings},
        }
    return {
        "ready": True, "status": "ready", "count": total,
        "snapshot_id": effective_snapshot,
        "filters": {"group_ref": group, "since": since_ts, "until": until_ts,
                    "query": keyword, "warnings": warnings},
    }


async def build_violation_groups(
    services: Mapping[str, Any], *, cancel_event: Any = None
) -> dict[str, Any]:
    """单独取得违规群筛选项，避免每次翻页重复全表 GROUP BY。"""
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "groups": []}
    group_lister = getattr(store, "violation_groups", None)
    if not callable(group_lister):
        return {"ready": True, "groups": []}
    try:
        if cancel_event is None:
            raw_groups = await group_lister()
        else:
            raw_groups = await group_lister(cancel_event=cancel_event)
        if not isinstance(raw_groups, (list, tuple)):
            raise ValueError("群清单接口返回了非列表数据")
        labels, names = await group_name_maps(services)
        groups = []
        for item in raw_groups:
            if not isinstance(item, Mapping):
                continue
            ref = str(item.get("group_ref") or "").strip()
            if not ref or len(ref) > MAX_VIOLATION_GROUP_CHARS:
                continue
            try:
                count = max(0, int(item.get("count", 0)))
            except (TypeError, ValueError, OverflowError):
                count = 0
            groups.append({
                "group_ref": ref, "count": count, "last_ts": item.get("last_ts"),
                "label": str(labels.get(ref, "") or ""),
                "name": str(names.get(ref, "") or ""),
            })
        return {"ready": True, "groups": groups}
    except (ReadCancelled, ReadBudgetExceeded):
        raise
    except Exception as exc:
        return {"ready": False, "groups": [], "message": type(exc).__name__}


def _normalize_snapshot_id(value: Any) -> int | None:
    """验证浏览器传来的快照值；None 仅表示尚未建立分页快照。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    token = str(value).strip()
    if not token or not token.isascii() or not token.isdecimal():
        return None
    try:
        result = int(token)
    except (TypeError, ValueError, OverflowError):
        return None
    if result > 9_223_372_036_854_775_807:
        return None
    return result


def _normalize_offset(value: Any) -> tuple[int, str]:
    """Bound page offsets without converting attacker-controlled huge integers."""
    warning = ""
    if isinstance(value, bool):
        return 0, "页码位置无效，已回到第一页。"
    if isinstance(value, int):
        number = value
    elif isinstance(value, str):
        token = value.strip()
        sign = 1
        if token.startswith(("+", "-")):
            sign = -1 if token[0] == "-" else 1
            token = token[1:]
        if not token or not token.isascii() or not token.isdecimal():
            return 0, "页码位置无效，已回到第一页。"
        significant = token.lstrip("0") or "0"
        if len(significant) > 18:
            number = MAX_VIOLATION_OFFSET + 1 if sign > 0 else -1
        else:
            number = sign * int(significant)
    else:
        return 0, "页码位置无效，已回到第一页。"

    if number < 0:
        warning = "页码位置不能为负数，已回到第一页。"
        return 0, warning
    if number > MAX_VIOLATION_OFFSET:
        warning = f"页码位置超出支持范围，已限制在 0 到 {MAX_VIOLATION_OFFSET}。"
        return MAX_VIOLATION_OFFSET, warning
    return number, warning


#: 「类型」列在列表里最多显示多少个字（仅**视图层**的展示预算，不碰库里的 category）。
#: 为什么要有它：``category`` 由规则层拼成 ``命中词表「<表名>」`` /
#: ``图片黑名单「<表名>、<表名>」``，而**表名本身可以很长**
#:（例如「内容黑名单 · 群内拉黑 · 示例群甲（000000）」），
#: ``core/models.py`` 又允许它到 64 字符 —— 一行里塞 64 个字会把
#: 「原文」「说明」两列挤成十几行（2026-10-23 用户报的就是这个）。
_CATEGORY_LABEL_MAX = 12


def category_label(category: Any) -> str:
    """把 ``category`` 压成**适合放进表格单元格**的短标签。

    规则（刻意保守，只做"去掉括号里的明细"这一件事）：

    * 含 ``「`` ⇒ 取 ``「`` **之前**的部分：``命中词表「X」`` → ``命中词表``、
      ``图片黑名单「A、B」`` → ``图片黑名单``；
    * 不含 ``「`` ⇒ **原样返回**（``语义判定`` / ``正则命中`` / ``疑似提示词注入``
      这些本来就短，不许多此一举地改它们）；
    * 结果仍超长（模型给的自由文本 category）⇒ 截到 ``_CATEGORY_LABEL_MAX`` 字 + 省略号。

    ★ 硬约束：**返回值必须是原串的前缀**（截断时允许末尾多一个省略号）。
    理由：面板的关键词搜索匹配完整类别内容（``infra/storage.py``），
    用户在搜索框里看到什么就能搜什么；如果短标签不是原串的一部分，
    照着界面上的字去搜会搜不到 —— 那是**静默的错误**。

    这一层**只影响显示**：库里的 ``category`` 一个字不动，通知文案
    （``{category}``，走 ``core/decision.py``）与搜索口径都不受影响。
    """
    text = str(category or "")
    cut = text.find("「")
    if cut > 0:
        text = text[:cut]
    if len(text) > _CATEGORY_LABEL_MAX:
        #: 截断**保留前缀关系**（用户照着界面上的字去搜照样能搜到）。
        text = text[:_CATEGORY_LABEL_MAX] + "…"
    return text


def _violation_rows(rows: Any) -> list[dict[str, Any]]:
    """违规记录 → 面板行。**列表与降级路径共用**，避免两处字段漂移。"""
    out: list[dict[str, Any]] = []
    for row in rows:
        reason = str(row.get("reason") or "")
        #: 违规原文 —— 库里一直有、SQL 一直取（``_VIOLATION_COLS`` 含 ``text``），
        #: 之前**在构造视图这一层被丢掉**，于是用户只能"按时间自己去原始记录里找"。
        #: 裁剪口径**刻意与 ``reason`` 不同**（``_TEXT_KEEP`` 800 vs ``_REASON_KEEP``
        #: 200）：reason 是摘要，text 是证据本身，见 ``_TEXT_KEEP`` 处的说明。
        text = str(row.get("text") or "")
        category = str(row.get("category") or "")
        out.append(
            {
                # 页面相邻翻页使用稳定记录 ID 游标；无效 ID 不会进入 DOM/API。
                "id": _positive_int_or_none(row.get("id")),
                "ts": row.get("ts"),
                # 群标识**完整给出**（2026-10-05 用户要求）——
                # 面板上的标识是用来**复制**的（配置、排查归属），截断就不可用。
                "group_ref": str(row.get("group_ref") or ""),
                "sender_name": str(row.get("sender_name") or ""),
                "severity": row.get("severity"),
                #: 完整类型 —— 面板上用来做 ``title``（悬浮/展开能看到全名），
                #: 也是「关键词搜索」实际匹配的那个字段，**不许丢**。
                "category": category,
                #: 短类型 —— 只给表格单元格显示用。完整名在 ``category`` 里，
                #: 点行展开时一并显示。见 :func:`category_label` 的约束说明。
                "category_label": category_label(category),
                #:
                #: ⚠️ **字段名刻意叫 ``_label`` 而不是 ``_short``**：项目有一道门禁
                #: （``_raw_archive_2026-10-05/e2e_full_ids.py``）会扫**任何**视图响应里以 ``_short`` 结尾的键 —— 那是
                #: "标识被截断"的历史事故（``group_ref_short`` / ``hash_short``）留下的防线。
                #: 这里缩短的是**展示标签**，不是标识；但门禁按后缀判，不按语义判。
                #: **改回 ``_short`` 会让那道门禁变红**，而且不该为它开豁免
                #: （开一次豁免，下次真的截断标识也能混过去）。
                "reason": reason[:_REASON_KEEP],
                # 前端据此显示"说明被截断了、可展开看全文" —— 不静默截断
                "reason_clipped": len(reason) > _REASON_KEEP,
                "text": text[:_TEXT_KEEP],
                "text_clipped": len(text) > _TEXT_KEEP,
                "rules": str(row.get("rules") or ""),
                "dry_run": bool(row.get("dry_run")),
                #: 原始记录表里的主键 —— 面板展开时用它去 ``raw/detail`` 取
                #: **平台原始 JSON**（里面有图片链接，用户靠它核对/找图）。
                #: ``None`` = 这条没有对应的原始记录（旧记录 / 已被清理 /
                #: 演练记录没有 message_id）⇒ 面板要**如实说明**，不许留白。
                #: 只传 id，**不把 payload 塞进列表** —— 一页 50 条 × 几 KB
                #: 会把列表接口撑肥，而用户只在展开那一条时才需要它。
                "raw_id": row.get("raw_id"),
            }
        )
    return out


def _positive_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError, OverflowError, AttributeError):
        return None
    return number if number > 0 else None


