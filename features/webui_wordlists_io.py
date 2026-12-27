"""词表**导入**（新词表系统）—— 解析 / 预演 / 落库。

从 ``features/webui_wordlists_io.py`` 拆出导出侧后仍超 400 预算 ⇒ 本文件继续压缩。
边界：**导入在本文件、导出在** :mod:`features.webui_wordlists_export`；
路由层（``webui_wordlists_routes``）只做"读参数 → 调这里 → 包信封"。

格式（依据：设计 §6）：接受 **JSON / CSV / TXT**，**按内容自动识别**（不靠扩展名）；
**两步走**（预演=纯只读 → 落库）；**按名字对齐**（同名并入 / 新名新建）；
默认**只并入不删除**，显式 ``replace`` 才替换（并如实报删了几条）。

★ 试算收口在匹配层：``WordMatcher.preview_hits_for_words(words, texts=…)``
（``infra/wordlist.py`` 新增），它和 ``preview_hits`` 共用同一份扫描循环与命中口径。
⇒ **本模块只调它**，绝不自建自动机/自抄口径（漂移的表现是"预演说会命中、真命中不命中"，不报错）。
试算的 ``word_count`` / ``words_capped`` 会如实带进预演响应（截断必须有可见数字）。

⚠️ ``apply_import`` **不是跨表原子事务**（数据层无此接口）：逐表写入原子，整体可能
**部分成功** ⇒ 响应用 ``partial`` / ``totals.failed`` 显式标出，界面必须说"已写入的不回滚"。
"""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any, Mapping

from core import wordlist_norm as wn
from core.log import get_logger
from core.wordlist_detectors import is_id_card_detector

_log = get_logger()

MAX_IMPORT_BYTES = 2_000_000   # 导入内容上限（字节）；超过截断并如实说明
MAX_IMPORT_WORDS = 50_000      # 单次导入最多处理多少词（跨表）
MAX_WORD_LEN = 200             # 单条词长度上限（超了算非法：多半整段误粘）
MAX_PREVIEW_TEXTS = 500        # 预演扫历史上限（与 matcher.preview_hits* 默认一致）
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_CSV_LIST_KEYS = ("list", "词表", "列表")
_CSV_WORD_KEYS = ("word", "词", "词条", "词语")
_CSV_ENABLED_KEYS = ("enabled", "启用")
#: CSV 里「群内通知（warn）」列的表头候选 —— 与导出侧写出的 ``warn`` 对齐，
#: 另认两个中文写法，免得用户手改表头后这一列被**静默忽略**（下一条就是"按不勾处理"并如实提示）。
_CSV_WARN_KEYS = ("warn", "群内通知", "群内警告")
#: CSV 里「匹配档位」列的表头候选 —— 标量是**词表级**字段（与 warn 同一形态），
#: 按名字归组时取该组首个可用值；缺列 ⇒ 落 ``-1``（跟随全局）并**计数说明**。
_CSV_LEVEL_KEYS = ("match_level", "档位", "匹配档位")
#: v0.71.0：CSV 里「识别图片中的文字(ocr_image_text)」列的表头候选。
_CSV_OCR_KEYS = ("ocr_image_text", "识别图片中的文字", "图片OCR")


def _service(services: Mapping[str, Any], name: str) -> Any:
    return services.get(name)


# ── 格式识别与解析 ────────────────────────────────────────────────────


def detect_format(content: str) -> str:
    """按**内容**识别：``json`` / ``csv`` / ``txt``（不靠扩展名）。"""
    text = str(content or "").lstrip("\ufeff \t\r\n")
    if not text:
        return "txt"
    if text[0] in "{[":
        return "json"
    first = next((ln for ln in text.splitlines() if ln.strip()), "")
    if "," in first:
        lower = first.lower()
        if any(k in lower for k in _CSV_WORD_KEYS) or any(k in first for k in _CSV_WORD_KEYS):
            return "csv"
    return "txt"


