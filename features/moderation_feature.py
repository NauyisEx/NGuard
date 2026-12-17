"""装配：把「管理动作」三条群内命令挂到注册表。

三条命令（实现分别在 :mod:`features.recall_commands` 与
:mod:`features.mute_commands`）：

* ``群守卫撤回`` —— 引用一条消息即可撤回它；
* ``群守卫禁言 <秒数> @某人`` —— 禁言，秒数 0 = 解禁；
* ``群守卫解除禁言 @某人`` —— 解禁的独立写法（不必记那个 0）。

**为什么单独一个 feature**：它们与其它命令有个本质区别 —— **要调用平台端口**。
单独成组，将来若要按"是否允许群内直接操作平台"做一个总开关，
改动点集中在这一处，而不是散在各命令里。

⚠️ 这三条都要求**管理员**（``admin_only = True``）：
撤回会动别人的消息、禁言直接影响他人，属于"群内公开、影响他人"的操作。
权限判据与其它管理员命令共用 ``core.commands.is_admin``（群主/管理员/配置的管理员名单）。
"""

from __future__ import annotations

from core.features import FeatureContext, FeatureSpec
from features.mute_commands import MuteMemberCommand, UnmuteMemberCommand
from features.recall_commands import RecallQuotedCommand


def install(ctx: FeatureContext) -> None:
    ctx.add_command(RecallQuotedCommand())
    ctx.add_command(MuteMemberCommand())
    ctx.add_command(UnmuteMemberCommand())


MODERATION_FEATURE = FeatureSpec(
    name="moderation",
    install=install,
    description="群内管理动作命令（引用撤回 / 禁言 / 解除禁言，均仅管理员）",
)

__all__ = ["MODERATION_FEATURE"]
