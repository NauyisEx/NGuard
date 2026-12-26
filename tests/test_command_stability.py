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
    api.logger = logging.getLogger("test.command_stability")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core.commands import CommandRegistry
from features.command_catalog import CommandCatalog
from features.image_command_feature import ImageBlacklistCommand
from features.recall_commands import RecallQuotedCommand
from features.report_feature import ReportCommand


class ReverseLookupCommandWarningTests(unittest.TestCase):
    def test_lookup_dependent_commands_expose_warning_and_reason(self) -> None:
        catalog = CommandCatalog(CommandRegistry([
            ReportCommand(),
            RecallQuotedCommand(),
            ImageBlacklistCommand(),
        ]))
        rows = {row["name"]: row for row in catalog.view()["commands"]}
        for name in ("群守卫举报", "群守卫撤回", "群守卫拉黑图片"):
            row = rows[name]
            self.assertTrue(row["lookup_may_be_unstable"], name)
            self.assertTrue(row["lookup_warning"], name)
            self.assertIn("QQ", row["lookup_warning"])
            self.assertIn("反查", row["lookup_warning"])
        self.assertIn("本地原始留痕", rows["群守卫举报"]["lookup_warning"])
        self.assertIn("本地原始留痕", rows["群守卫撤回"]["lookup_warning"])
        self.assertIn("内存", rows["群守卫拉黑图片"]["lookup_warning"])
        self.assertIn("同一条消息", rows["群守卫拉黑图片"]["lookup_warning"])

    def test_console_renders_backend_warning_without_hardcoded_command_names(self) -> None:
        root = Path(__file__).resolve().parents[1]
        app = (root / "pages" / "console" / "app.js").read_text(encoding="utf-8")
        html = (root / "pages" / "console" / "index.html").read_text(encoding="utf-8")
        self.assertIn("row.lookup_may_be_unstable === true", app)
        self.assertIn("row.lookup_warning", app)
        self.assertIn("command-lookup-warning", app)
        self.assertIn("引用反查可能不稳定", app)
        self.assertIn("可能不稳定", app)
        self.assertIn(".command-lookup-warning", html)


if __name__ == "__main__":
    unittest.main()
