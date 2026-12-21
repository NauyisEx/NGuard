"""群内命令：**禁言 / 解除禁言**。

用户 2026-10-06 的要求：

> 「群守卫禁言功能，发送群守卫禁言，后面跟上要禁言的秒数，然后再后面跟上艾特的人，
>   就会把这个人禁言多久，同时也要附带上解除禁言之类的功能。」

⇒ 参数顺序按用户说的：**命令 → 秒数 → @的人**（@ 写在秒数前后都能认，宽容但不含糊）。
⇒ 另外单给一条 `群守卫解除禁言 @某人`：不必让人记住"填 0"这件事。

### 时长单位是**秒**（刻意的）

操作台那个"禁言"参数用的是**分钟**（那时用户没指定）。这里用户明确说了"秒"，
所以命令层用秒 —— 两处单位不同是**真实存在的差异**，已在各自的说明里写明，
不做"悄悄换算"（那会让人按分钟填却禁了 1/60 的时间）。

### 两条平台边界

* **要求机器人是群管理员**，且**只能操作普通成员**（群主 / 管理员 / 机器人本身禁不了）；
* 平台上限 **30 天**，超过由适配器按上限钳制（``QQOfficialPlatform._mute_cap``）。
"""

from __future__ import annotations

from typing import Any

from core.commands import CommandContext
from core.log import get_logger
from features.moderation_common import (
    MUTE_CODE_HINT,
    failure_text,
    group_of,
    human_seconds,
    parse_seconds,
    port_or_reply,
    targets_or_reply,
    text_of,
)

_log = get_logger()


def _usage_hint() -> str:
    """没找到秒数时的用法说明（含例子与单位提醒）。"""
    return (
        "没找到**禁言秒数**。用法：`群守卫禁言 秒数 @某人`\n"
        "例如：`群守卫禁言 600 @张三`（= 10 分钟）、"
        "`群守卫禁言 3600 @张三`（= 1 小时）、"
        "`群守卫禁言 0 @张三`（= 解除禁言）\n"
        "⚠️ 秒数写在命令后面（@ 之前或之后都可以）；"
        "只想解禁也可以直接用 `群守卫解除禁言 @张三`。"
    )


async def _run_batch(ctx: CommandContext, seconds: int) -> str:
    """对全部被 @ 的成员执行禁言，逐个如实播报。"""
    targets, why = targets_or_reply(ctx)
    if not targets:
        return why

    port, why = port_or_reply(ctx)
    if port is None:
        return why

    group = group_of(ctx)
    ok_count = 0
    bad: list[str] = []
    for member in targets:
        try:
            action = await port.mute(group, member, seconds)
        except Exception as exc:
            _log.warning("[N-Guard] 群禁言：调用失败 %s", type(exc).__name__)
            bad.append(f"· {member[:12]}… —— 调用出错（{type(exc).__name__}）")
            continue
        if bool(getattr(action, "ok", False)):
            ok_count += 1
            continue
        detail, hint = failure_text(action, MUTE_CODE_HINT)
        bad.append(f"· {member[:12]}… —— {detail}" + (f"\n    ↳ {hint}" if hint else ""))

    #: 回执同时给出**人话**与**原始秒数**：用户填的是秒，得能核对上。
    #: （只给人话会在秒数不是整分钟时失去可核对性，例如 45 秒；
    #:   只在两者不同时附加，避免"已禁言 45 秒（45 秒）"这种冗余。）
    human = human_seconds(seconds)
    if seconds == 0:
        verb = "已解除禁言"
    elif human == f"{seconds} 秒":
        verb = f"已禁言 {human}"
    else:
        verb = f"已禁言 {human}（{seconds} 秒）"
    lines: list[str] = []
    if ok_count:
        lines.append(f"✅ {verb}：{ok_count} 人")
    if bad:
        lines.append(f"❌ 没成功：{len(bad)} 人")
        lines.extend(bad)
    return "\n".join(lines) or "没有可执行的成员。"


