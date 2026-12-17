"""图片文字本地 OCR（v0.71.0）。

设计约束（用户 2026-11-04 定案）：

* **跨平台 / Docker**：只依赖 Python 包，不绑定 Windows API；
* OCR 包默认装齐 RapidOCR / PaddleOCR / Tesseract（``tesserocr`` 轮子自带
  Tesseract/Leptonica）；Lite 包不装，检测为不可用；
* 允许用户手动 ``pip uninstall`` 不用的引擎省空间：所有引擎**惰性 import**，
  缺了就标记不可用，不自动安装、不崩；
* OCR 文本只给本地词表匹配，**绝不进入 audit_text / 大模型提示词**；
* 所有限制（张数/超时/置信度/字符数/并发）由 Settings 提供，默认不制造
  “后面的图不 OCR / 低置信度直接丢”的隐藏绕过。

引擎 API 差异很大，所以本模块只做两件事：
1. 把 ``(url, bytes)`` 转成引擎可读的结果；
2. 把结果统一成 ``{text, confidence, status, detail, ...}``。

真实 OCR 在 ``asyncio.to_thread`` 里跑；线程无法真正取消，超时后结果会被丢弃
并写 ``status=timeout``，但不会阻塞事件循环。
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.metadata
import importlib.util
import io
import time
import urllib.request
from pathlib import Path
from typing import Any, Mapping, Sequence

from core import keys
from core.log import get_logger

_log = get_logger()

ENGINES: tuple[str, ...] = ("rapidocr", "paddleocr", "tesseract")
ENGINE_LABELS: dict[str, str] = {
    "rapidocr": "RapidOCR（ONNX，跨平台）",
    "paddleocr": "PaddleOCR（中文精度，依赖较大）",
    "tesseract": "Tesseract（轻量，tesserocr 轮子）",
}
#: 用户设置里 ``auto`` 的探测顺序：先跨平台/默认引擎，再精度引擎，最后轻量引擎。
_AUTO_ORDER: tuple[str, ...] = ("rapidocr", "paddleocr", "tesseract")

_ASSET_TESSDATA = Path(__file__).resolve().parents[1] / "assets" / "ocr" / "tessdata"
#: Tesseract 语言数据不随 tesserocr 轮子分发；首次使用 Tesseract 时从固定 commit
#: 自动下载（不是让用户手动安装）。URL 固定到 tessdata_fast 的提交，文件用
#: Git blob SHA-1 校验（GitHub API 给的就是这个值），避免 main 漂移。
_TESSDATA_BASE = (
    "https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/"
    "87416418657359cb625c412a48b6e1d6d41c29bd/"
)
_TESSDATA_FILES: dict[str, tuple[int, str]] = {
    "chi_sim.traineddata": (2469156, "388bac276d033d06e5ed5ba7a7ad14ae58f97dab"),
    "eng.traineddata": (4113088, "bbef4675053b5b468cdb477053e28b1c698ba08e"),
}


class OcrService:
    """三引擎 OCR 门面。所有方法不抛异常。"""

    def __init__(self, settings: Any = None, *, data_dir: Any = None,
                 busy_timeout: float = 5.0) -> None:
        self._settings = settings
        self._data_dir = Path(str(data_dir)) if data_dir else None
        self._engines: dict[str, Any] = {}
        self._engine_lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(
            max(1, int(self._int(keys.ADV_OCR_CONCURRENCY, 1)))
        )
        self._busy_timeout = max(1.0, float(busy_timeout))
        self._last_error = ""

    # -- 配置 -----------------------------------------------------------

    def _int(self, key: str, default: int, minimum: int = 0) -> int:
        if self._settings is None:
            return int(default)
        try:
            return max(int(minimum), int(self._settings.get_int(key, default)))
        except Exception:
            return int(default)

    def _float(self, key: str, default: float, minimum: float = 0.0) -> float:
        if self._settings is None:
            return float(default)
        try:
            return max(float(minimum), float(self._settings.get_float(key, default)))
        except Exception:
            return float(default)

    def _str(self, key: str, default: str) -> str:
        if self._settings is None:
            return str(default)
        try:
            getter = getattr(self._settings, "get_str", None)
            if callable(getter):
                return str(getter(key, default) or default)
            value = self._settings.get(key, default)
            return str(value or default)
        except Exception:
            return str(default)

    def enabled(self) -> bool:
        if self._settings is None:
            return True
        try:
            return bool(self._settings.get_bool(keys.ADV_OCR_ENABLE, True))
        except Exception:
            return True

    def engine(self) -> str:
        requested = self._str(keys.ADV_OCR_ENGINE, "auto").strip().lower()
        if requested in ENGINES:
            return requested
        #: auto：取第一个**已安装**的引擎；都没装则返回 rapidocr（让状态如实报不可用）。
        for name in _AUTO_ORDER:
            if self.available(name):
                return name
        return "rapidocr"

    # -- 引擎探测/惰性构造 ----------------------------------------------

    def _module_spec(self, name: str) -> bool:
        try:
            if name == "rapidocr":
                return (
                    importlib.util.find_spec("rapidocr") is not None
                    or importlib.util.find_spec("rapidocr_onnxruntime") is not None
                )
            if name == "paddleocr":
                return (
                    importlib.util.find_spec("paddleocr") is not None
                    and importlib.util.find_spec("paddle") is not None
                )
            if name == "tesseract":
                return importlib.util.find_spec("tesserocr") is not None
        except Exception:
            return False
        return False

    def available(self, engine: str | None = None) -> bool:
        name = str(engine or self.engine())
        if not self._module_spec(name):
            return False
        if name == "tesseract":
            #: tesserocr 轮子已带 Tesseract/Leptonica；语言数据缺失时首次使用会自动
            #: 下载并校验，所以这里只判断 Python 包是否安装。
            return importlib.util.find_spec("tesserocr") is not None
        return True

    def _tessdata_dirs(self) -> tuple[Path, ...]:
        dirs: list[Path] = [_ASSET_TESSDATA]
        if self._data_dir is not None:
            dirs.append(self._data_dir / "ocr_tessdata")
        return tuple(dirs)

    def _ensure_tessdata(self) -> Path:
        """返回含可用语言数据的目录；缺失时自动下载固定版本文件。"""
        for folder in self._tessdata_dirs():
            if (folder / "chi_sim.traineddata").is_file() or (
                folder / "eng.traineddata"
            ).is_file():
                return folder
        target = self._tessdata_dirs()[-1]
        target.mkdir(parents=True, exist_ok=True)
        for filename, (size, git_sha1) in _TESSDATA_FILES.items():
            path = target / filename
            if path.is_file() and path.stat().st_size == size:
                continue
            url = _TESSDATA_BASE + filename
            _log.info("[N-Guard] 首次使用 Tesseract，下载语言数据 %s …", filename)
            with urllib.request.urlopen(url, timeout=60) as response:  # noqa: S310
                payload = response.read()
            if len(payload) != size:
                raise RuntimeError(f"{filename} 大小不符：{len(payload)} != {size}")
            blob = b"blob " + str(len(payload)).encode() + b"\x00" + payload
            actual = hashlib.sha1(blob).hexdigest()
            if actual != git_sha1:
                raise RuntimeError(f"{filename} 校验失败：{actual} != {git_sha1}")
            path.write_bytes(payload)
        return target

    def status(self) -> list[dict[str, Any]]:
        """面板/启动自检用：每个引擎是否可用、版本、原因。"""
        out: list[dict[str, Any]] = []
        for name in ENGINES:
            ok = self.available(name)
            reason = ""
            if not ok:
                if name == "tesseract":
                    reason = "缺少 tesserocr 轮子"
                elif name == "paddleocr":
                    reason = "缺少 paddleocr/paddlepaddle"
                else:
                    reason = "缺少 rapidocr/onnxruntime"
            out.append({
                "value": name,
                "label": ENGINE_LABELS.get(name, name),
                "available": ok,
                "version": self._version(name),
                "reason": reason,
            })
        return out

    def _version(self, name: str) -> str:
        pkg = "rapidocr" if name == "rapidocr" else (
            "paddleocr" if name == "paddleocr" else "tesserocr"
        )
        try:
            return str(importlib.metadata.version(pkg))
        except Exception:
            return ""

    def _open_engine(self, name: str, profile: str) -> Any:
        """同步构造引擎（在 to_thread 中调用；缓存实例）。"""
        cached = self._engines.get(f"{name}:{profile}")
        if cached is not None:
            return cached
        if name == "rapidocr":
            engine = self._make_rapidocr(profile)
        elif name == "paddleocr":
            engine = self._make_paddleocr(profile)
        elif name == "tesseract":
            engine = self._make_tesseract()
        else:
            raise RuntimeError(f"未知 OCR 引擎：{name}")
        self._engines[f"{name}:{profile}"] = engine
        return engine

    def _make_rapidocr(self, profile: str) -> Any:
        try:
            from rapidocr import RapidOCR  # type: ignore
        except Exception:
            from rapidocr_onnxruntime import RapidOCR  # type: ignore
        #: RapidOCR 不同版本的构造参数不同；不传未知参数，避免“升级即崩”。
        #: profile 目前只进入结果元数据；模型档位由安装的 RapidOCR 版本决定。
        return (RapidOCR(), profile)

    def _make_paddleocr(self, profile: str) -> Any:
        #: PaddleOCR 3.x 的 API 与 2.x 差异较大；用最小公共参数，失败时由
        #: 调用方转成 status=error，不会影响其它引擎。
        from paddleocr import PaddleOCR  # type: ignore

        last: Exception | None = None
        for kwargs in (
            {
                "use_doc_orientation_classify": False,
                "use_doc_unwarping": False,
                "use_textline_orientation": False,
                "lang": "ch",
            },
            {"use_angle_cls": True, "lang": "ch"},
            {"lang": "ch"},
        ):
            try:
                return (PaddleOCR(**kwargs), profile)
            except Exception as exc:  # pragma: no cover - 取决于 Paddle 版本
                last = exc
        raise RuntimeError(f"PaddleOCR 初始化失败：{type(last).__name__}")

    def _make_tesseract(self) -> Any:
        from tesserocr import PyTessBaseAPI  # type: ignore

        tessdata = self._ensure_tessdata()
        langs = []
        if (tessdata / "chi_sim.traineddata").is_file():
            langs.append("chi_sim")
        if (tessdata / "eng.traineddata").is_file():
            langs.append("eng")
        if not langs:
            raise RuntimeError("缺少 tessdata 语言数据")
        return (PyTessBaseAPI(path=str(tessdata), lang="+".join(langs)), "")

    # -- 识别 -----------------------------------------------------------

    async def recognize(
        self,
        images: Sequence[tuple[str, bytes]],
        *,
        group_ref: str = "",
        engine: str | None = None,
        profile: str = "auto",
    ) -> list[dict[str, Any]]:
        """批量识别图片；每条结果包含 status/text/confidence/elapsed/engine/detail。

        Args:
            images: ``(url, bytes)``，由调用方去重/限量后传入。
            group_ref: 仅用于日志（OCR 结果入库在外层做）。
            engine: 覆盖设置里的引擎；``None`` = 按设置。
            profile: 引擎档位（当前记录到结果元数据，不改变可用性）。

        Returns:
            与 ``images`` 同序的结果列表；失败也会返回一条 ``status=error``。
        """
        if not images:
            return []
        if not self.enabled():
            return [self._failure("", "OCR 总开关已关闭") for _ in images]
        name = str(engine or self.engine()).strip().lower()
        if name not in ENGINES:
            name = self.engine()
        if not self.available(name):
            reason = f"OCR 引擎不可用：{name}"
            return [self._failure("", reason, engine=name, profile=profile) for _ in images]

        timeout = self._float(keys.ADV_OCR_TIMEOUT_SECONDS, 15.0, 1.0)
        min_conf = self._float(keys.ADV_OCR_MIN_CONFIDENCE, 0.0, 0.0)
        max_chars = self._int(keys.ADV_OCR_MAX_CHARS, 0, 0)
        jobs = [
            self._recognize_one(str(url or ""), bytes(data or b""), name, profile,
                                timeout, min_conf, max_chars)
            for url, data in images
        ]
        return list(await asyncio.gather(*jobs))

    async def _recognize_one(
        self,
        url: str,
        data: bytes,
        engine: str,
        profile: str,
        timeout: float,
        min_conf: float,
        max_chars: int,
    ) -> dict[str, Any]:
        started = time.monotonic()
        try:
            async with self._sem:
                raw = await asyncio.wait_for(
                    asyncio.to_thread(
                        self._recognize_sync, url, data, engine, profile, min_conf
                    ),
                    timeout=timeout,
                )
        except asyncio.TimeoutError:
            return self._failure(url, f"OCR 超时（>{timeout:.1f}s）", engine=engine,
                                 profile=profile, status="timeout",
                                 elapsed_ms=int((time.monotonic() - started) * 1000))
        except Exception as exc:  # noqa: BLE001
            return self._failure(url, f"{type(exc).__name__}: {exc}", engine=engine,
                                 profile=profile,
                                 elapsed_ms=int((time.monotonic() - started) * 1000))
        text = str(raw.get("text") or "")
        truncated = False
        if max_chars > 0 and len(text) > max_chars:
            text = text[:max_chars]
            truncated = True
        return {
            "url": url,
            "text": text,
            "confidence": raw.get("confidence"),
            "status": "ok",
            "detail": ("truncated" if truncated else ""),
            "engine": engine,
            "engine_version": self._version(engine),
            "profile": profile,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "truncated": truncated,
        }

    def _recognize_sync(
        self, url: str, data: bytes, engine: str, profile: str, min_conf: float
    ) -> dict[str, Any]:
        #: 惰性构造放在线程里，避免首次加载模型阻塞事件循环。
        loaded = self._engines.get(f"{engine}:{profile}")
        if loaded is None:
            with _SYNC_LOCK:
                loaded = self._engines.get(f"{engine}:{profile}")
                if loaded is None:
                    loaded = self._open_engine(engine, profile)
        obj, _ = loaded if isinstance(loaded, tuple) else (loaded, "")
        if engine == "rapidocr":
            return _run_rapidocr(obj, data, min_conf)
        if engine == "paddleocr":
            return _run_paddleocr(obj, data, min_conf)
        if engine == "tesseract":
            return _run_tesseract(obj, data)
        raise RuntimeError(f"未知 OCR 引擎：{engine}")

    def _failure(
        self, url: str, reason: str, *, engine: str = "", profile: str = "",
        status: str = "error", elapsed_ms: int = 0,
    ) -> dict[str, Any]:
        self._last_error = str(reason or "")
        _log.warning("[N-Guard] OCR 未完成（%s）：%s", status, reason)
        return {
            "url": url, "text": "", "confidence": None, "status": status,
            "detail": str(reason or ""), "engine": engine,
            "engine_version": self._version(engine) if engine else "",
            "profile": profile, "elapsed_ms": int(elapsed_ms), "truncated": False,
        }

    @property
    def last_error(self) -> str:
        return self._last_error

    def reset(self) -> None:
        """清掉已加载引擎/路径缓存（引擎安装/卸载后调用）。"""
        self._engines.clear()
        self._last_error = ""


#: 引擎构造在本进程里只允许一个线程同时初始化（onnxruntime/paddle 初始化会争内存）。
_SYNC_LOCK = __import__("threading").Lock()


def _pil_image(data: bytes) -> Any:
    from PIL import Image

    return Image.open(io.BytesIO(data)).convert("RGB")


def _numpy_image(data: bytes) -> Any:
    import numpy as np

    return np.asarray(_pil_image(data))


def _run_rapidocr(engine: Any, data: bytes, min_conf: float) -> dict[str, Any]:
    """兼容 RapidOCR 3.x 的 Result 对象与旧版 (result, elapse) 元组。"""
    try:
        out = engine(_numpy_image(data))
    except TypeError:
        out = engine(_pil_image(data))
    lines: list[str] = []
    scores: list[float] = []
    # 3.x: out.txts / out.scores；旧版: (list[[box, text, score]], elapse)
    txts = getattr(out, "txts", None)
    if txts is None and isinstance(out, tuple) and out:
        payload = out[0]
        txts = [row[1] for row in payload if isinstance(row, (list, tuple)) and len(row) >= 2]
        scores = [float(row[2]) for row in payload
                  if isinstance(row, (list, tuple)) and len(row) >= 3]
    if txts is not None:
        lines = [str(x or "") for x in txts]
    if not scores:
        sc = getattr(out, "scores", None)
        if sc is not None:
            try:
                scores = [float(x) for x in sc]
            except Exception:
                scores = []
    kept: list[str] = []
    for i, line in enumerate(lines):
        line = str(line or "").strip()
        if not line:
            continue
        if i < len(scores) and scores[i] < min_conf:
            continue
        kept.append(line)
    conf = (sum(scores) / len(scores)) if scores else None
    return {"text": "\n".join(kept), "confidence": conf}


def _run_paddleocr(engine: Any, data: bytes, min_conf: float) -> dict[str, Any]:
    image = _numpy_image(data)
    try:
        out = engine.predict(image)
    except AttributeError:
        out = engine.ocr(image, cls=True)
    except Exception:
        out = engine.ocr(image, cls=True)
    texts: list[str] = []
    scores: list[float] = []

    def _walk(node: Any) -> None:
        if node is None:
            return
        if isinstance(node, Mapping):
            for key in ("rec_texts", "texts"):
                if isinstance(node.get(key), (list, tuple)):
                    texts.extend(str(x) for x in node[key])
                    break
            for key in ("rec_scores", "scores"):
                if isinstance(node.get(key), (list, tuple)):
                    try:
                        scores.extend(float(x) for x in node[key])
                    except Exception:
                        pass
                    break
            for key in ("res", "result", "data"):
                if key in node:
                    _walk(node[key])
            return
        if isinstance(node, (list, tuple)):
            # 兼容 [box, (text, score)] 的旧格式
            if len(node) >= 2 and isinstance(node[0], (list, tuple)) and (
                isinstance(node[1], (list, tuple)) and len(node[1]) >= 2
                and isinstance(node[1][0], str)
            ):
                texts.append(str(node[1][0]))
                try:
                    scores.append(float(node[1][1]))
                except Exception:
                    pass
                return
            for item in node:
                _walk(item)

    _walk(out)
    kept = [t.strip() for i, t in enumerate(texts)
            if t.strip() and (i >= len(scores) or scores[i] >= min_conf)]
    conf = (sum(scores) / len(scores)) if scores else None
    return {"text": "\n".join(kept), "confidence": conf}


def _run_tesseract(engine: Any, data: bytes) -> dict[str, Any]:
    api = engine
    #: PyTessBaseAPI 实例不是线程安全的；用户把并发调高时串行化同一实例。
    with _SYNC_LOCK:
        try:
            api.SetImage(_pil_image(data))
            text = str(api.GetUTF8Text() or "")
        finally:
            try:
                api.Clear()
            except Exception:
                pass
    return {"text": text.strip(), "confidence": None}


__all__ = ["ENGINE_LABELS", "ENGINES", "OcrService"]
