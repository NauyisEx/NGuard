"""「免审名单」三条命令 —— 从 :mod:`features.mention_commands` 再拆出。

理由与上一次拆分相同（见那边模块文档）：命令类的说明与示例会随使用反馈继续长，
而 features/ 有 400 行上限。按项目纪律 —— **逻辑膨胀要拆分，不抬预算**。

这里只放"本群免审"这一组（加 / 取消 / 查看）；解析与播报的共用工具仍在
:mod:`features.mention_commands`，由本模块 import 使用（单向依赖，不构成循环）。
"""

from __future__ import annotations

from collections.abc import Iterable

from core.collect_mention import DEFAULT_MAX_MENTION_IDS
from core.commands import CommandContext
from core.log import get_logger
from features.mention_commands import (
    _delta,
    _exempt_report,
    _extract_targets,
    _group,
    _group_policy_enabled,
    _mention_limit,
    _no_target_hint,
    _sender,
    _text,
)

_log = get_logger()

#: 免审命令组共用的"一次 @ 多人"说明 —— 三处文案（help / detail）共用一份，
#: 避免改了一处漏了另一处（用户看到的说明与后端行为不一致）。
_MULTI_HINT = (
    "可以**一次 @ 多个人**（同一行里连着 @ 即可，例：群守卫免审 @张三 @李四 @王五）；"
    "同一条消息最多 " + str(DEFAULT_MAX_MENTION_IDS) + " 个，"
    "要更多可在面板「设置 → 运行参数与安全上限 → 采集上限 → 被 @ 成员数上限」调大（硬顶 100）。"
    "超出上限的人会**明确告知**、不会静默丢掉。"
)

class AddExemptCommand:
    """`群守卫免审 @成员 …` —— 加入本群免审名单。"""

    name = "群守卫免审"
    command_group = "免审名单"
    command_group_order = 40
    command_order = 10
    aliases = ("群守卫开绿灯",)
    admin_only = True
    help = ("用法：群守卫免审 @成员 —— 加入本群免审（只对本群生效）。可一次 @ 多人")
    #: 详细说明（面板「群内命令」页显示）。
    detail = (
        "把某人加进**本群免审**（他的消息不再送审）。\n"
        "只对**本群**生效；同一个真人在另一个群仍会被审。\n"
        + _MULTI_HINT + "\n"
        "⚠️ 成员标识按机器人隔离 —— 换了机器人要重新加。\n"
        "⚠️ 必须 @ 到人，且命令要写在消息最前面。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫免审 @张三",
        "群守卫免审 @张三 @李四 @王五",
    )

    async def run(self, ctx: CommandContext) -> str:
        targets, hint, dropped = _extract_targets(ctx)
        if not targets:
            return _no_target_hint(hint, dropped, _mention_limit(ctx))
        return await _update_exempt(
            ctx, add=targets, remove=(), dropped=dropped, limit=_mention_limit(ctx)
        )


class RemoveExemptCommand:
    """`群守卫取消免审 @成员 …` —— 移出本群免审名单。"""

    name = "群守卫取消免审"
    command_group = "免审名单"
    command_group_order = 40
    command_order = 20
    aliases = ("群守卫关绿灯",)
    admin_only = True
    help = ("用法：群守卫取消免审 @成员 —— 移出本群免审（只对本群生效）。可一次 @ 多人")
    #: 详细说明（面板「群内命令」页显示）。
    detail = (
        "把某人移出**本群免审**，恢复对他的审核。\n"
        "只对本群生效 —— 别的群若也加过，要去那个群再发一次。\n"
        + _MULTI_HINT + "\n"
        "⚠️ 同样需要 @ 到人，且命令写在最前面。\n"
        "不确定他到底在不在名单里，先发「群守卫免审列表」看一眼。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫取消免审 @张三",
        "群守卫取消免审 @张三 @李四",
    )

    async def run(self, ctx: CommandContext) -> str:
        targets, hint, dropped = _extract_targets(ctx)
        if not targets:
            return _no_target_hint(hint, dropped, _mention_limit(ctx))
        return await _update_exempt(
            ctx, add=(), remove=targets, dropped=dropped, limit=_mention_limit(ctx)
        )


