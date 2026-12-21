""""@ 成员"命令的实现 —— 6 条群内命令 + 它们共用的解析与播报。

从 :mod:`features.mention_feature` 拆出（那支已到 461 行，超了 features/ 的
400 行上限）。按项目纪律 —— **逻辑膨胀要拆分，不抬预算**。

为什么这么切：这个模块是**命令的实现**（拿到 @ 的人 → 改名单 → 播报结果），
而 ``mention_feature`` 只剩"装配"（把命令挂上去）。两者职责不同，
且命令类的说明/示例会随使用反馈继续长，拆开后它能独立增长。

``mention_feature`` 再导出这里的所有命令类，既有引用点一行都不用改。
"""

from __future__ import annotations

from typing import Iterable

from core import keys
from core.collect_mention import DEFAULT_MAX_MENTION_IDS
from core.collect_mention_struct import resolve_mentioned_ids_ex
from core.commands import CommandContext
from core.log import get_logger

_log = get_logger()

_NO_MENTION_HINT = (
    "没检测到被 @ 的成员。用法：**先写命令，再 @ 要操作的人**：\n"
    "  群守卫免审 @张三\n"
    "  群守卫免审 @张三 @李四 @王五   ← 一次 @ 多个人也可以\n"
    f"（同一条消息最多采纳 {DEFAULT_MAX_MENTION_IDS} 个被 @ 成员，超出的人不会被处理、"
    "但会明确告诉你还有几个没处理；上限可在面板调整。）\n"
    "命令要写在前面；**开头 @ 一下别人也没关系**（会先去掉那些 @ 再识别命令），"
    "不必 @ 机器人、也不必加 /。"
)
_UNPARSED_MENTION_HINT = (
    "看到了 @ 标记，但没能解析出合法的成员标识（可能是平台不支持的写法）。\n"
    + _NO_MENTION_HINT
)
#: 用户**手打**了一个 `@名字`（不是从 QQ 的 @ 列表里选的）时的提示。
#:
#: ⚠️ 为什么值得单列一条（2026-10-06 用户问「群守卫禁言60@xxx 为什么无效」）
#: ---------------------------------------------------------------------
#: 手打的 `@张三` 在平台眼里就是**普通文字**（不会带上那个人的 openid），
#: 所以机器人**无法知道你说的是谁** —— 它拿不到标识，也无从猜（重名怎么办）。
#: 原先这种情况会落进「没检测到被 @ 的成员」那条通用提示，
#: 而消息里明明写着一个 `@`：用户会以为机器人没看懂他的写法，
#: 于是反复调整命令的写法（而不是去用 QQ 的 @ 功能）。
#: ⇒ 这里**直接点破**："你写的 @ 不算数，请从 @ 列表里选中那个人"。
_TYPED_MENTION_HINT = (
    "⚠️ 你写的 **`@` 是普通文字，不算「提到了谁」** —— 机器人拿不到那个人的标识，"
    "所以不知道该操作谁。\n"
    "请在 QQ 里**先打 `@`、再从弹出的成员列表里选中那个人**"
    "（选中的 @ 会显示成可点的高亮），机器人才能知道是谁。\n"
    "\n"
    "命令的写法本身没问题：`群守卫禁言60@某人` 这种连着写也能识别 —— "
    "只要那个 @ 是真的 @ 到人。"
)
_SELF_ONLY_HINT = "被 @ 的只有发命令的人自己，没有可操作的其它成员。"

def _text(ctx: CommandContext) -> str:
    return str(getattr(ctx.envelope, "text", "") or "")


def _sender(ctx: CommandContext) -> str:
    return str(getattr(ctx.envelope, "sender_ref", "") or "")


def _group(ctx: CommandContext) -> str:
    return str(getattr(ctx.envelope, "group_ref", "") or "")


def _mention_limit(ctx: CommandContext) -> int:
    """单条消息最多采纳几个被 @ 成员（来自配置，取不到用默认 10）。

    为什么要读配置而不是用默认值：默认 10 个对"一次把一批管理员设成免审"
    可能不够；面板「群成员」页可以勾很多，命令这边也该能调大。
    """
    settings = getattr(ctx, "settings", None)
    if settings is None:
        return DEFAULT_MAX_MENTION_IDS
    try:
        return settings.get_int(
            keys.ADV_LIMITS_MAX_MENTION_IDS, DEFAULT_MAX_MENTION_IDS,
            minimum=1,
        )
    except Exception:
        return DEFAULT_MAX_MENTION_IDS


