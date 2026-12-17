"""处置动作包。

与规则包对称：新增一种处置动作 = 新建一个文件 + 在
:func:`build_default_actions` 里注册一行，核心代码不改。

动作的执行顺序**不在这里决定**，而是由 :data:`core.decision.ACTION_ORDER`
统一裁定 —— 顺序是策略，不是实现细节。
"""

from __future__ import annotations

from typing import Any

from .base import Action, ActionContext
from .mute import MuteAction
from .notify import NotifyAction
from .recall import RecallAction
from .warn import WarnAction

__all__ = [
    "Action",
    "ActionContext",
    "MuteAction",
    "NotifyAction",
    "RecallAction",
    "WarnAction",
    "build_default_actions",
]


def build_default_actions() -> tuple[Any, ...]:
    """构造内置动作集合（顺序无关，流水线会按 ACTION_ORDER 重排）。"""
    return (RecallAction(), WarnAction(), MuteAction(), NotifyAction())