def _clean_import_words(raw: Any) -> tuple[list[str], list[str]]:
    """清洗成 ``(合法词, 非法词)``：去空白/引号、大小写无关去重；超长/含控制字符记非法。

    空行与空白串**不算非法**（多半只是排版），直接跳过。非法词留前 3 条样例给用户看。
    """
    valid: list[str] = []
    invalid: list[str] = []
    seen: set[str] = set()
    for item in raw or ():
        token = str(item or "").strip().strip("\"'").strip()
        if not token:
            continue
        if len(token) > MAX_WORD_LEN or _CTRL_RE.search(token):
            invalid.append(token[:80])
            continue
        key = token.lower()
        if key not in seen:
            seen.add(key)
            valid.append(token)
    return valid, invalid


def _json_records(payload: Any) -> list[dict[str, Any]]:
    """JSON 载荷 → ``records``：``[{name, fields, words}]``。"""
    if isinstance(payload, Mapping) and isinstance(payload.get("lists"), list):
        source = payload["lists"]
    elif isinstance(payload, Mapping) and "words" in payload:
        source = [payload]
    elif isinstance(payload, list):
        if all(isinstance(x, str) for x in payload):
            return [{"name": "", "fields": None, "words": list(payload)}]
        source = payload
    else:
        raise ValueError("JSON 里找不到 lists / words")
    records: list[dict[str, Any]] = []
    for item in source:
        if isinstance(item, str):
            records.append({"name": "", "fields": None, "words": [item]})
        elif isinstance(item, Mapping):
            records.append({"name": str(item.get("name") or ""),
                            "fields": {k: item[k] for k in (
                                "enabled", "recall", "notify", "warn", "mute", "mute_seconds",
                                "severity", "global_scope", "ocr_image_text", "match_level", "targets",
                            ) if k in item},
                            "words": list(item.get("words") or [])})
    return records


def _as_bool_cell(text: Any) -> bool:
    """CSV 单元格 → 布尔。空 / ``0`` / ``false`` / ``no`` / ``off`` ⇒ ``False``。

    ★ **缺列与空值一律按"不勾"** —— 反过来（把空当勾上）会是"导入一份文件，
    悄悄给每张表开了群内通知"，那是本项目最忌讳的静默误伤。
    """
    return str(text).strip().lower() not in ("", "0", "false", "no", "off", "none", "null")


def _as_level_cell(text: Any) -> int | None:
    """CSV/JSON 单元格 → 档位 ``-1..MAX_LEVEL``；空 / 非整数 / 超范围 ⇒ ``None``。

    ``None`` = **这张表没给可用档位**（落库时 ``-1`` 跟随全局），并且会在导入提示里
    计数说明 —— 不能静默当成某一档。
    """
    token = str(text).strip()
    if not token:
        return None
    try:
        value = int(token)
    except ValueError:
        return None
    return value if -1 <= value <= wn.MAX_LEVEL else None


