"""原始记录的**导出渲染** —— 把记录行变成 json / jsonl / txt 文本。

从 ``features/webui_raw_view.py`` 拆出（那支超了 400 行预算）。
拆分边界按「**读数据 vs 排版输出**」划：本模块只做后者，不碰数据库，
因此可以脱离存储单独测（喂几行 dict 就能验三种格式）。

三种格式各自的取舍
------------------
* ``json``：一个对象，``_export`` 是导出头、``records`` 是记录数组。
  适合程序化处理与长期归档；
* ``jsonl``：**每行一条**，便于 ``grep`` / 逐行喂给别的工具；
  首行也是合法 JSON（导出头），所以整份文件仍可逐行解析；
* ``txt``：给人读的。把「送审全文」与「平台原始结构」分成两段，
  并标出"该条已被单条体积上限截断"。

⚠️ **导出头里必须写明筛选条件与是否截断**：一个不知来路、
也不知道全不全的导出文件，三天后毫无价值。这件事在本项目是硬要求
（禁止静默失效），所以它不是可选的装饰。
"""

from __future__ import annotations

import json
import time
from typing import Any, Mapping, Sequence

#: 导出格式 → ``(mime, 扩展名)``。
_EXPORT_FORMATS: Mapping[str, tuple[str, str]] = {
    "json": ("application/json", "json"),
    "jsonl": ("application/x-ndjson", "jsonl"),
    "txt": ("text/plain", "txt"),
}


#: 一次导出最多多少条。
#:
#: 为什么是 5000：单条原始结构**上限** 512KB，5000 条理论最坏 2.5GB —— 不能按
#: "条数 × 上限"估。实测一条聊天记录的结构约 4–15KB，5000 条约 20–75MB，
#: 是一次可接受的下载量。超过就明确告诉用户"被截断了、请缩小范围"。
MAX_EXPORT = 5000


def _fmt_ts(ts: Any) -> str:
    """时间戳 → 本地可读时间（txt 导出用）。取不到给 ``—``，绝不抛。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
    except Exception:
        return "—"


def build_raw_export(
    services: Mapping[str, Any],
    *,
    rows: Sequence[Mapping[str, Any]],
    truncated: bool,
    filters: Mapping[str, Any],
    fmt: str = "json",
) -> dict[str, Any]:
    """把导出内容**渲染成文本**，交给面板做 Blob 下载。

    为什么由后端渲染而不是把 JSON 交给前端拼：
    1. 三种格式（json / jsonl / txt）的取舍应该只有一处实现；
    2. 前端在沙箱 iframe 里，能少做一点就少做一点；
    3. 这样导出内容与 ``filters`` 一起返回，"这份文件是怎么筛出来的"可复现。

    ⚠️ **导出头里写明筛选条件与是否截断** —— 一个不知来路的 JSON 文件
    在三天后毫无价值，而带口径的文件仍然可追溯。
    """
    kind = str(fmt or "json").strip().lower()
    if kind not in _EXPORT_FORMATS:
        kind = "json"
    mime, ext = _EXPORT_FORMATS[kind]
    stamp = time.strftime("%Y%m%d-%H%M%S")
    headers = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "count": len(rows),
        "truncated": bool(truncated),
        "filters": {k: v for k, v in dict(filters).items()},
        "note": (
            "原始消息留痕导出。payload = 平台原始结构；rendered = 未截断的送审全文。"
            "含群聊原文，请按敏感数据处理。"
        ),
    }

    if kind == "json":
        text = json.dumps(
            {"_export": headers, "records": [dict(r) for r in rows]},
            ensure_ascii=False, indent=2, default=str,
        )
    elif kind == "jsonl":
        # 每行一条：便于 grep / 逐行喂给别的工具。首行是导出头（也是合法 JSON）。
        lines = [json.dumps({"_export": headers}, ensure_ascii=False, default=str)]
        lines.extend(json.dumps(dict(r), ensure_ascii=False, default=str) for r in rows)
        text = "\n".join(lines) + "\n"
    else:  # txt —— 给人读
        blocks: list[str] = [
            "N-Guard 原始消息导出",
            "=" * 70,
            f"生成时间：{headers['generated_at']}",
            f"记录条数：{headers['count']}" + ("（**已截断**，还有更多未导出）" if truncated else ""),
            f"筛选条件：{json.dumps(headers['filters'], ensure_ascii=False)}",
            "=" * 70,
        ]
        for index, row in enumerate(rows, start=1):
            blocks.append("")
            blocks.append(f"── #{index}  id={row.get('id')} ──────────────────────────")
            blocks.append(f"时间：{_fmt_ts(row.get('ts'))}")
            blocks.append(f"群标识：{row.get('group_ref')}")
            blocks.append(f"发送者：{row.get('sender_name')} [{row.get('sender_ref')}]")
            blocks.append(f"消息 id：{row.get('message_id')}　类型：{row.get('message_type')}")
            blocks.append(f"原始长度：{len(str(row.get('payload') or ''))} 字"
                          + ("（**该条已被单条体积上限截断**）" if row.get("truncated") else ""))
            blocks.append("")
            blocks.append("【送审全文（未截断）】")
            blocks.append(str(row.get("rendered") or "（空）"))
            blocks.append("")
            blocks.append("【平台原始结构】")
            blocks.append(str(row.get("payload") or "（空）"))
        text = "\n".join(blocks) + "\n"

    # 附加说明：导出被上限截断时必须让人**在文件里**也看得到
    return {
        "filename": f"n-guard-raw-{stamp}.{ext}",
        "mime": mime,
        "text": text,
        "chars": len(text),
        "count": len(rows),
        "truncated": bool(truncated),
        "headers": headers,
    }


