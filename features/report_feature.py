"""允许群成员引用消息举报的命令入口。

举报是一个**面向全体成员**的群内命令。是否允许由每个群自己的
``allow_member_report`` 开关决定；实际判定与处置复用既有 LLM 规则、
动作顺序和动作证据。命令只负责参数化与把结构化结果交给审计层。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from core import keys, review_defaults as defaults, stage_budgets
from core.commands import CommandContext, CommandResult
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from core.models import ActionKind
from core.quoted_locator import quoted_locator_texts
from core.validator import Limits
from features.quoted_lookup import LOOKUP_STABILITY_REASON
from features.report_batch import report_batch_limits
from features.report_review import ReportReviewer

_log = get_logger()


class ReportCommand:
    """`群守卫举报` —— 引用一条群消息后提交大模型审核与群策略处置。"""

    name = "群守卫举报"
    command_group = "举报处理"
    command_group_order = 20
    command_order = 10
    aliases = ()
    admin_only = False
    super_admin_only = False
    pattern = None
    arg_words = ()
    arg_fields = ()
    arg_seconds = False
    arg_first_field = False
    arg_no_arguments = True
    help = "用法：先引用一条消息，再发送「群守卫举报」—— 由大模型审核并按本群配置处置"
    detail = (
        "全体群成员均可使用，但群管理员需先在控制台「群与绑定」的本群配置中开启"
        "「允许群成员举报」。\n"
        "先引用要举报的消息，再发送「群守卫举报」。举报会绕过本群自动大模型审核开关，"
        "把被引用消息交给大模型判定；判定违规后按本群勾选的动作处置，并在群内简要反馈是否处置成功。\n"
        "必须引用本机器人已经见过并保存在本机原始记录中的消息；没有引用、引用缺少可定位"
        "标识、记录不存在、消息已撤回或不是群成员消息时，不会猜测目标，也不会执行处置。\n"
        "被举报消息的发送者是管理员或在本群免审名单中时，会明确提示不能举报，不调用大模型"
        "或执行处置；重复内容只处理筛选后的有效消息与发送者。\n"
    )
    examples = (
        "群守卫举报",
    )
    lookup_may_be_unstable = True
    lookup_warning = LOOKUP_STABILITY_REASON

    def __init__(self, *, stages: tuple[Any, ...] = (), rules: Any = None) -> None:
        self._stages = tuple(stages)
        self._rules = rules
        self._recent: dict[tuple[str, str], float] = {}

    def timeout_budget(
        self, *, settings: Any = None, policy: Any = None
    ) -> float:
        """举报命令可能串联图片准备、降级链和多个平台动作。

        外层命令超时必须覆盖内层的真实配置，不能继续使用普通命令的
        双平台往返预算；否则动作已经执行而命令先被掐断，回执会和事实不符。
        """
        if policy is None or not bool(getattr(policy, "allow_member_report", False)):
            return 0.0
        judge = stage_budgets.judge_rule_budget(
            settings,
            floor=8.0,
            candidates=stage_budgets.judge_candidates(policy),
        )
        configured_actions = tuple(getattr(policy, "actions", ()) or ())
        same_limit, multi_limit = report_batch_limits(policy)
        max_targets = max(1, max(same_limit, multi_limit) - 1)
        max_senders = max(1, min(max_targets, multi_limit - 1))
        actions = 0.0
        if ActionKind.RECALL in configured_actions:
            actions += stage_budgets.action_budget(
                settings, ActionKind.RECALL, floor=10.0
            ) * max_targets
        sender_actions = tuple(
            kind for kind in configured_actions if kind is not ActionKind.RECALL
        )
        if sender_actions:
            actions += stage_budgets.accumulated_actions_budget(
                settings, sender_actions, floor=10.0
            ) * max_senders
        limits = Limits.from_settings(settings)
        attachments = max(0, min(50, int(getattr(limits, "max_attachments", 12))))
        hash_count = int(defaults.HASH_IMAGES) if bool(
            getattr(policy, "image_blacklist_enable", True)
        ) else 0
        vision_count = max(0, int(getattr(policy, "vision_image_max", 0) or 0))
        max_images = min(attachments, max(hash_count, vision_count))
        image_timeout = max(1.0, float(getattr(policy, "image_timeout", 10.0) or 10.0))
        image_budget = 10.0 + max_images * (image_timeout + 2.0)
        vision_budget = 5.0 + min(max_images, vision_count) * 4.0
        return round(
            10.0 + image_budget + vision_budget + judge + actions
            + stage_budgets.MARGIN_SECONDS,
            3,
        )

    async def run(self, ctx: CommandContext) -> CommandResult:
        # 关闭状态的提示优先于重复举报冷却，不能在关闭后仍让群成员看到旧缓存结论。
        enabled = bool(getattr(ctx.policy, "allow_member_report", False))
        key = self._report_key(ctx) if enabled else None
        stamp = time.monotonic()
        if key is not None:
            if self._recent.get(key, 0.0) > stamp:
                return CommandResult(
                    "这条消息刚刚已经处理过，请稍后再试。",
                    "skipped",
                    "report_duplicate",
                    {"report_state": "duplicate"},
                )
            if len(self._recent) > 1024:
                self._recent = {
                    item: deadline for item, deadline in self._recent.items()
                    if deadline > stamp
                }
            # 先占位再 await：并发举报同一条消息时，后到的那次不会重复调用模型/动作。
            self._recent[key] = stamp + 30.0
        outcome = None
        try:
            outcome = await ReportReviewer(
                services=ctx.services,
                stages=self._stages,
                rules=self._rules,
            ).run(ctx)
        except asyncio.CancelledError:
            if key is not None:
                self._recent.pop(key, None)
            raise
        except Exception as exc:
            if key is not None:
                self._recent.pop(key, None)
            _log.warning(
                "[N-Guard] 群成员举报处理失败（%s）", type(exc).__name__
            )
            return CommandResult(
                "举报处理失败，未处置。",
                "failed",
                "report_internal_error",
                {"report_state": "internal_error"},
            )
        if key is not None and outcome.state in {
            "undecided", "target_not_found", "target_unavailable",
            "target_not_reportable", "already_recalled", "group_unbound",
            "review_disabled", "target_ambiguous", "lookup_window_exhausted",
            "archive_disabled", "unlocatable_quote", "target_admin",
            "target_exempt_user", "target_protected",
        }:
            self._recent.pop(key, None)
        return CommandResult(
            outcome.text,
            outcome.status,
            outcome.code,
            outcome.audit_details(),
        )

    @staticmethod
    def _report_key(ctx: CommandContext) -> tuple[str, str] | None:
        envelope = ctx.envelope
        quote_ref = str(getattr(envelope, "quoted_message_id", "") or "").strip()
        token = quote_ref
        if not token:
            locators = quoted_locator_texts(envelope)
            if not locators:
                return None
            token = "locators:" + "\x1f".join(locators)
        return (str(getattr(envelope, "group_ref", "") or ""), token)


REPORT_CONFIG_KEYS = (
    keys.ADV_QUOTE_LOOKUP_WINDOW_HOURS,
    keys.ADV_QUOTE_LOOKUP_MAX_MESSAGES,
)


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*REPORT_CONFIG_KEYS)
    # Capture the already assembled stage/rule registries. The command runs
    # inside the pipeline and must not invoke the pipeline recursively.
    ctx.add_command(ReportCommand(stages=tuple(ctx.stages), rules=ctx.rules))


REPORT_FEATURE = FeatureSpec(
    name="member_report",
    install=install,
    description="群成员引用消息举报：强制大模型判定、按分群动作处置并写入使用审计",
)


__all__ = ["REPORT_FEATURE", "ReportCommand"]