def _csv_records(content: str) -> list[dict[str, Any]]:
    """CSV → ``records``（表头 ``list,word[,enabled][,warn][,match_level]``）。

    ``warn`` / ``match_level`` 都是**词表级**字段（一张表一个值），所以按名字归组时
    取**该组首个可用单元格**，装进该组 ``fields``；**没有这一列**时对应键不出现
    （= 按默认处理，由 :func:`parse_import` 如实标出"缺列"并计数）。
    这样它与 JSON 导入走**同一条**定义字段通路。
    """
    rows = [r for r in csv.reader(io.StringIO(content.lstrip("\ufeff")))
            if any(str(c).strip() for c in r)]
    if not rows:
        return []
    header = [str(c).strip().lower() for c in rows[0]]
    list_idx = next((i for i, n in enumerate(header) if n in _CSV_LIST_KEYS), -1)
    word_idx = next((i for i, n in enumerate(header) if n in _CSV_WORD_KEYS), -1)
    if word_idx < 0:
        return [{"name": "", "fields": None, "words": [str(r[0]).strip() for r in rows if r]}]
    warn_idx = next((i for i, n in enumerate(header) if n in _CSV_WARN_KEYS), -1)
    level_idx = next((i for i, n in enumerate(header) if n in _CSV_LEVEL_KEYS), -1)
    ocr_idx = next((i for i, n in enumerate(header) if n in _CSV_OCR_KEYS), -1)
    grouped: dict[str, list[str]] = {}
    warns: dict[str, bool] = {}
    levels: dict[str, int] = {}
    ocr_flags: dict[str, bool] = {}
    for row in rows[1:]:
        word = str(row[word_idx]).strip() if word_idx < len(row) else ""
        if not word:
            continue
        name = str(row[list_idx]).strip() if 0 <= list_idx < len(row) else ""
        grouped.setdefault(name, []).append(word)
        if warn_idx >= 0 and name not in warns:
            warns[name] = _as_bool_cell(row[warn_idx] if warn_idx < len(row) else "")
        if level_idx >= 0 and name not in levels:
            level = _as_level_cell(row[level_idx] if level_idx < len(row) else "")
            if level is not None:
                levels[name] = level
        if ocr_idx >= 0 and name not in ocr_flags:
            ocr_flags[name] = _as_bool_cell(row[ocr_idx] if ocr_idx < len(row) else "")

    def _fields_of(name: str) -> dict[str, Any] | None:
        fields: dict[str, Any] = {}
        if warn_idx >= 0:
            fields["warn"] = warns.get(name, False)
        if name in levels:
            fields["match_level"] = levels[name]
        if ocr_idx >= 0:
            fields["ocr_image_text"] = ocr_flags.get(name, False)
        return fields or None

    return [
        {"name": n, "fields": _fields_of(n), "words": w}
        for n, w in grouped.items()
    ]


def _txt_records(content: str) -> list[dict[str, Any]]:
    """TXT → 一份无名表：一行一词。"""
    words = [ln.strip() for ln in str(content or "").splitlines() if ln.strip()]
    return [{"name": "", "fields": None, "words": words}]


def parse_import(content: str) -> dict[str, Any]:
    """解析导入内容为统一结构。**永不抛** —— 失败回 ``error`` 字段。

    Returns ``{"format","records","error","truncated","limit","bytes"}``。
    """
    text = str(content or "")
    info: dict[str, Any] = {"format": detect_format(text), "records": [], "error": "",
                           "truncated": False, "limit": MAX_IMPORT_BYTES,
                           "bytes": len(text.encode("utf-8", errors="replace"))}
    if info["bytes"] > MAX_IMPORT_BYTES:
        # 按 UTF-8 字符边界安全截断
        text = text.encode("utf-8", errors="replace")[:MAX_IMPORT_BYTES].decode("utf-8", "ignore")
        info["truncated"] = True
    try:
        if info["format"] == "json":
            records = _json_records(json.loads(text or "{}"))
        elif info["format"] == "csv":
            records = _csv_records(text)
        else:
            records = _txt_records(text)
    except Exception as exc:
        info["error"] = f"{type(exc).__name__}: {exc}"
        return info
    #: ★ 文件里有没有「群内通知(warn)」这个字段/列 —— 缺了要**如实说明**。
    #: 判据：任一条记录明确带了 ``warn`` 键（CSV 有 warn 列 ⇒ ``fields={"warn":…}``；
    #: JSON 导出含 warn 键 ⇒ 命中）。TXT / 无该列的 CSV ⇒ ``False``（= 按不勾处理）。
    info["warn_column"] = any(
        isinstance(rec.get("fields"), Mapping) and "warn" in rec["fields"]
        for rec in records
    )
    #: ★ 匹配档位（``match_level``）：缺列/缺键 ⇒ 落 ``-1``（跟随全局），**必须计数说明**。
    #: 逐个记录判断，而不是只看"有没有这一列" —— CSV 有列但某张表单元格空，
    #: 那张表同样是"没给档位"，也要算进 N 里。
    has_level = [
        isinstance(rec.get("fields"), Mapping) and "match_level" in rec["fields"]
        for rec in records
    ]
    info["level_column"] = any(has_level)
    info["level_missing"] = sum(1 for present in has_level if not present)
    #: ★ v0.71.0：OCR 列缺失按「不勾」处理，和 warn 一样必须**如实说明**。
    info["ocr_column"] = any(
        isinstance(rec.get("fields"), Mapping) and "ocr_image_text" in rec["fields"]
        for rec in records
    )
    total = 0
    trimmed: list[dict[str, Any]] = []
    for rec in records:
        words = list(rec.get("words") or [])
        if total + len(words) > MAX_IMPORT_WORDS:
            words = words[: max(0, MAX_IMPORT_WORDS - total)]
            info["truncated"] = True
        total += len(words)
        trimmed.append({**rec, "words": words})
    info["records"] = trimmed
    return info