def _extract_targets(ctx: CommandContext) -> tuple[tuple[str, ...], str, int]:
    """取出去重后的目标成员标识 + "为什么没人可操作"的说明 + **被丢掉的人数**。

    Returns:
        ``(目标 id 元组, 说明文本, 未采纳数)``。目标非空时说明文本恒为空串。

    ⚠️ 第三个返回值（未采纳数）是 2026-10-05 补上的，用户这次要的正是
    "一次 @ 多个人"这个场景。原实现把超出上限的人**静默丢掉**：
    管理员 @ 15 个人发免审，只有前 10 个进名单，后 5 个没了，
    而回复说的是"已设为本群免审" —— 看起来成功、实际少做了一部分。
    现在这个数会一路传到播报里，明确告诉用户"还有 N 个没处理、以及为什么"。
    """
    ids, _source, dropped = resolve_mentioned_ids_ex(
        getattr(ctx.envelope, "mentions", ()) or (),
        _text(ctx),
        max_ids=_mention_limit(ctx),
    )
    if not ids:
        # 三种"没有可操作的人"要分开说 —— 它们的**下一步动作完全不同**：
        #   ① 平台给了 `<@…>` 但标识不合法 → 平台写法问题；
        #   ② 正文里有 `@`、但既没有 `<@…>` 也没有结构化提及
        #      → 用户**手打**的 @（拿不到人，要去用 QQ 的 @ 功能）；
        #   ③ 压根没 @ 任何人 → 教写法。
        # 合并成一句"没检测到被 @ 的成员"，用户只能瞎猜是哪一种。
        body = _text(ctx)
        if "<@" in body:
            hint = _UNPARSED_MENTION_HINT
        elif "@" in body and not (getattr(ctx.envelope, "mentions", ()) or ()):
            hint = _TYPED_MENTION_HINT
        else:
            hint = _NO_MENTION_HINT
        return (), hint, dropped

    sender = _sender(ctx)
    targets = tuple(i for i in ids if i != sender)
    if not targets:
        return (), _SELF_ONLY_HINT, dropped
    return targets, "", dropped


def _no_target_hint(hint: str, dropped: int, limit: int) -> str:
    """没有可操作目标时，把"还有几个被 @ 的人没被采纳"一并说清楚。

    为什么连"没目标"这条分支也要带上这个数：``_extract_targets`` 在
    **全部目标都是发命令者自己**、或**标识没过白名单**时也会返回空目标，
    而这两种情况下 ``dropped`` 可能大于 0。只回一句"没检测到被 @ 的成员"，
    用户会以为自己的 @ 根本没被平台发过来 —— 实际是发来了、我们没用上。
    """
    if dropped <= 0:
        return hint
    return (
        f"{hint}\n"
        f"⚠️ 另有 {dropped} 个被 @ 的人**没有被采纳**（单条消息最多采纳 {limit} 个，"
        "或该 @ 的标识不合法）——这些人这次**没有被处理**。"
    )


def _delta(
    current: list[str], *, add: Iterable[str], remove: Iterable[str]
) -> tuple[list[str], list[str], list[str], list[str], list[str]]:
    """在 ``current`` 上原地增删，返回 ``(结果, 新增, 已在, 移除, 本来就没有)``。"""
    added: list[str] = []
    already: list[str] = []
    removed: list[str] = []
    absent: list[str] = []
    for item in add:
        if item in current:
            already.append(item)
        else:
            current.append(item)
            added.append(item)
    for item in remove:
        if item in current:
            current.remove(item)
            removed.append(item)
        else:
            absent.append(item)
    return current, added, already, removed, absent


# -- 管理员（**本群**）--------------------------------------------------------------
#
# ★ v0.67.0（用户 2026-10-20 实测报的缺陷）：QQ 开放平台下发的用户标识
# **跨群一致**，而旧实现只有一个**全局** ``admin_ids`` ⇒ 在 A 群设了管理员，
# 在 B 群也生效。现在这三个命令**只改本群**（``group_admins`` 表）；
# 全局名单保留给面板，语义变成「全局管理员（所有群都认）」，群内**不再往那里写**。
#
# 为什么不用 ``group_policies``（那张表本来就是"每群一份"）：
# 它"有没有一行"就是"这个群归不归机器人管"的判据（``is_configured``），
# 为了加个管理员而写一行，会**顺带把审核打开** —— 硬伤，见 ``infra/storage.py``。


