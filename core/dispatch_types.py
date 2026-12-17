"""分发表决的**类型与归一化** —— 从 :mod:`core.dispatch` 拆出。

为什么要单独一支（两个理由，都不是洁癖）
------------------------------------
1. ``dispatch.py`` 已贴着 360 行预算，而下面这个归一化函数必须写清楚；
2. ``_coerce_decision`` 与两个类型定义放在一起，读者一眼能看出
   "决定长什么样"与"怎么认定一个决定"是同一件事。

⚠️ **为什么需要归一化**（真机踩出来的，代价是"命令与审核全都不工作"）：
插件同时存在**包模块**（``astrbot_plugin_n_guard.core.dispatch``）与
**扁平模块**（``core.dispatch``）两条导入路径时，同一个类会有**两个类对象** ——
features 层构造的决定会被 ``isinstance`` 判为非法，于是**门静默失效**。
真机日志：``分发门 group_configured 返回了无法识别的决定（类型 DispatchDecision），
已跳过``。现象就是"发命令毫无反应、群里也不审核"，而且看起来毫无原因。

所以这里**只看契约字段**（plan 的**值** + reason 是字符串），
并把外来对象**转换**成本模块的实例 —— 下游拿到的类型始终统一。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class DispatchPlan(str, Enum):
    """消息的去向。"""

    IGNORE = "ignore"      # 与本插件无关 → 计数后结束
    COMMAND = "command"    # 群内命令 → 命令通道
    REVIEW = "review"      # 内容审核 → 阶段流水线
    OBSERVE = "observe"    # 只记录不处置（未生效群 / 演练）
    DISABLED = "disabled"  # 插件总开关关闭
    #: 普通成员发了一条他**没有权限**的命令 → **不回复**（按开关可"直接撤回，不给解释"）。
    #:
    #: 为什么要单独一类：用户明确要求"普通成员除了两个例外，其他任何命令都不响应"。
    #: 它**不是** IGNORE（那会连记录都不留），也**不是** REVIEW（那是"按内容判定"，
    #: 会花大模型的钱、还可能把"免审"这类命令词误判成违规）。
    #: 它是一条**确定性策略**：权限不够 ⇒ 不响应（可选撤回）⇒ 留痕。
    UNAUTHORIZED_COMMAND = "unauthorized_command"


@dataclass(frozen=True)
class DispatchDecision:
    """一次分发决策。"""

    plan: DispatchPlan
    reason: str
    handler: str = ""

    @property
    def terminal(self) -> bool:
        """是否不需要进入审核流水线。"""
        #: ``UNAUTHORIZED_COMMAND`` 同样**不进审核流水线**：它是一条确定性策略
        #: （权限不够 ⇒ 不响应 / 可选撤回），与"按内容判定"无关。
        return self.plan in (
            DispatchPlan.IGNORE,
            DispatchPlan.DISABLED,
            DispatchPlan.UNAUTHORIZED_COMMAND,
        )


#: 合法的去向值（**按值比较**，不认类身份 —— 见模块文档）。
#:
#: ⚠️ 这是一张**白名单**：新增 ``DispatchPlan`` 取值时**必须同时加到这里**，
#: 否则该门返回的决定会被 :func:`coerce_decision` 判成"不符合契约"⇒ **整门被跳过**
#: ⇒ 落到默认的 REVIEW。2026-10-11 我就踩了：加了 ``UNAUTHORIZED_COMMAND`` 却忘了登记，
#: 表现是"普通成员发无权限命令"那条策略**完全没生效**，而链条只在日志里留了一句
#: 「分发门 command 返回了无法识别的决定…已跳过」——
#: ★ **是那条"不许静默"的日志把它暴露出来的**（否则会以"策略没生效"的形式悄悄挂着）。
_PLAN_VALUES: dict[str, DispatchPlan] = {
    "ignore": DispatchPlan.IGNORE,
    "command": DispatchPlan.COMMAND,
    "review": DispatchPlan.REVIEW,
    "observe": DispatchPlan.OBSERVE,
    "disabled": DispatchPlan.DISABLED,
    "unauthorized_command": DispatchPlan.UNAUTHORIZED_COMMAND,
}


def coerce_decision(obj: Any) -> DispatchDecision | None:
    """把门返回的决定归一成本模块的 :class:`DispatchDecision`；不符合契约返回 ``None``。

    判据只有两条（都在契约里写着）：``plan`` 是五个去向之一、``reason`` 是字符串。
    刻意**不**检查 ``handler``（它本来就是可选的）。
    """
    plan = getattr(obj, "plan", None)
    # DispatchPlan 继承 str，取值时统一用 str()；外来对象自然也是这个形状。
    target = _PLAN_VALUES.get(str(getattr(plan, "value", plan) or ""))
    if target is None:
        return None
    reason = getattr(obj, "reason", None)
    if not isinstance(reason, str):
        return None
    return DispatchDecision(
        plan=target, reason=reason, handler=str(getattr(obj, "handler", "") or "")
    )


__all__ = ["DispatchDecision", "DispatchPlan", "coerce_decision"]
