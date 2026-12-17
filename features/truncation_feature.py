"""未完整送审 → **通知管理员**（而不是告诉模型）。

用户为什么要求这个
------------------
> 「消息不完整，告诉模型有什么用？这个没必要讲，只要在发生消息不完整时，
>   进行提示管理员就可以了，告诉模型也没法审查。」

v0.9.0 把「内容不完整，别据此断定没有违规」写进了**送审文本**。用户的判断是：
模型看不到的东西它本来也审不了，这句话对模型没有意义 —— 该知道的是**人**。
于是本功能把那条信号从"文本里的提示"改成"结构化的内部信号 + 邮件通知"：

* 采集阶段照常检测「有没有读全」（``core/collect.py::compose_audit_text_ex``），
  把原因码写进 ``materials``（键 ``audit_incomplete``）并留痕；
* 本功能在 ``collect`` 之后读它，**按群节流后发信给管理员**，并在面板「总览」计数。

三条硬约束
----------
1. **不阻断审核**：本功能任何失败都只留痕，绝不影响这条消息照常判定与处置；
2. **收件人按群**：取 ``policy.notify_email_to``，留空**就不发**
   （绝不回落全局 —— 那会把 A 群的告警发到 B 群的管理员手里）；
3. **不静默丢弃**：被节流压掉的条数会在**下一次**通知里如实写明。

诚实标注补偿边界
----------------
去掉模型提示后，模型对截断消息给出的"通过"与真"通过"，在判定层面**无法区分**。
补偿控制就是"这封通知 + 面板计数"。**若本群未配置收件人、管理员也不看面板，
则这条消息没有任何补偿** —— 这一点写进邮件正文，不粉饰。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from core.collect import QUOTED_NOTICE_REASONS
from core.context import MATERIAL_AUDIT_INCOMPLETE
from core.ducktype import is_action_result
from core.features import FeatureContext, FeatureSpec
from core.stages import StageResult

# 邮件正文构造按项目纪律拆到 ``features/truncation_mail.py``（本文件撞上
# features/ 的 400 行预算）。这里**再导出** TRUNCATION_SUBJECT，调用方不用改。
from .truncation_mail import TRUNCATION_SUBJECT, build_truncation_mail  # noqa: F401

#: 本功能消费的配置键（供契约测试核对）。
TRUNCATION_CONFIG_KEYS: tuple[str, ...] = (
    keys.NOTIFY_TRUNCATED,
    keys.NOTIFY_TRUNCATED_QUOTE,
    keys.ADV_NOTIFY_TRUNCATED_INTERVAL_MINUTES,
)

#: 范围化开关 :data:`keys.NOTIFY_TRUNCATED_QUOTE` 管的就是**引用类**原因全体
#: （单段过长 / 段数层数超限 / 引用被放弃）。**绝不**含"发送者正文"两类
#: （``REASON_TEXT_CLIPPED`` / ``REASON_TOO_LONG``）—— 那两个说"本条正文没审全"，
#: 无论开关如何都必须通知。口径直接取 :data:`core.collect.QUOTED_NOTICE_REASONS`，
#: 不在本文件另抄一份名单（两份必然漂移）。
_SUPPRESSIBLE_QUOTE_REASONS: frozenset[str] = frozenset(QUOTED_NOTICE_REASONS)


def _is_quote_noise_only(reasons: tuple[str, ...]) -> bool:
    """``reasons`` 非空且**全部**是引用类原因（于是可被范围化开关压掉）。

    为什么要"全部"：只要还夹着**任何**别的原因（正文被截、送审文本超总长），
    关掉引用噪音就不该把整条通知吞掉 —— 那会把真问题一起**静默**掉。
    """
    return bool(reasons) and all(
        reason in _SUPPRESSIBLE_QUOTE_REASONS for reason in reasons
    )


# ---------------------------------------------------------------------------
# 阶段
# ---------------------------------------------------------------------------


class TruncationStage:
    """未完整送审通知阶段 —— 插在 ``collect`` 之后。

    只做一件事：把采集阶段报告的「不完整原因」交给服务处理。
    它**不阻断**审核（返回 ``StageResult.cont``）—— 这条消息照常判、照常处置；
    它只是让管理员**知道**这次判定建立在可能不完整的内容上。
    """

    name = "truncation"
    enabled_path = None

    def __init__(self, service: Any = None) -> None:
        self._service = service

    async def run(self, context: Any) -> StageResult:
        reasons = _reasons_of(context)
        if not reasons:
            return StageResult.cont(context)
        service = self._service
        if service is None:
            return StageResult.cont(context.note("truncation:no_service"))
        try:
            note = await service.consider(context, reasons)
        except Exception as exc:
            # 通知失败**绝不能**影响审核主流程，但必须留痕（禁止静默失效）。
            note = f"truncation:failed:{type(exc).__name__}"
        return StageResult.cont(context.note(note) if note else context)


def _reasons_of(context: Any) -> tuple[str, ...]:
    materials = getattr(context, "materials", None)
    if not isinstance(materials, Mapping):
        return ()
    raw = materials.get(MATERIAL_AUDIT_INCOMPLETE)
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(str(item) for item in raw if str(item))


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------


class TruncationNotice:
    """未完整送审通知服务 —— 计数 + 按群节流 + 发信。

    统计口径（面板「总览」读它）：

    * ``seen``                 —— 观察到多少条"没完整送审"的消息（**核心指标**）；
    * ``notified``             —— 实际发出多少封通知；
    * ``suppressed``           —— 被节流压掉多少条（会并入下一次通知正文）；
    * ``skipped_no_recipient`` —— 因本群未配收件人而没发的条数；
    * ``dry_run``              —— 演练模式下按规则未发的条数；
    * ``failed``               —— 发信失败（含 notifier 抛异常 / 返回失败 / 未装配）。
    """

    def __init__(
        self,
        *,
        notifier: Any = None,
        clock: Any = None,
        settings: Any = None,
    ) -> None:
        self._notifier = notifier
        self._clock = clock
        self._settings = settings
        self._seen = 0
        self._notified = 0
        self._suppressed = 0
        self._skipped_no_recipient = 0
        self._dry_run = 0
        self._failed = 0
        self._last_error = ""
        #: 群 → 上一次成功发信的时刻（节流用）。
        self._last_sent: dict[str, float] = {}
        #: 群 → 自上次成功发信以来被压掉的条数（下次通知正文如实写出）。
        self._pending: dict[str, int] = {}

    # -- 主流程 -------------------------------------------------------------

    async def consider(self, context: Any, reasons: tuple[str, ...]) -> str:
        """处理一条"没完整送审"的消息，返回一条留痕说明（非空）。"""
        self._seen += 1
        settings = self._settings_of(context)

        if settings is not None and not settings.get_bool(keys.NOTIFY_TRUNCATED, True):
            return "truncation:disabled"

        # 范围化开关：**只**停"引用类"（引用被放弃 / 段数层数超限 / 引用单段过长）
        # 的发信 —— 发送者正文被截、送审文本超长照常通知。语义与上面的总开关一致：
        # 只停发信，不停检测、不停面板计数（``_seen`` 已在开头 +1）。
        # fallback 取 **False**：与 schema 默认值一致（用户要求"默认关掉"）——
        # 若配置缺失也按"关闭引用类噪音"处理，而不是静默变成开启。
        if (
            settings is not None
            and not settings.get_bool(keys.NOTIFY_TRUNCATED_QUOTE, False)
            and _is_quote_noise_only(reasons)
        ):
            return "truncation:quote_disabled"

        if self._is_dry_run(context, settings):
            self._dry_run += 1
            return "truncation:dry_run"

        # **收件人按群**。留空 = 这个群不发（明确计数并留痕），
        # 绝不回落全局收件人 —— 那会把 A 群的告警发到 B 群的管理员手里。
        #
        # 顺序说明：收件人/通知器的缺失**先于**节流判断。否则一条注定发不出去的
        # 消息会被计成"被节流压掉"，把"本群没配收件人"这个真问题盖住 ——
        # 那正是本项目最忌讳的假象。
        to = str(getattr(context.policy, keys.NOTIFY_EMAIL_TO, "") or "").strip()
        if not to:
            self._skipped_no_recipient += 1
            return "truncation:skipped_no_recipient"

        notifier = getattr(context, "notifier", None) or self._notifier
        if notifier is None:
            self._failed += 1
            self._last_error = "no_notifier"
            return "truncation:failed:no_notifier"

        now = self._now(context)
        group = str(getattr(context.envelope, "group_ref", "") or "")
        interval = self._interval_minutes(settings)
        if interval > 0:
            last = self._last_sent.get(group)
            if last is not None and (now - last) < interval * 60.0:
                # 被压掉的条数**不丢**：累计到下一次通知里一起报。
                self._suppressed += 1
                self._pending[group] = self._pending.get(group, 0) + 1
                return f"truncation:throttled:{self._pending[group]}"

        merged = self._pending.get(group, 0)
        subject, body = build_truncation_mail(
            context,
            reasons,
            settings=settings,
            merged_count=merged,
            group_label=self._group_label(context),
        )
        try:
            result = await notifier.send_mail(subject=subject, body=body, to=to)
        except Exception as exc:
            self._failed += 1
            self._last_error = type(exc).__name__
            return f"truncation:failed:{type(exc).__name__}"

        if not is_action_result(result) or not bool(result.ok):
            self._failed += 1
            self._last_error = str(getattr(result, "code", "invalid_result"))
            return f"truncation:send_failed:{self._last_error}"

        # 成功才推进节流窗口并清零合并计数 —— 失败时保留，下一次照实报。
        self._notified += 1
        self._last_sent[group] = now
        self._pending[group] = 0
        return f"truncation:notified:{group}"

    # -- 统计 ---------------------------------------------------------------

    def stats(self) -> Mapping[str, Any]:
        settings = self._settings
        enabled = True
        #: 范围化开关的当前状态 —— 面板据此解释"为什么引用类告警没来"。
        #: 与 schema 默认一致：缺失即 False（引用类默认静音）。
        quote_enabled = False
        if settings is not None:
            try:
                enabled = bool(settings.get_bool(keys.NOTIFY_TRUNCATED, True))
                quote_enabled = bool(
                    settings.get_bool(keys.NOTIFY_TRUNCATED_QUOTE, False)
                )
            except Exception as exc:
                self._last_error = f"stats:{type(exc).__name__}"
        return {
            "enabled": enabled,
            "quote_enabled": quote_enabled,
            "seen": self._seen,
            "notified": self._notified,
            "suppressed": self._suppressed,
            "skipped_no_recipient": self._skipped_no_recipient,
            "dry_run": self._dry_run,
            "failed": self._failed,
            "last_error": self._last_error,
        }

    # -- 辅助 ---------------------------------------------------------------

    def _settings_of(self, context: Any) -> Any:
        settings = getattr(context, "settings", None)
        return settings if settings is not None else self._settings

    def _is_dry_run(self, context: Any, settings: Any) -> bool:
        policy = getattr(context, "policy", None)
        if not bool(getattr(policy, "dry_run", False)):
            return False
        # 与 NotifyAction 同规则：演练默认不发，打开开关才发。
        if settings is None:
            return True
        try:
            return not bool(settings.get_bool(keys.ADV_NOTIFY_DRY_RUN_NOTIFY, False))
        except Exception as exc:
            self._last_error = f"dry_run:{type(exc).__name__}"
            return True

    def _interval_minutes(self, settings: Any) -> int:
        if settings is None:
            return 10
        try:
            return int(
                settings.get_int(
                    keys.ADV_NOTIFY_TRUNCATED_INTERVAL_MINUTES,
                    10,
                    minimum=0,
                )
            )
        except Exception as exc:
            self._last_error = f"interval:{type(exc).__name__}"
            return 10

    def _now(self, context: Any) -> float:
        """时间优先取可注入的 ``services["clock"]`` —— 直接 ``time.time()`` 会让测试不稳定。"""
        clock = None
        extra = getattr(context, "extra", None)
        if isinstance(extra, Mapping):
            clock = extra.get("clock")
        if clock is None:
            clock = self._clock
        if clock is not None:
            try:
                value = clock.now()
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    return float(value)
            except Exception as exc:
                self._last_error = f"clock:{type(exc).__name__}"
        value = getattr(context, "now", 0.0)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value:
            return float(value)
        import time as _time

        return _time.time()

    def _group_label(self, context: Any) -> str:
        extra = getattr(context, "extra", None)
        if not isinstance(extra, Mapping):
            return ""
        bindings = extra.get("bindings")
        getter = getattr(bindings, "label_of", None)
        if not callable(getter):
            return ""
        try:
            return str(getter(str(getattr(context.envelope, "group_ref", "") or "")) or "")
        except Exception as exc:
            self._last_error = f"label:{type(exc).__name__}"
            return ""


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------


def provide(ctx: FeatureContext) -> None:
    ctx.provide("truncation_notice", _build_notice)


def _build_notice(services: Mapping[str, Any]) -> TruncationNotice:
    return TruncationNotice(
        notifier=services.get("notifier"),
        clock=services.get("clock"),
        settings=services.get("settings"),
    )


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*TRUNCATION_CONFIG_KEYS)
    service = ctx.service("truncation_notice")
    if service is None:
        ctx.warn("未完整送审通知服务不可用，通知阶段已跳过")
        return
    # 插在采集之后 —— audit_text 与不完整原因就是在采集阶段算出来的。
    ctx.add_stage(TruncationStage(service), after="collect")


TRUNCATION_FEATURE = FeatureSpec(
    name="truncation",
    provide=provide,
    install=install,
    description="未完整送审通知：消息没被完整审核时提醒本群管理员，按群节流并计数",
)


__all__ = [
    "TRUNCATION_CONFIG_KEYS",
    "TRUNCATION_FEATURE",
    "TRUNCATION_SUBJECT",
    "TruncationNotice",
    "TruncationStage",
    "build_truncation_mail",
    "install",
    "provide",
]
