"""入群申请的**去重键**与**合并选代表** —— 纯逻辑，零依赖。

为什么必须有这个模块（2026-10-20 真机缺陷）
--------------------------------------------
平台返回的 ``join_request_id`` **不是稳定标识**：同一条申请（同群、同成员、
``apply_at`` 完全相同）连续拉 5 次，拿到 **5 个互不相同**的 160 字符值。
我们当初拿它做 ``UNIQUE(group_ref, join_request_id)`` ⇒ 幂等完全失效，
每点一次「从平台刷新」就多插一行（真机现场：9 行里 2 组重复，各 4/5 行）。

真正稳定的是 **申请发生时刻 + 申请人**：
* ``apply_at`` 是"申请发生的时刻"（不是我们拉取的时刻）—— 跨次拉取逐位一致；
* ``member_ref`` 在同一群内稳定。

⚠️ 若把键退化成"只有成员"（``(group_ref, member_ref)``），**同一个人被拒后再申请
会被并进那条 ``declined`` 行 ⇒ 再也批不了**。所以 ``apply_at`` 必须进键。

``apply_at`` 缺失（=0，平台没给时间）时
----------------------------------------
退回 ``member|id:<平台令牌>``：此时**没有稳定键可用**，只能承认"每次拉取可能堆一行"，
由调用方把这类行的条数**如实报出去**（不静默）。实测这批数据都有 ``apply_at``。
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

#: 状态"进展"排序：**值越小越进展**，合并重复行时保留最进展的那条。
#: 终态（已同意 / 已拒绝）必须赢过 pending —— 否则一次刷新会把"已经批过"的申请
#: 变回待处理，用户会**再批一次**（非幂等的外部动作，重复批是事故）。
STATUS_RANK: Mapping[str, int] = {
    "approved": 0,
    "declined": 0,
    "processing": 1,
    "failed": 2,
    "pending": 3,
}


def dedup_key_of(member_ref: Any, apply_at: Any, join_request_id: Any) -> str:
    """算出这条申请的**稳定去重键**；算不出来返回空串（调用方必须**跳过并计数**）。

    格式：``<成员>|<申请时刻>``，时刻固定三位小数（与迁移里的 SQL ``printf('%.3f')``
    逐字一致 —— 两处不一致会让老库回填出来的键与新写入的键对不上，从而继续堆行）。
    """
    member = str(member_ref or "").strip()
    try:
        moment = float(apply_at or 0.0)
    except (TypeError, ValueError):
        moment = 0.0
    if moment > 0:
        return f"{member}|{moment:.3f}"
    token = str(join_request_id or "").strip()
    if not token:
        return ""
    return f"{member}|id:{token}"


def _rank(row: Mapping[str, Any]) -> tuple[int, float, float, int]:
    """排序用：状态优先，其次"决定得最晚"，再次"最近见到"，最后 id 大者优先。"""
    status = str(row.get("status") or "pending")
    return (
        STATUS_RANK.get(status, 3),
        -float(row.get("decided_at") or 0.0),
        -float(row.get("seen_at") or 0.0),
        -int(row.get("id") or 0),
    )


def pick_representative(rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """同一 ``dedup_key`` 的多行里选一条当代表（合并旧数据时用）。

    规则（都来自"非幂等动作不许重复"）：
    1. 终态（approved / declined）优先 —— 已经批过的不能退回待处理；
    2. 其次 processing（说明有人正在处理，别让用户以为没动）；
    3. 其次 failed；最后 pending；
    4. 同状态取 ``decided_at`` 最晚，再取 ``seen_at`` 最晚，最后取 id 最大的。
    """
    items = [dict(row) for row in rows]
    if not items:
        return {}
    return sorted(items, key=_rank)[0]


__all__ = ["STATUS_RANK", "dedup_key_of", "pick_representative"]
