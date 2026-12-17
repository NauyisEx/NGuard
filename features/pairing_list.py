"""`群守卫绑定列表` 命令 —— 查看已绑定 / 待绑定 / 已撤销的记录。

从 ``features/pairing_feature.py`` 拆出：那支已贴着 400 行预算，
而"把记录**渲染成一段人话**"与"识别绑定码、执行绑定"是两件独立的事。

本模块额外负责回答一个用户明确问过的问题
----------------------------------------
> 「我把同一个群绑定了两遍……那配置哪一套生效呢？」

所以列表里必须能一眼看出"同一个群有多条生效绑定"：给每一行标注本群共几条，
并在末尾汇总，写清"撤销其中任意一条不会解除绑定"。**这只是显示** ——
真正的去重约束在存储层（见 :mod:`infra.storage_pairings`）。
"""

from __future__ import annotations

from typing import Any, Mapping

from core.commands import CommandContext


def _full_ref(ref: str) -> str:
    """**完整**给出群标识（不再截断；原名 ``_short_ref`` 已随行为一起改名）。

    2026-10-05 用户要求：「所有带有 QQ 平台 ID 标识的地方都要显示完全，方便我复制」。

    为什么这里也必须给全：管理员发「群守卫绑定列表」就是为了**拿到群标识** ——
    拿去核对"面板里那条绑定是哪个群"、或填进别处。截断成"前 8…后 4"之后
    复制出去是个带省略号的假值，写进任何配置都匹配不上，等于白列。

    ⚠️ 这是**群内回复**（全群可见），与面板不同。这里给全是有意的权衡：
    该命令 ``admin_only``，而群成员本来就在这个群里，
    知道群标识不构成额外风险；反过来"管理员拿不到自己群的标识"是实打实的卡点。
    日志侧仍保持截断 —— 日志会被贴到群外/提给第三方排查，口径不同
    （见 ``core.trace_summary.REF_KEEP``）。
    """
    return str(ref or "")


def render_binding_list(records: list[Mapping[str, Any]]) -> str:
    """把绑定记录渲染成群里可读的文本。**没有记录时也给指引。**"""
    if not records:
        return "还没有任何绑定记录。\n用「群守卫新建绑定 <备注> [群号]」（私聊）生成绑定码。"

    bound = [r for r in records if r.get("status") == "bound"]
    pending = [r for r in records if r.get("status") == "pending"]
    #: group_ref → 生效中的绑定条数。同一个群绑了两遍会 > 1。
    counts: dict[str, int] = {}
    for row in bound:
        ref = str(row.get("group_ref") or "")
        if ref:
            counts[ref] = counts.get(ref, 0) + 1

    lines = ["【群绑定】"]
    if bound:
        lines.append(f"已绑定 {len(bound)} 个群：")
        for row in bound[:20]:
            ref = str(row.get("group_ref") or "")
            no = row.get("declared_no") or "—"
            mark = (
                f"　⚠️ 本群共 {counts[ref]} 条绑定"
                if counts.get(ref, 0) > 1
                else ""
            )
            lines.append(f"· {row.get('label')}　自填群号 {no}　{_full_ref(ref)}{mark}")

        dup = {ref: n for ref, n in counts.items() if n > 1}
        if dup:
            # 用户就是在这个场景下提问的：必须把"哪一套生效"讲明白。
            lines.append("")
            lines.append(f"⚠️ {len(dup)} 个群绑了不止一遍（同一个群只该有一条生效绑定）：")
            for ref, n in list(dup.items())[:10]:
                names = "、".join(
                    str(r.get("label") or "未命名")
                    for r in bound
                    if str(r.get("group_ref") or "") == ref
                )
                lines.append(f"· {_full_ref(ref)} 共 {n} 条：{names}")
            lines.append("配置按群保存，改哪一条都是改同一份；撤销其中任意一条不会解除绑定。")
    else:
        lines.append("已绑定：无")

    lines.append(f"待绑定（未使用）：{len(pending)} 条")
    if len(records) > len(bound) + len(pending):
        lines.append(f"已撤销：{len(records) - len(bound) - len(pending)} 条")
    return "\n".join(lines)


class ListBindingsCommand:
    """`群守卫绑定列表` —— 查看已绑定与待绑定的记录。"""

    name = "群守卫绑定列表"
    aliases = ()
    pattern = None
    admin_only = True
    help = "用法：群守卫绑定列表"
    #: 详细说明（面板「群内命令」页与群守卫帮助都会显示）。
    detail = (
        "列出已绑定的群（备注 / 群标识 / 状态）。与面板「群与绑定」页同源。\n"
        "群标识是**完整值**（不省略），可直接复制去核对或填写。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫绑定列表",
    )

    async def run(self, ctx: CommandContext) -> str:
        service = ctx.services.get("bindings")
        if service is None:
            return "群绑定服务不可用，请检查插件日志。"
        return render_binding_list([dict(r) for r in await service.list_records()])


__all__ = ["ListBindingsCommand", "render_binding_list"]
