"""群绑定功能 —— 用「授权码」把不透明 openid 与人类认得出的群对应起来。

解决的问题
----------
QQ 开放平台只给不透明的 ``group_openid``，而且**机器人没收到消息时拿不到任何群标识**。
管理员想给某个群配策略，却没法告诉插件"我要配的是哪个群"。

流程（四步）
------------
1. **私聊**机器人：`群守卫新建绑定 技术交流群 123456789`
   → 机器人回一个绑定码，形如 `NG-7K2M-9X4P-Q3RW`；
2. 把码复制到**目标群**里发出去（用哪个账号都行）；
3. 机器人认出码 → 记录该群的 `group_ref` → 绑定成功；
4. 之后通知里就能显示「技术交流群」而不是一串 openid。

三条安全设计（为什么这么做）
----------------------------
1. **建绑定只在私聊允许**。群里返回码会把凭据暴露给所有群成员 ——
   在群里发这个命令会被直接拒绝，并提示改用私聊。
2. **码只存哈希**（``sha256``），明文仅在创建时返回一次。库泄露也无法复用。
3. **裸码不带命令前缀**，所以用**模式匹配**识别，且要求整条消息匹配 ——
   正常聊天不会被误伤。

⚠️ 关于「真实群号」
------------------
它是**用户自填**的，无法验证，可能填错或故意填别人的。因此界面上标注为「自填」，
且**绝不参与任何身份判断** —— 身份一律用平台给的 ``group_ref``。
"""

from __future__ import annotations

import time
from typing import Any, Mapping

from core import keys
from core.commands import CommandContext, is_admin
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from features.pairing_list import ListBindingsCommand
from infra.pairing import (
    CODE_ALPHABET,
    CODE_PREFIX,
    CODE_SEGMENT,
    CODE_SEGMENTS,
    CONSUME_ALREADY_BOUND,
    CONSUME_EXPIRED,
    CONSUME_GROUP_BOUND,
    CONSUME_NOT_FOUND,
    CONSUME_OK,
    CONSUME_RATE_LIMITED,
    CONSUME_REVOKED,
    DEFAULT_TTL_SECONDS,
    GroupBindings,
)

_log = get_logger()

PAIRING_CONFIG_KEYS: tuple[str, ...] = (
    keys.GROUP_BINDING_ENABLE,
    keys.ADV_BINDING_TTL_MINUTES,
    # 只用于**诊断提示**：QQ 开放平台不下发群成员角色，管理员身份只能靠这里显式配置。
    keys.ADMIN_IDS,
)

#: 管理员可见的失败原因（**具体**文案只发给管理员，不构成探测信号）。
_FAILURE_REPLIES: Mapping[str, str] = {
    CONSUME_NOT_FOUND: "绑定码无效（也可能已经过期）。",
    CONSUME_ALREADY_BOUND: "这个绑定码已经被用过了。",
    CONSUME_EXPIRED: "绑定码已过期，请重新生成。",
    CONSUME_REVOKED: "绑定码已被撤销。",
    CONSUME_RATE_LIMITED: "本群短时间内提交了过多无效绑定码，已暂停处理。",
}


def _has_admin_ids(settings: Any) -> bool:
    """是否显式配置过管理员 ID（用于决定要不要附上身份识别提示）。"""
    if settings is None:
        return False
    try:
        return bool(settings.get_items(keys.ADMIN_IDS, ()))
    except Exception:
        return False

#: 裸绑定码的识别模式。
#: **整条消息匹配**（``fullmatch``），因此不会误伤正常聊天。
#: 允许大小写与多余空白 —— 手抄容易出错，归一化在服务层做。
CODE_PATTERN = (
    rf"(?i){CODE_PREFIX}-?"
    + "-?".join([f"[{CODE_ALPHABET}]{{{CODE_SEGMENT}}}" for _ in range(CODE_SEGMENTS)])
)


def _args(ctx: CommandContext, *, drop: int = 1) -> list[str]:
    text = str(getattr(ctx.envelope, "text", "") or "").strip()
    return text.split()[drop:]


