"""处置动作的基类与上下文。

动作与规则的职责完全对称：**规则只判定，动作只执行**。
每个动作拿到一份只读的 :class:`ActionContext`，不允许互相调用、不允许改状态。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol, runtime_checkable

from ..models import ActionKind, ActionResult, Decision, MessageEnvelope


@dataclass(frozen=True)
class ActionContext:
    """动作执行所需的全部上下文（只读）。

    ``platform`` / ``notifier`` 刻意声明为 ``Any`` —— 它们在这里只是"端口实现"，
    动作通过 :mod:`core.ports` 定义的契约调用它们，不需要知道具体类型。

    ``action_results`` 保存**已执行完的前序动作结果**。流水线在每一步之前
    用 ``dataclasses.replace`` 派生出新上下文，因此它始终是只读的 ——
    这样通知动作可以如实汇报"撤回成功了没有"，而不用回头去查平台状态。
    """

    envelope: MessageEnvelope
    decision: Decision
    platform: Any = None
    notifier: Any = None
    settings: Any = None
    dry_run: bool = False
    mute_seconds: int = 0
    now: float = 0.0
    action_results: tuple[ActionResult, ...] = field(default_factory=tuple)

    #: 本群此刻生效的策略快照。
    #:
    #: 为什么动作需要它：告警收件人、是否发邮件这类东西现在是**按群配置**的
    #: （每个群一份收件人列表），而 ``settings`` 只有全局值。
    #: 动作不去读 ``settings`` 猜，而是读这份已经解析好的快照 ——
    #: 与阶段层的约定保持一致：**只有策略层知道"按群配置"这件事**。
    policy: Any = None

    #: 连带撤回目标（由采集阶段填充）。
    recall_targets: tuple[Any, ...] = field(default_factory=tuple)

    #: 阶段产出的材料（采集文本 / 图片字节 / 图片披露句…）。
    #:
    #: 为什么动作需要它：**违规邮件的附件**必须来自这里 ——
    #: 图片字节是采集阶段下载进内存的（``materials["image_bytes"]``），
    #: 动作若拿不到它，就只能"再下载一遍"（流量翻倍、且可能已过期）。
    #: 只读快照，动作**不得**就地修改（阶段之间靠 ReviewContext 通信，
    #: 动作越权改材料会让"谁改的"变得查不出来）。
    materials: Mapping[str, Any] = field(default_factory=dict)

    #: 存储端口（``SqliteStore``）—— v0.63.0 新增，由 ``ActStage`` 注入。
    #:
    #: 为什么动作需要它：**撤回要留痕**。撤回成功后必须把
    #: ``raw_messages.recalled_at`` 写上，否则「按正文反查」还会把**已经撤掉的**
    #: 消息当成候选 ⇒ 用户看到"撤了跟没撤一样"（2026-10-13 用户实测报过）。
    #: 这条留痕原先只在两条**人工**路径（群命令 / 操作台按钮）里做，
    #: 自动处置那条路（本目录的动作）压根没有 store 可拿。
    #:
    #: ⚠️ **不要让动作用 ``getattr(ctx, "store", None)`` 去取**：
    #: 它是这里的**真字段**，直接 ``ctx.store`` 访问；为 ``None`` 说明
    #: 装配时漏传，要让它**可见**（记 warning），而不是被默认值悄悄吞掉
    #: —— 那正是本项目记的"``getattr(…, 默认值)`` 是静默失效温床"。
    #: 允许为 ``None``（单测/直连场景），此时动作照常返回结果、**只是不留痕**。
    store: Any = None

    #: 成员举报聚合处理时的全部有效目标消息，供群警告与邮件通知一次性汇总。
    batch_envelopes: tuple[MessageEnvelope, ...] = field(default_factory=tuple)

    @property
    def group_ref(self) -> str:
        return self.envelope.group_ref

    @property
    def sender_ref(self) -> str:
        return self.envelope.sender_ref


@runtime_checkable
class Action(Protocol):
    """处置动作协议。

    实现约定：

    * ``execute`` **不得抛异常**。任何失败都要转成 ``ActionResult.failure(...)``。
      流水线虽然会兜底，但动作自己知道失败原因，能给出更准确的错误码。
    * 演练模式（``dry_run``）下必须**只返回 ``dry_run`` 结果、不产生任何副作用**。
      这个判断放在动作内部，而不是流水线外部 —— 否则很容易漏掉某个动作。
    """

    #: 动作种类，决定它何时被执行。
    kind: ActionKind

    #: 动作名，用于日志与结果展示。
    name: str

    async def execute(self, ctx: ActionContext) -> ActionResult:
        ...
