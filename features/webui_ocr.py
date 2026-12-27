"""OCR 引擎状态/安装/卸载（设置页与路由）。

从 webui_feature 拆出，守住 400 行预算；路由处理也在这里，
由 webui_feature 统一注册。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys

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


def build_ocr_readiness(services: Mapping[str, Any]) -> dict[str, Any]:
    """总览页使用的 OCR 就绪快照。

    ``known=False`` 表示服务不可用，页面不能据此误报“没安装”。只有能够真实
    探测模块时才返回确定的安装结论。
    """
    settings = _service(services, "settings")
    ocr = _service(services, "ocr")
    rows = build_ocr_status(services)
    names: list[str] = [str(x.get("engine") or "") for x in rows if x.get("engine")]
    if not names and ocr is not None:
        try:
            from infra.ocr import ENGINES
            names = list(ENGINES)
        except Exception:
            names = []
    available_check = getattr(ocr, "available", None)
    known = bool(names and callable(available_check))
    available: list[str] = []
    if known:
        for name in names:
            try:
                if bool(available_check(name)):
                    available.append(name)
            except Exception:
                known = False
                available = []
                break
    configured = "auto"
    if settings is not None:
        try:
            configured = str(settings.get_str(keys.ADV_OCR_ENGINE, "auto") or "auto").strip().lower()
        except Exception:
            configured = "auto"
    enabled = True
    if settings is not None:
        try:
            enabled = bool(settings.get_bool(keys.ADV_OCR_ENABLE, True))
        except Exception:
            enabled = True
    selected = ""
    if ocr is not None and callable(getattr(ocr, "engine", None)):
        try:
            selected = str(ocr.engine() or "").strip().lower()
        except Exception:
            selected = ""
    if not selected:
        selected = available[0] if available else (configured if configured != "auto" else "rapidocr")
    selected_available = selected in available if known else False
    labels = {str(x.get("engine") or ""): str(x.get("label") or "") for x in rows}
    return {
        "known": bool(known),
        "enabled": bool(enabled),
        "configured_engine": configured,
        "selected_engine": selected,
        "selected_label": labels.get(selected, selected),
        "selected_available": bool(selected_available),
        "available_engines": list(available) if known else [],
        "any_installed": bool(available) if known else None,
        "engine_ready": bool(selected_available) if known else None,
        "effective": bool(enabled and selected_available) if known else None,
        "reason": (
            "missing_engine" if known and not available
            else ("selected_unavailable" if known and not selected_available
                  else ("" if known else "status_unavailable"))
        ),
    }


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


__all__ = ["build_ocr_handlers", "build_ocr_readiness", "build_ocr_status"]