class AddAdminCommand:
    """`群守卫设为管理员 @成员 …` —— 加入**本群**管理员。**仅超级管理员可用。**"""

    name = "群守卫设为管理员"
    command_group = "管理员名单"
    command_group_order = 50
    command_order = 10
    aliases = ()
    admin_only = True
    #: ★ 仅**超级管理员**可用（2026-10-11 用户要求）：
    #: 否则一个管理员可以无限拉管理员、拉人进来内斗，还能凭手速撤掉别人的管理员。
    #: 超级管理员**只能在面板设置**，群内没有任何命令可以提权。
    super_admin_only = True
    help = ("用法：群守卫设为管理员 @成员 —— 加入**本群**管理员（只在本群生效；"
            "需写在最前面）。可一次 @ 多人。"
            "⚠️ 你得先是管理员：平台给了你的群内角色即可；否则先发「群守卫我是谁」自举")
    #: 详细说明（面板「群内命令」页显示）。
    detail = (
        "把某人加进**本群**的管理员名单 —— **只在这个群生效**，别的群不认。\n"
        "为什么按群：QQ 给的用户标识在不同群里是**同一个**，所以一份「全局名单」"
        "会让一个人在 A 群被授权后，在 B 群也拿到权限。\n"
        "什么时候需要它：平台偶尔没下发某人的群内角色时，用它兜底授权一次。\n"
        "正常情况下群主/管理员靠平台给的角色就能用命令，**不需要**加这里。\n"
        "可以**一次 @ 多个人**（同一条消息最多 " + str(DEFAULT_MAX_MENTION_IDS) + " 个；"
        "要更多可在面板「设置 → 运行参数与安全上限 → 采集上限 → 被 @ 成员上限」调大，硬顶 100）。\n"
        "⚠️ 必须 @ 到人（不是手打名字），且命令要写在消息最前面。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫设为管理员 @张三",
        "群守卫设为管理员 @张三 @李四 @王五",
    )

    async def run(self, ctx: CommandContext) -> str:
        targets, hint, dropped = _extract_targets(ctx)
        if not targets:
            return _no_target_hint(hint, dropped, _mention_limit(ctx))
        return await _update_group_admins(
            ctx, add=targets, remove=(), dropped=dropped, limit=_mention_limit(ctx)
        )


class RemoveAdminCommand:
    """`群守卫取消管理员 @成员 …` —— 移出**本群**管理员。"""

    name = "群守卫取消管理员"
    command_group = "管理员名单"
    command_group_order = 50
    command_order = 20
    aliases = ()
    admin_only = True
    #: 同上：撤销管理员同样**只给超级管理员**（不然可以互相撤销、内斗）。
    super_admin_only = True
    help = "用法：群守卫取消管理员 @成员 —— 移出**本群**管理员（只影响本群；可一次 @ 多人）"
    #: 详细说明（面板「群内命令」页显示）。
    detail = (
        "把某人移出**本群**的管理员名单（别的群不受影响）。\n"
        "注意：这不会影响他在 QQ 群里本身的群主/管理员身份 —— 只收回插件这边的权限。\n"
        "⚠️ 如果他同时还在**全局管理员名单**（面板里那份，所有群都认），"
        "本群撤销**不会**收回他在别的群的权限，需要去面板删掉。\n"
        "与添加一样，可以**一次 @ 多个人**（同样受「被 @ 成员数上限」约束）。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫取消管理员 @张三",
        "群守卫取消管理员 @张三 @李四",
    )

    async def run(self, ctx: CommandContext) -> str:
        targets, hint, dropped = _extract_targets(ctx)
        if not targets:
            return _no_target_hint(hint, dropped, _mention_limit(ctx))
        return await _update_group_admins(
            ctx, add=(), remove=targets, dropped=dropped, limit=_mention_limit(ctx)
        )


