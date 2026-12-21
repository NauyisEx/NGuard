"""决策引擎 —— 把多条规则的结论汇总成一个可执行的决定。

职责边界很清晰：

* **规则**只回答"这条消息有没有问题、多严重"；
* **决策**回答"所以我们要做什么"。

把这两件事分开，是为了让"改处置策略"永远不需要碰规则代码。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .models import ActionKind, Decision, RuleResult, Verdict
from .rule_names import RULE_IMAGE_BLACKLIST, RULE_WORDLIST

#: 默认动作集：警告 + 撤回 + 邮件通知。
DEFAULT_ACTIONS: tuple[ActionKind, ...] = (
    ActionKind.WARN,
    ActionKind.RECALL,
    ActionKind.NOTIFY,
)

#: 处置动作的执行顺序 —— **顺序是一等公民**。
#: 先撤掉违规内容再发言，否则会出现「提醒已发出、违规消息还挂在那里」的观感事故。
ACTION_ORDER: tuple[ActionKind, ...] = (
    ActionKind.RECALL,
    ActionKind.WARN,
    ActionKind.MUTE,
    ActionKind.NOTIFY,
)

_ACTION_BY_NAME = {
    "warn": ActionKind.WARN,
    "recall": ActionKind.RECALL,
    "mute": ActionKind.MUTE,
    "notify": ActionKind.NOTIFY,
}


@dataclass(frozen=True)
class DecisionConfig:
    """决策所需配置的快照。由内部设置默认值与 Web 面板保存值提供。"""

    min_severity: int = 5
    actions: tuple[ActionKind, ...] = DEFAULT_ACTIONS

    #: 可疑信号只允许发送已勾选的管理员通知。
    suspect_actions: tuple[ActionKind, ...] = ()

    punish_enable: bool = True
    punish_threshold: int = 3
    #: 普通禁言固定时长（秒）。递增阶梯没有生效时的兜底；0 = 不普通禁言。
    mute_default_seconds: int = 0
    punish_durations: tuple[int, ...] = (60, 300, 1800, 7200)
    punish_max_seconds: int = 2_592_000


def parse_actions(tokens: Sequence[str]) -> tuple[ActionKind, ...]:
    """把配置里的动作名列表解析成枚举元组（未知项忽略）。"""
    out: list[ActionKind] = []
    for token in tokens:
        kind = _ACTION_BY_NAME.get(str(token).strip().lower())
        if kind is not None and kind not in out:
            out.append(kind)
    return tuple(out)


def build_decision_config(settings: Any) -> DecisionConfig:
    """从配置构造决策配置。``settings`` 为 ``None`` 时返回全默认值。"""
    if settings is None:
        return DecisionConfig()

    from . import keys

    tokens = settings.get_items(keys.ACTIONS, ("warn", "recall", "notify"))
    actions = parse_actions(tokens)

    durations = tuple(
        d
        for d in settings.get_int_list(
            keys.ADV_PUNISH_DURATIONS, (60, 300, 1800, 7200)
        )
        if d > 0
    ) or (60, 300, 1800, 7200)

    return DecisionConfig(
        min_severity=settings.get_int(keys.MIN_SEVERITY, 5, minimum=0, maximum=10),
        actions=actions,
        punish_enable=settings.get_bool(keys.PUNISH_ENABLE, True),
        punish_threshold=settings.get_int(
            keys.PUNISH_THRESHOLD, 3, minimum=1),
        punish_durations=durations,
        punish_max_seconds=settings.get_int(
            keys.ADV_PUNISH_MAX_SECONDS, 2_592_000, minimum=60),
    )


def mute_seconds_for(strike_count: int, config: DecisionConfig) -> int:
    """按累计违规次数计算禁言时长。

    规则：达到 ``punish_threshold`` 次后开始禁言，每多一次往后取一档；
    档位用完则停在最后一档。最终结果被 ``punish_max_seconds`` 封顶。

    ``strike_count`` 是**含本次在内**的违规次数。
    """
    if not config.punish_enable or config.punish_threshold <= 0:
        return 0
    if strike_count < config.punish_threshold:
        return 0
    index = min(strike_count - config.punish_threshold, len(config.punish_durations) - 1)
    seconds = config.punish_durations[max(index, 0)]
    return int(min(seconds, config.punish_max_seconds))


#: 图片黑名单命中（每张表一项）。**键名的唯一出处**在这里。
#: 项形状与词表侧的 ``wl_hits``（键名出处：``features/wordlist_feature.py``
#: 的 ``MATERIAL_WL_HITS``）**刻意一致**，所以两边能拼成一份直接喂
#: :func:`wordlist_summary` —— 图片表的勾选与词表勾选在真机上表现一致。
MATERIAL_IMG_HITS = "img_hits"


def table_hits(materials: Any) -> tuple[Mapping[str, Any], ...]:
    """把**词表命中**与**图片黑名单命中**合成一份"命中表"列表。

    决策层与处置层要的只是"命中了哪些表、每张表勾了什么后果"，与"命中物
    是文字还是图片"**无关** ⇒ 合并成一份。

    ⚠️ 必须是**唯一**入口：每个消费点各写一遍 ``if 词表 ... elif 图片``，
    迟早会漏改一处 —— 那时表现是"图片表勾的禁言不生效"这种半套语义，
    而且不报错（本项目的静默少做红线）。

    刻意**不**做去重：两边表 id 分属不同的表定义表，不可能撞；而"一条消息
    命中同一张表的多个词 / 多张图"在产出端已经按表收敛过了。
    """
    if not isinstance(materials, Mapping):
        return ()
    found: list[Mapping[str, Any]] = []
    #: ``"wl_hits"`` 用字面量而不是再定义一次常量：那份常量已经存在于
    #: ``features/wordlist_feature.MATERIAL_WL_HITS``，在 core 里再写一份
    #: 就是"两份名单"，改一处漏一处。
    for key in ("wl_hits", MATERIAL_IMG_HITS):
        raw = materials.get(key)
        if isinstance(raw, (list, tuple)):
            found.extend(item for item in raw if isinstance(item, Mapping))
    return tuple(found)


def wordlist_summary(hits: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """合并文字、OCR 和图片黑名单的动作，只有勾选禁言的表才参与时长比较。"""
    actions: set[ActionKind] = set()
    severity = mute_seconds = 0
    names: list[str] = []
    for item in hits or ():
        if not isinstance(item, Mapping):
            continue
        actions.update(kind for kind in ACTION_ORDER if item.get(kind.value))
        severity = max(severity, int(item.get("severity") or 0))
        if item.get("mute"):
            mute_seconds = max(mute_seconds, int(item.get("mute_seconds") or 0))
        if item.get("name"):
            names.append(str(item["name"]))
    return {
        "matched": bool(hits),
        "actions": tuple(kind for kind in ACTION_ORDER if kind in actions),
        "severity": severity,
        "mute_seconds": mute_seconds,
        "names": tuple(names),
    }


def mute_seconds_for_decision(
    summary: Mapping[str, Any],
    *,
    strike_count: int,
    config: DecisionConfig,
) -> int:
    """本地表只用其勾选的固定时长。普通违规优先使用递增档位，未达阈值则用群固定时长。"""
    if summary.get("matched") or ActionKind.MUTE in tuple(summary.get("actions") or ()):
        seconds = max(0, int(summary.get("mute_seconds") or 0))
        cap = int(config.punish_max_seconds or 0)
        return min(seconds, cap) if cap > 0 else seconds
    if ActionKind.MUTE not in config.actions:
        return 0
    ladder = mute_seconds_for(strike_count, config)
    if ladder > 0:
        return ladder
    return max(0, int(config.mute_default_seconds or 0))


def table_decision(
    hits: Sequence[Mapping[str, Any]],
    *,
    severity: int = 0,
    category: str = "",
    reason: str = "",
    rule_names: tuple[str, ...] = (),
    suspect: bool = False,
) -> Decision:
    """本地命中按表处置，抢先执行与最终决策使用相同的动作集合。"""
    summary = wordlist_summary(hits)
    names = "、".join(str(n) for n in summary["names"]) or "（未命名）"
    return Decision(
        violated=True,
        severity=max(int(severity or 0), int(summary["severity"] or 0)),
        category=category or f"命中黑名单「{names}」",
        reason=reason or f"本地黑名单命中：{names}",
        actions=summary["actions"],
        rule_names=rule_names,
        suspect=suspect,
    )


def decide(
    results: Sequence[RuleResult],
    *,
    config: DecisionConfig,
    strike_count: int = 1,
    wordlist_hits: Sequence[Mapping[str, Any]] = (),
) -> Decision:
    """本地黑名单优先，普通违规受群阈值和勾选动作约束。次数只影响禁言时长。"""
    violations = [r for r in results or () if r.verdict is Verdict.VIOLATION]
    rule_names = tuple(r.rule for r in violations)
    if wordlist_hits:
        local = [r for r in violations if r.rule in (RULE_WORDLIST, RULE_IMAGE_BLACKLIST)]
        source = max(local, key=lambda r: (r.severity, r.rule), default=None)
        return table_decision(
            wordlist_hits,
            severity=source.severity if source else 0,
            category=source.category if source else "",
            reason=source.reason if source else "",
            rule_names=rule_names or (RULE_WORDLIST,),
        )

    if not violations:
        signal = next((r for r in results or () if r.verdict is Verdict.SUSPECT), None)
        if (signal is not None and ActionKind.NOTIFY in config.actions
                and ActionKind.NOTIFY in config.suspect_actions):
            return Decision(
                violated=False,
                severity=0,
                category=signal.category,
                reason=signal.reason,
                actions=(ActionKind.NOTIFY,),
                suspect=True,
            )
        return Decision.allow()

    top = max(violations, key=lambda r: (r.severity, r.rule))
    reached = top.severity >= config.min_severity
    return Decision(
        violated=reached,
        severity=top.severity,
        category=top.category,
        reason=top.reason,
        actions=config.actions if reached else (),
        rule_names=rule_names,
        suspect=any(r.suspect for r in violations),
    )
