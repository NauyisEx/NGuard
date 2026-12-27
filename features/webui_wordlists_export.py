"""词表**导出渲染**（新词表系统）—— 把词表定义 + 词条渲染成 JSON / CSV 文本。

从 ``features/webui_wordlists_io.py`` 拆出（那支加完导入导出后 653 行，超 400 预算）。
拆分边界按「**导入 vs 导出**」划，与 ``webui_raw_view`` / ``webui_raw_export``
同一惯例：本模块只做"读出来 → 排版成文本"，不碰导入、不碰路由。

格式（唯一依据：设计 §6.1）
-------------------------
* **JSON**：``{"schema": "nguard.wordlist/v1", "exported_at": ..., "lists": [ {…, "words": […]} ]}``
  —— 完整、可原样导回（备份 / 换机器搬）。
* **CSV**：多表导出首列 ``list``，列 ``list,word,enabled,warn,match_level``；单表导出省略 ``list``，
  列 ``word,enabled,warn,match_level``。``match_level`` 为 ``-1`` 表示跟随全局。
  **UTF-8 带 BOM** —— 不带 BOM 时 Excel 打开中文乱码，是"导出了但没法用"最常见的原因。

⚠️ **导出只读**：不修改任何数据；超上限（词条数）时**截断并如实说明**。
"""

from __future__ import annotations

import csv
import io
import json
import re
import time
from typing import Any, Mapping

from core.wordlist_detectors import is_id_card_detector

#: 导出/导入共用的 JSON schema 标识（留字段便于以后演进）。
IMPORT_SCHEMA = "nguard.wordlist/v1"

#: 单次导出最多多少词（跨所有表）。
MAX_EXPORT_WORDS = 50_000


def _service(services: Mapping[str, Any], name: str) -> Any:
    return services.get(name)


def _safe_name(name: str) -> str:
    """文件名里用的安全名（保留中英文/数字/点划，其余换成下划线）。"""
    token = re.sub(r"[^\w\u4e00-\u9fff.-]+", "_", str(name or "").strip())
    return token or "wordlist"


def _stored_level(definition: Mapping[str, Any]) -> int:
    """词表**自己**的档位（``-1`` = 跟随全局）。读不到/坏值一律按跟随全局。

    ⚠️ 不许写 ``int(x or -1)``：严格档 ``0`` 会被当成假值吞掉。
    """
    try:
        return int(definition.get("match_level", -1))
    except (TypeError, ValueError):
        return -1


async def _entries_of(store: Any, list_id: int) -> list[dict[str, Any]]:
    """分页读出某份词表的**全部**词条（导出用；绝不一次拉爆）。"""
    lister = getattr(store, "list_entries", None)
    if not callable(lister):
        return []
    out: list[dict[str, Any]] = []
    offset = 0
    while True:
        rows, total = await lister(int(list_id), offset=offset, limit=500)
        if not rows:
            break
        out.extend(dict(r) for r in rows)
        offset += len(rows)
        if offset >= int(total):
            break
    return out


