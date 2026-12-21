"""分群策略功能 —— 每个群自己的判定与处置姿态。

本功能提供分群策略服务、策略层、未配置群分发门，以及管理员使用的本群大模型快捷开关。

安全边界
--------
* 只有 :data:`infra.grouppolicy.FIELD_SPECS` 白名单里的字段能被覆盖；
* 群内配置开关命令**全部 admin_only**；
* 命令**不回显**任何敏感配置（收件人、SMTP 密钥一律不展示）。

真实能力边界（不装作能做的事）
------------------------------
* 覆盖只影响**判定与处置姿态**，改不了平台能力（例如没管理员权限照样撤不掉）；
* 群标识是平台给的**不透明 openid**，管理员只能在本群内设置本群 ——
  不提供"跨群设置别的群"的命令，那需要真实群号，而平台不给。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from core.commands import CommandContext
from core.dispatch import DispatchDecision, DispatchPlan
from core.features import FeatureContext, FeatureSpec
from core.log import get_logger
from infra.groupref import UNBOUND_REASON, binding_state, near_miss_refs
from infra.groupfields import ALLOWED_FIELDS
from infra.grouppolicy import GroupPolicy, GroupPolicyLayer, describe_fields
from features.group_llm_commands import DisableGroupLlmCommand, EnableGroupLlmCommand

_log = get_logger()

GROUP_CONFIG_KEYS: tuple[str, ...] = (keys.GROUP_POLICY_ENABLE,)

#: 分发原因码：库里**有**配置、但那份配置的群标识与本群不是同一个字符串。
#: 单独一个码（而不是混进 ``group_not_configured``）是为了让它**在面板计数里
#: 一眼可见** —— 真机上这个错配静默了很久，用户只看到"绑定了却不生效"。
REF_MISMATCH = "ref_mismatch"


class ConfiguredGate:
    """「每群一份配置」的分发门：**没配置的群不审核**。

    用户 2026-10-02 明确选定：不要"全局策略 + 分群覆盖"两层，每个群一份配置。
    直接推论就是"没配置的群不审"—— 但那必须是**看得见**的：

    * 计数：走 ``note_skip("group_not_configured")``；
    * 日志：每个群**首次**被跳过时记一条 INFO，说明该怎么办。

    ⚠️ **优先级必须落在 CommandGate 之后**（20 < 25 < 30）。
    放在命令门之前会把"在群里发绑定码"一起挡掉 —— 而未配置的群恰恰只能
    靠发绑定码建立身份，那就成了死锁：**越没配置越配不上**。
    这个顺序有专门的回归测试（``tests/test_group_config.py``）。

    群标识错配（2026-10-03 真机事故）
    --------------------------------
    "未配置"有两种，后果天差地别：

    * 这个群**真的**没配过 → 正常，去配就行；
    * 库里**有**一份配置，但它用的群标识与本群只差几位（例如短了 8 位）
      → 那是**写错了群标识**，用户以为配好了、实际一个字不生效。

    第二种只说一句"尚未配置"等于把线索藏起来。因此这里会去比一遍前缀关系：
    命中就记 :data:`REF_MISMATCH` 计数，并**在日志里把两个标识都写出来**。
    """

    name = "group_configured"
    priority = 25

    def __init__(self, policies: Any = None) -> None:
        self._notified: set[str] = set()
        #: 分群配置服务（用来找"疑似写错群标识"的那份配置）。可为 None。
        self._policies = policies

    def decide(self, envelope: Any, ctx: Any):
        policy = getattr(ctx, "policy", None)
        if policy is None:
            return None
        if not getattr(policy, "group_configured", True):
            # ★ **命令兜底**（真机踩出来的，见 tests/test_group_fallback.py）：
            #   正常情况下命令门（priority 20）先命中，命令根本走不到本门。
            #   但真机上出现过"命令门没命中、消息落到本门被拦"的情形，
            #   后果是**用户发命令完全静默**（连"本群未配置"都听不到）。
            #   所以这里再复检一次：是命令就送进命令通道，让命令自己去回应。
            name = self._command_name(envelope, ctx)
            if name:
                _log.warning(
                    "[N-Guard] ⚠️ 命令门漏判，已由「未配置门」兜底："
                    "把命令「%s」送进命令通道。命令门本该先命中 —— "
                    "请查 core/dispatch.py 的 CommandGate 与链序。",
                    name,
                )
                return DispatchDecision(DispatchPlan.COMMAND, "command_fallback", name)
            hits = self._near_miss(envelope)
            if hits:
                self._note_mismatch(envelope, hits)
                return DispatchDecision(DispatchPlan.IGNORE, REF_MISMATCH)
            self._note_once(envelope, "group_not_configured", "尚未配置")
            return DispatchDecision(DispatchPlan.IGNORE, "group_not_configured")
        if not getattr(policy, "review_enabled", True):
            if (
                bool(getattr(policy, "review_schedule_enabled", False))
                and not bool(getattr(policy, "review_schedule_active", True))
            ):
                return DispatchDecision(DispatchPlan.IGNORE, "group_review_schedule_inactive")
            self._note_once(envelope, "group_review_disabled", "已在配置里关闭审核")
            return DispatchDecision(DispatchPlan.IGNORE, "group_review_disabled")
        return None

    def _near_miss(self, envelope: Any) -> tuple[str, ...]:
        """库里有没有"疑似本来想写给这个群"的配置（群标识互为前缀）。"""
        layer = getattr(self._policies, "layer", None)
        groups = tuple(getattr(layer, "groups", ()) or ())
        return near_miss_refs(groups, str(getattr(envelope, "group_ref", "") or ""))

    def _note_mismatch(self, envelope: Any, hits: tuple[str, ...]) -> None:
        """群标识错配：**把两个标识都写出来**，并给出下一步（只记一次）。"""
        group_ref = str(getattr(envelope, "group_ref", "") or "")
        if group_ref in self._notified:
            return
        self._notified.add(group_ref)
        _log.warning(
            "[N-Guard] ⚠️ 群标识错配：本群是 %s…（%d 位），但库里那份配置挂在 %s…（%d 位）"
            " 上 —— 两者不是同一个字符串，所以本群消息**不会进入审核**。"
            "多半是配置写错了群标识。请在面板「群与绑定」里选中**本群**重新保存一次配置"
            "（或用「清空群配置」清掉那份用不到的）。",
            group_ref[:12],
            len(group_ref),
            hits[0][:12],
            len(hits[0]),
        )

    def _command_name(self, envelope: Any, ctx: Any) -> str:
        """这条消息命中哪个命令？命中返回命令名，否则空串。

        为什么保留这段复检（它原是「运行期断言」，现在是**兜底**）：
        未配置的群**只能靠"在群里发绑定码"建立身份**（见类文档）——
        命令被误拦就等于"越没配置越配不上"，成了死锁。
        所以不能只报警，必须**真的把它放过去**。

        只看"有没有命中"，**不打印消息内容**（日志不该沾用户聊天记录）。
        """
        registry = getattr(ctx, "commands", None)
        if registry is None:
            _log.error(
                "[N-Guard] 命令表不可用（None）—— 命令门与本兜底都无法工作，"
                "所有群内命令都不会响应（含绑定码）。"
            )
            return ""
        text = str(getattr(envelope, "text", "") or "")
        try:
            matched = registry.match(text)
        except Exception as exc:
            _log.warning("[N-Guard] 命令匹配抛异常：%s", type(exc).__name__)
            return ""
        return str(getattr(matched, "name", "") or "") if matched else ""

    def _note_once(self, envelope: Any, reason: str, why: str) -> None:
        group_ref = str(getattr(envelope, "group_ref", "") or "")
        if not group_ref or group_ref in self._notified:
            return
        self._notified.add(group_ref)
        _log.info(
            "[N-Guard] 群 %s… %s，本群消息不进入审核（%s）。"
            "请在面板「群与绑定」里新建/选择该群并填写配置。",
            group_ref[:12],
            why,
            reason,
        )


def _args(ctx: CommandContext, *, drop: int = 1) -> list[str]:
    """从消息文本里取出命令参数（去掉命令名本身）。"""
    text = str(getattr(ctx.envelope, "text", "") or "").strip()
    parts = text.split()
    return parts[drop:]


class SetGroupPolicyCommand:
    """`群守卫设置 <字段> <值>` —— 给本群加一条覆盖。"""

    name = "群守卫设置"
    command_group = "审核配置"
    command_group_order = 20
    command_order = 10
    aliases = ()
    admin_only = True
    #: 参数语法：第一个 token 必须是已知字段名，其后允许自由文本（值可能是任意字符串）。
    #: 不声明的话，群守卫设置 min_severity 7 会被判成**不是命令** ⇒ 送去审查
    #: ⇒ 管理员自己的运维命令有可能被大模型判成"攻击性"（用户明确提醒过这个风险）。
    arg_fields = ALLOWED_FIELDS
    arg_first_field = True
    help = "用法：群守卫设置 <字段> <值>　（字段列表见「群守卫查看」）"
    #: 详细说明（面板「群内命令」页显示）。
    detail = (
        "在群里直接改**本群配置**的某一项，不用回面板。\n"
        "字段名与面板上的一致（例如 min_severity / review_enabled）；\n"
        "不确定有哪些字段，先发「群守卫查看」。\n"
        "改完立即生效，不需要重启。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫设置 min_severity 7",
        "群守卫设置 review_enabled 开启",
    )

    async def run(self, ctx: CommandContext) -> str:
        args = _args(ctx)
        if len(args) < 2:
            return f"参数不足。\n{self.help}\n\n可用字段：\n{describe_fields()}"

        service = ctx.services.get("group_policies")
        if service is None:
            return "分群策略服务不可用，请检查插件日志。"

        field, value = args[0], " ".join(args[1:])
        group_ref = str(getattr(ctx.envelope, "group_ref", "") or "")
        # 身份未建立时**说清楚**：含糊的"字段或取值不被接受"会把
        # "这个群还没绑定"误导成"我填错了字段名"（真机上就是这么绕远的）。
        if await binding_state(ctx.services.get("store"), group_ref) is False:
            return UNBOUND_REASON
        changed = await service.set(group_ref, field, value)
        if not changed:
            return (
                f"设置失败：字段或取值不被接受。\n"
                f"可用字段：\n{describe_fields()}"
            )
        return f"已设置本群覆盖：{field} = {value}"


class UnsetGroupPolicyCommand:
    """`群守卫清除 [字段]` —— 删除本群的一条或全部覆盖。"""

    name = "群守卫清除"
    command_group = "审核配置"
    command_group_order = 20
    command_order = 20
    aliases = ()
    admin_only = True
    #: 参数语法：字段名，或关键字「全部」。
    arg_fields = ALLOWED_FIELDS
    arg_words = ("全部",)
    help = "用法：群守卫清除 <字段>　或　群守卫清除 全部"
    #: 详细说明（面板「群内命令」页显示）。
    detail = (
        "把本群的某一项配置**恢复成默认**（清掉这条覆盖）。\n"
        "发「全部」则是把本群配置整个清空 —— ⚠️ 清空后本群变回「未配置」，就不再审核它了。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫清除 min_severity",
        "群守卫清除 全部",
    )

    async def run(self, ctx: CommandContext) -> str:
        args = _args(ctx)
        if not args:
            return f"参数不足。\n{self.help}"

        service = ctx.services.get("group_policies")
        if service is None:
            return "分群策略服务不可用，请检查插件日志。"

        group_ref = str(getattr(ctx.envelope, "group_ref", "") or "")
        field = "" if args[0] in ("全部", "all", "*") else args[0]
        removed = await service.unset(group_ref, field)
        if not removed:
            return "没有可清除的覆盖。"
        return f"已清除 {removed} 条本群覆盖。"


class ShowGroupPolicyCommand:
    """`群守卫查看` —— 查看本群当前生效的覆盖与字段说明。"""

    name = "群守卫查看"
    command_group = "审核配置"
    command_group_order = 20
    command_order = 30
    aliases = ()
    admin_only = True
    help = "用法：群守卫查看 —— 查看本群的策略覆盖"
    #: 详细说明（面板「群内命令」页显示）。
    detail = (
        "列出本群**已经改过**的配置项（只显示被覆盖过的，没改过的不列）。\n"
        "想知道「这个群到底动过什么」就用它。\n"
    )
    #: 可直接照抄的群内消息（面板会逐条列出）。
    examples = (
        "群守卫查看",
    )

    async def run(self, ctx: CommandContext) -> str:
        service = ctx.services.get("group_policies")
        if service is None:
            return "分群策略服务不可用，请检查插件日志。"

        group_ref = str(getattr(ctx.envelope, "group_ref", "") or "")
        overrides = service.overrides(group_ref)

        lines = ["【本群策略覆盖】"]
        if overrides:
            for field in sorted(overrides):
                lines.append(f"· {field} = {_render(overrides[field])}")
        else:
            lines.append("（无覆盖，使用全局配置）")
        lines.append("")
        lines.append("可用字段：")
        lines.append(describe_fields())
        return "\n".join(lines)


def _render(value: Any) -> str:
    from core.models import ActionKind

    if isinstance(value, bool):
        return "开启" if value else "关闭"
    if isinstance(value, ActionKind):
        return value.value
    if isinstance(value, (tuple, list)):
        return ",".join(
            item.value if isinstance(item, ActionKind) else str(item) for item in value
        )
    return str(value)


# ---------------------------------------------------------------------------
# 装配
# ---------------------------------------------------------------------------


def provide(ctx: FeatureContext) -> None:
    ctx.provide("group_policies", _build_group_policy)


def _build_group_policy(services: Mapping[str, Any]) -> GroupPolicy:
    return GroupPolicy(services.get("store"), GroupPolicyLayer())


async def _load_on_startup(services: Mapping[str, Any]) -> None:
    """启动时把覆盖载入内存快照 —— 策略层是同步接口，不能每条消息查库。"""
    service = services.get("group_policies")
    loader = getattr(service, "reload", None)
    if not callable(loader):
        return
    count = await loader()
    if count:
        _log.info("[N-Guard] 已加载 %d 条分群策略覆盖", count)


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*GROUP_CONFIG_KEYS)

    settings = ctx.service("settings")
    if settings is not None and not settings.get_bool(keys.GROUP_POLICY_ENABLE, True):
        # 总开关关闭：命令也不挂 —— 否则会出现"能设置但不生效"的迷惑状态。
        # 走 disable() 而不是裸 return，避免启动自检谎报它在生效。
        ctx.disable("按配置关闭")
        _log.info("[N-Guard] 分群策略已按配置关闭")
        return

    service = ctx.service("group_policies")
    layer = getattr(service, "layer", None)
    if layer is None:
        ctx.warn("分群策略服务不可用，分群覆盖已跳过")
        return

    # 注入策略层 —— 这是主干为"按上下文改配置"预留的扩展点
    ctx.add_policy_layer(layer)
    # 注入分发门 —— 未配置的群不审核（priority 25，必须落在命令门之后）
    # 把服务一并交进去：门要能回答"库里那份配置是不是写错了群标识"，
    # 否则"绑定了却不生效"在日志与计数里都看不见。
    ctx.add_dispatcher(ConfiguredGate(service))
    ctx.on_startup("group_policies", _load_on_startup)

    #: 只开放常用的大模型审核快捷开关，完整群配置仍由控制台管理。
    ctx.add_command(DisableGroupLlmCommand())
    ctx.add_command(EnableGroupLlmCommand())


GROUP_FEATURE = FeatureSpec(
    name="group",
    provide=provide,
    install=install,
    description="群配置：每群独立审核策略，可设每日定时审核时段；未配置的群不审核",
)


__all__ = [
    "GROUP_CONFIG_KEYS",
    "GROUP_FEATURE",
    "ConfiguredGate",
    "SetGroupPolicyCommand",
    "ShowGroupPolicyCommand",
    "UnsetGroupPolicyCommand",
    "install",
    "provide",
]
