"""领域异常。

设计原则：**这些异常只在领域层内部使用，绝不允许穿透到 AstrBot 的事件处理器**。

流水线（`core.pipeline`）会在每个环节把异常收敛成结构化的「跳过 + 计数 + 日志」，
因为一次未捕获的异常会让整个消息处理器挂掉，进而在群里表现为「机器人不理人」。

`ValidationFailed` 是唯一被当作**正常控制流**使用的异常：入站消息校验失败
是预期内的高频事件（而不是故障），流水线会捕获它并返回一个「已拒绝」的结果。
"""

from __future__ import annotations


class GuardError(Exception):
    """本项目所有领域异常的基类。"""


class ConfigError(GuardError):
    """配置非法。仅在装配阶段抛出；运行期读取配置一律走兜底，不抛。"""


class AssemblyConflict(GuardError):
    """装配期冲突：两个功能抢同一个名字。

    这是**编程错误**而不是运行期状况，因此刻意不做兜底 ——
    静默让后注册者覆盖先注册者，会导致"我的功能拿到的到底是谁的服务"
    变成一个查不出来的问题。装配阶段就炸，问题在第一次启动时暴露。
    """


class ValidationFailed(GuardError):
    """入站消息未通过零信任校验。

    Attributes:
        field: 未通过校验的字段名（用于计数与告警分类，**不含字段值**，避免泄漏用户内容）。
        reason: 人类可读的原因，同样不得包含原始内容。
    """

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(f"{field}: {reason}")
        self.field = field
        self.reason = reason


class RuleFailed(GuardError):
    """规则评估失败。由流水线捕获，转成 ``Verdict.UNDECIDED``。"""


class ActionFailed(GuardError):
    """处置动作执行失败。由流水线捕获，转成失败态的 ``ActionResult``。"""