class ListAdminCommand:
    """`群守卫管理员列表` —— 查看**本群**管理员（并列出全局那份，只读）。"""

    name = "群守卫管理员列表"
    command_group = "管理员名单"
    command_group_order = 50
    command_order = 30
    aliases = ()
    admin_only = True
    help = "用法：群守卫管理员列表 —— 查看**本群**管理员（另附全局名单，只读）"
    #: 详细说明（面板「群内命令」页显示）。
    detail = (
        "查看**本群管理员**名单（只在本群生效的那份）。\n"
        "下面会另附一行**全局管理员**的人数 —— 那份在面板里改，所有群都认。\n"
        "与「群里的管理员」是两件事：这张表只决定「谁能在群里用管理员命令」。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫管理员列表",
    )

    async def run(self, ctx: CommandContext) -> str:
        group_ref = str(getattr(ctx.envelope, "group_ref", "") or "").strip()
        if not group_ref:
            return "这条命令只能在群里用（当前消息没有群标识）。"
        store = ctx.services.get("store")
        if store is None or not getattr(store, "ready", False):
            return "读取失败：持久化存储不可用。"
        try:
            rows = await store.list_group_admins(group_ref)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 读取本群管理员失败：%s", type(exc).__name__)
            return "读取本群管理员失败，请检查插件日志。"

        lines = ["【本群管理员（只在本群生效）】"]
        if rows:
            lines.append("\n".join(f"· {r.get('sender_ref') or ''}" for r in rows))
        else:
            lines.append("（本群还没有单独授权过管理员）")
        globals_n = 0
        settings = ctx.settings
        if settings is not None:
            try:
                globals_n = len(list(settings.get_items(keys.ADMIN_IDS, ())))
            except Exception:
                globals_n = 0
        lines.append("")
        if globals_n:
            lines.append(
                f"另有 **{globals_n} 人**在「全局管理员」名单里（面板设置，**所有群都认**）—— "
                "要收回请到面板删，群内命令改不了它。"
            )
        else:
            lines.append("「全局管理员」名单为空（面板设置，所有群都认）。")
        lines.append("")
        lines.append(
            "说明：群角色由平台在事件体里给出；**若该字段没下发，群主也需在此授权一次**。"
            "用「群守卫设为管理员 @成员」加 /「群守卫取消管理员 @成员」移除（都只影响本群）。"
        )
        return "\n".join(lines)


async def _update_group_admins(
    ctx: CommandContext, *, add: Iterable[str], remove: Iterable[str],
    dropped: int = 0, limit: int = 0,
) -> str:
    """改**本群**的管理员名单；逐项如实回报（写失败 / 未热更新都必须说出来）。"""
    group_ref = str(getattr(ctx.envelope, "group_ref", "") or "").strip()
    if not group_ref:
        return "这条命令只能在群里用（当前消息没有群标识），管理员名单未改动。"
    store = ctx.services.get("store")
    if store is None or not getattr(store, "ready", False):
        return "保存失败：持久化存储不可用，管理员名单未改动。"

    wanted_add = [str(x).strip() for x in add if str(x or "").strip()]
    wanted_remove = [str(x).strip() for x in remove if str(x or "").strip()]
    try:
        existing = {
            str(r.get("sender_ref") or "")
            for r in await store.list_group_admins(group_ref)
        }
    except Exception:  # noqa: BLE001
        existing = set()

    actor = str(getattr(ctx.envelope, "sender_ref", "") or "")
    added: list[str] = []
    already: list[str] = []
    failed: list[str] = []
    for ref in wanted_add:
        ok = await store.add_group_admin(group_ref, ref, added_by=actor)
        if ok:
            added.append(ref)
        elif ref in existing:
            already.append(ref)
        else:
            failed.append(ref)

    removed: list[str] = []
    absent: list[str] = []
    for ref in wanted_remove:
        if await store.remove_group_admin(group_ref, ref):
            removed.append(ref)
        else:
            absent.append(ref)

    report = _group_admin_report(
        added, already, removed, absent, dropped=dropped, limit=limit
    )
    if failed:
        report += (
            "\n⚠️ 这几个人**没写进去**（存储报错），请稍后重试或看插件日志："
            + "、".join(failed)
        )
    if not added and not removed:
        return report

    #: 就地生效：策略层持有"每群管理员"快照，写完必须重载；
    #: 重载失败要**如实说**，否则用户会以为"改了没用"。
    reload_ok = True
    layer = ctx.services.get("group_policies")
    reloader = getattr(layer, "reload", None)
    if callable(reloader):
        try:
            await reloader()
        except Exception as exc:  # noqa: BLE001
            reload_ok = False
            _log.warning("[N-Guard] 管理员名单热更新失败：%s", type(exc).__name__)
    if not reload_ok:
        report += "\n⚠️ 名单已写入数据库，但**热更新失败**：重启机器人后才会生效。"

    #: 全局名单里如果还有被移除的人，必须提醒 —— 否则"撤了却还能用"。
    stale_global: list[str] = []
    settings = ctx.settings
    if settings is not None and removed:
        try:
            global_refs = {str(x).strip() for x in settings.get_items(keys.ADMIN_IDS, ())}
        except Exception:  # noqa: BLE001
            global_refs = set()
        stale_global = [ref for ref in removed if ref in global_refs]
    if stale_global:
        report += (
            "\n⚠️ 其中 " + "、".join(stale_global) + " 还在**全局管理员名单**里"
            "（所有群都认）—— 本群撤销**不会**收回他在别的群的权限，"
            "要彻底收回请到面板「设置 → 生效范围与豁免 → 管理员名单」删掉。"
        )
    _log.info(
        "[N-Guard] 本群管理员更新：群=%s… 新增 %d，移除 %d",
        group_ref[:12],
        len(added),
        len(removed),
    )
    return report