class ListExemptCommand:
    """`群守卫免审列表` —— 查看本群免审名单。"""

    name = "群守卫免审列表"
    command_group = "免审名单"
    command_group_order = 40
    command_order = 30
    aliases = ()
    admin_only = True
    help = "用法：群守卫免审列表 —— 查看本群免审名单（只对本群生效）"
    #: 详细说明（面板「群内命令」页显示）。
    detail = (
        "查看**本群免审**名单（谁的消息不会被审核）。\n"
        "只显示本群的 —— 别的群的免审名单在这里看不到，要去那个群发。\n"
        "⚠️ 成员标识按机器人隔离：换了机器人，之前的名单不会跟过来。\n"
        "名单为空说明本群还没加过人，属正常。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫免审列表",
    )

    async def run(self, ctx: CommandContext) -> str:
        service = ctx.services.get("group_policies")
        if service is None:
            return "分群策略服务不可用，请检查插件日志。"
        group_ref = _group(ctx)
        if not group_ref:
            return "无法确定本群标识，读不到本群免审名单。"
        try:
            ids = list(service.overrides(group_ref).get("exempt_users", ()) or ())
        except Exception as exc:
            _log.warning("[N-Guard] 读取本群免审名单失败：%s", type(exc).__name__)
            return "读取本群免审名单失败，请检查插件日志。"
        lines = ["【本群免审名单】"]
        lines.append("\n".join(f"· {i}" for i in ids) if ids else "（本群还没有免审成员）")
        lines.append("")
        lines.append("说明：名单里的成员在本群**不进入审核**；这份名单**只对本群生效**。")
        lines.append("用「群守卫免审 @成员」添加，「群守卫取消免审 @成员」移除。")
        return "\n".join(lines)


async def _update_exempt(
    ctx: CommandContext, *, add: Iterable[str], remove: Iterable[str],
    dropped: int = 0, limit: int = 0,
) -> str:
    """改本群 ``exempt_users``：写入后如实回报。

    ``dropped`` / ``limit`` 来自 :func:`features.mention_commands._extract_targets`：
    "一次 @ 一批人"时超出上限的人**没被处理**，这两个数会把这件事带进播报
    （两条返回路径——"无变化"与"写入成功"——都要带上，漏一条就是一次静默）。
    """
    settings = ctx.settings
    if settings is not None and not _group_policy_enabled(settings):
        # 分群配置关着时免审名单不会生效 —— 现在写入就是"假成功"，故不写。
        return (
            "分群配置已在设置里关闭，本群免审名单不会生效。\n"
            "请先在面板「高级」里开启「分群策略」，再执行本命令。"
        )

    service = ctx.services.get("group_policies")
    if service is None:
        return "分群策略服务不可用，免审名单未改动。"
    group_ref = _group(ctx)
    if not group_ref:
        return "无法确定本群标识，免审名单未改动。"
    try:
        current = list(service.overrides(group_ref).get("exempt_users", ()) or ())
    except Exception as exc:
        _log.warning("[N-Guard] 读取本群免审名单失败：%s", type(exc).__name__)
        return "读取本群免审名单失败，未改动。"

    current, added, already, removed, absent = _delta(current, add=add, remove=remove)
    report = _exempt_report(
        added, already, removed, absent, dropped=dropped, limit=limit
    )
    if not added and not removed:
        return report

    setter = getattr(service, "set_many", None)
    if not callable(setter):
        return "分群策略服务不支持写入，免审名单未改动。"
    try:
        saved, errors = await setter(group_ref, {"exempt_users": ",".join(current)})
    except Exception as exc:
        _log.warning("[N-Guard] 写入本群免审名单失败：%s", type(exc).__name__)
        return "保存失败：写入本群配置时出错，免审名单未改动。"

    reason = errors.get("exempt_users") if isinstance(errors, dict) else None
    if reason:
        return f"保存失败：{reason}（免审名单未改动）"
    if not saved:
        return "保存未生效，免审名单未改动。"
    _log.info("[N-Guard] 本群免审名单更新：新增 %d，移除 %d", len(added), len(removed))
    return _exempt_report(
        added, already, removed, absent, dropped=dropped, limit=limit
    )
