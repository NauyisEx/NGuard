"""OCR 引擎的「安装之后按需下载」管理器（v0.72.0）。

用户 2026-11-04 改案：不再分 Lite / OCR 两个插件包（zip 大小几乎一样），
改为**一个插件包**；装好后在面板里选择要下载哪几个 OCR 引擎，按需安装。

约束：
* 不把引擎塞进插件 zip / 不依赖用户手动 pip/系统安装；
* 每个引擎装到自己的隔离目录 ``<data_dir>/ocr_engines/<engine>``，
  用户可以删目录/面板卸载来省空间；
* 只允许固定引擎名 + 固定 requirements，**不接受任意包名**；
* pip 安装是长任务：放到后台 asyncio 任务，面板轮询状态；日志落盘；
* 不阻塞事件循环；失败可见、可重试。
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Mapping

from core import keys
from core.log import get_logger

_log = get_logger()

#: 每个引擎的固定依赖（只允许这些；升级时改这里并重新测试）。
#: 体积是“安装后大致占用”，用于面板提示，不是承诺值。
ENGINE_SPECS: dict[str, dict[str, Any]] = {
    "rapidocr": {
        "label": "RapidOCR（ONNX，跨平台，推荐）",
        "requirements": ("rapidocr==3.10.0", "onnxruntime==1.31.1"),
        "size_hint": "约 100–200MB",
        "note": "轻量、跨平台；默认引擎。",
    },
    "paddleocr": {
        "label": "PaddleOCR（中文精度更高，较大）",
        "requirements": ("paddlepaddle==3.3.1", "paddleocr==3.7.0"),
        "size_hint": "约 500MB–1GB",
        "note": "仅 Python 3.13 + Windows/Linux x86_64/macOS arm64 有轮子；模型首次使用下载。",
    },
    "tesseract": {
        "label": "Tesseract（轻量，语言数据自动下载）",
        "requirements": ("tesserocr==2.12.0",),
        "size_hint": "约 30–80MB",
        "note": "tesserocr 轮子自带 Tesseract/Leptonica；中文/英文语言数据首次使用下载。",
    },
}

_STATUS_FILE = "state.json"
_MARKER = ".nguard-ocr-engine"
_MAX_LOG_BYTES = 2 * 1024 * 1024
#: 国内镜像顺序（可被设置覆盖；每个失败后自动尝试下一个，最后官方源兜底）。
#: 2026-11-04 真机教训：清华镜像没有 tesserocr 项目（from versions: none），
#: 不能只配一个镜像；多个镜像依次降级 + 官方源兜底。
_DOMESTIC_PIP_INDEXES: tuple[str, ...] = (
    "https://pypi.tuna.tsinghua.edu.cn/simple",
    "https://mirrors.aliyun.com/pypi/simple/",
    "https://pypi.mirrors.ustc.edu.cn/simple/",
    "https://mirrors.cloud.tencent.com/pypi/simple",
    "https://repo.huaweicloud.com/repository/pypi/simple",
)
_OFFICIAL_PIP_INDEX = "https://pypi.org/simple"
_DEFAULT_PIP_INDEXES: tuple[str, ...] = (*_DOMESTIC_PIP_INDEXES, _OFFICIAL_PIP_INDEX)
_DEFAULT_PIP_INDEX = ",".join(_DEFAULT_PIP_INDEXES)
_PIP_INDEX_KEY = getattr(keys, "ADV_OCR_PIP_INDEX", "advanced.ocr_pip_index")
_PIP_TIMEOUT_SECONDS = 30
_PIP_RETRIES = 1
_PIP_OFFICIAL_TIMEOUT_SECONDS = 60
_PIP_OFFICIAL_RETRIES = 3


class OcrEngineManager:
    """引擎目录/依赖/pip 安装/卸载/状态。"""

    def __init__(
        self, data_dir: Any = None, *, settings: Any = None, on_change: Any = None
    ) -> None:
        self._data_dir = Path(str(data_dir)) if data_dir else None
        self._root = self._data_dir / "ocr_engines" if self._data_dir else None
        self._settings = settings
        self._on_change = on_change
        self._tasks: dict[str, asyncio.Task[Any]] = {}
        self._state_path = self._root / _STATUS_FILE if self._root else None
        #: 插件启动时把历史安装的引擎目录接上，否则惰性 import 找不到包。
        self._load_paths()

    # -- 基础 -----------------------------------------------------------

    def _state(self) -> dict[str, dict[str, Any]]:
        if self._state_path is None or not self._state_path.is_file():
            return {}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _save_state(self, state: Mapping[str, Any]) -> None:
        if self._state_path is None:
            return
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(dict(state), ensure_ascii=False, indent=2),
                           encoding="utf-8")
            tmp.replace(self._state_path)
        except Exception as exc:  # noqa: BLE001
            _log.warning("[N-Guard] 保存 OCR 引擎状态失败：%s", type(exc).__name__)

    def pip_indexes(self) -> list[str]:
        """当前安装源顺序：设置的镜像（逗号/空格/换行分隔）+ 其余国内镜像 + 官方源。"""
        configured = ""
        if self._settings is not None:
            try:
                configured = str(
                    self._settings.get_str(_PIP_INDEX_KEY, _DEFAULT_PIP_INDEX) or ""
                )
            except Exception:
                configured = ""
        tokens: list[str] = []
        for chunk in configured.replace("\n", ",").replace(";", ",").split(","):
            token = chunk.strip()
            if token and token.lower().startswith(("http://", "https://")):
                tokens.append(token)
        #: 用户配置的源优先；再补国内镜像；官方永远最后。去重但保持顺序。
        ordered: list[str] = []
        for token in (*tokens, *_DOMESTIC_PIP_INDEXES, _OFFICIAL_PIP_INDEX):
            if token and token not in ordered:
                ordered.append(token)
        return ordered

    def pip_index(self) -> str:
        """首个安装源（兼容旧接口/面板显示）。"""
        indexes = self.pip_indexes()
        return indexes[0] if indexes else ""

    def _install_command(
        self, engine: str, staging: Path, *, index: str | None = None,
        timeout: int = _PIP_TIMEOUT_SECONDS, retries: int = _PIP_RETRIES,
    ) -> list[str]:
        cmd = [
            sys.executable, "-m", "pip", "install",
            "--disable-pip-version-check", "--no-input", "--upgrade",
            "--timeout", str(timeout),
            "--retries", str(retries),
            "--target", str(staging),
        ]
        use_index = index or ""
        if use_index:
            cmd.extend(["--index-url", use_index])
        cmd.extend(ENGINE_SPECS[engine]["requirements"])
        return cmd

    @staticmethod
    def _tail(path: Path, limit: int = 40) -> str:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-max(1, limit):])
        except Exception:
            return ""

    def _target(self, engine: str) -> Path | None:
        if self._root is None:
            return None
        return self._root / engine

    def _installed(self, engine: str) -> bool:
        target = self._target(engine)
        return bool(target is not None and (target / _MARKER).is_file())

    def _log_path(self, engine: str) -> Path | None:
        if self._root is None:
            return None
        return self._root / f"{engine}.log"

    def _load_paths(self) -> None:
        """把已安装引擎目录加入 sys.path，让惰性 import 找得到。"""
        for engine in ENGINE_SPECS:
            target = self._target(engine)
            if target is None or not self._installed(engine):
                continue
            text = str(target)
            if text not in sys.path:
                sys.path.insert(0, text)

    def _refresh(self) -> None:
        self._load_paths()
        if callable(self._on_change):
            try:
                self._on_change()
            except Exception:
                pass

    # -- 状态 -----------------------------------------------------------

    def status(self) -> list[dict[str, Any]]:
        self._load_paths()
        saved = self._state()
        rows: list[dict[str, Any]] = []
        for engine, spec in ENGINE_SPECS.items():
            target = self._target(engine)
            installed = self._installed(engine)
            item = saved.get(engine) if isinstance(saved.get(engine), dict) else {}
            status = "installed" if installed else str(item.get("status") or "not_installed")
            if status == "installing" and engine not in self._tasks:
                status = "interrupted"
            rows.append({
                "engine": engine,
                "label": spec["label"],
                "size_hint": spec["size_hint"],
                "note": spec["note"],
                "installed": installed,
                "status": status,
                "error": "" if installed else str(item.get("error") or ""),
                "log_path": str(self._log_path(engine) or ""),
                "log_tail": "" if installed else self.log_tail(engine, 20),
                "target": str(target or ""),
                "updated_at": float(item.get("updated_at") or 0.0),
            })
        return rows

    def log_tail(self, engine: str, limit: int = 30) -> str:
        path = self._log_path(engine)
        if path is None or not path.is_file():
            return ""
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            return "\n".join(lines[-max(1, limit):])
        except Exception:
            return ""

    # -- 安装 -----------------------------------------------------------

    async def start_install(self, engine: str) -> dict[str, Any]:
        name = str(engine or "").strip().lower()
        if name not in ENGINE_SPECS:
            return {"ok": False, "message": "未知 OCR 引擎"}
        if self._root is None:
            return {"ok": False, "message": "数据目录不可用，无法安装 OCR 引擎"}
        if self._installed(name):
            return {"ok": True, "message": "该引擎已经安装", "status": "installed"}
        running = self._tasks.get(name)
        if running is not None and not running.done():
            return {"ok": True, "message": "该引擎正在安装", "status": "installing"}
        state = self._state()
        state[name] = {"status": "installing", "updated_at": time.time(), "error": ""}
        self._save_state(state)
        self._tasks[name] = asyncio.create_task(self._install(name))
        return {"ok": True, "message": "已开始安装", "status": "installing"}

    async def _install(self, engine: str) -> None:
        state = self._state()
        staging = self._root / f".{engine}.installing-{int(time.time())}" if self._root else None
        log_path = self._log_path(engine)
        try:
            if staging is None or log_path is None:
                raise RuntimeError("数据目录不可用")
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            log_path.parent.mkdir(parents=True, exist_ok=True)
            configured_indexes = self.pip_indexes()
            attempts: list[tuple[str, str]] = [
                (f"源{i + 1}/{len(configured_indexes)}", index)
                for i, index in enumerate(configured_indexes)
            ]
            rc = 1
            with log_path.open("ab") as log:
                log.write(
                    f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} install {engine} ===\n".encode()
                )
                log.write(f"python={sys.version.split()[0]} executable={sys.executable}\n".encode())
                log.write(f"sources={configured_indexes}\n".encode())
                log.flush()
                for label, index in attempts:
                    official = index == _OFFICIAL_PIP_INDEX
                    cmd = self._install_command(
                        engine, staging, index=index,
                        timeout=_PIP_OFFICIAL_TIMEOUT_SECONDS if official else _PIP_TIMEOUT_SECONDS,
                        retries=_PIP_OFFICIAL_RETRIES if official else _PIP_RETRIES,
                    )
                    log.write(f"\n--- {label}: {index or 'pip 默认'} ---\n".encode())
                    log.flush()
                    _log.info("[N-Guard] 安装 OCR 引擎 %s（%s）：%s", engine, label, " ".join(cmd))
                    proc = await asyncio.create_subprocess_exec(
                        *cmd, stdout=log, stderr=asyncio.subprocess.STDOUT,
                    )
                    rc = await proc.wait()
                    if rc == 0:
                        break
                    #: 镜像缺 wheel/同步滞后时自动试下一个源；官方永远最后。
                    log.write(f"--- pip 退出码 {rc} ---\n".encode())
                    log.flush()
            if rc != 0:
                tail = self._tail(log_path, 25)
                raise RuntimeError(
                    f"pip 退出码 {rc}；已尝试 {len(configured_indexes)} 个安装源。"
                    + (f" 最后日志：{tail}" if tail else " 详见日志")
                )
            (staging / _MARKER).write_text(engine, encoding="utf-8")
            target = self._target(engine)
            if target is None:
                raise RuntimeError("数据目录不可用")
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
            staging.replace(target)
            state = self._state()
            state[engine] = {"status": "installed", "updated_at": time.time(), "error": ""}
            self._save_state(state)
            self._refresh()
            _log.info("[N-Guard] OCR 引擎安装完成：%s", engine)
        except Exception as exc:  # noqa: BLE001
            if staging is not None:
                shutil.rmtree(staging, ignore_errors=True)
            message = f"{type(exc).__name__}: {exc}"
            state = self._state()
            state[engine] = {"status": "error", "updated_at": time.time(), "error": message}
            self._save_state(state)
            _log.warning("[N-Guard] OCR 引擎安装失败（%s）：%s", engine, message)
        finally:
            self._tasks.pop(engine, None)

    async def uninstall(self, engine: str) -> dict[str, Any]:
        name = str(engine or "").strip().lower()
        if name not in ENGINE_SPECS:
            return {"ok": False, "message": "未知 OCR 引擎"}
        task = self._tasks.get(name)
        if task is not None and not task.done():
            return {"ok": False, "message": "该引擎正在安装，不能卸载"}
        target = self._target(name)
        if target is None:
            return {"ok": False, "message": "数据目录不可用"}
        try:
            shutil.rmtree(target, ignore_errors=True)
            state = self._state()
            state[name] = {"status": "not_installed", "updated_at": time.time(), "error": ""}
            self._save_state(state)
            self._refresh()
            return {"ok": True, "message": "已卸载", "status": "not_installed"}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": f"卸载失败：{type(exc).__name__}: {exc}"}


__all__ = ["ENGINE_SPECS", "OcrEngineManager"]