def _is_private(ctx: CommandContext) -> bool:
    """是否私聊。群聊的 ``group_ref`` 非空。"""
    return not str(getattr(ctx.envelope, "group_ref", "") or "").strip()


def _format_bound_at(value: Any) -> str:
    """把 ``bound_at`` 时间戳格式化成人类可读的本地时间。

    拿不到合理值时回「未知时间」而不是编一个 —— 编时间等于假信息。
    """
    try:
        ts = float(value or 0)
    except (TypeError, ValueError):
        return "未知时间"
    if ts <= 0:
        return "未知时间"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


# ---------------------------------------------------------------------------
# 命令
# ---------------------------------------------------------------------------


class CreateBindingCommand:
    """`群守卫新建绑定 <备注> [自填群号]` —— 生成绑定码（**仅私聊**）。"""

    name = "群守卫新建绑定"
    #: 参数语法：参数是**群名**（自由文本）。
    #: ⚠️ 自由文本必然能被夹带内容 —— 这两条命令是 admin_only，
    #: 且 CommandGate 会**把非管理员发来的仅管理员命令交回审查**，
    #: 所以对普通成员不构成绕过通道。
    arg_free_text = True
    aliases = ("群守卫绑定",)
    pattern = None
    admin_only = True
    help = "用法（请在**私聊**里发）：群守卫新建绑定 <备注> [自填群号]"
    #: 详细说明（面板「群内命令」页与群守卫帮助都会显示）。
    detail = (
        "在**私聊**里生成一个绑定码；再把码发到目标群，即可把该群接进来。\n"
        "备注是给你自己看的名字（面板上就显示它）；自填群号只是备忘，不作身份依据。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫新建绑定 测试群",
        "群守卫新建绑定 测试群 123456789",
    )

    async def run(self, ctx: CommandContext) -> str:
        if not _is_private(ctx):
            # 群里返回码 = 把凭据广播给所有群成员
            return (
                "⚠️ 为避免绑定码泄露给群成员，请在**私聊**里发这条命令。\n"
                f"{self.help}"
            )

        args = _args(ctx)
        if not args:
            return self.help

        service = ctx.services.get("bindings")
        if service is None:
            return "群绑定服务不可用，请检查插件日志。"

        label = args[0]
        declared_no = args[1] if len(args) > 1 else ""
        code = await service.create(
            label=label,
            declared_no=declared_no,
            created_by=str(getattr(ctx.envelope, "sender_ref", "") or ""),
        )
        if not code:
            return "创建失败（备注不能为空，或存储不可用）。"

        lines = [
            "✅ 绑定码已生成：",
            "",
            f"    {code}",
            "",
            f"备注：{label}",
        ]
        if declared_no:
            lines.append(f"自填群号：{declared_no}（**仅作标识，未经验证**）")
        lines += [
            "",
            "接下来：把上面这串码复制到**目标群**里发出去（用哪个账号都行）。",
            "机器人认出后会自动绑定该群。",
        ]
        return "\n".join(lines)


