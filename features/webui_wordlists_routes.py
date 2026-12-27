"""面板「词表」页的 handler（新词表系统）—— 定义 / 词条 / 试算 / 导入导出。

从 ``features/webui_feature.py`` 拆出：那支贴着 400 行预算，新词表系统的路由又多，
按项目纪律「逻辑膨胀要拆模块，**不抬预算**」放到这里 —— 与
:mod:`features.webui_raw_routes` / :mod:`features.webui_members_routes` 同一做法。
：**本模块只做"读参数 → 调 views/io → 包信封"**，数据构造在
:mod:`features.webui_views`，导入在 :mod:`features.webui_wordlists_io`，
导出在 :mod:`features.webui_wordlists_export`。

⚠️ GET 路由的参数**必须**经 ``pick_param`` / ``query_param`` 从**查询串**读
（框架只把路径参数注入 kwargs）；POST 走 ``json_body`` 读请求体。少读一次的表现是
"面板上选什么都像没选"，且毫无报错。

★ 这是 v0.64.0 的**新模型**：没有 ``kind``（黑名单/敏感词/危险词是三份**内置词表**），
一切按 ``list_id``；写操作照旧要求"如实回报是否真的改了 + 具体失败原因"。
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from core import wordlist_norm as wn
from features.webui_filter import int_param
from features.webui_io import json_body, json_err, json_ok, merge_payload, pick_param, query_param
from features.webui_views import (
    build_list_entries_page,
    build_list_preview,
    build_words_lists,
)
from features.webui_wordlists_export import build_export
from features.webui_wordlists_io import (
    apply_import,
    build_import_preview,
)


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("", "0", "false", "no", "off", "none", "null")


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


#: "请求体里没有这个键"的哨兵 —— 必须与"传了非法值"分开（前者保持库里原值）。
_MISSING = object()


def _level_or_invalid(value: Any) -> tuple[bool, int | None]:
    """面板档位 → ``-1..MAX_LEVEL``；非法值返回 ``(False, None)``。

    刻意**不**用 ``int(float(...))``：那会把 ``""`` 变成 0（静默把"没选"当"严格档"），
    也刻意**不**把非法值回落成 ``-1``（那会让用户以为设上了）。两种静默降级都不许。
    """
    if isinstance(value, bool):
        return False, None
    if isinstance(value, int):
        num = value
    elif isinstance(value, float) and float(value).is_integer():
        num = int(value)
    elif isinstance(value, str):
        token = value.strip()
        if not token:
            return False, None
        try:
            num = int(token)
        except ValueError:
            return False, None
    else:
        return False, None
    if num < -1 or num > wn.MAX_LEVEL:
        return False, None
    return True, num


def _notify_changed(services: Mapping[str, Any]) -> None:
    """词表变了 = 判定依据变了：清复读缓存 + 让匹配立刻生效。绝不抛。"""
    from features.webui_actions import _on_wordlist_changed

    _on_wordlist_changed(services)


def build_wordlist_handlers(
    services: Mapping[str, Any],
    *,
    param: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """构造词表页的全部 handler（路由名 → 协程函数）。"""
    get_param = param or query_param

    def _pick(kw: Mapping[str, Any], name: str, default: Any = "") -> Any:
        return pick_param(kw, name, default, get_param=get_param)

    def _store() -> Any:
        return services.get("store")

    def _list_id(kw: Mapping[str, Any]) -> int:
        return _as_int(_pick(kw, "list_id", 0), 0)

    # -- 只读 ---------------------------------------------------------------

    async def lists(**_kw: Any) -> Any:
        """全部词表（含 targets / entry_count）。未就绪 ⇒ ready:false + 原因。"""
        try:
            return json_ok(await build_words_lists(services))
        except Exception as exc:
            return json_err(f"读取词表失败：{type(exc).__name__}")

    async def list_entries(**kw: Any) -> Any:
        """某份词表的词条（分页 + 搜索）。"""
        list_id = _list_id(kw)
        if list_id <= 0:
            return json_err("list_id 不能为空")
        try:
            return json_ok(
                await build_list_entries_page(
                    services,
                    list_id=list_id,
                    offset=int_param(_pick(kw, "offset", 0), 0),
                    limit=int_param(_pick(kw, "limit", 100), 100, minimum=1, maximum=500),
                    query=str(_pick(kw, "q", "") or ""),
                )
            )
        except Exception as exc:
            return json_err(f"读取词条失败：{type(exc).__name__}")

    async def list_preview(**kw: Any) -> Any:
        """单份词表**只读试算**（生效条数 + 近期历史预计命中）。"""
        list_id = _list_id(kw)
        if list_id <= 0:
            return json_err("list_id 不能为空")
        try:
            return json_ok(await build_list_preview(services, list_id=list_id))
        except Exception as exc:
            return json_err(f"预计算失败：{type(exc).__name__}")

    async def export(**kw: Any) -> Any:
        """导出 JSON / CSV 文本（前端做 Blob 下载）。**只读**。"""
        list_id = _list_id(kw)
        try:
            return json_ok(
                await build_export(
                    services,
                    fmt=str(_pick(kw, "format", "json") or "json"),
                    list_id=list_id or None,
                )
            )
        except Exception as exc:
            return json_err(f"导出失败：{type(exc).__name__}")

    # -- 写 ---------------------------------------------------------------

    async def list_save(**kw: Any) -> Any:
        """新建 / 编辑一份词表。名字冲突 / 词表不存在 ⇒ 400 + 人话提示。"""
        store = _store()
        if store is None or not getattr(store, "ready", False):
            return json_err("存储未就绪，无法保存词表", 503)
        data = merge_payload(await json_body(default={}), kw)
        name = str(data.get("name") or "").strip()
        if not name:
            return json_err("词表名不能为空")
        raw_id = data.get("list_id")
        list_id = None if raw_id in (None, "", 0, "0") else _as_int(raw_id, 0) or None
        targets = data.get("targets")
        targets = [str(t).strip() for t in targets or () if str(t).strip()]
        global_scope = _as_bool(data.get("global_scope"), True)
        #: ★ 匹配档位（每张表自己的）：**没带这个键 ⇒ 不传给数据层** ⇒ 库里原值不变
        #: （保存表单缺字段时把用户设过的档位冲掉，是最典型的静默丢设置）。
        #: 带了但非法（""/"abc"/9）⇒ 如实拒绝，绝不悄悄当成"跟随全局"。
        raw_level = data.get("match_level", _MISSING)
        level: int | None = None
        if raw_level is not _MISSING and raw_level is not None:
            valid, level = _level_or_invalid(raw_level)
            if not valid:
                return json_err(
                    f"匹配档位非法：{raw_level!r} —— 只能是 -1（跟随全局）"
                    f"或 0–{wn.MAX_LEVEL}"
                )
        kwargs: dict[str, Any] = {
            "list_id": list_id,
            "name": name,
            "enabled": _as_bool(data.get("enabled"), True),
            "recall": _as_bool(data.get("recall"), False),
            "warn": _as_bool(data.get("warn"), False),
            "notify": _as_bool(data.get("notify"), False),
            "mute": _as_bool(data.get("mute"), False),
            "mute_seconds": _as_int(data.get("mute_seconds"), 600),
            "severity": _as_int(data.get("severity"), 10),
            "global_scope": global_scope,
        }
        if level is not None:
            kwargs["match_level"] = level
        #: ★ v0.71.0：OCR 开关。没带这个键 ⇒ 不传给数据层（保持原值），
        #: 与 match_level 同一纪律：缺字段不能把用户勾过的 OCR 悄悄冲掉。
        raw_ocr = data.get("ocr_image_text", _MISSING)
        if raw_ocr is not _MISSING and raw_ocr is not None:
            kwargs["ocr_image_text"] = _as_bool(raw_ocr, False)
        try:
            new_id = await store.upsert_def(**kwargs)
        except ValueError as exc:
            return json_err(str(exc))
        except RuntimeError as exc:
            return json_err(str(exc), 503)
        except Exception as exc:
            return json_err(f"保存失败：{type(exc).__name__}", 503)
        # 生效范围：全局 ⇒ 清空 targets；选定群/不生效 ⇒ 按提交的列表整体替换。
        setter = getattr(store, "set_targets", None)
        if callable(setter):
            try:
                await setter(new_id, [] if global_scope else targets)
            except Exception as exc:
                return json_err(f"词表已保存，但生效群写入失败：{type(exc).__name__}", 503)
        _notify_changed(services)
        return json_ok({"ok": True, "list_id": int(new_id), "saved": True})

    async def list_delete(**kw: Any) -> Any:
        """删一份词表（连同 targets / 词条）；返回**被删词条数**（供前端二次确认）。"""
        store = _store()
        if store is None or not getattr(store, "ready", False):
            return json_err("存储未就绪，无法删除词表", 503)
        data = merge_payload(await json_body(default={}), kw)
        list_id = _as_int(data.get("list_id"), 0)
        if list_id <= 0:
            return json_err("list_id 不能为空")
        getter = getattr(store, "get_def", None)
        if callable(getter):
            try:
                current = await getter(list_id)
            except Exception:
                current = None
            if current is None:
                return json_err(f"词表不存在：{list_id}")
            if isinstance(current, Mapping) and str(current.get("detector_type") or "") not in ("", "keyword"):
                return json_err("内置规则不能删除")
        try:
            removed = int(await store.delete_def(list_id))
        except ValueError as exc:
            return json_err(str(exc))
        except Exception as exc:
            return json_err(f"删除失败：{type(exc).__name__}", 503)
        _notify_changed(services)
        return json_ok({"ok": True, "removed": removed})

    async def entry_add(**kw: Any) -> Any:
        """往某份词表加一条词。"""
        store = _store()
        if store is None or not getattr(store, "ready", False):
            return json_err("存储未就绪，无法写入", 503)
        data = merge_payload(await json_body(default={}), kw)
        list_id = _as_int(data.get("list_id"), 0)
        word = str(data.get("word") or "").strip()
        if list_id <= 0:
            return json_err("list_id 不能为空")
        if not word:
            return json_err("word 不能为空")
        getter = getattr(store, "get_def", None)
        if callable(getter):
            try:
                current = await getter(list_id)
            except Exception:
                current = None
            if isinstance(current, Mapping) and str(current.get("detector_type") or "") not in ("", "keyword"):
                return json_err("内置规则不支持添加词条")
        try:
            added = int(await store.add_entries(list_id, [word], source="manual"))
        except ValueError as exc:
            return json_err(str(exc))
        except Exception as exc:
            return json_err(f"写入失败：{type(exc).__name__}", 503)
        _notify_changed(services)
        return json_ok({"changed": added > 0, "added": added})

    async def entry_remove(**kw: Any) -> Any:
        """从某份词表删一条词。"""
        store = _store()
        if store is None or not getattr(store, "ready", False):
            return json_err("存储未就绪，无法删除", 503)
        data = merge_payload(await json_body(default={}), kw)
        list_id = _as_int(data.get("list_id"), 0)
        word = str(data.get("word") or "").strip()
        if list_id <= 0:
            return json_err("list_id 不能为空")
        if not word:
            return json_err("word 不能为空")
        getter = getattr(store, "get_def", None)
        if callable(getter):
            try:
                current = await getter(list_id)
            except Exception:
                current = None
            if isinstance(current, Mapping) and str(current.get("detector_type") or "") not in ("", "keyword"):
                return json_err("内置规则不支持删除词条")
        try:
            removed = int(await store.remove_entry(list_id, word))
        except ValueError as exc:
            return json_err(str(exc))
        except Exception as exc:
            return json_err(f"删除失败：{type(exc).__name__}", 503)
        _notify_changed(services)
        return json_ok({"removed": removed})

    async def import_preview(**kw: Any) -> Any:
        """导入**第一步**：纯只读预演（不写任何东西）。"""
        data = merge_payload(await json_body(default={}), kw)
        content = data.get("content")
        if content is None:
            content = data.get("text") or ""
        try:
            return json_ok(
                await build_import_preview(
                    services, str(content), replace=_as_bool(data.get("replace"), False),
                    target_list_id=data.get("target_list_id"),
                    current_list_id=data.get("current_list_id"),
                )
            )
        except Exception as exc:
            return json_err(f"预演失败：{type(exc).__name__}")

    async def import_apply(**kw: Any) -> Any:
        """导入**第二步**：落库（默认只并入不删除；``replace=true`` 才替换）。"""
        data = merge_payload(await json_body(default={}), kw)
        content = data.get("content")
        if content is None:
            content = data.get("text") or ""
        try:
            return json_ok(
                await apply_import(
                    services, str(content), replace=_as_bool(data.get("replace"), False),
                    target_list_id=data.get("target_list_id"),
                    current_list_id=data.get("current_list_id"),
                )
            )
        except Exception as exc:
            return json_err(f"导入失败：{type(exc).__name__}", 503)

    return {
        "words/lists": lists,
        "words/list_entries": list_entries,
        "words/list_preview": list_preview,
        "words/export": export,
        "words/list_save": list_save,
        "words/list_delete": list_delete,
        "words/entry_add": entry_add,
        "words/entry_remove": entry_remove,
        "words/import_preview": import_preview,
        "words/import_apply": import_apply,
    }


__all__ = ["build_wordlist_handlers"]