# ── 与库交互 ──────────────────────────────────────────────────────────


async def _history_texts(store: Any, *, limit: int = MAX_PREVIEW_TEXTS) -> tuple[list[str], bool]:
    """近期历史正文（入站，**完整送审文本**）→ ``(文本, 是否截断)``。"""
    lister = getattr(store, "list_raw_texts", None)
    if not callable(lister):
        return [], False
    texts = [str(t).strip() for t in await lister(group_ref="", limit=limit, direction="in")]
    texts = [t for t in texts if t]
    counter = getattr(store, "count_raw_messages", None)
    total = int(await counter(group_ref="")) if callable(counter) else len(texts)
    return texts, total > limit


async def _existing_words(store: Any, list_id: int) -> set[str]:
    """某份词表现有词集合（小写，用于"重复跳过"计数）。分页读。"""
    lister = getattr(store, "list_entries", None)
    if not callable(lister):
        return set()
    out: set[str] = set()
    offset = 0
    while True:
        rows, total = await lister(int(list_id), offset=offset, limit=500)
        if not rows:
            break
        out.update(str(r.get("word") or "").strip().lower() for r in rows)
        offset += len(rows)
        if offset >= int(total):
            break
    return out


async def _preview_for_words(services: Mapping[str, Any], words: list[str]) -> dict[str, Any]:
    """走匹配层**同一个**入口试算（词条未落库用 ``preview_hits_for_words``）。

    不自建自动机/自抄口径；词表服务未就绪时如实回 ``available:false`` + 原因。
    """
    matcher = _service(services, "wordlist")
    fn = getattr(matcher, "preview_hits_for_words", None)
    base = {"scanned": 0, "capped": False, "hit_messages": 0, "hit_words": {},
            "word_count": 0, "words_capped": False}
    if matcher is None or not callable(fn):
        return {**base, "available": False,
                "message": "词表服务未就绪，无法试算（不影响导入本身）"}
    store = _service(services, "store")
    try:
        texts, capped_hist = await _history_texts(store) if store is not None else ([], False)
    except Exception as exc:
        return {**base, "available": False, "message": f"读取历史消息失败：{type(exc).__name__}"}
    try:
        out = await fn(words, texts=texts, max_texts=MAX_PREVIEW_TEXTS)
    except Exception as exc:
        return {**base, "available": False, "message": f"试算失败：{type(exc).__name__}"}
    return {"available": True, "message": "",
            "scanned": int(out.get("scanned") or 0),
            "capped": bool(out.get("capped")) or bool(capped_hist),
            "hit_messages": int(out.get("hit_messages") or 0),
            "hit_words": dict(out.get("hit_words") or {}),
            "word_count": int(out.get("word_count") or 0),
            "words_capped": bool(out.get("words_capped"))}


# ── 预演（纯只读）────────────────────────────────────────────────────