class BindByCodeCommand:
    """裸绑定码 —— 在目标群里直接发码即可绑定。

    **不设 admin_only**：这正是设计意图 —— "用任何一个账号在群里发码"。
    安全性由"码本身是 59 位随机 + 限时 + 一次性"保证，而不是由发送者身份保证。
    """

    name = "群守卫绑定码"
    aliases = ()
    pattern = CODE_PATTERN
    admin_only = False
    help = "把绑定码直接发到目标群里即可。"
    #: 详细说明（面板「群内命令」页与群守卫帮助都会显示）。
    detail = (
        "把绑定码**直接发到目标群**就完成绑定 —— 不用加命令名。\n"
        "码由「群守卫新建绑定」在私聊里生成，限时且只能用一次。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    #: ⚠️ 这里**必须放一条能真的照抄的消息**（裸码本身），不要放"（先做 A 再做 B）"这种说明 ——
    #: 说明已经在 ``help`` / ``detail`` 里；``examples`` 的用途是"复制到群里就能用"。
    #: 2026-10-11 契约测试（"每条命令的每个 examples 都必须被识别为它自己"）把
    #: 两条说明性 examples 抓了出来：那种文字**从来就不是命令**，列在面板上只会误导。
    examples = (
        "NG-2ABC-3DEF-4GHJ",
    )

    async def run(self, ctx: CommandContext) -> str:
        service = ctx.services.get("bindings")
        if service is None:
            return ""

        group_ref = str(getattr(ctx.envelope, "group_ref", "") or "")
        if not group_ref:
            # 私聊里发裸码没有意义 —— 绑定的是"群"，私聊没有群
            return "请在**目标群**里发送绑定码。"

        text = str(getattr(ctx.envelope, "text", "") or "")
        # 记下"这条码是在哪个机器人实例上发的" —— 同一个群在不同机器人下是
        # **两个不同的 group_ref**（官方：不同 bot 的群 openid 不相同）。
        # 不记的话，面板只能显示一串无从归属的群标识。
        platform_id = str(getattr(ctx.envelope, "platform_id", "") or "")
        result, record = await service.consume(
            text,
            group_ref=group_ref,
            sender_ref=str(getattr(ctx.envelope, "sender_ref", "") or ""),
            platform_id=platform_id,
        )

        if result == CONSUME_OK:
            label = str((record or {}).get("label") or "未命名")
            _log.info(
                "[N-Guard] 群绑定成功：备注=%s 平台群标识=%s…", label, group_ref[:12]
            )
            return f"✅ 本群已绑定：{label}"

        if result == CONSUME_GROUP_BOUND:
            # 码是好的，只是这个群已有一条生效绑定。
            # **必须说清是哪一条挡住了、怎么清理** —— 否则用户只知道"绑不上"，
            # 却不知道去撤哪一条，正是"绑定两遍"这个缺陷的现场。
            existing = dict(record or {})
            label = str(existing.get("label") or "未命名")
            when = _format_bound_at(existing.get("bound_at"))
            _log.info(
                "[N-Guard] 群绑定被拒（该群已有生效绑定）：备注=%s 平台群标识=%s…",
                label,
                group_ref[:12],
            )
            return (
                f"⚠️ 这个群已经绑过了：备注「{label}」，绑于 {when}。\n"
                "一个群只允许一条生效中的绑定。要重新绑定，请先在面板「群与绑定」里"
                "「撤销」原来那条，再重新生成绑定码。"
            )

        # ⚠️ 失败**必须留痕**。这里曾经是静默的：群里发了码却什么都没发生，
        #    日志里也一个字都没有 —— 使用者只能得出"系统没识别"，
        #    而维护者连"消息到底有没有到插件"都无从判断。
        _log.info(
            "[N-Guard] 群绑定码未生效：平台群标识=%s… 发送者=%s… 结果=%s",
            group_ref[:12],
            str(getattr(ctx.envelope, "sender_ref", "") or "")[:12],
            result,
        )

        if is_admin(ctx.envelope, ctx.settings, getattr(ctx, "policy", None)):
            # 只有管理员能看到**具体**原因 —— 他们需要知道自己是不是手抖打错了
            specific = _FAILURE_REPLIES.get(result)
            if specific:
                return specific

        # 其他人（以及无法归类的失败）拿到**同一条**反馈。
        # 它不区分"码不存在 / 过期 / 已用过 / 已撤销"，因此**不构成探测信号**；
        # 但比"什么都不回"强得多：至少能确认"机器人收到了，是码本身的问题"。
        reply = "绑定码无效或已失效，请在面板重新生成后重发。"
        if not _has_admin_ids(ctx.settings):
            reply += (
                "\n（提示：未配置「管理员 ID」，而 QQ 开放平台不下发群成员角色，"
                "因此管理命令无法识别你的身份。）"
            )
        return reply


class RevokeBindingCommand:
    """`群守卫撤销绑定 <备注>` —— 撤销某条绑定。"""

    name = "群守卫撤销绑定"
    #: 参数语法：参数是**群名**（自由文本）。
    #: ⚠️ 自由文本必然能被夹带内容 —— 这两条命令是 admin_only，
    #: 且 CommandGate 会**把非管理员发来的仅管理员命令交回审查**，
    #: 所以对普通成员不构成绕过通道。
    arg_free_text = True
    aliases = ()
    pattern = None
    admin_only = True
    help = "用法：群守卫撤销绑定 <备注>"
    #: 详细说明（面板「群内命令」页与群守卫帮助都会显示）。
    detail = (
        "解除某个群的绑定（按备注）。\n"
        "⚠️ 撤销后该群会变回「未配置」—— 就不再审核它了，但历史记录不会删。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫撤销绑定 测试群",
    )

    async def run(self, ctx: CommandContext) -> str:
        args = _args(ctx)
        if not args:
            return self.help
        service = ctx.services.get("bindings")
        if service is None:
            return "群绑定服务不可用，请检查插件日志。"

        target = args[0]
        records = await service.list_records()
        hit = [r for r in records if str(r.get("label") or "") == target]
        if not hit:
            return f"没有找到备注为「{target}」的绑定。"

        removed = 0
        for row in hit:
            ref = str(row.get("group_ref") or "")
            if ref:
                removed += await service.revoke(group_ref=ref)
        if removed:
            return f"已撤销 {removed} 条绑定（备注「{target}」）。"
        return "撤销失败。"


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------


def provide(ctx: FeatureContext) -> None:
    ctx.provide("bindings", _build_bindings)


def _build_bindings(services: Mapping[str, Any]) -> GroupBindings:
    settings = services.get("settings")
    ttl = DEFAULT_TTL_SECONDS
    if settings is not None:
        ttl = (
            settings.get_int(
                keys.ADV_BINDING_TTL_MINUTES, 30, minimum=1)
            * 60
        )
    return GroupBindings(services.get("store"), ttl_seconds=ttl)


async def _load_on_startup(services: Mapping[str, Any]) -> None:
    """启动时载入 ``group_ref → 备注``，供通知里显示可读群名。"""
    service = services.get("bindings")
    loader = getattr(service, "reload_labels", None)
    if not callable(loader):
        return
    count = await loader()
    if count:
        _log.info("[N-Guard] 已载入 %d 个群绑定备注", count)


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*PAIRING_CONFIG_KEYS)

    settings = ctx.service("settings")
    if settings is not None and not settings.get_bool(keys.GROUP_BINDING_ENABLE, True):
        # 必须走 disable()：只 return 的话装配器仍会把它记进 features，
        # 启动自检就会谎报"群绑定在生效"。
        ctx.disable("按配置关闭")
        _log.info("[N-Guard] 群绑定已按配置关闭")
        return

    if ctx.service("bindings") is None:
        ctx.warn("群绑定服务不可用，群绑定功能已跳过")
        return

    ctx.on_startup("bindings", _load_on_startup)
    #: ★ 只注册**发码**这一条（`BindByCodeCommand`，裸码形态，普通成员在**未绑定群**里可用）。
    #: ⚠️ 2026-10-11 起**不再注册「群守卫新建绑定 / 绑定列表 / 撤销绑定」**（用户要求精简）：
    #: 生成绑定码与撤销绑定都在**面板「群与绑定」页**（那里有「生成绑定码」按钮），
    #: 群内不再提这三条 —— 用户确认过面板入口存在。
    ctx.add_command(BindByCodeCommand())


PAIRING_FEATURE = FeatureSpec(
    name="pairing",
    provide=provide,
    install=install,
    description="群绑定：私聊生成授权码 → 群内发码 → 自动识别并绑定群身份",
)


__all__ = [
    "BindByCodeCommand",
    "CODE_PATTERN",
    "CreateBindingCommand",
    "ListBindingsCommand",
    "PAIRING_CONFIG_KEYS",
    "PAIRING_FEATURE",
    "RevokeBindingCommand",
    "install",
    "provide",
]
