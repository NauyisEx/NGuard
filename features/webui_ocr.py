"""OCR 引擎状态/安装/卸载（设置页与路由）。

从 webui_feature 拆出，守住 400 行预算；路由处理也在这里，
由 webui_feature 统一注册。
"""

from __future__ import annotations

from typing import Any, Mapping

from features.webui_io import json_body, json_err, json_ok, merge_payload


def _service(services: Mapping[str, Any], name: str) -> Any:
    return services.get(name)


def build_ocr_status(services: Mapping[str, Any]) -> list[dict[str, Any]]:
    """返回三引擎可用/安装状态；读不到就返回空列表，绝不拖垮设置页。"""
    manager = _service(services, "ocr_engines")
    if manager is None or not callable(getattr(manager, "status", None)):
        return []
    try:
        rows = list(manager.status() or ())
    except Exception:
        return []
    service = _service(services, "ocr")
    index_getter = getattr(manager, "pip_index", None)
    pip_index = ""
    if callable(index_getter):
        try:
            pip_index = str(index_getter() or "")
        except Exception:
            pip_index = ""
    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        item = dict(row)
        item["pip_index"] = pip_index
        engine = str(item.get("engine") or "")
        avail = getattr(service, "available", None)
        try:
            item["available"] = bool(avail(engine)) if callable(avail) else False
        except Exception:
            item["available"] = False
        out.append(item)
    return out


def build_ocr_handlers(services: Mapping[str, Any]) -> dict[str, Any]:
    """注册给 webui_feature 的 OCR 页面/安装/卸载处理器。"""

    async def engines(**kw: Any) -> Any:
        manager = _service(services, "ocr_engines")
        index = ""
        getter = getattr(manager, "pip_index", None)
        if callable(getter):
            try:
                index = str(getter() or "")
            except Exception:
                index = ""
        return json_ok({
            "engines": build_ocr_status(services),
            "engine": str(getattr(_service(services, "ocr"), "engine", lambda: "")() or ""),
            "pip_index": index,
        })

    async def install(**kw: Any) -> Any:
        manager = _service(services, "ocr_engines")
        if manager is None or not callable(getattr(manager, "start_install", None)):
            return json_err("OCR 引擎管理器不可用", 503)
        data = merge_payload(await json_body(default={}), kw)
        engine = str(data.get("engine") or "").strip().lower()
        result = await manager.start_install(engine)
        return json_ok(result) if result.get("ok") else json_err(
            str(result.get("message") or "安装失败")
        )

    async def uninstall(**kw: Any) -> Any:
        manager = _service(services, "ocr_engines")
        if manager is None or not callable(getattr(manager, "uninstall", None)):
            return json_err("OCR 引擎管理器不可用", 503)
        data = merge_payload(await json_body(default={}), kw)
        engine = str(data.get("engine") or "").strip().lower()
        result = await manager.uninstall(engine)
        return json_ok(result) if result.get("ok") else json_err(
            str(result.get("message") or "卸载失败")
        )

    return {
        "ocr/engines": engines,
        "ocr/install": install,
        "ocr/uninstall": uninstall,
    }


__all__ = ["build_ocr_handlers", "build_ocr_status"]

