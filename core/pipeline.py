"""审核流水线 —— **薄编排层**。

职责只有一件：把三个组件按顺序接起来。

    Gate（零信任校验） → Dispatch（责任链路由） → StagePipeline（五阶段处理）

它**不做任何业务判断**：不判定、不决策、不处置。
旧项目的主干之所以失控，就是因为主干逐渐长出了业务逻辑。
这里用"薄"来防止那件事复发 —— 如果哪天想往这个文件里加 if，
那说明该加的是一个分发器或一个阶段，而不是一个 if。

三条不可协商的纪律（每条都对应旧项目踩过的坑）：

1. **失败安全降级**：任何环节异常都收敛成结构化结果，绝不上抛。
2. **禁止静默**：所有"跳过 / 未审 / 放过"必须走 :meth:`_note_skip`，带原因。
3. **单一入口**：全插件只有 ``handle`` 一个业务入口。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any, Callable, Mapping, Sequence

from . import keys
from .commands import (
    PERMISSION_DENIED_HINT,
    SUPER_ADMIN_REQUIRED_HINT,
    CommandResult,
    CommandContext,
    CommandRegistry,
    is_admin,
    is_super_admin,
)
from .context import ReviewContext
from .dispatch import DispatchChain, DispatchContext, DispatchPlan
from .errors import ValidationFailed
from .history_sink import remember_message
from .log import get_logger
from .models import PipelineOutcome, RawInbound
from .policy import EffectivePolicy, PolicyResolver
from .raw_sink import (
    remember_raw_message,
    should_archive,
    short_circuit_reason,
    skip_code_of,
)

_log = get_logger()
from . import stage_budgets
from .stages import StagePipeline
from .trace import note_dispatch
#: 日志里标识的截断函数与常量（复用 core.trace_summary 那一套，不新造）
#: ⚠️ 取别名 ``short_ref``：本文件 ``_run_stages`` 里的局部变量 ``short`` 是**阶段名**（字符串），
#: 直接用原名会把"调用函数"写成"拿字符串当函数调"。
from .trace_summary import short as short_ref
from .validator import Limits, validate_inbound

#: 阶段短路日志里 ``消息=`` 的**本文件专用**截断长度。
#:
#: ★ 为什么另起一个（2026-10-17 实测）：这行日志的目的是"让日志能和库里那行对上号"，
#: 而 ``core.trace_summary.REF_KEEP``(=12) **没有区分力** —— 同一张图连发 4 条时，
#: 那 4 条的 ``message_id`` **前 29 个字符完全相同**
#: （共享前缀：``ROBOT1.0_`` + 平台侧 20 个字符，共 29 个），
#: 截 12 个字符**连一条都区分不出来**，
#: 等于印了个四行一模一样的标记。取 ``32`` 是"盖过那 29 字符的公共前缀、又能
#: 在肉眼/日志里保持短"的实测值。
#: ⚠️ 只本文件这一行用它；**不动** ``trace_summary.REF_KEEP`` 本身 ——
#: 那是全仓公用的口径，改它会波及别的日志（群标识的截断等）。
SHORT_CIRCUIT_MID_KEEP = 32


class GuardPipeline:
    """一条消息从入站到处置的完整链路。"""

    def __init__(
        self,
        *,
        settings: Any = None,
        chain: DispatchChain | None = None,
        stages: StagePipeline | None = None,
        policy_resolver: PolicyResolver | None = None,
        commands: CommandRegistry | None = None,
        supported_platforms: Sequence[str] = ("qq_official", "qq_official_webhook"),
        services: Mapping[str, Any] | None = None,
        clock: Any = None,
        on_skip: Callable[[str], None] | None = None,
        command_timeout: float = 5.0,
        limits: Limits | None = None,
    ) -> None:
        self._settings = settings
        self._chain = chain or DispatchChain()
        self._stages = stages or StagePipeline()
        self._resolver = policy_resolver or PolicyResolver()
        self._commands = commands
        self._supported = tuple(supported_platforms or ())
        self._services: dict[str, Any] = dict(services or {})
        self._clock = clock
        self._on_skip = on_skip
        self._command_timeout = max(0.1, float(command_timeout))
        self._limits = limits
        #: 计数回调自身失败的次数（诊断用；静默吞掉会让计数丢失变得不可见）。
        self._skip_failures = 0
        #: 「入站校验未通过」的**可见化**状态（见 :meth:`_note_invalid`）。
        self._invalid_counts: dict[str, int] = {}

    # -- 对外入口 -----------------------------------------------------------

    async def handle(
        self,
        raw: RawInbound | None,
        *,
        selftest: bool = False,
        simulate: bool = False,
        platform: Any = None,
        notifier: Any = None,
    ) -> PipelineOutcome:
        """处理一条入站消息。**永不抛异常。**

        Args:
            raw: 未校验的原始字段。
            selftest: 自检模式 —— 只跑判定与决策，不处置、不落记录。
            simulate: 模拟模式 —— **门照跑**（走真实分发链：范围/豁免/未配置/
                命令/去重都参与），但一切写入与处置都不发生。与 ``selftest``
                的唯一区别是它**不绕过门**（selftest 会被强制成 ``REVIEW``），
                因而能回答"这条消息从某个群进来会被哪道门拦下、放行后又会被
                怎么处置"。二者都不处置、不落记录、不写缓存（见
                :attr:`core.context.ReviewContext.simulate`）。
            platform: 本次事件使用的平台端口。``None`` 时回落到装配期注入的默认端口。
                QQ 开放平台的客户端来自 ``event.bot``，是每次事件才确定的，
                因此必须支持按次注入。
            notifier: 本次事件使用的通知端口（同上）。
        """
        now = self._now()

        # ---- L1 零信任校验 -------------------------------------------------
        try:
            envelope = validate_inbound(
                raw, self._limits or Limits.from_settings(self._settings), now=now
            )
        except ValidationFailed as exc:
            reason = f"invalid:{exc.field}"
            self._note_skip(reason)
            self._note_invalid(reason, detail=str(getattr(exc, "reason", "") or ""))
            return PipelineOutcome(accepted=False, skip_reason=reason)
        except Exception as exc:
            reason = f"invalid:unexpected:{type(exc).__name__}"
            self._note_skip(reason)
            self._note_invalid(reason)
            return PipelineOutcome(accepted=False, skip_reason=reason)

        # 分发和历史使用同一时刻的策略。停审期间的消息可以留痕，但不能进入
        # 之后的审核上下文或连带撤回范围。
        policy = self._resolve_policy(envelope, selftest)
        if policy.review_enabled and not remember_message(self._services, envelope, policy=policy):
            self._note_skip("history_remember_failed")
        #: ⚠️ 名录会**落库**（``group_members``）。自检/模拟是"试算"，
        #: 用它那条探针身份去写名录既是**污染**、又让"不落记录"这句话变成假话
        #: （2026-10-16 核实：原实现**没有**在这一步短路，测试台一直在写名录）。
        #: ⇒ 只在**调用点**短路（不去改 infra/storage*），并留下可见原因。
        if not (selftest or simulate):
            try:
                members = self._services.get("members")
                if members is not None:
                    await members.note_and_flush(envelope)
            except Exception as exc:
                # 名录是**附加价值**，绝不允许它影响消息处理；但必须留痕（禁止静默）。
                _log.warning("[N-Guard] 群成员记账异常（已忽略）：%s", type(exc).__name__)

        # ---- L2 分发 -------------------------------------------------------
        plan, reason, handler, dispatch_notes = await self._dispatch(
            envelope, policy, now, selftest, simulate
        )
        #: 模拟模式要把"分发这一层的结论"如实带出去（面板要显示"从某群进来会走
        #: 哪条路"）。刻意走 diagnostics 这一条**既有出口**，不新增 PipelineOutcome
        #: 字段 —— 那些字段是公共类型，本文件之外还有消费方。
        dispatch_diag: tuple[str, ...] = ()
        if simulate:
            dispatch_diag = (
                f"dispatch:plan:{plan.value}",
                f"dispatch:reason:{reason}",
                f"dispatch:handler:{handler}",
            ) + tuple(dispatch_notes)

        # **非审核路径也要留痕**：被去重/豁免拦下、走命令通道的消息，同样要能被
        # 「群守卫撤回」反查到 —— 那些门省的只是送审/判定，不是记录。
        # 不补这一步，用户看到的就是"机器人明明收到了，引用它却说没有记录"。
        # 具体哪些原因要补、哪些绝不能补（不归我管的群）见 core/raw_sink.py。
        #: ⚠️ 模拟模式**绝不能**补落盘：这是"只跑不执行"的硬约束 —— 补落盘会往
        #: ``raw_messages`` 写一行探针记录（那正是本次要修掉的那类漏写）。
        if plan is not DispatchPlan.REVIEW and not selftest and not simulate:
            #: ★ 2026-10-19（用户实测报的第二个洞）：**分发层的跳过也没留痕**。
            #: 文本复读（``dedup_hit:<指纹>``）走的是**分发门**、不是阶段短路 ——
            #: 上个版本只补了阶段短路那一支，于是"复读消息"依旧：
            #: 原始记录里有行、但既没有 ``skip_reason``（面板只能显示"没存下原因"），
            #: ``judge_calls`` 里也没有那一行。⇒ 把同一套补法搬到**这里**：
            #: 落盘时带上 `skip_reason`，落成功了再写一条"没判"的留痕。
            #: 判据用语**统一**成 `core.raw_sink.skip_code_of()` 折出来的稳定码
            #: （``dedup_hit:9jzmQOhZ`` ⇒ ``dedup_hit``），面板才不用靠猜前缀。
            archived = await remember_raw_message(
                self._services, envelope, self._settings, policy=policy,
                raw_payload=getattr(raw, "raw_data", None), reason=reason,
                skip_reason=skip_code_of(reason),
            )
            if not archived:
                self._note_skip("raw_archive_failed")
            elif should_archive(reason):
                #: ★ 两个条件都要：**该落**（`should_archive`）且**落成了**。
                #: ⚠️ 只看 `archived` 是不够的 —— `remember_raw_message` 对
                #: "这个原因本来就不该留痕"也返回 ``True``（"无事可做"不是失败）。
                #: 只看它，就会给 `group_not_configured` 这种消息留一条
                #: **对不上号的孤儿留痕**（原始记录里根本没有那一行）。
                #: 这个坑是 `tests/test_judge_trace_dispatch.py` 第 4 组抓到的。
                await self._note_short_circuit_judge(
                    envelope, reason=skip_code_of(reason)
                )

        if plan is DispatchPlan.DISABLED or plan is DispatchPlan.IGNORE:
            self._note_skip(reason)
            note_dispatch(envelope, plan, reason, self._settings)
            return PipelineOutcome(
                accepted=True, envelope=envelope, plan=plan.value,
                skip_reason=reason, diagnostics=dispatch_diag,
            )

        if plan is DispatchPlan.COMMAND:
            #: 模拟模式**不许真的跑命令**（那是真实副作用：回复群消息 / 改配置）。
            #: 命令门照跑（它决定"这条是命令"），但执行被拦在这里，并如实说明。
            if simulate:
                return PipelineOutcome(
                    accepted=True, envelope=envelope, plan=plan.value,
                    skip_reason="simulate", diagnostics=dispatch_diag + ("command:skipped:simulate",),
                )
            reply, audit_id = await self._run_command(
                envelope, policy, now, platform=platform, notifier=notifier
            )
            return PipelineOutcome(
                accepted=True,
                envelope=envelope,
                plan=plan.value,
                command_reply=reply,
                command_audit_id=audit_id,
            )

        if plan is DispatchPlan.UNAUTHORIZED_COMMAND:
            #: ★ 普通成员发了他没有权限的命令（用户 2026-10-11 的要求）。
            #: **不回复**（"不响应"）；**直接撤回**，不给解释。
            #:
            #: ⚠️ 这个去向**只在撤回开关开着时**才会被门给出（`core.dispatch.CommandGate`）：
            #: 开关**关**时那条消息走的是**审查通道** —— 用户纠正过这一点：
            #: 「如果没开那个识别到无权限撤回的话，那就应该把消息送去审核才对」。
            #: （我第一版把两种情况都做成"不响应 + 不送审"，等于给一个前缀就绕过审核。）
            #:
            #: 这里仍**再读一次开关**是**纵深防御 + 如实口径**：配置在门与动作之间被改掉时，
            #: 宁可"不撤"（返回 ``disabled``）也不做用户当时没开的事。
            self._note_skip(reason)
            #: 模拟模式**不许真的撤回**（撤回不可逆）——如实记成"模拟未撤回"。
            if simulate:
                return PipelineOutcome(
                    accepted=True, envelope=envelope, plan=plan.value,
                    skip_reason=reason,
                    unauthorized_recall="simulate",
                    diagnostics=dispatch_diag + ("unauthorized_recall:skipped:simulate",),
                )
            command_name = str(handler or "unmatched")
            audit_id = await self._begin_command_audit(envelope, command_name)
            recalled = await self._maybe_recall_unauthorized(
                envelope, platform, now, reason
            )
            await self._finish_command_audit(
                audit_id,
                status="denied",
                result_code="permission_denied",
                details={"recall": recalled},
            )
            return PipelineOutcome(
                accepted=True, envelope=envelope, plan=plan.value,
                skip_reason=reason, unauthorized_recall=recalled,
                command_audit_id=audit_id,
            )

        # ---- L4 处理（阶段流水线）------------------------------------------
        return await self._run_stages(
            envelope,
            policy,
            now,
            plan,
            selftest,
            platform if platform is not None else self._services.get("platform"),
            notifier if notifier is not None else self._services.get("notifier"),
            # 原始 payload 从**未校验的 raw** 上取（envelope 里没有它，也不该有）
            getattr(raw, "raw_data", None),
            simulate=simulate,
            dispatch_notes=dispatch_diag,
        )

    # -- 各层 ---------------------------------------------------------------

    async def _maybe_recall_unauthorized(
        self, envelope: Any, platform: Any, now: float, reason: str
    ) -> str:
        """普通成员发无权限命令时，按开关决定是否**直接撤回**（不给解释）。

        返回**如实口径**（见 ``PipelineOutcome.unauthorized_recall``）：
        ``disabled`` / ``recalled`` / ``recall_failed:<原因>``。

        ★ 用户原话：「识别到普通用户发送无权限群守卫命令时直接撤回，不给解释」，
        并要求做成**可选开关**（默认关，避免升级后突然开始撤消息）。

        ⚠️ 三条纪律：
        * **直接调端口、不走动作层**：那是给"判定违规"用的处置链（要 Decision 快照、
          要通知、要记账），这里**没有任何判定**，硬塞一个 Decision 进去等于**造假**。
        * **撤回失败必须如实记**（平台受理 ≠ 效果发生，本项目栽过）—— 不假装成功。
        * **拿不到消息 ID 就直接说没撤**（不是"撤了但没生效"）。
        """
        if not self._settings.get_bool(keys.RECALL_UNAUTHORIZED_COMMAND, False):
            return "disabled"
        port = platform if platform is not None else self._services.get("platform")
        if port is None:
            return "recall_failed:平台适配不可用"
        message_id = str(getattr(envelope, "message_id", "") or "")
        if not message_id:
            return "recall_failed:消息缺少 ID"
        age = max(0.0, float(now) - float(getattr(envelope, "timestamp", 0.0) or 0.0))
        try:
            result = await port.recall(
                envelope.group_ref, message_id, message_age_seconds=age
            )
        except Exception as exc:
            _log.warning(
                "[N-Guard] 撤回无权限命令失败（%s）：%s", reason, type(exc).__name__
            )
            return f"recall_failed:{type(exc).__name__}"
        ok = bool(getattr(result, "ok", False))
        if not ok:
            _log.info(
                "[N-Guard] 撤回无权限命令被平台拒绝：%s / %s",
                getattr(result, "code", ""), getattr(result, "detail", ""),
            )
            return f"recall_failed:{getattr(result, 'code', '') or 'unknown'}"
        #: 平台**已接受请求**。⚠️ 这只是"平台收了"，不等于"消息一定没了" ——
        #: 口径按本项目纪律写明（``recalled`` 而不是"撤回成功"）。
        return "recalled"

    def _resolve_policy(self, envelope: Any, selftest: bool) -> EffectivePolicy:
        try:
            return self._resolver.resolve(envelope, self._settings)
        except Exception:
            # 策略解析失败时回退到全默认策略（会正常审核），
            # 绝不能回退成"关闭审核" —— 那是给攻击者留后门。
            self._note_skip("policy_resolve_failed")
            return EffectivePolicy()

    async def _dispatch(
        self,
        envelope: Any,
        policy: EffectivePolicy,
        now: float,
        selftest: bool,
        simulate: bool = False,
    ) -> tuple[DispatchPlan, str, str, tuple[str, ...]]:
        """跑分发链，返回 ``(计划, 原因, 处理器, 记账)``。

        ``simulate`` 为真时**照常跑真实链**（只看 ``selftest`` 决定要不要绕门）：
        自检台走的是"绕过范围/豁免门、强制审核"，而模拟要的是**门照跑**，
        否则"从某个群进来会不会被拦下"这个用户最关心的问题就答不了。
        """
        #: ★ 关键：``selftest and not simulate`` —— 模拟模式**不**绕门。
        if selftest and not simulate:
            # 自检台要能测"如果这条消息在群里发出来会怎样"，
            # 因此刻意绕过范围/豁免门，强制走审核通道。
            return DispatchPlan.REVIEW, "selftest", "", ()

        ctx = DispatchContext(
            settings=self._settings,
            policy=policy,
            now=now,
            commands=self._commands,
            supported_platforms=self._supported,
            enabled_platform_ids=self._enabled_platform_ids(),
            extra=self._services,
            simulate=simulate,
        )
        try:
            decision = self._chain.resolve(envelope, ctx)
        except Exception as exc:
            self._note_skip(f"dispatch_failed:{type(exc).__name__}")
            # 分发本身出错时按"要审核"处理：宁可多审，不可漏审。
            return DispatchPlan.REVIEW, "dispatch_failed", "", tuple(ctx.notes)
        #: 门在表态过程中留下的记账（例如模拟时被跳过的实例范围门）—— 原样带出去。
        return decision.plan, decision.reason, decision.handler, tuple(ctx.notes)

    def _enabled_platform_ids(self) -> tuple[str, ...] | None:
        """读取「生效的机器人实例」白名单（``keys.ENABLED_PLATFORM_IDS``）。

        * ``None`` —— 配置里没有这一项（嵌入式 / 单测）：范围门不表态。
        * 元组（可能为空）—— 真的配了；空元组 = 一个都不管（线上默认）。

        读取失败**返回空元组而不是 None**：方向必须是 fail-closed ——
        宁可什么都不管，也绝不因为"读配置出错"就放开去管一个陌生机器人。
        """
        settings = self._settings
        if settings is None:
            return None
        try:
            if not settings.has(keys.ENABLED_PLATFORM_IDS):
                return None
            return tuple(settings.get_items(keys.ENABLED_PLATFORM_IDS, ()))
        except Exception as exc:
            self._note_skip(f"platform_scope_read_failed:{type(exc).__name__}")
            return ()

    def _command_budget(self, command: Any = None, policy: EffectivePolicy | None = None) -> float:
        """命令层兜底超时的**动态**值（每次执行现算）。

        ⚠️ 不能沿用构造期的 ``self._command_timeout``（默认 5 秒）：平台调用
        超时默认 **10 秒**（面板可调），``5 < 10`` ⇒ 命令会在平台返回之前被
        掐断，用户看到"命令执行超时"→ 再发一次，而**那一次其实已经生效了**。

        现算而不是构造期算：``api_timeout_seconds`` 是**面板可调**的，
        构造期读成常量会让"改了配置要重启才生效"（本项目三令五申的坑）。
        """
        budget = stage_budgets.command_budget(
            self._settings, floor=self._command_timeout
        )
        hook = getattr(command, "timeout_budget", None) if command is not None else None
        if callable(hook):
            try:
                budget = max(
                    budget,
                    float(hook(settings=self._settings, policy=policy) or 0.0),
                )
            except Exception as exc:
                self._note_skip(f"command_budget_failed:{type(exc).__name__}")
                _log.warning(
                    "[N-Guard] 命令「%s」预算申报失败（使用默认命令预算）：%s",
                    str(getattr(command, "name", "") or "unknown"),
                    type(exc).__name__,
                )
        return budget

    async def _run_command(
        self,
        envelope: Any,
        policy: EffectivePolicy,
        now: float,
        *,
        platform: Any = None,
        notifier: Any = None,
    ) -> tuple[str, int]:
        registry = self._commands
        command = registry.match(envelope.text) if registry is not None else None
        if command is None:
            return "", 0

        name = str(getattr(command, "name", ""))
        audit_id = await self._begin_command_audit(envelope, name)

        async def done(
            reply: str, *, status: str = "completed", code: str = "returned",
            details: Mapping[str, Any] | None = None,
        ) -> tuple[str, int]:
            await self._finish_command_audit(
                audit_id, status=status, result_code=code, details=details
            )
            return reply, audit_id

        #: ★ 先查**超级管理员**这一档（比 admin_only 更高）。
        #: 有权限的普通管理员走到这里**仍然要给出说明** —— 静默拒绝会让他以为"命令坏了"，
        #: 而这条命令是**故意**不给他用的（避免管理员之间无限拉人 / 互相撤销）。
        if bool(getattr(command, "super_admin_only", False)) and not is_super_admin(
            envelope, self._settings
        ):
            self._note_skip(f"command_super_admin_required:{name}")
            return await done(
                SUPER_ADMIN_REQUIRED_HINT,
                status="denied",
                code="super_admin_required",
            )
        if bool(getattr(command, "admin_only", False)) and not is_admin(
            envelope, self._settings, policy
        ):
            self._note_skip(f"command_permission_denied:{name}")
            # 文案是**单一来源常量**（core/commands.PERMISSION_DENIED_HINT）——
            # 主干不许内联长文案，权限提示只从 core/commands 读取（避免文案漂移）。
            return await done(
                PERMISSION_DENIED_HINT, status="denied", code="permission_denied"
            )

        ctx = CommandContext(
            envelope=envelope,
            policy=policy,
            settings=self._settings,
            now=now,
            services=dict(self._services),
            platform=platform if platform is not None else self._services.get("platform"),
            notifier=notifier if notifier is not None else self._services.get("notifier"),
        )
        try:
            reply = command.run(ctx)
            if asyncio.iscoroutine(reply) or isinstance(reply, asyncio.Future):
                reply = await asyncio.wait_for(
                    reply, timeout=self._command_budget(command, policy)
                )
        except asyncio.TimeoutError:
            self._note_skip(f"command_timeout:{name}")
            return await done(
                "命令执行超时，请稍后重试。", status="timeout", code="command_timeout"
            )
        except Exception as exc:
            self._note_skip(f"command_error:{name}:{type(exc).__name__}")
            return await done(
                "命令执行失败，请稍后重试。",
                status="failed",
                code=f"command_error:{type(exc).__name__}",
            )

        if isinstance(reply, CommandResult):
            command_result = reply
            if not isinstance(command_result.text, str):
                self._note_skip(f"command_nontext_reply:{name}")
                return await done("", status="failed", code="nontext_reply")
            if not command_result.text:
                self._note_skip(f"command_empty_reply:{name}")
                return await done("", status="failed", code="empty_reply")
            final_status = command_result.status
            if not isinstance(final_status, str) or final_status not in {
                "completed", "failed", "denied", "timeout", "skipped", "interrupted"
            }:
                final_status = "failed"
            result_code = (
                command_result.code
                if isinstance(command_result.code, str) and command_result.code
                else "invalid_result_code"
            )
            details = (
                command_result.details
                if isinstance(command_result.details, Mapping)
                else {}
            )
            return await done(
                command_result.text,
                status=final_status,
                code=result_code,
                details=details,
            )
        if not isinstance(reply, str):
            # 命令返回了非字符串 —— 以前这里静默变成空回复，群里"毫无反应"，
            # 事后完全没有线索。必须留痕。
            self._note_skip(f"command_nontext_reply:{name}")
            _log.warning(
                "[N-Guard] 命令「%s」返回了非字符串（%s）—— 群里不会有任何回复。",
                name,
                type(reply).__name__,
            )
            return await done("", status="failed", code="nontext_reply")
        if not reply:
            # 命令**命中并执行了**，却什么都不回。用户看到的就是"机器人没反应"，
            # 而这与"命令没命中"在现象上完全一样 —— 不留痕就永远分不清。
            self._note_skip(f"command_empty_reply:{name}")
            _log.warning(
                "[N-Guard] 命令「%s」执行了但返回空回复 —— 群里不会有任何反应。",
                name,
            )
            return await done("", status="failed", code="empty_reply")
        return await done(reply, code="handler_returned")

    async def _begin_command_audit(self, envelope: Any, action_key: str) -> int:
        store = self._services.get("store")
        method = getattr(store, "begin_admin_audit", None)
        if not callable(method):
            return 0
        role = getattr(envelope, "role", "")
        role = str(getattr(role, "value", role) or "")
        try:
            return int(
                await method(
                    source="group_command",
                    action_key=action_key or "unknown",
                    group_ref=str(getattr(envelope, "group_ref", "") or ""),
                    actor_ref=str(getattr(envelope, "sender_ref", "") or ""),
                    actor_name=str(getattr(envelope, "sender_name", "") or ""),
                    actor_role=role,
                    message_id=str(getattr(envelope, "message_id", "") or ""),
                )
                or 0
            )
        except Exception as exc:
            _log.warning("[N-Guard] 群内命令审计开始失败（%s）", type(exc).__name__)
            return 0

    async def _finish_command_audit(
        self,
        audit_id: int,
        *,
        status: str,
        result_code: str,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        if audit_id <= 0:
            return
        store = self._services.get("store")
        method = getattr(store, "finish_admin_audit", None)
        if not callable(method):
            return
        try:
            await method(
                audit_id,
                status=status,
                result_code=result_code[:120],
                details=details or {},
            )
        except Exception as exc:
            _log.warning("[N-Guard] 群内命令审计结果失败（%s）", type(exc).__name__)

    async def _run_stages(
        self,
        envelope: Any,
        policy: EffectivePolicy,
        now: float,
        plan: DispatchPlan,
        selftest: bool,
        platform: Any = None,
        notifier: Any = None,
        raw_payload: Any = None,
        *,
        simulate: bool = False,
        dispatch_notes: Sequence[str] = (),
    ) -> PipelineOutcome:
        strike_count = await self._strike_count(envelope, policy, now)
        context = ReviewContext(
            envelope=envelope,
            policy=policy,
            settings=self._settings,
            now=now,
            plan=plan.value,
            strike_count=strike_count,
            selftest=selftest,
            simulate=simulate,
            extra=dict(self._services),
            platform=platform,
            notifier=notifier,
            #: 原始 payload **直达**上下文，不经过 envelope —— 见 ReviewContext.raw_payload
            raw_payload=raw_payload,
        )
        #: 分发层的记账（含"模拟时被跳过的门"）**先于**阶段落进诊断，
        #: 这样即便某个阶段中途短路，这段结论也一定在 diagnostics 里。
        for note in dispatch_notes:
            context = context.note(note)
        final = await self._stages.run(context)
        # 阶段短路（例如图片复读命中）也要变成一条可计数的跳过原因 ——
        # 否则"这条压根没判定"会静默消失在统计之外，
        # 而"复读到底省了多少"正是运维要看的数。
        short = str(getattr(final, "short_circuit", "") or "")
        if selftest:
            skip_reason = "selftest"
        elif simulate:
            skip_reason = "simulate"
        else:
            skip_reason = f"short_circuit:{short}" if short else ""
        if short:
            self._note_skip(f"short_circuit:{short}")
            #: ★ **阶段短路也要留痕**（2026-10-17 用户报「图片发第二遍后撤回说没有记录」）。
            #:
            #: 短路发生在 `image_dedup` 这个阶段，而它的落点**早于** `raw_archive` 阶段
            #: ⇒ 被短路的那些图一行都没进 `raw_messages`：群里看得见、机器人也确实收到了，
            #: 但面板「原始记录」里没有、引用它发「群守卫撤回」也只能回"查不到记录"。
            #:
            #: 这里是**统一入口**：让**现在与将来**的每一个阶段短路点都被同一段逻辑覆盖
            #: （`StagePipeline` 只用 `short_circuit=<阶段名>` 这一个出口往下传）。
            #:
            #: ⚠️ 三条纪律，与上面 `plan is not DispatchPlan.REVIEW` 那一支**逐条对齐**：
            #: * **该不该落由 `core/raw_sink.py` 的显式清单说了算** ——
            #:   `short_circuit_reason()` 对**没登记**的短路点返回空串（fail-closed 不落盘），
            #:   同时 e2e 的门禁会把"没登记"判红，逼人显式决定。刻意**不做前缀豁免**：
            #:   那等于让新短路点自动继承"要落盘"，把显式决策这条纪律拆掉。
            #: * **`selftest` / `simulate` 绝不写库** —— 测试页的承诺是"只跑不执行"，
            #:   在这里补落盘等于往 `raw_messages` 写一行探针记录（那正是本次修掉的那类漏写）。
            #: * **落盘失败必须留痕**（`raw_archive_failed`），不许静默吞掉 ——
            #:   否则下一次又是"引用它却说没有记录"，而且查不出来。
            archive_reason = short_circuit_reason(short)
            if archive_reason and not selftest and not simulate:
                #: ★ **留一条能与原始记录对上号的日志**（2026-10-17）：`_note_skip` 只
                #: 是个**内存计数器**（只进「消息去向概览」），**不含群 / 消息 ID** ——
                #: 短路一旦发生，日志里就是**零线索**，用户事后无法定位「到底是哪一条」。
                #: 这里用**本条消息自己的 `message_id`**（与 `raw_messages.message_id`
                #: 列同源），按本文件具名常量 `SHORT_CIRCUIT_MID_KEEP`(=32) 与
                #: **既有**函数 `short()`（本文件别名 `short_ref`）截短 ⇒ 「日志那一行」与「库里那一行」按同一个
                #: 前缀就能对上。
                #: ★ 为什么不是全仓公用的 `core.trace_summary.REF_KEEP`(=12)（2026-10-17 实测）：
                #: 同图连发时那几条 `message_id` 的前 29 字符完全相同，12 个字符**连一条都
                #: 区分不出来**；32 才盖得过那个公共前缀。只本行用，不改公用常量。
                #: ⚠️ **绝不写正文 / 媒体内容 / 附件名 / URL**（本项目踩过：新写的诊断串
                #: 绕过了当时那个日志正文开关，把原文写进了同一条日志行）。
                #: 取不到的字段**整段略去**，不打印 `None` / 空占位。行长克制（热路径）。
                segs = [f"阶段={short}"]
                group_ref = str(getattr(envelope, "group_ref", "") or "").strip()
                if group_ref:
                    segs.append(f"群={short_ref(group_ref)}…")
                message_id = str(getattr(envelope, "message_id", "") or "").strip()
                if message_id:
                    segs.append(f"消息={short_ref(message_id, SHORT_CIRCUIT_MID_KEEP)}…")
                segs.append(f"原因={archive_reason}")
                _log.info("[N-Guard] 阶段短路跳过审核：%s", " ".join(segs))
                if not await remember_raw_message(
                    self._services, envelope, self._settings, policy=policy,
                    raw_payload=raw_payload, reason=archive_reason,
                    skip_reason=archive_reason,
                ):
                    self._note_skip("raw_archive_failed")
                #: ★ E2（2026-10-19）：**短路也要有一条判定留痕**。
                #: 否则「原始记录 → 展开」里那一栏永远是空的，用户看不出
                #: 「没判」与「判了但没记」的区别。写的是**一行 ok=0 的记录**，
                #: reason 用**落盘码本身**（`image_dedup_hit`）—— 分发门那一支
                #: 用的也是同一套码（`dedup_hit` / `command` …），
                #: 界面才不用靠前缀猜"这是哪一种跳过"。
                #: 幂等由 `judge_calls` 的部分唯一索引保证（同消息只有一行）。
                await self._note_short_circuit_judge(
                    envelope, reason=archive_reason
                )
        return PipelineOutcome(
            accepted=True,
            envelope=envelope,
            decision=final.decision,
            results=final.rule_results,
            action_results=final.action_results,
            plan=final.plan,
            skip_reason=skip_reason,
            diagnostics=final.diagnostics,
        )

    async def _strike_count(
        self, envelope: Any, policy: EffectivePolicy, now: float
    ) -> int:
        store = self._services.get("store")
        if store is None:
            return 1
        try:
            prior = await store.count_violations(
                group_ref=envelope.group_ref,
                sender_ref=envelope.sender_ref,
                since=now - policy.punish_window_hours * 3600.0,
            )
            return max(1, int(prior) + 1)
        except Exception as exc:
            # 计数失败不能阻断审核，但必须留痕 ——
            # 否则表现为"禁言莫名其妙不生效"，查不出原因。
            self._note_skip(f"strike_count_failed:{type(exc).__name__}")
            return 1

    # -- 辅助 ---------------------------------------------------------------

    def _now(self) -> float:
        if self._clock is not None:
            try:
                value = self._clock.now()
                if isinstance(value, (int, float)):
                    return float(value)
            except Exception:
                # 时钟故障不该阻断审核，但也不能静默 —— 记一次回调失败。
                self._skip_failures += 1
        return time.time()

    async def _note_short_circuit_judge(
        self, envelope: Any, *, reason: str
    ) -> None:
        """给「这条消息没有判定」补一条判定留痕（**尽力而为，绝不影响主流程**）。

        Args:
            reason: **稳定码**（``dedup_hit`` / ``image_dedup_hit`` / ``command`` …），
                必须是 :func:`core.raw_sink.skip_code_of` 折出来的形态 ——
                带指纹的原始码（``dedup_hit:9jzmQOhZ``）存进去，界面就只能靠猜前缀，
                而"猜"正是这一版要根除的东西。

        两个入口共用这一处：**分发门跳过**（``dedup_hit`` / 豁免 / 命令 …）与
        **阶段短路**（``image_dedup``）。它们的共同语义是"消息到了、但没送审" ——
        正是用户会问"为什么没有判定记录"的那些行。

        store 没装配 / 没有这个方法 / 写库失败 ⇒ 只记一个计数，**不抛**：
        这是留痕，不是审核的一部分。
        """
        code = str(reason or "").strip()
        if not code:
            return
        services = self._services if isinstance(self._services, Mapping) else {}
        store = services.get("store")
        writer = getattr(store, "add_judge_call_once", None)
        if not callable(writer):
            return
        now = time.time()
        try:
            await writer(
                ts=now, call_ts=now,
                platform=str(getattr(envelope, "platform", "") or ""),
                platform_id=str(getattr(envelope, "platform_id", "") or ""),
                group_ref=str(getattr(envelope, "group_ref", "") or ""),
                message_id=str(getattr(envelope, "message_id", "") or ""),
                message_ts=float(getattr(envelope, "timestamp", 0.0) or 0.0),
                source="short_circuit",
                reason=code,
            )
        except Exception as exc:  # noqa: BLE001 留痕失败不许影响审核
            _log.warning("[N-Guard] 未判定的留痕失败：%s", type(exc).__name__)
            self._note_skip("judge_trace_failed")

    def _note_skip(self, reason: str) -> None:
        """记录一次"未审 / 跳过"。

        **这是本项目的强制纪律**：任何让消息不被审核的路径都必须留下痕迹，
        否则就会出现「功能整体不工作，却不报错、不计数、不告警」的静默失效。
        """
        if self._on_skip is None:
            return
        try:
            self._on_skip(str(reason))
        except Exception:
            self._skip_failures += 1

    #: 同一条「入站校验未通过」的原因，**第一次必打日志**，之后每这么多条打一次。
    #:
    #: ★ 为什么这条日志非加不可（2026-10-16 真机排查）：
    #:   入站校验失败这条路原先**只计一条计数器、什么日志都不留**。实测后果是：
    #:   一旦平台侧某个字段变了（例如 `group_id` 变成空串），**每一条消息**都会被
    #:   静默丢掉 —— 日志里既没有「已审核」也没有「未进入审核」，
    #:   面板上也看不到任何记录，用户完全无从判断是插件坏了、还是消息没到。
    #:   计数器是给**面板**看的，日志是给**排查**看的，**两者都要有**。
    #:
    #: ★ 节流策略：只打第一次会让人以为已经好了；每次都打又会被一条坏配置刷爆日志。
    #:   所以"第一次 + 之后每 N 条一次"，且**带上累计数**。
    #: ⚠️ **绝不记录字段值** —— `ValidationFailed.reason` 本身也已保证不含原始内容。
    _INVALID_LOG_EVERY = 100

    def _note_invalid(self, reason: str, detail: str = "") -> None:
        """把「这条消息没通过零信任校验」变成**日志里看得见的一行**（节流）。"""
        count = self._invalid_counts.get(reason, 0) + 1
        self._invalid_counts[reason] = count
        if count != 1 and count % self._INVALID_LOG_EVERY != 0:
            return
        _log.warning(
            "[N-Guard] 入站校验未通过，本条被忽略（未进入审核）：%s%s —— 累计 %d 条。"
            "若**每条**都这样，说明平台下发的字段变了、或上限配得太严："
            "先看面板「概览 → 消息去向计数」确认原因码，"
            "再去「设置 → 运行参数与安全上限 → 字段上限」核对对应上限。",
            reason,
            f"（{detail}）" if detail else "",
            count,
        )

    def skip_failures(self) -> int:
        """计数回调失败的次数。大于 0 说明计数链路有问题，需要告警。"""
        return self._skip_failures