def _as_id(value: Any) -> int | None:
    """把面板传来的 id 解析成正整数；空 / 0 / 非数字一律 None（= 没指定）。"""
    try:
        token = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return token if token > 0 else None


def _resolve_target(
    defs: list[dict], *, target_list_id: Any = None, current_list_id: Any = None
) -> dict[str, Any]:
    """决定"这批词要并进哪张表"。返回 ``{"id","name","exists","requested"}``。

    ⚠️ 目标**不存在**时 ``exists=False``：调用方必须**明确报错**，
    不许悄悄新建一张同名表（那正是"每导入一次就多一张表"的来源之一）。
    """
    by_id = {int(d.get("id") or 0): d for d in defs}
    want = _as_id(target_list_id)
    if want is not None:
        found = by_id.get(want)
        return {
            "id": want, "name": str((found or {}).get("name") or ""),
            "exists": found is not None, "requested": "target",
        }
    cur = _as_id(current_list_id)
    if cur is not None and cur in by_id:
        return {
            "id": cur, "name": str(by_id[cur].get("name") or ""),
            "exists": True, "requested": "current",
        }
    return {"id": None, "name": "", "exists": False, "requested": ""}


def _merge_notice(plans: list[dict], target_name: str) -> str:
    """多表并进一张表时，必须**说清楚**（否则就是静默改名）。"""
    if len(plans) <= 1:
        return ""
    names = [str(p.get("name") or "（未命名）") for p in plans]
    shown = " / ".join(names[:4]) + (" / …" if len(names) > 4 else "")
    total = sum(int(p.get("added") or 0) for p in plans)
    return f"将把 {len(plans)} 张表（{shown}）的 {total} 条词合并进『{target_name}』"