async def build_export(
    services: Mapping[str, Any], *, fmt: str = "json", list_id: int | None = None
) -> dict[str, Any]:
    """导出为 JSON / CSV 文本（交前端做 Blob 下载）。**只读**，超上限则截断并说明。"""
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "message": "存储未就绪，无法导出"}
    kind = str(fmt or "json").strip().lower()
    if kind not in ("json", "csv"):
        kind = "json"

    try:
        defs = [dict(d) for d in await store.list_defs()]
    except Exception as exc:
        return {"ready": False, "message": f"读取词表失败：{type(exc).__name__}"}
    if list_id:
        defs = [d for d in defs if int(d.get("id") or 0) == int(list_id)]
        if not defs:
            return {"ready": False, "message": f"找不到词表 id={list_id}"}
        if is_id_card_detector(defs[0]):
            return {"ready": False, "message": "内置规则不参与导出"}
    else:
        defs = [d for d in defs if not is_id_card_detector(d)]

    budget = MAX_EXPORT_WORDS
    truncated = False
    payload_lists: list[dict[str, Any]] = []
    csv_rows: list[tuple[str, str, str, str, str, str]] = []
    for definition in defs:
        entries = await _entries_of(store, int(definition["id"]))
        words: list[str] = []
        for row in entries:
            if budget <= 0:
                truncated = True
                break
            words.append(str(row.get("word") or ""))
            budget -= 1
        stored_level = _stored_level(definition)
        payload_lists.append({
            "name": str(definition.get("name") or ""),
            "enabled": bool(definition.get("enabled")),
            "recall": bool(definition.get("recall")),
            #: ★ 第 4 类后果：群内通知。导出**必须带上**它（否则导回去就丢了 —— 静默少一项）。
            "warn": bool(definition.get("warn")),
            "notify": bool(definition.get("notify")),
            "mute": bool(definition.get("mute")),
            "mute_seconds": int(definition.get("mute_seconds") or 0),
            "severity": int(definition.get("severity") or 0),
            "global_scope": bool(definition.get("global_scope")),
            "targets": [str(t) for t in (definition.get("targets") or [])],
            #: ★ 匹配档位：``-1`` = 跟随全局。导出必须带上，否则导回去静默变回跟随。
            "match_level": stored_level,
            #: ★ v0.71.0：文字词表的图片 OCR 开关。导出必须带上，否则导回去静默变回不勾。
            "ocr_image_text": bool(definition.get("ocr_image_text")),
            "words": words,
        })
        for row in entries[: len(words)]:
            csv_rows.append((
                str(definition.get("name") or ""),
                str(row.get("word") or ""),
                "1" if row.get("enabled", True) else "0",
                "1" if definition.get("warn") else "0",
                str(stored_level),
                "1" if definition.get("ocr_image_text") else "0",
            ))

    stamp = time.strftime("%Y%m%d-%H%M%S")
    #: v0.71.0：只有导出集合里真的启用了 OCR 时才加最后一列。
    #: 这样既有 CSV 消费者（以及老测试的列序契约）在默认 OCR=0 时完全不变；
    #: 有 OCR 数据时列尾多一个 ``ocr_image_text``，导入侧可选识别。
    include_ocr_column = any(bool(d.get("ocr_image_text")) for d in defs)
    if kind == "json":
        body = json.dumps(
            {"schema": IMPORT_SCHEMA, "exported_at": time.time(), "lists": payload_lists},
            ensure_ascii=False, indent=2,
        )
        mime = "application/json"
        filename = f"nguard-wordlists-{stamp}.json"
    else:
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        if list_id:
            head = ["word", "enabled", "warn", "match_level"]
            if include_ocr_column:
                head.append("ocr_image_text")
            writer.writerow(head)
            for _name, word, enabled, warn, level, ocr in csv_rows:
                row = [word, enabled, warn, level]
                if include_ocr_column:
                    row.append(ocr)
                writer.writerow(row)
            filename = f"nguard-{_safe_name(defs[0].get('name'))}.csv"
        else:
            head = ["list", "word", "enabled", "warn", "match_level"]
            if include_ocr_column:
                head.append("ocr_image_text")
            writer.writerow(head)
            for name, word, enabled, warn, level, ocr in csv_rows:
                row = [name, word, enabled, warn, level]
                if include_ocr_column:
                    row.append(ocr)
                writer.writerow(row)
            filename = f"nguard-wordlists-{stamp}.csv"
        # ★ BOM：不带它 Excel 打开中文就是乱码（"导出了但没法用"的头号原因）。
        body = "\ufeff" + buf.getvalue()
        mime = "text/csv"

    total = sum(len(item["words"]) for item in payload_lists)
    return {
        "ready": True,
        "format": kind,
        "filename": filename,
        "mime": mime,
        "text": body,
        "chars": len(body),
        "count": total,
        "lists": len(payload_lists),
        "truncated": truncated,
        "limits": {"words": MAX_EXPORT_WORDS},
        "message": "",
    }


__all__ = ["IMPORT_SCHEMA", "MAX_EXPORT_WORDS", "build_export"]
