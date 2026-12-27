from __future__ import annotations

import logging
import sys
import unittest
from pathlib import Path
from types import ModuleType

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError:
    astrbot = ModuleType("astrbot")
    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("test.overview_ocr")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from features.webui_ocr import build_ocr_readiness


class _Settings:
    def __init__(self, *, enabled=True, engine="auto"):
        self.enabled = enabled
        self.engine = engine

    def get_bool(self, key, default=False):
        return self.enabled if key == "advanced.ocr_enable" else default

    def get_str(self, key, default=""):
        return self.engine if key == "advanced.ocr_engine" else default


class _Ocr:
    def __init__(self, available, selected="rapidocr"):
        self._available = set(available)
        self._selected = selected

    def engine(self):
        return self._selected

    def available(self, engine=None):
        return str(engine or self._selected) in self._available


class OverviewOcrReadinessTests(unittest.TestCase):
    def test_no_installed_engine_is_a_confirmed_warning_state(self) -> None:
        state = build_ocr_readiness({
            "settings": _Settings(enabled=True, engine="auto"),
            "ocr": _Ocr(set(), "rapidocr"),
        })
        self.assertTrue(state["known"])
        self.assertEqual(state["available_engines"], [])
        self.assertIs(state["any_installed"], False)
        self.assertIs(state["engine_ready"], False)
        self.assertIs(state["effective"], False)
        self.assertEqual(state["reason"], "missing_engine")

    def test_installed_other_engine_does_not_mask_unavailable_selection(self) -> None:
        state = build_ocr_readiness({
            "settings": _Settings(enabled=True, engine="rapidocr"),
            "ocr": _Ocr({"paddleocr"}, "rapidocr"),
        })
        self.assertEqual(state["available_engines"], ["paddleocr"])
        self.assertIs(state["any_installed"], True)
        self.assertIs(state["selected_available"], False)
        self.assertEqual(state["reason"], "selected_unavailable")

    def test_missing_service_is_unknown_instead_of_false_missing(self) -> None:
        state = build_ocr_readiness({"settings": _Settings()})
        self.assertFalse(state["known"])
        self.assertIsNone(state["any_installed"])
        self.assertEqual(state["reason"], "status_unavailable")

    def test_overview_console_renders_strong_missing_ocr_task(self) -> None:
        root = Path(__file__).resolve().parents[1]
        app = (root / "pages" / "console" / "app.js").read_text(encoding="utf-8")
        self.assertIn("var ocr = objectOf(data.ocr)", app)
        self.assertIn("没有安装 OCR 引擎", app)
        self.assertIn("所有勾选了 OCR 的规则均不会生效", app)
        self.assertIn('title: "当前选择的 OCR 引擎不可用"', app)
        self.assertIn("severity: 0", app)


if __name__ == "__main__":
    unittest.main()