async def build_import_preview(
    services: Mapping[str, Any], content: str, *, replace: bool = False,
    target_list_id: Any = None, current_list_id: Any = None,
) -> dict[str, Any]:
    """导入**第一步**：纯只读预演（不写任何东西、不触发任何动作）。"""
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "message": "存储未就绪，无法预演导入"}
    parsed = parse_import(content)
    if parsed["error"]:
        return {"ready": False, "message": "无法识别导入内容：" + parsed["error"]}
    if not parsed["records"]:
        return {"ready": False, "message": "导入内容里没有找到任何词条"}
    try:
        all_defs = [dict(d) for d in await store.list_defs()]
    except Exception as exc:
        return {"ready": False, "message": f"读取现有词表失败：{type(exc).__name__}"}
    detectors = [d for d in all_defs if is_id_card_detector(d)]
    detector_names = {str(d.get("name") or "") for d in detectors}
    if any(str(rec.get("name") or "").strip() in detector_names for rec in parsed["records"]):
        return {"ready": False, "message": "内置规则不参与词条导入"}
    if target_list_id not in (None, "", 0, "0"):
        try:
            wanted = int(target_list_id)
        except (TypeError, ValueError):
            wanted = -1
        if any(int(d.get("id") or 0) == wanted for d in detectors):
            return {"ready": False, "message": "内置规则不能作为词条导入目标"}
    existing_defs = {
        str(d.get("name") or ""): d for d in all_defs if not is_id_card_detector(d)
    }

    plans: list[dict[str, Any]] = []
    all_words: list[str] = []
    added = dup_total = invalid_total = 0
    target = _resolve_target(
        list(existing_defs.values()), target_list_id=target_list_id,
        current_list_id=current_list_id,
    )
    if target["requested"] == "target" and not target["exists"]:
        return {
            "ready": False,
            "message": f"目标词表不存在（id={target['id']}）—— 可能已被删除，请刷新后重试",
            "target": target,
        }
    for rec in parsed["records"]:
        name = str(rec.get("name") or "").strip()
        valid, invalid = _clean_import_words(rec.get("words"))
        if target["exists"]:
            #: ★ 指定了目标 ⇒ **忽略文件里的名字**，全部并进目标表。
            existing = {"id": target["id"], "name": target["name"], "entry_count": 0}
            name = str(target["name"] or name)
            list_id = int(target["id"])
        else:
            existing = existing_defs.get(name) if name else None
            list_id = int(existing["id"]) if existing else None
        if list_id is not None:
            current = await _existing_words(store, list_id)
            dup = sum(1 for w in valid if w.lower() in current)
            to_add = [w for w in valid if w.lower() not in current]
        else:
            dup, to_add = 0, list(valid)
        all_words.extend(to_add)
        added += len(to_add)
        dup_total += dup
        invalid_total += len(invalid)
        plans.append({
            "name": name,
            "action": (
                "merge_into" if target["exists"]
                else ("merge" if existing else "create")
            ),
            "list_id": list_id,
            "entry_count": int(existing["entry_count"]) if existing else 0,
            "added": len(to_add), "duplicate": dup, "invalid": len(invalid),
            "invalid_samples": invalid[:3], "samples": to_add[:3],
        })
    return {
        "ready": True,
        "format": parsed["format"],
        "truncated": bool(parsed["truncated"]),
        "limits": {"bytes": MAX_IMPORT_BYTES, "words": MAX_IMPORT_WORDS},
        "lists": plans,
        "totals": {"added": added, "duplicate": dup_total, "invalid": invalid_total,
                   "create": sum(1 for p in plans if p["action"] == "create"),
                   "merge": sum(1 for p in plans
                                if p["action"] in ("merge", "merge_into"))},
        #: ★ 并入指定词表（2026-10-19）：面板要显示"并进哪张表"和"合并了哪几张表"。
        "target": target,
        "merge_notice": (
            _merge_notice(plans, str(target["name"] or "")) if target["exists"] else ""
        ),
        "replace": bool(replace),
        "preview": await _preview_for_words(services, all_words),
        #: ★ 导入内容有没有「群内通知(warn)」列 —— 缺列按"不勾"并**如实提示**（不许静默当勾上）。
        "warn_column": bool(parsed.get("warn_column")),
        "warn_note": _warn_note(parsed),
        #: ★ 缺「匹配档位」列/值时**计数说明**（按跟随全局，不是某一档）。
        "level_column": bool(parsed.get("level_column")),
        "level_note": _level_note(parsed),
        #: ★ v0.71.0：OCR 开关列/键缺失 ⇒ 一律按不勾，并提示。
        "ocr_column": bool(parsed.get("ocr_column")),
        "ocr_note": (
            "" if parsed.get("ocr_column")
            else "导入内容里没有「识别图片中的文字(ocr_image_text)」列/键 ⇒ 一律按【不勾】处理（不会静默勾上）。"
        ),
        "message": "",
    }


# ── 落库（第二步）────────────────────────────────────────────────────


def _warn_note(parsed: Mapping[str, Any]) -> str:
    """导入内容缺「群内通知(warn)」列/键时，给一句**如实**说明（缺列 = 按不勾，不是勾上）。"""
    if parsed.get("warn_column"):
        return ""
    return ("导入内容里没有「群内通知(warn)」列/键 ⇒ 这些词表的「群内通知」一律按"
            "【不勾】处理（不会当成勾上）。要勾就在文件里补上 warn 列（CSV）/ warn 键（JSON）。")


def _level_note(parsed: Mapping[str, Any]) -> str:
    """导入内容缺失/非法档位时，**计数**说明"按跟随全局处理"（不许静默）。"""
    missing = int(parsed.get("level_missing") or 0)
    if missing <= 0:
        return ""
    if parsed.get("level_column"):
        return (f"有 {missing} 张表没有可用的档位值（空或非法）⇒ "
                "按【跟随全局】处理（不会被当成 0 严格档）。")
    return (f"导入内容里没有「匹配档位(match_level)」列/键 ⇒ 有 {missing} 张表没有档位列，"
            "按【跟随全局】处理。")


