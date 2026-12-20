"""本群的大模型审核开关命令。"""

from __future__ import annotations

from typing import Any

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
            code = "enabled" if target else "disabled"

        rule_flags = getattr(ctx.policy, "rule_flags", {})
        global_llm_enabled = bool(
            rule_flags.get("llm", True) if hasattr(rule_flags, "get") else True
        )
        effective = global_llm_enabled and target
        if target and not effective:
            text = (
                "已开启本群的大模型审核。当前全局大模型总开关仍处于关闭状态，"
                "全局开关开启后本群设置会立即生效。"
            )
            code = "enabled_global_off"
        elif target:
            text = "已开启本群的大模型审核。"
        else:
            text = "已停用本群的大模型审核，本地词表、规则和图片黑名单继续按原设置工作。"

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