class MuteMemberCommand:
    """`群守卫禁言 <秒数> @某人…` —— 禁言指定成员。**仅管理员。**"""

    name = "群守卫禁言"
    command_group = "群成员管理"
    command_group_order = 35
    command_order = 20
    aliases = ()
    admin_only = True
    pattern = None
    #: ★ 必须与执行层 ``parse_seconds`` **同源**（2026-10-12）。
    #: 执行层本来就能解析 ``600`` / ``600秒`` / ``600 秒`` / ``600@张三``（紧贴），
    #: 但识别层只认「纯数字 / @提及」⇒ ``群守卫禁言 600@张三`` / ``600秒``
    #: 会被判成"参数不成形" ⇒ **整条不算命令** ⇒ 管理员既无回执也不生效。
    #: 不声明 ``arg_seconds`` 就会再次出现这种"执行层能收、识别层不认"的漂移。
    arg_seconds = True
    help = "用法：群守卫禁言 <秒数> @某人 —— 例如「群守卫禁言 3600 @张三」（0 秒 = 解除禁言）"
    detail = (
        "把被 @ 的人禁言指定**秒数**。\n"
        "  · 写法：`群守卫禁言 秒数 @某人`，可以一次 @ 多个人；\n"
        "  · **秒数在 @ 之前**（写在后面也认，但推荐按这个顺序）；\n"
        "  · 秒数与 @ 之间**可以不留空格**（`群守卫禁言 600@张三` 也认）；\n"
        "  · 秒数填 **0** 等于解除禁言（与「群守卫解除禁言」同效）；\n"
        "  · 常见时长：600 = 10 分钟、3600 = 1 小时、86400 = 1 天；\n"
        "  · 平台上限是 **30 天**，超过按上限执行（会如实告诉你被钳制了）；\n"
        "  · 要求机器人是**群管理员**，且**只能操作普通成员**。\n"
        "\n"
        "⚠️ 注意单位：**这里填秒**（操作台那个「禁言」参数填的是分钟）。\n"
    )
    examples = (
        "群守卫禁言 600 @张三",
        "群守卫禁言 3600 @张三 @李四",
        "群守卫禁言 600@张三",
        "群守卫禁言 0 @张三",
    )

    async def run(self, ctx: CommandContext) -> str:
        try:
            return await self._run(ctx)
        except Exception as exc:
            _log.warning("[N-Guard] 群守卫禁言执行异常：%s", type(exc).__name__)
            return "禁言失败：内部错误，请检查插件日志。"

    async def _run(self, ctx: CommandContext) -> str:
        if not group_of(ctx):
            return "本命令只能在群里使用。"
        # 命令名（含别名）要传进去：用户会把秒数写成「群守卫禁言60」这种一体形态，
        # 不切掉命令名就取不到那个数字。
        seconds = parse_seconds(text_of(ctx), MuteMemberCommand.name,
                                *MuteMemberCommand.aliases)
        if seconds is None:
            return _usage_hint()
        return await _run_batch(ctx, seconds)


class UnmuteMemberCommand:
    """`群守卫解除禁言 @某人…` —— 等价于「群守卫禁言 0」，独立一条更好记。"""

    name = "群守卫解除禁言"
    command_group = "群成员管理"
    command_group_order = 35
    command_order = 30
    aliases = ("群守卫解禁", "群守卫取消禁言")
    admin_only = True
    pattern = None
    #: ★ 与 :class:`MuteMemberCommand` 同理：本命令执行层也是"直接解禁"，
    #: 但用户常把秒数一起打进来（``群守卫解除禁言 600@张三``）——
    #: 识别层必须与执行层同口径，否则这种写法会被判成不是命令（无回执、无动作）。
    arg_seconds = True
    help = "用法：群守卫解除禁言 @某人 —— 解除被 @ 成员的禁言"
    detail = (
        "解除被 @ 成员的禁言。等价于 `群守卫禁言 0 @某人`，但不必记那个 0。\n"
        "  · 可以一次 @ 多个人；\n"
        "  · 秒数与 @ 之间**可以不留空格**（`群守卫解除禁言 @张三` 也认）；\n"
        "  · 要求机器人是**群管理员**。\n"
    )
    examples = (
        "群守卫解除禁言 @张三",
        "群守卫解除禁言 @张三 @李四",
    )

    async def run(self, ctx: CommandContext) -> str:
        try:
            return await self._run(ctx)
        except Exception as exc:
            _log.warning("[N-Guard] 群守卫解除禁言执行异常：%s", type(exc).__name__)
            return "解除禁言失败：内部错误，请检查插件日志。"

    async def _run(self, ctx: CommandContext) -> str:
        if not group_of(ctx):
            return "本命令只能在群里使用。"
        return await _run_batch(ctx, 0)


__all__ = ["MuteMemberCommand", "UnmuteMemberCommand"]
