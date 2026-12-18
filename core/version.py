"""Plugin version information.

The AstrBot manifest is the canonical version source because AstrBot Cloud reads
its version before loading the plugin. Front-end and README version mirrors are
synchronized by ``tools/sync_version.py`` for releases.
"""

from __future__ import annotations

import re
import time
from pathlib import Path

_VERSION_PATTERN = re.compile(r"(?m)^version:\s*[\"']?v?(\d+\.\d+\.\d+)[\"']?\s*$")


def _read_plugin_version() -> str:
    """Read and validate the version from the required AstrBot manifest."""
    manifest = Path(__file__).resolve().parents[1] / "metadata.yaml"
    try:
        contents = manifest.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise RuntimeError(f"Cannot read plugin manifest: {manifest}") from exc

    match = _VERSION_PATTERN.search(contents)
    if match is None:
        raise RuntimeError(f"Plugin manifest has no valid version field: {manifest}")
    return f"v{match.group(1)}"


__version__ = _read_plugin_version()
_loaded_at: float = 0.0


def mark_loaded() -> float:
    """Record when the current plugin backend was loaded."""
    global _loaded_at
    _loaded_at = time.time()
    return _loaded_at


def loaded_at() -> float:
    """Return the plugin load time, or zero before initialization."""
    return _loaded_at


def stamp() -> str:
    """Return the current local time for logs and the dashboard."""
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def describe() -> dict[str, object]:
    """Return version information for the dashboard API."""
    return {"version": __version__, "loaded_at": _loaded_at}


__all__ = ["__version__", "describe", "loaded_at", "mark_loaded", "stamp"]