def _def_fields(fields: Mapping[str, Any] | None) -> dict[str, Any]:
    """从 JSON 记录里挑出词表定义字段（缺省用数据层默认）。"""
    f = fields or {}
    out: dict[str, Any] = {
        "enabled": bool(f.get("enabled", True)),
        "recall": bool(f.get("recall", False)), "notify": bool(f.get("notify", False)),
        "warn": bool(f.get("warn", False)),
        "mute": bool(f.get("mute", False)),
        "mute_seconds": int(f.get("mute_seconds", 600) or 0),
        "severity": int(f.get("severity", 10) or 0),
        "global_scope": bool(f.get("global_scope", True)),
        #: ★ v0.71.0：每张文字词表的 OCR 开关（文件没带该键时默认不勾）。
        "ocr_image_text": bool(f.get("ocr_image_text", False)),
    }
    #: ★ 档位只在文件里**给了可用值**时才交给数据层 —— 不给 ⇒ ``upsert_def`` 收不到
    #: ``match_level``（新建落 ``-1`` 跟随全局；已有表的原值也绝不会被冲掉）。
    #: 注意 ``0``（严格档）必须能通过：这里用 ``in`` 判存在，不用 ``or``。
    if "match_level" in f:
        level = _as_level_cell(f.get("match_level"))
        if level is not None:
            out["match_level"] = level
    targets = f.get("targets")
    out["targets"] = [str(t) for t in targets] if isinstance(targets, list) else []
    return out


