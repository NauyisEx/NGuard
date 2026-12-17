"""面板**筛选参数**的共享工具 —— 时间解析、整数钳制、取值优先级。

为什么要有这个模块（2026-10-05，第三次重复之后）
------------------------------------------------
「按群 / 时间 / 关键词筛选」这件事在面板上出现了三次（违规记录、原始记录、
以后还会有别的）。每次我都就地写一份 ``_as_ts`` —— 到第三份时停下来想了一下：

**这两处的时间口径本来就该完全一致**（都是"把用户给的时间字符串解析成时间戳"）。
不共用并不会带来"改 A 影响 B"的安全感，只会带来**漂移**：
某天有人把 ``YYYY/MM/DD`` 的写法补进其中一份，另一份就少了这种支持 ——
而用户看到的是"原始记录能筛、违规记录筛不了"，且没人会想到那是两个解析器。
所以抽出来，**一处实现、一处演进**。

三个函数，覆盖面板筛选的全部共性：

* :func:`as_ts` —— 时间归一。认不出来返回 ``None``（不限），**绝不静默变成 0**
  （变成 0 会让"从 1970 年起全给你"，看着像筛选没生效，方向比"给多了"危险）；
* :func:`int_param` —— 整数参数钳制（分页的 limit/offset 必须封顶，
  否则一个 ``limit=999999`` 就能把响应撑爆）；
* :func:`pick` —— ``kwargs`` 与查询串的取值优先级（AstrBot 注入路径参数到 kwargs，
  前端走查询串，两种都得认；只认一个会让另一种调用方式**静默地筛不上**）。
"""

from __future__ import annotations

import time
import math
from typing import Any, Mapping

__all__ = ["as_ts", "filters_of", "int_param", "pick"]

#: 时间字符串的**可识别格式**（按出现概率排）。
#: 加新格式只改这里 —— 违规记录与原始记录会同时支持。
_TS_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%Y/%m/%d",
    "%Y/%m/%d %H:%M",
)

#: 超过它就当**毫秒**时间戳（约 2001 年之后的毫秒值都是这个量级）。
_MILLIS_THRESHOLD = 1e11


def as_ts(value: Any) -> float | None:
    """把筛选时间归一成**秒级时间戳**。认不出来返回 ``None``（= 不限）。

    支持：``None``/空串、秒或毫秒时间戳（数字或纯数字串）、
    ``YYYY-MM-DD[ HH:MM[:SS]]``、``YYYY/MM/DD[ HH:MM]``。

    ⚠️ 认不出来**不报错也不当 0**。当 0 等于"从 1970 年起"，
    用户会看到一堆旧数据却以为筛选没生效；返回 ``None``（不限）至少是
    "给多了但看得见"，且调用方会把这条写进 ``warnings`` 明确告诉他。
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        # NaN / inf 会穿透所有比较，必须显式挡掉
        if number != number or number in (float("inf"), float("-inf")):
            return None
        return number / 1000.0 if number > _MILLIS_THRESHOLD else number
    token = str(value).strip()
    if not token:
        return None
    try:
        number = float(token)
        if not math.isfinite(number):
            return None
        return number / 1000.0 if number > _MILLIS_THRESHOLD else number
    except ValueError:
        pass
    for fmt in _TS_FORMATS:
        try:
            return time.mktime(time.strptime(token, fmt))
        except ValueError:
            continue
    return None


def int_param(value: Any, default: int, *, minimum: int = 0, maximum: int = 10**9) -> int:
    """整数参数 → 钳到 ``[minimum, maximum]``；解析不出来用 ``default``。

    ``maximum`` 是**拒绝服务防线**：面板是网络入口，一个 ``limit=99999999``
    就能让后端拼出巨大响应。不是可选的装饰。
    """
    try:
        if isinstance(value, bool):
            return default
        return max(minimum, min(maximum, int(str(value).strip())))
    except (TypeError, ValueError, AttributeError):
        return default


def pick(params: Mapping[str, Any], name: str, default: Any = "", *, fallback: Any = None) -> Any:
    """从 ``kwargs`` 取，取不到再走查询串。

    ``fallback`` 是"没有框架时的查询串取值函数"（通常是 ``webui_io.query_param``）——
    由调用方传入而不是在这里 import，是为了让本模块**不依赖框架**、可单独测。

    为什么两个来源都认：AstrBot 会把**路径参数**注入 kwargs，
    而本面板前端走的是查询串。只认一个的话，另一种调用方式会**静默地筛不上**
    （返回全部而不是报错）—— 那比报错更难发现。
    """
    value = params.get(name)
    if value in (None, ""):
        value = fallback(name, default) if callable(fallback) else default
    return default if value is None else value


def filters_of(
    params: Mapping[str, Any], *, fallback: Any = None
) -> dict[str, Any]:
    """把四条通用筛选参数一次抽出来：``group_ref / since / until / q``。

    顺带把"时间认不出来"变成 ``warnings`` 里的一句话 ——
    **筛选没生效必须让人知道**，否则他会对着"看起来筛了其实没筛"的结果下判断。
    """
    raw_since = pick(params, "since", "", fallback=fallback)
    raw_until = pick(params, "until", "", fallback=fallback)
    since_ts, until_ts = as_ts(raw_since), as_ts(raw_until)

    warnings: list[str] = []
    if raw_since not in (None, "") and since_ts is None:
        warnings.append(f"起始时间无法识别，已按「不限」处理：{raw_since!r}")
    if raw_until not in (None, "") and until_ts is None:
        warnings.append(f"结束时间无法识别，已按「不限」处理：{raw_until!r}")

    return {
        "group_ref": str(pick(params, "group_ref", "", fallback=fallback) or "").strip(),
        "since": since_ts,
        "until": until_ts,
        "query": str(pick(params, "q", "", fallback=fallback) or "").strip(),
        "warnings": warnings,
    }