# -- 免审（本群）------------------------------------------------------------------


# -- 共享给 mention_exempt 的解析与播报工具（跨模块引用，故在此声明）----


def _group_policy_enabled(settings) -> bool:
    try:
        return bool(settings.get_bool(keys.GROUP_POLICY_ENABLE, True))
    except Exception:
        # 读配置失败时**不**断言它关了：放行让后续逻辑自我校验（fail-open 于"是否关闭"
        # 这一判断本身是安全的 —— 真正的写入仍由服务可用性把关）。
        return True


# -- 回报文案 ---------------------------------------------------------------------


def _report(
    added: list[str],
    already: list[str],
    removed: list[str],
    absent: list[str],
    *,
    added_text: str,
    removed_text: str,
    already_text: str,
    absent_text: str,
    empty_text: str,
    dropped: int = 0,
    dropped_text: str = "",
    limit: int = 0,
) -> str:
    """统一构造"如实回报"：只列出实际发生的那几类，没发生的绝不编。

    ``dropped`` 是"被 @ 了但因为超过单条上限没处理"的人数。**必须报出来** ——
    不报的话，用户会以为全员都设上了（见 :func:`_extract_targets` 的说明）。

    ``limit`` 只用来把原因讲清楚（"最多采纳 N 个"）。调用方漏传时回退默认值，
    绝不写出"最多采纳 0 个"这种自相矛盾的句子 —— 播报文案错了比不播报更坏。
    """
    lines: list[str] = []
    for ids, text in (
        (added, added_text),
        (removed, removed_text),
        (already, already_text),
        (absent, absent_text),
    ):
        if ids:
            lines.append(f"{text}：" + "、".join(ids))
    if dropped > 0:
        shown_limit = limit if limit > 0 else DEFAULT_MAX_MENTION_IDS
        # 这句话要能让人**知道下一步怎么办**，而不只是"有东西丢了"
        lines.append(
            f"⚠️ 另有 {dropped} 个被 @ 的人**未处理**：单条消息最多采纳 {shown_limit} 个"
            f"（{dropped_text}）。请再发一条命令，或到面板「群成员」页勾选批量设置。"
        )
    return "\n".join(lines) or empty_text


def _group_admin_report(
    added: list[str], already: list[str], removed: list[str], absent: list[str],
    *, dropped: int = 0, limit: int = 0,
) -> str:
    return _report(
        added, already, removed, absent,
        added_text="已设为本群管理员（只对本群生效）",
        removed_text="已移出本群管理员（只对本群生效）",
        already_text="本来就在本群管理员名单里、未重复加入",
        absent_text="本来就不在本群管理员名单里、未移除",
        empty_text="本群管理员名单无变化。",
        dropped=dropped, limit=limit,
        dropped_text="本群管理员名单是按群保存的，一次 @ 太多人也不便维护",
    )


def _exempt_report(
    added: list[str], already: list[str], removed: list[str], absent: list[str],
    *, dropped: int = 0, limit: int = 0,
) -> str:
    return _report(
        added, already, removed, absent,
        added_text="已设为本群免审（只对本群生效）",
        removed_text="已移出本群免审（只对本群生效）",
        already_text="本来就在本群免审名单里、未重复加入",
        absent_text="本来就不在本群免审名单里、未移除",
        empty_text="本群免审名单无变化。",
        dropped=dropped, limit=limit,
        dropped_text="免审名单是按群保存的文本字段，一次加太多人也不便维护",
    )