async def apply_import(
    services: Mapping[str, Any], content: str, *, replace: bool = False,
    target_list_id: Any = None, current_list_id: Any = None,
) -> dict[str, Any]:
    """导入**第二步**：落库（默认只并入不删除；``replace=True`` 才替换该表词条）。

    ⚠️ 不是跨表原子事务：逐表写入原子，整体可能**部分成功** ⇒ ``partial`` 显式标出。
    """
    store = _service(services, "store")
    if store is None or not getattr(store, "ready", False):
        return {"ready": False, "message": "存储未就绪，无法落库"}
    parsed = parse_import(content)
    if parsed["error"]:
        return {"ready": False, "message": "无法识别导入内容：" + parsed["error"]}
    if not parsed["records"]:
        return {"ready": False, "message": "导入内容里没有找到任何词条"}
    try:
        # 不信前端：以落库当刻的库为准重新算 名字 → id
        all_defs = [dict(d) for d in await store.list_defs()]
    except Exception as exc:
        return {"ready": False, "message": f"读取现有词表失败：{type(exc).__name__}"}
    detectors = [d for d in all_defs if is_id_card_detector(d)]
    detector_names = {str(d.get("name") or "") for d in detectors}
    if any(str(rec.get("name") or "").strip() in detector_names for rec in parsed["records"]):
        return {"ready": False, "message": "内置规则不参与词条导入"}
    if target_list_id not in (None, "", 0, "0"):
        try:
            wanted = int(target_list_id)
        except (TypeError, ValueError):
            wanted = -1
        if any(int(d.get("id") or 0) == wanted for d in detectors):
            return {"ready": False, "message": "内置规则不能作为词条导入目标"}
    existing_defs = {
        str(d.get("name") or ""): d for d in all_defs if not is_id_card_detector(d)
    }

    results: list[dict[str, Any]] = []
    added = removed_total = invalid_total = 0
    target = _resolve_target(
        list(existing_defs.values()), target_list_id=target_list_id,
        current_list_id=current_list_id,
    )
    if target["requested"] == "target" and not target["exists"]:
        return {
            "ready": False,
            "message": f"目标词表不存在（id={target['id']}）—— 可能已被删除，请刷新后重试",
            "target": target,
        }
    for rec in parsed["records"]:
        name = str(rec.get("name") or "").strip()
        valid, invalid = _clean_import_words(rec.get("words"))
        invalid_total += len(invalid)
        fields = _def_fields(rec.get("fields"))
        try:
            if target["exists"]:
                #: 指定目标：全部并进它；**名字以目标为准**（文件里的名字只用于提示）。
                name = str(target["name"] or name)
                existing = existing_defs.get(name) or {"id": target["id"]}
            else:
                existing = existing_defs.get(name) if name else None
            if existing is None and not name:
                name = "导入词表"          # 无名（TXT / 无表头 CSV）：给个默认落点
                existing = existing_defs.get(name)
            if existing is not None:
                list_id, action = int(existing["id"]), (
                    "merge_into" if target["exists"] else "merge"
                )
                if replace:
                    written, removed = await store.replace_entries(list_id, valid, source="import")
                else:
                    written, removed = await store.add_entries(list_id, valid, source="import"), 0
            else:
                action = "create"
                list_id = await store.upsert_def(
                    name=name, **{k: v for k, v in fields.items() if k != "targets"}
                )
                if not fields["global_scope"] and fields["targets"]:
                    await store.set_targets(list_id, fields["targets"])
                written = await store.add_entries(list_id, valid, source="import")
                removed = 0
                existing_defs[name] = {"id": list_id}
            added += int(written)
            removed_total += int(removed)
            results.append({"name": name, "action": action, "list_id": int(list_id),
                            "added": int(written), "removed": int(removed),
                            "invalid": len(invalid), "ok": True, "message": ""})
        except ValueError as exc:
            results.append({"name": name, "action": "failed", "list_id": None, "added": 0,
                            "removed": 0, "invalid": len(invalid), "ok": False,
                            "message": str(exc)})
        except Exception as exc:
            results.append({"name": name, "action": "failed", "list_id": None, "added": 0,
                            "removed": 0, "invalid": len(invalid), "ok": False,
                            "message": type(exc).__name__})

    try:  # 判定依据变了：清复读缓存 + 让匹配立刻生效
        from features.webui_actions import _on_wordlist_changed

        _on_wordlist_changed(services)
    except Exception as exc:
        _log.warning("[N-Guard] 导入后刷新匹配失败（已忽略）：%s", type(exc).__name__)

    failed = sum(1 for r in results if not r["ok"])
    return {
        "ready": True, "replace": bool(replace), "truncated": bool(parsed["truncated"]),
        #: ★ 并入指定词表（2026-10-19）：面板要显示"并进哪张表 / 合并了哪几张表"。
        "target": target,
        "merge_notice": (
            _merge_notice(results, str(target["name"] or "")) if target["exists"] else ""
        ),
        "results": results,
        "totals": {"added": added, "removed": removed_total, "invalid": invalid_total,
                   "ok": sum(1 for r in results if r["ok"]), "failed": failed},
        #: ★ 部分成功旗标：库里已有部分写入且**不会回滚** —— 界面必须照实说。
        "partial": failed > 0,
        #: ★ 缺「群内通知(warn)」列时**如实说明**（该列按"不勾"处理，不是勾上）。
        "warn_column": bool(parsed.get("warn_column")),
        "warn_note": _warn_note(parsed),
        #: ★ 缺「匹配档位」列/值时**计数说明**（按跟随全局，不是某一档）。
        "level_column": bool(parsed.get("level_column")),
        "level_note": _level_note(parsed),
        #: ★ v0.71.0：OCR 开关列/键缺失 ⇒ 一律按不勾，并提示。
        "ocr_column": bool(parsed.get("ocr_column")),
        "ocr_note": (
            "" if parsed.get("ocr_column")
            else "导入内容里没有「识别图片中的文字(ocr_image_text)」列/键 ⇒ 一律按【不勾】处理（不会静默勾上）。"
        ),
        "message": "",
    }


__all__ = [
    "MAX_IMPORT_BYTES", "MAX_IMPORT_WORDS", "MAX_PREVIEW_TEXTS",
    "apply_import", "build_import_preview", "detect_format", "parse_import",
]
