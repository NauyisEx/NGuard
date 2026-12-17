"""自检台的「送审留痕」 —— **只在自检模式下工作**，正常流量零开销、零泄漏。

为什么用 contextvar 而不是模块级 list
------------------------------------
自检是"用户点一下发一条"的交互操作，但同一个进程里**可能同时有真实群消息在判** ——
共用一个 list 会把两者的材料混在一起，后果是**把群里的真话显示到测试面板上**。
contextvar 天然按协程隔离：自检那条链路自己 set/reset，正常流量拿到的永远是默认值
``None``，一个字节都不会被记。

为什么单独一个文件
----------------
``llm.py`` 贴着 260 行预算（只剩十几行），而"要不要把这次送审记下来"是**独立职责** ——
它不参与任何判定。按项目纪律：逻辑膨胀要拆分，不抬预算。
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

#: 当前是否有自检台在收集。``None``（默认）= 没有人看，也就是**正常流量**。
_TRACE: ContextVar[list[dict[str, Any]] | None] = ContextVar(
    "nguard_llm_trace", default=None
)

#: 单次自检最多记几条。自检只判一条消息，正常只会有一条 ——
#: 这个上限纯属防御（万一某条路径触发多次送审，也不至于无限增长）。
MAX_ENTRIES = 8

#: 单个字段的展示上限（字符）。**截断必须如实标注**，
#: 否则面板上看到的就是"以为完整、其实被砍过"的东西 —— 那比不显示更误导。
FIELD_MAX = 20000


def begin() -> Any:
    """开始收集，返回 token（结束时交给 :func:`end`）。"""
    return _TRACE.set([])


def end(token: Any) -> list[dict[str, Any]]:
    """结束收集并**必然 reset**（不留副作用），返回收集到的记录。

    ⚠️ reset 失败**一律不抛** —— 记录已经拿到了，reset 只影响"之后的收集"。
    而且实践中真会失败：``reset`` 对非 Token 参数抛的是 ``TypeError``
    （不是 ValueError/LookupError），调用方在异常路径上随手传个 ``None`` 就炸了。
    """
    records = _TRACE.get() or []
    try:
        _TRACE.reset(token)
    except Exception as exc:
        from ..log import get_logger

        get_logger().warning(
            "[N-Guard] 自检留痕的 token 无法复位（%s）—— 后续计数可能受影响",
            type(exc).__name__,
        )
    return records


def note_call(
    *, system_prompt: str, prompt: str, provider_id: str, image_count: int
) -> None:
    """记一次「送了什么」。**不在自检模式时什么都不做**。"""
    records = _TRACE.get()
    if records is None or len(records) >= MAX_ENTRIES:
        return
    records.append(
        {
            "provider_id": str(provider_id or ""),
            #: **实际调通**的模型，由 :func:`note_used` 在调用返回后回填。
            #: 与 ``provider_id``（配置里的首选）**是两件事** —— 降级生效时两者不同，
            #: 面板必须显示这一个，否则会把"降级后的模型判的"记成"首选判的"。
            "used_provider_id": "",
            "system_prompt": _clip(system_prompt),
            "prompt": _clip(prompt),
            "image_count": int(image_count),
            "reply": None,
        }
    )


def note_used(provider_id: str) -> None:
    """回填**实际调通**的模型标识（降级生效时与首选不同）。

    为什么必须回填、不能只看首选
    ----------------------------
    2026-10-15 真机：首选 Deepseek 挂了，实际是降级链上的 GLM 判的，而测试台显示的
    仍是 Deepseek —— 因为 :func:`note_call` 在**调用前**记的是"打算用谁"。
    "配置里配了谁"与"这次到底是谁判的"是两个问题，用户看面板要的是后者。

    ⚠️ 必须由**调用方**把实际值传进来（``ChainLlm.chat_ex`` 的第三个返回值），
    **不许**去读进程级的 ``last_used``：并发判定时那个值会被别的消息覆盖，
    会把 A 消息的结论记到 B 消息头上。
    """
    records = _TRACE.get()
    if not records:
        return
    records[-1]["used_provider_id"] = str(provider_id or "")


def note_reply(reply: Any) -> None:
    """记「收到了什么」（原始文本，未经解析）。"""
    records = _TRACE.get()
    if not records:
        return
    records[-1]["reply"] = None if reply is None else _clip(str(reply))


def _clip(text: str) -> str:
    token = str(text or "")
    if len(token) <= FIELD_MAX:
        return token
    return token[:FIELD_MAX] + f"\n……（已截断，原文共 {len(token)} 字）"


__all__ = ["begin", "end", "note_call", "note_reply", "note_used"]
