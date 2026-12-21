"""本群的大模型审核开关命令。"""

from __future__ import annotations

from core.commands import CommandContext, CommandResult
from infra.groupref import UNBOUND_REASON, binding_state


class _GroupLlmCommand:
    admin_only = True
    aliases = ()
    arg_words = ()
    arg_fields = ()
    arg_no_arguments = True

    def __init__(self, *, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self.name = "群守卫启用大模型" if self.enabled else "群守卫停用大模型"
        self.command_group = "审核开关"
        self.command_group_order = 10
        self.command_order = 10 if self.enabled else 20
        self.help = f"群内发送「{self.name}」"
        self.detail = (
            ("开启" if self.enabled else "关闭")
            + "本群的大模型语义审核，其他本地审核规则继续按原设置工作。"
        )
        self.examples = (self.name,)

    async def run(self, ctx: CommandContext) -> CommandResult:
        group_ref = str(getattr(ctx.envelope, "group_ref", "") or "").strip()
        if not group_ref:
            return CommandResult("这条命令只能在群里使用。", "failed", "missing_group")

        if await binding_state(ctx.services.get("store"), group_ref) is False:
            return CommandResult(UNBOUND_REASON, "failed", "group_unbound")

        if not bool(getattr(ctx.policy, "group_configured", False)):
            return CommandResult(
                "本群还没有完成群守卫配置，请先在控制台配置本群后再切换大模型审核。",
                "failed",
                "group_unconfigured",
            )

        service = ctx.services.get("group_policies")
        if service is None or not callable(getattr(service, "set", None)):
            return CommandResult("分群策略服务不可用，请检查插件日志。", "failed", "service_unavailable")

        before = bool(getattr(ctx.policy, "llm_enabled", True))
        target = self.enabled
        if before == target:
            code = "already_enabled" if target else "already_disabled"
        else:
            try:
                written = await service.set(
                    group_ref, "llm_enabled", "开启" if target else "关闭"
                )
            except Exception as exc:
                return CommandResult(
                    "本群大模型审核开关保存失败，请检查存储状态。",
                    "failed",
                    "write_failed",
                    {"exception": type(exc).__name__},
                )
            if not written:
                return CommandResult("本群大模型审核开关保存失败，请检查存储状态。", "failed", "write_failed")
            if target:
                # 关闭期间只跑过本地规则的内容需要重新交给模型审核。
                from features.cache_feature import drop_dedup_cache

                drop_dedup_cache(ctx.services, group_ref)
            code = "enabled" if target else "disabled"

        rule_flags = getattr(ctx.policy, "rule_flags", {})
        global_llm_enabled = bool(
            rule_flags.get("llm", True) if hasattr(rule_flags, "get") else True
        )
        review = bool(getattr(ctx.policy, "review_enabled", True))
        effective = global_llm_enabled and target and review
        if target and not global_llm_enabled:
            text = "已开启本群的大模型审核，当前全局大模型开关已关闭。"
            code = "enabled_global_off"
        elif target:
            text = "已开启本群的大模型审核。"
        else:
            text = "已停用本群的大模型审核。"
            if review:
                text += "本地词表、规则和图片黑名单继续按原设置工作。"
        if not review:
            text += ("当前不在审核时段内。" if not getattr(ctx.policy, "review_schedule_active", True)
                     else "本群审核总开关已关闭。")

        return CommandResult(
            text,
            "completed",
            code,
            {"before": before, "after": target, "effective_after": effective},
        )


class EnableGroupLlmCommand(_GroupLlmCommand):
    def __init__(self) -> None:
        super().__init__(enabled=True)


class DisableGroupLlmCommand(_GroupLlmCommand):
    def __init__(self) -> None:
        super().__init__(enabled=False)


__all__ = ["DisableGroupLlmCommand", "EnableGroupLlmCommand"]
