"""图片文字本地 OCR 功能（v0.71.0）。

本功能只负责**提供** ``ocr`` 服务与引擎状态；真正的触发点在
``features/wordlist_feature.py`` 的 WordlistStage（只有勾选了
``word_list_defs.ocr_image_text`` 的表才 OCR）。

为什么不做成独立阶段：
* 词表清单/匹配器/``wl_hits`` 都已经在 WordlistStage；
* 不引入与 ``image_hash`` / ``wordlist`` 的锚点排序博弈；
* 不勾选 OCR 时零开销。

OCR 结果不入 ``audit_text``；入库/保留期由 WordlistStage + OcrResultMixin 负责。
"""

from __future__ import annotations

from typing import Any, Mapping

from core import keys
from core.features import FeatureContext, FeatureSpec
from infra.ocr import OcrService
from infra.ocr_engine_manager import OcrEngineManager

OCR_CONFIG_KEYS: tuple[str, ...] = (
    #: ⚠️ 用 getattr 而不是直接 ``keys.ADV_OCR_*``：AstrBot 覆盖安装插件时
    #: 会在**同一进程**里加载新代码，而 ``core.keys`` 可能还是旧版本的缓存模块。
    #: 直接取属性会让“安装新包”在导入阶段就失败（v0.72.0 真机事故：
    #: module 'core.keys' has no attribute 'ADV_OCR_ENABLE'）。
    #: 缺属性时用同值的点分键兜底；进程重启后自然用新 keys。
    getattr(keys, "ADV_OCR_ENABLE", "advanced.ocr_enable"),
    getattr(keys, "ADV_OCR_ENGINE", "advanced.ocr_engine"),
    getattr(keys, "ADV_OCR_PIP_INDEX", "advanced.ocr_pip_index"),
    getattr(keys, "ADV_OCR_MAX_IMAGES", "advanced.ocr_max_images"),
    getattr(keys, "ADV_OCR_TIMEOUT_SECONDS", "advanced.ocr_timeout_seconds"),
    getattr(keys, "ADV_OCR_MIN_CONFIDENCE", "advanced.ocr_min_confidence"),
    getattr(keys, "ADV_OCR_MAX_CHARS", "advanced.ocr_max_chars"),
    getattr(keys, "ADV_OCR_CONCURRENCY", "advanced.ocr_concurrency"),
    getattr(keys, "ADV_OCR_STORE_TEXT", "advanced.ocr_store_text"),
)


def provide(ctx: FeatureContext) -> None:
    #: 管理器先解析：OcrService 要借它把用户安装的引擎目录加入 sys.path。
    ctx.provide("ocr_engines", _build_engine_manager)
    ctx.provide("ocr", _build_ocr)


def _build_engine_manager(services: Mapping[str, Any]) -> OcrEngineManager:
    return OcrEngineManager(
        services.get("data_dir"), settings=services.get("settings")
    )


def _build_ocr(services: Mapping[str, Any]) -> OcrService:
    service = OcrService(services.get("settings"), data_dir=services.get("data_dir"))
    manager = services.get("ocr_engines")
    if manager is not None:
        manager._on_change = service.reset
    return service


def install(ctx: FeatureContext) -> None:
    #: 不挂阶段；只登记配置键，供启动自检/设置导入知道这些键被谁使用。
    for key in OCR_CONFIG_KEYS:
        ctx.config_keys.append(key)


OCR_FEATURE = FeatureSpec(
    name="ocr",
    provide=provide,
    install=install,
    description="图片文字本地 OCR：提供三引擎服务与状态，供文字词表匹配使用",
)


__all__ = ["OCR_CONFIG_KEYS", "OCR_FEATURE", "install", "provide"]
