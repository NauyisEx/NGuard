"""上下文编号的容错解析 —— ``context_violations`` 的归一。

从 ``core/rules/llm_parse.py`` 拆出：它本该守住 190 行预算，而"把模型给的
上下文编号洗成可用的 1 起升序数组"这件事有独立的容错规则（缺失 / 畸形 /
越界 / 去重），与"主体判定字段的严格校验"是两件事，分开更好测也更好演进。

**本模块绝不抛异常。** 模型输出不可信，任何一个畸形编号都只能被丢弃并留痕，
不能让它把一次真实的判定带崩 —— 判定崩了就等于违规被放过去了。
"""

from __future__ import annotations

from typing import Any


def coerce_context_violations(
    value: Any, count: int, *, require: bool = False
) -> tuple[tuple[int, ...], str]:
    """把模型给的 ``context_violations`` 归一成**去重升序**的 1 起编号。

    容错是刻意的：模型经常给出 ``"2"``、``[2, "3"]``、``[[2]]``、``[0]``
    这类畸形值。处理原则：

    * 字段缺失 → 视为空数组；**但 ``require=True`` 时必须留痕**（见下）；
    * 不是数组 / 元素不是数字 / 编号越界（<1 或 >count）→ 丢弃该编号，
      返回一段可读的 note（**绝不抛异常、绝不崩**）；
    * 合法编号去重并升序返回 —— 顺序稳定，下游映射历史条目的行为才确定。

    ``require``：本条**判了违规、而且确实附带了上下文**时由调用方置 True。
    此时模型不给 ``context_violations`` 不再是"正常没有这个字段"，而是
    **"它忘了指认"** —— 后果是连带撤回静默失效（只撤当前那条）。

    真机教训（2026-10-04）
    ----------------------
    用户报「领导人姓名分开发的，为什么只撤了一条」。日志只能到
    ``recall_context=skipped``，而**成因被这里吞掉了**：原先"字段缺失不留痕"
    的理由是"非违规判定本来就不该有这个字段"——那个理由对非违规成立，
    对**违规+有上下文**恰恰相反：那正是最需要留痕的情形。
    """
    if value is None:
        if require:
            return (), "（本条判了违规且附带了上下文，但模型没有指认任何历史编号）"
        return (), ""
    if not isinstance(value, (list, tuple)):
        return (), "（context_violations 不是数组，已忽略）"

    kept: set[int] = set()
    dropped: list[str] = []
    for item in value:
        index = _index_or_none(item)
        if index is None:
            dropped.append(_short(item))
        elif index < 1 or index > int(count):
            dropped.append(str(index))
        else:
            kept.add(index)

    note = ""
    if dropped:
        note = "（已忽略无效的上下文编号：" + "、".join(dropped[:8]) + "）"
    return tuple(sorted(kept)), note


def _index_or_none(value: Any) -> int | None:
    """一个值能否当作编号 —— **bool 不算**（``True`` 会被当成 1 的陷阱）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and float(value).is_integer():
        return int(value)
    return None


def _short(value: Any) -> str:
    """把畸形值截成一小段用于留痕，避免 note 被超长内容淹没。"""
    text = repr(value)
    return text if len(text) <= 16 else text[:13] + "..."


__all__ = ["coerce_context_violations"]
