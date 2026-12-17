"""内置命令功能：群内只读状态查询。

只做**一条**命令，目的是把命令通道打通并证明它可用 ——
而不是一口气把旧项目那 9 条命令照搬过来。
后续要加命令，只需在本文件加一个类并 ``ctx.add_command(...)`` 一行。

命令设计约定：

* **私聊一律不响应**（旧项目的既定行为，这里延续）；
* 命令处理**永不抛异常**，参数非法时给用法提示；
* 不在群内泄漏敏感配置（收件人邮箱、SMTP 密钥、授权码一律不展示）。
"""

from __future__ import annotations

from core.commands import CommandContext, is_admin
from core.features import FeatureContext, FeatureSpec
from core.models import ActionKind, Role

_ACTION_LABEL = {
    ActionKind.WARN: "警告",
    ActionKind.RECALL: "撤回",
    ActionKind.MUTE: "禁言",
    ActionKind.NOTIFY: "通知",
}


class StatusCommand:
    """`群守卫状态` —— 查看本群审核状态与处置档位。"""

    name = "群守卫状态"
    aliases = ("群守卫",)
    admin_only = False
    help = "用法：群守卫状态 —— 查看本群审核状态与处置档位"
    #: 详细说明（面板「群内命令」页与群守卫帮助都会显示）。
    detail = (
        "一眼看清本群现在「会不会管、按什么标准管、要不要处置」。\n"
        "没配置的群也会如实显示「尚未配置」—— 所以新建的群第一件事就该发它。\n"
        "它不触发任何处置，随便发。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫状态",
    )

    async def run(self, ctx: CommandContext) -> str:
        policy = ctx.policy

        channels = [
            label
            for label, enabled in (
                ("正则", policy.regex_enabled),
                ("语义", policy.llm_enabled),
            )
            if enabled
        ]

        actions = "、".join(
            _ACTION_LABEL.get(kind, str(kind.value)) for kind in policy.actions
        ) or "无"

        lines = [
            "【N-Guard 状态】",
        ]
        # ★ **先回答"为什么它没在管这里"** —— 未配置的群不审核，
        #   但以前命令能回、却不说原因，用户只会看到"状态是开的，可是没人管我"。
        if not getattr(policy, "group_configured", True):
            lines.append(
                "⚠️ 本群**尚未配置** —— 目前不审核本群消息（命令仍可用）。"
                "请在控制台「群与绑定」里找到本群、点「配置」保存一份即可。"
            )
        lines.extend([
            f"总开关：{'开启' if policy.enabled else '关闭'}"
            + ("（演练模式）" if policy.dry_run else ""),
            f"判定通道：{'、'.join(channels) or '全部关闭'}",
            f"处置阈值：严重度 ≥ {policy.min_severity}",
            f"处置动作：{actions}",
        ])

        if policy.punish_enable:
            lines.append(
                f"递增禁言：第 {policy.punish_threshold} 次起"
                f"（档位 {'/'.join(str(d) for d in policy.punish_durations)} 秒）"
            )
        else:
            lines.append("递增禁言：关闭")

        strikes = ctx.services.get("strike_count")
        if isinstance(strikes, int):
            lines.append(f"本群本周期违规计数：{strikes}")

        return "\n".join(lines)


class WhoAmICommand:
    """`群守卫我是谁` —— 只回调用者**自己**的成员标识与管理员状态。

    为什么必须有这条命令（**解开管理员死锁的关键**）
    ------------------------------------------------
    平台事件体里本来就有群角色（``author.member_role``），但 AstrBot 没把它映射到
    ``event.role``，且**不是每条消息都带上该字段**（见 ``docs/PLATFORM-CAPABILITY.md``）。
    万一这条消息没带上，``is_admin`` 就只剩 ``admin_ids`` 一条路 —— 而那个列表要填的
    openid **用户拿不到**，命令本身又是 ``admin_only``，于是一时谁都授权不了
    （用户原话：「我是群主，结果拒绝我说不是管理员」）。

    破解点在"**用户自己发消息时能拿到自己的 openid**"：由机器人把它回给本人，
    本人再填进管理员名单即可自举。因此本命令 ``admin_only = False``。

    纪律：只回调用者自己的信息（绝不泄漏他人标识）；永不抛异常。
    """

    name = "群守卫我是谁"
    aliases = ("群守卫我的ID", "群守卫我的id")
    admin_only = False
    pattern = None
    help = "用法：群守卫我是谁 —— 查看你自己的成员标识与管理员状态（人人可用）"
    #: 详细说明（面板「群内命令」页与群守卫帮助都会显示）。
    detail = (
        "拿到你自己的**成员标识**（openid）。\n"
        "遇到「我是群主/管理员，命令却说权限不够」时就用它 ——\n"
        "它会如实告诉你：本条消息有没有带上你的群内角色；没带上的话该怎么兜底。\n"
        "人人可用；只显示你自己的信息，不会泄露别人。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫我是谁",
    )

    async def run(self, ctx: CommandContext) -> str:
        envelope = ctx.envelope
        sender_ref = str(getattr(envelope, "sender_ref", "") or "")
        role = getattr(envelope, "role", None)

        lines = ["【你是谁 · 成员标识】", f"你的成员标识：`{sender_ref}`"]

        if is_admin(envelope, ctx.settings, getattr(ctx, "policy", None)):
            if role in (Role.OWNER, Role.ADMIN):
                kind = "群主" if role == Role.OWNER else "群管理员"
                lines.append(f"当前权限：**已是管理员**（平台识别你为{kind}）。")
            else:
                lines.append("当前权限：**已是管理员**（你已在控制台的管理员名单里）。")
        else:
            lines.append(
                "当前权限：**还不是管理员**。本条消息没带上你的群内角色"
                "（平台把角色放在事件体里，可能未下发或机器人没收到带角色的群消息）——"
                "**群主也需手工授权一次**。"
            )

        lines.append("")
        lines.append("怎么用它：")
        lines.append(
            "· 把上面的成员标识填到控制台「设置 → 生效范围与豁免 → 管理员名单」"
            "（一行一个），保存后你就能用全部管理员命令；"
        )
        lines.append("· 也可以把它填到 AstrBot 的 admins_id 里，效果一样。")
        return "\n".join(lines)


def install(ctx: FeatureContext) -> None:
    #: ⚠️ 2026-10-11 起**不再注册 `群守卫状态`**（含别名「群守卫」）——
    #: 用户要求精简群内命令，只留与"查自己是谁"相关的这一条自举入口。
    #: 顺带消掉了一个隐患：那个别名「群守卫」是**所有命令名的公共前缀**，
    #: 在纯前缀匹配下会吞掉一切以「群守卫」开头的文本（v0.59.0 已从匹配层堵住，
    #: 这里从"命令清单"层再消一次）。
    ctx.add_command(WhoAmICommand())


COMMANDS_FEATURE = FeatureSpec(
    name="commands",
    install=install,
    description="群内命令通道（自举用的「我是谁」）",
)
