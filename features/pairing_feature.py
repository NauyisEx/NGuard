"""群绑定功能 —— 用「授权码」把不透明 openid 与人类认得出的群对应起来。

解决的问题
----------
QQ 开放平台只给不透明的 ``group_openid``，而且**机器人没收到消息时拿不到任何群标识**。
管理员想给某个群配策略，却没法告诉插件"我要配的是哪个群"。

流程（四步）
------------
1. 在 N-Guard 控制台「群与绑定」页创建绑定码；
2. 把码复制到**目标群**里发出去（用哪个账号都行）；
3. 机器人认出码 → 记录该群的 `group_ref` → 绑定成功；
4. 之后通知里就能显示「技术交流群」而不是一串 openid。

三条安全设计（为什么这么做）
----------------------------
1. 绑定码在控制台生成，避免在群内创建时把凭据意外发给所有成员。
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


class BindByCodeCommand:
    """裸绑定码 —— 在目标群里直接发码即可绑定。

    **不设 admin_only**：这正是设计意图 —— "用任何一个账号在群里发码"。
    安全性由"码本身是 59 位随机 + 限时 + 一次性"保证，而不是由发送者身份保证。
    """

    name = "群守卫绑定码"
    aliases = ()
    pattern = CODE_PATTERN
    admin_only = False
    catalog_visible = False
    help = "在目标群发送控制台生成的绑定码即可完成绑定。"
    #: 绑定流程说明。这个识别器不属于普通群命令目录。
    detail = (
        "把绑定码**直接发到目标群**就完成绑定 —— 不用加命令名。\n"
        "码由控制台「群与绑定」页生成，限时且只能用一次。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    #: ⚠️ 这里**必须放一条能真的照抄的消息**（裸码本身），不要放"（先做 A 再做 B）"这种说明 ——
    #: 说明已经在 ``help`` / ``detail`` 里；``examples`` 的用途是"复制到群里就能用"。
    #: 2026-10-11 契约测试（"每条命令的每个 examples 都必须被识别为它自己"）把
    #: 两条说明性 examples 抓了出来：那种文字**从来就不是命令**，列在面板上只会误导。
    examples = (
        "NG-2ABC-3DEF-4GHJ",
    )

    def is_available(self, envelope: Any, ctx: Any) -> bool:
        """只有控制台生成且仍可用的码才允许绕过内容审核。"""
        extra = getattr(ctx, "extra", None)
        service = extra.get("bindings") if isinstance(extra, Mapping) else None
        checker = getattr(service, "accepts_code", None)
        if not callable(checker):
            return False
        try:
            return bool(checker(getattr(envelope, "text", "")))
        except Exception:
            return False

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
    #: 群内只接收控制台生成的绑定码；它作为绑定流程凭据保留运行，但不展示为普通命令。
    ctx.add_command(BindByCodeCommand())


PAIRING_FEATURE = FeatureSpec(
    name="pairing",
    provide=provide,
    install=install,
    description="群绑定：控制台生成绑定码 → 群内发送 → 自动识别并绑定群身份",
)


__all__ = [
    "BindByCodeCommand",
    "CODE_PATTERN",
    "PAIRING_CONFIG_KEYS",
    "PAIRING_FEATURE",
    "install",
    "provide",
]
