"""判定留痕落库（`judge_calls`）—— 让「原始记录」点开就能看到模型返回了什么。

为什么需要它（用户原话）
------------------------
「其实大模型也会返回内容，比如判定依据啊、判定结果之类的。但这个我们似乎没有落盘，
数据与日志那里也没有详细内容。建议把大模型返回原始内容也加进原始记录里那一页，
点击某条记录展开可以查看。方便后期了解大模型的判定。」

现状核实（2026-10-18）：回复原文在 `core/rules/llm.py` 里解析完就丢了，
只有**违规**消息的 `reason`（截断到 256 字）进了 `violations`；
**合规消息一条记录都没有**。自检台的 `llm_trace` 只在自检模式下收集。

本功能做的事
------------
* 规则层把「这次调用」的事实挂到 `ctx.extra["llm_calls"]`（core 不碰 IO）；
* `JudgeStage` 搬进 `context.materials["llm_calls"]`；
* **本阶段的 `JudgeTraceStage`**（`after="judge"`）按配置落库到 `judge_calls`。

四条不许含糊的口径
------------------
1. **合规也记**（否则"为什么没处理"永远只能答到"模型判了不违规"）；
2. **没判也要记**（短路 / 没配模型 / 断网）—— 否则"没有记录"会与"判为合规"长得一模一样；
3. **自检 / 模拟一行都不写**（复用 `selftest` / `simulate` 判据，与 `raw_archive` 同一口径）；
4. **截断可见**：原文超上限就截，并记下原文总长度，界面上标「已截断」。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from core.context import ReviewContext
from core.features import FeatureContext, FeatureSpec
from core.stages import StageResult

#: 本功能读的配置键（面板字段清单由内部设置 schema 决定，这里只登记依赖）。
JT_CONFIG_KEYS = (
    keys.ADV_JUDGE_TRACE_ENABLE,
    keys.ADV_JUDGE_TRACE_KEEP_REPLY,
    keys.ADV_JUDGE_TRACE_MAX_CHARS,
    keys.ADV_JUDGE_TRACE_MAX_CALLS,
)

DEFAULT_TRACE_ENABLE = True
DEFAULT_KEEP_REPLY = True
DEFAULT_MAX_CHARS = 8000
DEFAULT_MAX_CALLS = 8
#: 配置读不到时的兜底上限（防止有人把键删了/写坏后无限写库）。
HARD_MAX_CHARS = 60_000


def _get_bool(settings: Any, key: str, default: bool) -> bool:
    if settings is None:
        return default
    try:
        return bool(settings.get_bool(key, default))
    except Exception:  # noqa: BLE001 配置读炸不许影响审核
        return default


def _get_int(settings: Any, key: str, default: int, *, low: int, high: int) -> int:
    if settings is None:
        return default
    try:
        return max(low, min(int(settings.get_int(key, default, minimum=low, maximum=high)),
                            high))
    except Exception:  # noqa: BLE001
        return default


def _skip_reason_of(context: ReviewContext) -> str:
    """判定**没发生**时，为什么。从既有诊断里取，**不新造一套原因码**。"""
    for note in getattr(context, "diagnostics", ()) or ():
        text = str(note)
        if text.startswith("judge:llm_skipped:"):
            #: ⚠️ 这里刻意**不复用**诊断前缀 `judge:llm_skipped:`：
            #: 诊断记账码有一套强制的"三张清单显式登记"门禁（见 core/raw_sink.py），
            #: 而这是**数据库里的原因码**，属于另一套词汇。混用会让门禁去追
            #: 一个根本不是"跳过路线"的字符串。
            return "llm_not_called:" + text[len("judge:llm_skipped:"):]
    #: 兜底：连诊断都没有 ⇒ 判定阶段压根没跑到（例如更早的短路）。
    return "not_judged"


class JudgeTraceStage:
    """把 `materials["llm_calls"]` 落库；没有调用时写一行"没判 + 原因"。"""

    name = "judge_trace"
    enabled_path = None

    def __init__(self, store: Any = None) -> None:
        self._store = store

    async def run(self, context: ReviewContext) -> StageResult:
        #: ★ 自检 / 模拟**必须短路**：测试台的承诺是"不落记录"。
        #: 与 `RawArchiveStage` 用**同一个判据**（不新造开关），且跳过必须可见。
        if bool(getattr(context, "selftest", False)) or bool(
            getattr(context, "simulate", False)
        ):
            which = "simulate" if getattr(context, "simulate", False) else "selftest"
            return StageResult.cont(context.note(f"judge_trace:skipped:{which}"))

        settings = getattr(context, "settings", None)
        if not _get_bool(settings, keys.ADV_JUDGE_TRACE_ENABLE, DEFAULT_TRACE_ENABLE):
            return StageResult.cont(context.note("judge_trace:skipped:disabled"))
        if self._store is None:
            return StageResult.cont(context.note("judge_trace:no_store"))

        keep_reply = _get_bool(settings, keys.ADV_JUDGE_TRACE_KEEP_REPLY, DEFAULT_KEEP_REPLY)
        max_chars = _get_int(
            settings, keys.ADV_JUDGE_TRACE_MAX_CHARS, DEFAULT_MAX_CHARS,
            low=200, high=HARD_MAX_CHARS,
        )
        max_calls = _get_int(
            settings, keys.ADV_JUDGE_TRACE_MAX_CALLS, DEFAULT_MAX_CALLS, low=1, high=50
        )

        envelope = context.envelope
        base = {
            "ts": float(getattr(context, "now", 0.0) or 0.0),
            "platform": str(getattr(envelope, "platform", "") or ""),
            "platform_id": str(getattr(envelope, "platform_id", "") or ""),
            "group_ref": str(getattr(envelope, "group_ref", "") or ""),
            "message_id": str(getattr(envelope, "message_id", "") or ""),
            "message_ts": float(getattr(envelope, "timestamp", 0.0) or 0.0),
            "source": "live",
        }

        materials = context.materials if isinstance(context.materials, Mapping) else {}
        calls = list(materials.get("llm_calls") or ())
        written = 0
        if not calls:
            #: **没判也要留一行** —— 否则界面上"没有记录"= "判为合规"，那是假成功。
            await self._store.add_judge_call(
                **base, ok=False, reason=_skip_reason_of(context), reply=""
            )
            written = 1
        else:
            for raw in calls[:max_calls]:
                if not isinstance(raw, Mapping):
                    continue
                row = dict(base)
                row.update({k: raw.get(k) for k in (
                    "call_ts", "latency_ms", "provider_id", "used_provider_id",
                    "reason", "ok", "image_count", "parsed_ok", "violation",
                    "severity", "category", "judge_reason",
                )})
                text = str(raw.get("reply") or "")
                if not keep_reply:
                    #: 关掉"存原文"时**仍然记长度** —— 界面上要能说"模型回了 N 字，按设置未保存"。
                    row["reply"] = ""
                    row["reply_chars"] = len(text)
                    row["reply_truncated"] = False
                else:
                    row["reply_chars"] = len(text)
                    if len(text) > max_chars:
                        row["reply"] = text[:max_chars]
                        row["reply_truncated"] = True
                    else:
                        row["reply"] = text
                        row["reply_truncated"] = False
                await self._store.add_judge_call(**row)
                written += 1

        updated = context
        dropped = max(0, len(calls) - max_calls)
        if dropped:
            #: 超上限必须**说出来**（本项目纪律：截断要有信号），且界面上要显示。
            updated = updated.note(f"judge_trace:dropped:{dropped}")
        return StageResult.cont(updated.note(f"judge_trace:written:{written}"))


def install(ctx: FeatureContext) -> None:
    ctx.declare_keys(*JT_CONFIG_KEYS)
    #: 挂在 judge 之后：那时 `materials["llm_calls"]` 才有内容。
    ctx.add_stage(JudgeTraceStage(store=ctx.service("store")), after="judge")


JUDGE_TRACE_FEATURE = FeatureSpec(
    name="judge_trace",
    install=install,
    description="判定留痕：把大模型返回的原文与解析结果落盘，供「原始记录」点开查看",
)


__all__ = ["JUDGE_TRACE_FEATURE", "JudgeTraceStage", "install"]
