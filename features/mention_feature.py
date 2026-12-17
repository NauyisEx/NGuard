""""群内 @ 成员授权"功能的**装配**部分。

命令本体在 :mod:`features.mention_commands` —— 那里是"拿到 @ 的人 → 改名单 →
播报结果"的实现；这里只负责把它们挂到装配上下文上，并声明功能元信息。
（拆分的理由见那边的模块文档。）
"""

from __future__ import annotations

from core.features import FeatureContext, FeatureSpec
from features.mention_commands import (  # noqa: F401  (再导出，既有引用点不用改)
    AddAdminCommand,
    ListAdminCommand,
    RemoveAdminCommand,
)
from features.mention_exempt import (  # noqa: F401  (同上)
    AddExemptCommand,
    ListExemptCommand,
    RemoveExemptCommand,
)

# -- 装配 -------------------------------------------------------------------------


def install(ctx: FeatureContext) -> None:
    ctx.add_command(AddAdminCommand())
    ctx.add_command(RemoveAdminCommand())
    #: ⚠️ 2026-10-11 起**不再注册「群守卫管理员列表 / 免审列表」**（用户要求精简）。
    #: 名单本身仍在面板可见（群成员页 / 免审在操作台可查改），只是不再从群里列。
    ctx.add_command(AddExemptCommand())
    ctx.add_command(RemoveExemptCommand())


MENTION_FEATURE = FeatureSpec(
    name="mention",
    install=install,
    description="群内 @ 成员授权：管理员在群里 @ 人即可开绿灯 / 加管理员",
)


__all__ = [
    "MENTION_FEATURE",
    "AddAdminCommand",
    "AddExemptCommand",
    "ListAdminCommand",
    "ListExemptCommand",
    "RemoveAdminCommand",
    "RemoveExemptCommand",
    "install",
]
