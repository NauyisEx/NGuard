"""上下文阶段 —— 「同一发送者的近期发言」的采集与**选择性连带撤回**。

为什么拆成独立模块
------------------
原实现把上下文采集塞在 ``core/stages_builtin.py`` 里，且在**采集阶段**就把
"本次送审的历史"全部当成撤回目标 —— 但那时根本还不知道哪几条违规。
把目标生成挪到判定之后需要新增一个阶段，两个阶段合起来会把
``stages_builtin.py`` 顶出行数预算；按项目规矩**逻辑膨胀要拆文件**，
于是把"上下文"这条线整条搬到这里。

两个阶段
--------
* :class:`ContextCollectStage`（插在 collect 之后、judge 之前）：
  取同一发送者的近期发言，既送进提示词（纯文本），也保留结构化条目供回指；
* :class:`ContextTargetStage`（插在 judge 之后、decide 之前）：
  依据**判定结论**挑出真正需要连带撤回的那几条历史。

三条不能动摇的原则
------------------
1. **绝不把带进来的历史全撤。** 没有目标时保持空并留痕 ——
   全撤会连用户正常的聊天记录一起删掉，那比"不撤"严重得多。
2. **判定对象是当前消息。** 历史只是背景；只有被指认参与违规的才撤。
3. **本地正则可以复扫，内容黑名单不触发连带撤回（2026-11-04 用户真机要求）。**
   语义判定（LLM）仍按模型指认/窗口选择目标；内容黑名单/图片黑名单这类
   本地命中只撤当前消息，不能因为一条黑名单命中就撤同一发送者最近 N 条。
4. **窗口内全撤只由语义判定触发**；本地命中即使开了 window 也不扩散。
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Mapping

from .context import ReviewContext
from . import keys
from .models import RecallTarget, RuleContext, Verdict
from .policy import RECALL_SCOPE_WINDOW
#: ★ v0.64.0：词表规则名从 `"wordlist_blacklist"` 变成 `"wordlist"`（词表是实体、不再按 kind 分规则）。
#: 这里原先**写死了旧名** ⇒ 复扫门**永远不成立** ⇒ 连带撤回的"本地规则复扫"永久失效，
#: 而且**不报错**（典型的静默断裂：功能少做了一部分，没人知道）。
#: ⇒ 一律用常量，别再出现字面量。
from .rule_names import RULE_LLM
from .rules.regex import RegexRule
from .stages import StageResult

#: 送进提示词的历史文本（与模型看到的 ``#N`` 编号一一对应）。
CONTEXT_TEXTS_KEY = "context"
#: 结构化历史条目（含 message_id / timestamp / sender_name），供撤回回指。
#: **刻意与文本分开存**：message_id 绝不能被渲染进提示词（见 build_judge_prompt）。
CONTEXT_ENTRIES_KEY = "context_entries"

#: 可以对**任意文本**重放的本地规则 —— 它们的匹配逻辑全在 ``evaluate`` 里，
#: 因此直接复用规则对象即可，不需要另写一套匹配代码。
_RESCAN_RULE_FACTORIES: dict[str, Callable[[], Any]] = {
    "regex": RegexRule,
}


# ---------------------------------------------------------------------------
# 采集
# ---------------------------------------------------------------------------


class ContextCollectStage:
    """上下文采集阶段 —— 补上「同一发送者的近期发言」。

    为什么需要它：把一句违规话拆成几条发（「你」「是」「傻」「子」），
    每一条单独看都没问题，**任何逐条判定的方案都抓不到**。

    ⚠️ **记账（``history.remember``）已从这里搬走**，搬到
    :func:`core.history_sink.remember_message`，由 ``GuardPipeline`` 在
    **分发之前**调用。原因（真机教训 2026-10-04）：本阶段在**分发之后**才跑，
    而"复读去重 / 豁免 / 未配置群"这些门都在分发层就返回了 —— 于是被跳过的
    消息**不进历史**，判后面那条时模型看不到前面的发言，连带撤回必然失效
    （用户原话：「为什么现在完全不撤回了」）。
    「跳过」是判定层的事，「这条消息存在过」是事实层的事，两者不该互相污染。

    本阶段现在只**读**历史：``recent(before=本条时间戳)`` 是**严格早于**，
    所以即便本条已在历史里，也不会混进自己的上下文。

    ⚠️ 本阶段**不生成** ``recall_targets``。采集时还不知道谁违规，
    任何"把带进来的历史都当成撤回目标"的做法都是一股脑撤回。
    目标生成见 :class:`ContextTargetStage`。
    """

    name = "context"
    enabled_path = None

    def __init__(self, history: Any = None) -> None:
        self._history = history

    async def run(self, context: ReviewContext) -> StageResult:
        history = self._history
        if history is None:
            return StageResult.cont(context.note("context:no_history"))

        policy = context.policy
        if not policy.context_enabled:
            return StageResult.cont(context)
        try:
            entries = history.recent(
                platform_id=context.envelope.platform_id,
                group_ref=context.envelope.group_ref,
                sender_ref=context.envelope.sender_ref,
                limit=policy.context_message_count,
                window_seconds=policy.context_window_seconds,
                before=context.envelope.timestamp,
            )
        except Exception as exc:
            return StageResult.cont(
                context.note(f"context:failed:{type(exc).__name__}")
            )

        if not entries:
            return StageResult.cont(context)

        # 文本与结构化条目必须**成对**保留：模型填的 #N 直接按下标回指到条目，
        # 一旦两者错位，撤掉的就会是另一条历史。
        texts: list[str] = []
        kept: list[Any] = []
        # 历史单独使用一份合成文本预算，不挤占当前消息。只保留连续的最近发言，
        # 并让送审编号、连带撤回目标始终指向同一条消息。
        budget = policy.collect_max_audit_chars
        remaining = budget
        for entry in reversed(entries):
            text = str(getattr(entry, "text", ""))
            if not text.strip():
                continue
            if budget > 0 and len(text) > remaining:
                context = context.note(f"context:over_limit:{len(entries) - len(kept)}")
                break
            texts.append(text)
            kept.append(entry)
            remaining -= len(text)
        if not kept:
            return StageResult.cont(context)

        materials = dict(context.materials)
        materials[CONTEXT_TEXTS_KEY] = tuple(reversed(texts))
        materials[CONTEXT_ENTRIES_KEY] = tuple(reversed(kept))
        return StageResult.cont(
            context.evolve(materials=materials).note(f"context:collected:{len(kept)}")
        )


# ---------------------------------------------------------------------------
# 撤回目标
# ---------------------------------------------------------------------------


class ContextTargetStage:
    """判定之后挑选「被判定参与违规」的历史条目作为连带撤回目标。

    必须插在 judge 之后（要读规则结论）、decide / act 之前（act 要读目标）。

    目标来源：

    1. **模型指认**：语义判定规则把 ``context_violations`` 写进 ``RuleResult``，
       这里按下标映射回历史条目；
    2. **本地正则复扫**：正则命中时模型可能没被调用，用触发本次违规的正则
       重扫历史文本，命中的也算（**内容黑名单不复扫**，见 2026-11-04 用户要求）。

    窗口内全撤（``recall_context_scope=window``）只允许由**语义判定**触发；
    本地命中即使开了 window 也不扩散。

    没有目标时**保持空**并留痕，绝不退回"撤全部"。
    """

    name = "context_targets"
    enabled_path = None

    def __init__(self) -> None:
        pass

    async def run(self, context: ReviewContext) -> StageResult:
        if not context.policy.recall_context:
            return StageResult.cont(context.note("context_targets:disabled"))

        entries = _entries_of(context.materials)
        if not entries:
            return StageResult.cont(
                context.note("recall_context:no_violating_history")
            )

        if not _has_violation(context.rule_results):
            # 本次没有任何规则判违规 —— 不该撤任何东西（普通撤回也不会执行）。
            return StageResult.cont(context)

        semantic = _has_semantic_violation(context.rule_results)
        selected = _model_indices(context.rule_results, len(entries)) if semantic else set()
        rescan_hits, notes = await self._rescan(context, entries)
        selected |= rescan_hits
        #: ★ 2026-11-04（用户真机）：**只有语义判定能触发窗口内全撤**。
        #: 内容黑名单/图片黑名单这类本地命中只应撤当前消息；以前这里无条件
        #: 按 window 选全部历史，于是“一条黑名单消息撤了同一发送者最近 N 条”。
        #: 本地正则仍保留复扫（只撤真正命中正则的历史），但不再扩散到整个窗口。
        if semantic and (
            getattr(context.policy, keys.RECALL_CONTEXT_SCOPE, RECALL_SCOPE_WINDOW)
            == RECALL_SCOPE_WINDOW
        ):
            selected |= set(range(1, len(entries) + 1))
            notes.append(f"recall_context:scope_window:{len(entries)}")
        elif not semantic:
            notes.append("recall_context:local_only_no_collateral")

        updated = context
        for note in notes:
            updated = updated.note(note)

        targets = _build_targets(entries, selected, context.now)
        if not targets:
            # **绝不退回"撤全部"。** 没有可撤的目标是正常结果（模型没指认、
            # 历史里也没复扫命中），如实留痕即可 —— 全撤会误删正常聊天记录。
            return StageResult.cont(
                updated.note("recall_context:no_violating_history")
            )
        return StageResult.cont(
            updated.evolve(recall_targets=targets).note(
                f"recall_context:targets:{len(targets)}"
            )
        )

    async def _rescan(
        self, context: ReviewContext, entries: tuple[Any, ...]
    ) -> tuple[set[int], list[str]]:
        """用触发本次违规的本地规则复扫历史文本，返回命中的编号与留痕。"""
        names = _triggered_local_rules(context.rule_results)
        if not names:
            return set(), []

        hits: set[int] = set()
        notes: list[str] = []
        for name in sorted(names):
            factory = _RESCAN_RULE_FACTORIES.get(name)
            if factory is None:
                continue
            rule = factory()
            for index, entry in enumerate(entries, start=1):
                text = str(getattr(entry, "text", ""))
                if not text.strip():
                    continue
                try:
                    outcome = await rule.evaluate(
                        replace(context.envelope, text=text),
                        _rule_ctx(context, {"audit_text": text}),
                    )
                except Exception as exc:
                    # 单个规则重放失败不能拖垮整条流水线，但必须留痕。
                    notes.append(
                        f"recall_context:rescan_failed:{name}:{type(exc).__name__}"
                    )
                    continue
                if getattr(outcome, "verdict", None) is Verdict.VIOLATION:
                    hits.add(index)
        return hits, notes


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------


def _entries_of(materials: Any) -> tuple[Any, ...]:
    if not isinstance(materials, Mapping):
        return ()
    raw = materials.get(CONTEXT_ENTRIES_KEY)
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(raw)


def _has_violation(results: Any) -> bool:
    for result in results or ():
        if getattr(result, "verdict", None) is Verdict.VIOLATION:
            return True
    return False


def _has_semantic_violation(results: Any) -> bool:
    """是否由**语义判定**（LLM）判了违规。

    连带撤回的“窗口内全撤”只允许由语义判定触发；内容黑名单/图片黑名单等
    本地命中只能撤当前消息（用户 2026-11-04 真机要求）。
    """
    for result in results or ():
        if getattr(result, "verdict", None) is not Verdict.VIOLATION:
            continue
        if str(getattr(result, "rule", "")) == RULE_LLM:
            return True
    return False


def _model_indices(results: Any, count: int) -> set[int]:
    """只取**语义判定**指认的历史编号（再次校验范围，防御性）。

    解析层已经做过一次容错，这里再兜一层：即便上游塞进越界值，
    本阶段也只会忽略它，而不会 IndexError 让整条流水线崩掉。
    """
    found: set[int] = set()
    for result in results or ():
        if getattr(result, "verdict", None) is not Verdict.VIOLATION:
            continue
        if str(getattr(result, "rule", "")) != RULE_LLM:
            continue
        for index in getattr(result, "context_violations", ()) or ():
            if isinstance(index, int) and not isinstance(index, bool) and 1 <= index <= count:
                found.add(index)
    return found


def _triggered_local_rules(results: Any) -> set[str]:
    names: set[str] = set()
    for result in results or ():
        if getattr(result, "verdict", None) is not Verdict.VIOLATION:
            continue
        name = str(getattr(result, "rule", ""))
        #: 内容黑名单（wordlist）不再复扫历史 —— 用户 2026-11-04 明确：
        #: 一条消息命中黑名单，不应连带撤同一发送者最近 N 条。
        if name in _RESCAN_RULE_FACTORIES:
            names.add(name)
    return names


def _rule_ctx(context: ReviewContext, materials: dict[str, Any]) -> RuleContext:
    """为重放构造一个只读规则上下文。

    与 :class:`core.stages_builtin.JudgeStage` 的构造保持一致：
    设置 / 策略 / 时间 / 历史计数 / 运行期依赖都从同一份上下文取。
    """
    extra = context.extra if isinstance(context.extra, Mapping) else {}
    return RuleContext(
        settings=context.settings,
        policy=context.policy,
        now=context.now,
        group_strike_count=max(0, context.strike_count - 1),
        extra=extra,
        materials=materials,
    )


def _build_targets(
    entries: tuple[Any, ...], indices: set[int], now: float
) -> tuple[RecallTarget, ...]:
    targets: list[RecallTarget] = []
    for index in sorted(indices):
        if not 1 <= index <= len(entries):
            continue
        entry = entries[index - 1]
        message_id = str(getattr(entry, "message_id", ""))
        if not message_id:
            # 没有 message_id 就撤不了；不静默，交给调用方看 note。
            continue
        timestamp = float(getattr(entry, "timestamp", now) or now)
        targets.append(
            RecallTarget(
                message_id=message_id,
                age_seconds=max(0.0, float(now) - timestamp),
                text=str(getattr(entry, "text", "")),
            )
        )
    return tuple(targets)


__all__ = [
    "CONTEXT_ENTRIES_KEY",
    "CONTEXT_TEXTS_KEY",
    "ContextCollectStage",
    "ContextTargetStage",
]
