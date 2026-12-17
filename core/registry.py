"""规则注册表 —— 扩展性的落点。

新增一种审核规则的方式：在 ``core/rules/`` 下新建一个文件、实现 ``Rule`` 协议、
然后在 ``core/rules/__init__.py`` 的 ``build_default_registry()`` 里注册一行。

**核心代码一行都不用改。** 这就是"良好扩展性"的具体含义 ——
而不是在一个巨大的 ``if/elif`` 链里加分支。

规则是否参与本次评估由配置决定（``enabled_path``），因此运营可以随时在面板上
关掉某条规则而不需要改代码或重启逻辑。
"""

from __future__ import annotations

from typing import Any, Iterable, Protocol, runtime_checkable

from .models import MessageEnvelope, RuleContext, RuleResult


@runtime_checkable
class Rule(Protocol):
    """审核规则协议。

    实现者必须满足：

    * ``evaluate`` **不得**访问平台、数据库或网络（LLM 规则通过 ``LlmPort`` 例外）；
    * ``evaluate`` 内部异常会被流水线捕获并转成 ``UNDECIDED``，但规则自己
      也应当尽量返回结构化结果而不是抛异常；
    * ``evaluate`` 必须是幂等的纯查询 —— 不允许有副作用。
    """

    #: 规则唯一名，用于日志、配置路径与违规记录。
    name: str

    #: 启用开关的配置路径；``None`` 表示常开。
    enabled_path: str | None

    #: 配置缺失时的默认启用状态。
    default_enabled: bool

    async def evaluate(self, envelope: MessageEnvelope, ctx: RuleContext) -> RuleResult:
        ...


class RuleRegistry:
    """规则的注册与筛选。"""

    __slots__ = ("_rules",)

    def __init__(self, rules: Iterable[Rule] = ()) -> None:
        self._rules: dict[str, Rule] = {}
        for rule in rules:
            self.register(rule)

    # -- 注册 ---------------------------------------------------------------

    def register(self, rule: Rule) -> None:
        """注册一条规则。

        Raises:
            ValueError: 规则名为空或重复。**刻意在装配阶段就炸** ——
                静默覆盖会让"我明明注册了这条规则"变成一个查不出来的幽灵问题。
        """
        name = getattr(rule, "name", None)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("规则必须有非空的 name")
        key = name.strip()
        if key in self._rules:
            raise ValueError(f"规则名重复：{key}")
        if not callable(getattr(rule, "evaluate", None)):
            raise ValueError(f"规则 {key} 未实现 evaluate")
        self._rules[key] = rule

    # -- 查询 ---------------------------------------------------------------

    def get(self, name: str) -> Rule | None:
        if not isinstance(name, str):
            return None
        return self._rules.get(name)

    def names(self) -> tuple[str, ...]:
        """返回全部规则名（注册顺序）。"""
        return tuple(self._rules)

    def __len__(self) -> int:
        return len(self._rules)

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and name in self._rules

    def select(self, policy: Any) -> list[Rule]:
        """按**策略快照**筛出本次要执行的规则。

        注意参数是 ``EffectivePolicy`` 而不是 ``Settings`` ——
        阶段与注册表都只认策略快照，配置到策略的翻译只发生在
        :func:`core.policy.from_global` 一处。这样"规则该不该跑"的语义
        只有一个实现，不会出现两处判断不一致。

        策略缺失或读取失败时回退到 ``default_enabled``，
        绝不因为"策略算不出来"而把审核整体关掉。
        """
        checker = getattr(policy, "rule_enabled", None)
        selected: list[Rule] = []
        for rule in self._rules.values():
            name = str(getattr(rule, "name", ""))
            default = bool(getattr(rule, "default_enabled", True))
            if not callable(checker):
                if default:
                    selected.append(rule)
                continue
            try:
                if checker(name, default):
                    selected.append(rule)
            except Exception:
                if default:
                    selected.append(rule)
        return selected
