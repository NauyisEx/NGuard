"""上下文审核功能 —— 识别「把违规话拆成多条发」。

这个功能又一次检验了扩展点的成色：它需要

* 一个新服务（``history``）—— ``provide`` 自带；
* **两个新阶段**：上下文采集必须插在「采集」之后、「判定」之前；
  撤回目标必须插在「判定」之后、「决策」之前（采集时还不知道谁违规，
  旧实现因此在采集阶段就把历史全当目标，退化成"一股脑撤回"）。
  这次触发了一个真实的扩展点缺口：原来的 ``add_stage`` 只支持**追加**，
  而追加会让上下文采集跑在「记录」之后，等于永远拿不到上下文。

  于是先给扩展点补上了 ``after=`` / ``before=`` 定位插入（见
  ``core/features.py``）。**这正是本项目那条规矩的又一次实战：
  撞到"必须改主干"时，先补扩展点。**

* 一个新动作（连带撤回）—— ``add_action`` 即可，无需改动。

两条独立的开关
--------------

* ``enable_context_review``：把历史发言**送进模型**（识别拆条绕过）；
* ``recall_context``：判违规后**只把被判定参与违规的那几条**历史撤回
  （治"后半部分还挂着"，而不是把带进来的历史全删）。

两者可以独立开启 —— 只想"判得更准"就开前者，还想"撤得更干净"再开后者。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import review_defaults as defaults
from core import keys
from core.actions.recall_context import DEFAULT_MAX_TARGETS, RecallContextAction
from core.features import FeatureContext, FeatureSpec
from core.stages_context import ContextCollectStage, ContextTargetStage
from infra.history import (
    DEFAULT_MAX_PER_SENDER,
    DEFAULT_TTL_SECONDS,
    MessageHistory,
)

CONTEXT_CONFIG_KEYS: tuple[str, ...] = (
    keys.ENABLE_CONTEXT_REVIEW,
    keys.CONTEXT_MESSAGE_COUNT,
    keys.CONTEXT_WINDOW_SECONDS,
    keys.RECALL_CONTEXT,
    keys.ADV_RECALL_CONTEXT_MAX,
    keys.ADV_HISTORY_MAX_PER_SENDER,
    keys.ADV_HISTORY_TTL_SECONDS,
    keys.ADV_LIMITS_MAX_TEXT_CHARS,
)


def provide(ctx: FeatureContext) -> None:
    ctx.provide("history", _build_history)


def _build_history(services: Mapping[str, Any]) -> MessageHistory:
    settings = services.get("settings")
    if settings is None:
        return MessageHistory(enabled=False)
    history = MessageHistory(clock=services.get("clock"))
    configure_history(history, settings)
    return history


def configure_history(history: MessageHistory, settings: Any) -> None:
    history.configure(
        max_per_sender=settings.get_int(
            keys.ADV_HISTORY_MAX_PER_SENDER,
            DEFAULT_MAX_PER_SENDER,
            minimum=1,
        ),
        ttl_seconds=settings.get_int(
            keys.ADV_HISTORY_TTL_SECONDS,
            DEFAULT_TTL_SECONDS,
            minimum=60,
        ),
        text_len=settings.get_int(
            keys.ADV_LIMITS_MAX_TEXT_CHARS, defaults.TEXT_CHARS, minimum=64),
    )


async def _load_history_settings(services: Mapping[str, Any]) -> None:
    history = services.get("history")
    settings = services.get("settings")
    if isinstance(history, MessageHistory) and settings is not None:
        configure_history(history, settings)


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*CONTEXT_CONFIG_KEYS)
    ctx.on_startup("history_settings", _load_history_settings)

    history = ctx.service("history")
    if history is None:
        ctx.warn("历史服务不可用，上下文审核功能已跳过")
        return

    # 采集插在「采集」之后、「判定」之前 —— 判定阶段才能拿到上下文。
    ctx.add_stage(ContextCollectStage(history), after="collect")
    # 撤回目标插在「判定」之后、「决策」之前 —— 此时才知道谁违规，
    # 也才可能只挑出**参与违规的那几条**历史（而不是把带进来的全撤）。
    #: 2026-11-04：不再注入内容黑名单复扫 —— 本地命中不应连带撤回历史；
    #: 语义判定（LLM）仍按模型指认/窗口选择目标。
    ctx.add_stage(ContextTargetStage(), after="judge")
    # 连带撤回与普通撤回同属 RECALL 类别，由决策层统一决定是否执行。
    ctx.add_action(RecallContextAction(max_targets=DEFAULT_MAX_TARGETS))


CONTEXT_FEATURE = FeatureSpec(
    name="context",
    provide=provide,
    install=install,
    description="上下文审核：附带同一发送者近期发言，识别拆条绕过；支持连带撤回",
)


__all__ = [
    "CONTEXT_CONFIG_KEYS",
    "CONTEXT_FEATURE",
    "install",
    "provide",
]
