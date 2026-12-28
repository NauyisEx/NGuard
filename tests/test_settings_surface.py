from __future__ import annotations

import logging
import sys
import unittest
from types import ModuleType

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError:
    astrbot = ModuleType("astrbot")
    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("test.settings_surface")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core import keys
from core.config import Settings
from features.settings_schema import build_settings_page, default_settings


class SettingsSurfaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.schema_keys = set(default_settings())
        self.page = build_settings_page(Settings(default_settings()))
        self.visible = {
            field["key"]
            for theme in self.page["themes"]
            for bucket in ("basic", "advanced")
            for field in theme[bucket]
        }
        self.notify = {
            field["key"]
            for bucket in ("basic", "advanced")
            for field in self.page["notify_fields"][bucket]
        }
        self.group = set(self.page["group_scoped_keys"])
        self.model_page = set(self.page["elsewhere_keys"]["模型调用管理"])
        self.binding_page = set(self.page["elsewhere_keys"]["群与绑定"])

    def test_every_schema_key_has_exactly_one_configuration_surface(self) -> None:
        self.assertEqual(self.binding_page, {keys.ENABLED_PLATFORM_IDS})
        surfaces = (self.visible, self.notify, self.group, self.model_page, self.binding_page)
        self.assertEqual(set().union(*surfaces), self.schema_keys)
        self.assertEqual(sum(len(surface) for surface in surfaces), len(self.schema_keys))
        for index, left in enumerate(surfaces):
            for right in surfaces[index + 1:]:
                self.assertFalse(left & right)

    def test_judge_theme_is_restored_without_model_management_mirror_keys(self) -> None:
        judge = next(theme for theme in self.page["themes"] if theme["id"] == "judge")
        judge_keys = {field["key"] for field in judge["advanced"]}
        self.assertEqual(len(judge_keys), 27)
        self.assertIn("advanced.judge_timeout_seconds", judge_keys)
        self.assertNotIn("advanced.judge_parallel_enabled", judge_keys)
        self.assertNotIn("advanced.judge_model_concurrency", judge_keys)
        self.assertNotIn("advanced.judge_concurrency_wait_ms", judge_keys)
        self.assertNotIn(keys.LLM_RELAY_ENABLED, judge_keys)
        self.assertNotIn(keys.ADV_RELAY_TOTAL_TIMEOUT_SECONDS, judge_keys)
        self.assertEqual(self.model_page, {
            keys.LLM_RELAY_ENABLED,
            keys.ADV_RELAY_TOTAL_TIMEOUT_SECONDS,
        })

    def test_whole_theme_move_for_email_is_preserved(self) -> None:
        self.assertNotIn("notify", {theme["id"] for theme in self.page["themes"]})
        self.assertEqual(len(self.notify), 22)
        self.assertIn("notify_smtp_host", self.notify)
        self.assertIn("advanced.notify_attach_image", self.notify)
        self.assertIn("advanced.judge_alert_enable", self.notify)


if __name__ == "__main__":
    unittest.main()
