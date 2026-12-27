from __future__ import annotations

import json
import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, patch

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError:
    astrbot = ModuleType("astrbot")
    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("test.regex_lists")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core.config import Settings
from core.context import ReviewContext
from core.models import ActionKind, MessageEnvelope, Verdict
from core.policy import EffectivePolicy
from core.regex_rules import (
    HAS_HARD_TIMEOUT,
    MAX_PATTERN_LEN,
    RegexBudget,
    RegexPatternError,
    compile_pattern,
    search_pattern,
    validate_pattern,
)
from core.rules.wordlist import WordListRule
from features.settings_schema import default_settings
from features.webui_regexlists_io import apply_regex_import, build_regex_export
from features.webui_regexlists_routes import build_regexlist_handlers
from features.webui_builtin_rules_routes import build_builtin_rule_handlers
from features.wordlist_feature import WordlistStage
from infra.local_rules_migration import migrate_legacy_regex_settings
from infra.regex_runtime import RegexRuleMatcher
from infra.storage import SqliteStore
from infra.wordlist import WordMatcher


def message(text: str, group: str = "group-1") -> MessageEnvelope:
    return MessageEnvelope(
        platform="qq_official", platform_id="bot-1", group_ref=group,
        sender_ref="member-1", sender_name="成员", message_id="message-1",
        text=text, timestamp=time.time(),
    )


class RegexCoreTests(unittest.TestCase):
    def test_validation_and_limits(self) -> None:
        self.assertTrue(validate_pattern(r"abc\d+")[0])
        self.assertFalse(validate_pattern("[")[0])
        self.assertFalse(validate_pattern("")[0])
        self.assertFalse(validate_pattern("a\nb")[0])
        self.assertFalse(validate_pattern("a" * (MAX_PATTERN_LEN + 1))[0])
        with self.assertRaises(RegexPatternError):
            compile_pattern("(")

    def test_pattern_spaces_are_preserved(self) -> None:
        compiled = compile_pattern(" abc ")
        self.assertIsNotNone(compiled.search("x abc y"))
        self.assertIsNone(compiled.search("abc"))

    @unittest.skipUnless(HAS_HARD_TIMEOUT, "需要 regex 安全引擎")
    def test_catastrophic_backtracking_times_out(self) -> None:
        compiled = compile_pattern(r"(a+)+$")
        result = search_pattern(compiled, "a" * 5000 + "!", timeout_ms=5)
        self.assertTrue(result.timed_out)
        self.assertFalse(result.matched)


class RegexListIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.temp.name) / "regex.db")
        self.assertTrue(await self.store.initialize())
        self.matcher = RegexRuleMatcher(self.store)

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.temp.cleanup()

    async def _group(self, name: str = "引流正则") -> int:
        lid = await self.store.upsert_regex_list(
            name=name, enabled=True, recall=True, warn=False, notify=False,
            mute=True, mute_seconds=90, severity=9, global_scope=True,
            ocr_image_text=False,
        )
        await self.store.add_regex_rules(lid, [(r"加群\s*\d+", True), (r"vx[:：]\w+", True)])
        self.matcher.invalidate()
        return lid

    def _stage(self) -> WordlistStage:
        return WordlistStage(
            WordMatcher(self.store), self.store.defs_for_group,
            store=self.store, settings=Settings(default_settings()),
            regex_matcher=self.matcher,
            regex_list_defs=self.store.regex_lists_for_group,
        )

    async def test_storage_edit_toggle_remove_and_duplicates(self) -> None:
        lid = await self._group()
        rows, total = await self.store.list_regex_rules(lid)
        self.assertEqual(total, 2)
        first = rows[0]
        self.assertTrue(await self.store.update_regex_rule(first["id"], pattern=r"新规则\d+"))
        self.assertTrue(await self.store.set_regex_rule_enabled(first["id"], False))
        self.assertTrue(await self.store.remove_regex_rule(first["id"]))
        added, duplicate = await self.store.add_regex_rules(lid, [(rows[1]["pattern"], True)])
        self.assertEqual((added, duplicate), (0, 1))

    async def test_stage_hits_regex_and_skips_model(self) -> None:
        await self._group()
        text = "请加群 12345"
        ctx = ReviewContext(
            envelope=message(text), policy=EffectivePolicy(),
            settings=Settings(default_settings()), now=time.time(),
            materials={"audit_text": text},
        )
        out = await self._stage().run(ctx)
        hits = out.context.materials["wl_hits"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["hit_key"], "regex:1")
        self.assertEqual(hits[0]["hit_type"], "regex")
        self.assertEqual(hits[0]["hits"], ())
        verdict = await WordListRule().evaluate(
            ctx.envelope, SimpleNamespace(materials=out.context.materials)
        )
        self.assertEqual(verdict.verdict, Verdict.VIOLATION)
        self.assertIn("自定义正则", verdict.category)
        self.assertNotIn("加群", verdict.reason)

    async def test_scope_only_applies_selected_group(self) -> None:
        lid = await self.store.upsert_regex_list(
            name="分群规则", enabled=True, recall=True, global_scope=False
        )
        await self.store.add_regex_rules(lid, [(r"secret", True)])
        await self.store.set_regex_targets(lid, ["group-2"])
        self.matcher.invalidate()
        self.assertEqual(len(await self.store.regex_lists_for_group("group-2")), 1)
        self.assertEqual(await self.store.regex_lists_for_group("group-1"), [])

    async def test_sample_test_and_preview_are_read_only(self) -> None:
        lid = await self._group()
        result = await self.matcher.test_list(lid, "vx:hello")
        self.assertTrue(result["matched"])
        self.assertEqual(len(result["matched_rule_ids"]), 1)
        before, _ = await self.store.list_regex_rules(lid)
        again, _ = await self.store.list_regex_rules(lid)
        self.assertEqual(before, again)

    @unittest.skipUnless(HAS_HARD_TIMEOUT, "需要 regex 安全引擎")
    async def test_timeout_marks_local_check_incomplete(self) -> None:
        lid = await self.store.upsert_regex_list(
            name="回溯测试", enabled=True, recall=True, global_scope=True
        )
        await self.store.add_regex_rules(lid, [(r"(a+)+$", True)])
        self.matcher.invalidate()
        text = "a" * 5000 + "!"
        ctx = ReviewContext(
            envelope=message(text), policy=EffectivePolicy(),
            settings=Settings(default_settings()), now=time.time(),
            materials={"audit_text": text},
        )
        out = await self._stage().run(ctx)
        self.assertTrue(out.context.materials.get("local_check_incomplete"))
        self.assertEqual(out.context.materials["wl_hits"], [])

    async def test_legacy_settings_migrate_with_invalid_disabled(self) -> None:
        conn = self.store._conn
        with self.store._lock:
            conn.executemany(
                "INSERT OR REPLACE INTO plugin_settings(key,value,updated_at) VALUES (?,?,0)",
                [
                    ("advanced.rules_regex_enabled", json.dumps(True)),
                    ("advanced.rules_regex_patterns", json.dumps("abc\\d+\n[")),
                    ("advanced.severity_regex", json.dumps(7)),
                ],
            )
            conn.commit()
            report = migrate_legacy_regex_settings(conn)
            conn.commit()
        self.assertTrue(report["migrated"])
        self.assertEqual((report["valid"], report["invalid"]), (1, 1))
        rows, total = await self.store.list_regex_rules(report["list_id"])
        self.assertEqual(total, 2)
        status = {r["pattern"]: r["enabled"] for r in rows}
        self.assertTrue(status["abc\\d+"])
        self.assertFalse(status["["])
        with self.assertRaises(RegexPatternError):
            await self.store.set_regex_rule_enabled(
                next(r["id"] for r in rows if r["pattern"] == "["), True
            )
        definition = await self.store.get_regex_list(report["list_id"])
        self.assertEqual(definition["severity"], 7)
        self.assertFalse(definition["recall"])
        self.assertEqual(migrate_legacy_regex_settings(conn)["migrated"], False)

    async def test_routes_save_add_test_and_builtin_list(self) -> None:
        services = {"store": self.store, "regex_rules": self.matcher}
        handlers = build_regexlist_handlers(services)
        builtins = build_builtin_rule_handlers(services)
        with patch(
            "features.webui_regexlists_routes.json_body",
            AsyncMock(return_value={"name": "路由规则", "recall": True, "global_scope": True}),
        ):
            saved, status = await handlers["regexlists/save"]()
        self.assertEqual(status, 200)
        lid = int(saved["list_id"])
        with patch(
            "features.webui_regexlists_routes.json_body",
            AsyncMock(return_value={"list_id": lid, "text": r"abc\d+"}),
        ):
            added, _ = await handlers["regexlists/rule_add"]()
        self.assertEqual(added["added"], 1)
        with patch(
            "features.webui_regexlists_routes.json_body",
            AsyncMock(return_value={"list_id": lid, "text": "abc123"}),
        ):
            tested, _ = await handlers["regexlists/test"]()
        self.assertTrue(tested["matched"])
        listed, _ = await builtins["builtinrules/list"]()
        self.assertTrue(listed["ready"])
        self.assertEqual(listed["rules"][0]["name"], "18位身份证号防护")

    async def test_export_and_import_round_trip(self) -> None:
        await self._group()
        exported = await build_regex_export({"store": self.store}, fmt="json")
        self.assertTrue(exported["ready"])
        payload = json.loads(exported["text"])
        self.assertEqual(payload["schema"], "nguard.regexlist/v1")
        self.assertEqual(len(payload["lists"][0]["rules"]), 2)
        # 改一个名称后导回，应创建独立规则组。
        payload["lists"][0]["name"] = "导入后的正则"
        result = await apply_regex_import(
            {"store": self.store}, json.dumps(payload, ensure_ascii=False)
        )
        self.assertTrue(result["ready"])
        self.assertEqual(result["totals"]["ok"], 1)
        self.assertEqual(result["totals"]["added"], 2)
        names = {x["name"] for x in await self.store.list_regex_lists()}
        self.assertIn("导入后的正则", names)


class ConsoleContractTests(unittest.TestCase):
    def test_content_blacklist_has_four_peer_sections_and_routes(self) -> None:
        root = Path(__file__).resolve().parents[1]
        html = (root / "pages" / "console" / "index.html").read_text(encoding="utf-8")
        app = (root / "pages" / "console" / "app.js").read_text(encoding="utf-8")
        methods = (root / "features" / "webui_route_methods.py").read_text(encoding="utf-8")
        for pane in ("view-words", "view-images", "view-regex", "view-builtin"):
            self.assertIn(f'id="{pane}"', html)
        for label in ("文字词表", "图片黑名单", "自定义正则", "系统内置规则"):
            self.assertIn(label, app)
        for route in (
            "regexlists/list", "regexlists/rule_update", "regexlists/test",
            "builtinrules/list", "builtinrules/save",
        ):
            self.assertIn(f'"{route}"', methods)
            self.assertIn(f'"{route}"', app)

if __name__ == "__main__":
    unittest.main()
