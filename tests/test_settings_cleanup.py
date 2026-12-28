from __future__ import annotations

import inspect
import json
import logging
import sqlite3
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
    api.logger = logging.getLogger("test.settings_cleanup")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core import keys
from core.config import Settings
from core.llm_reasons import REASON_OK, REASON_TIMEOUT
from core.models import MessageEnvelope, RuleContext
from core.policy import RECALL_SCOPE_DESIGNATED, RECALL_SCOPE_OFF, RECALL_SCOPE_WINDOW
from core.rules.image_blacklist import DEFAULT_SEVERITY, ImageBlacklistRule
from features.backfill_feature import DEFAULT_LEDGER_KEEP_ROWS, run_backfill_tick
from features.maintenance_feature import run_maintenance
from features.settings_schema import build_settings_page, default_settings
from features.webui_join_routes import build_join_handlers
from features.webui_members_view import set_exempt
from features.webui_regexlists_io import regex_rule_limit
from infra.groupfields import parse_field
from infra.history import MessageHistory
from infra.llm_chain import ChainLlm
from infra.model_breaker import ModelBreaker
from infra.perceptual import HASH_CHARS
from infra.settings_migration import (
    REMOVED_SETTING_KEYS,
    REMOVED_SETTINGS_MARKER,
    migrate_removed_settings,
)
from infra.storage import SqliteStore
from infra.wordlist import WordMatcher

REMOVED_KEYS = {
    "advanced.group_admin_max", "advanced.members_max_rows",
    "advanced.raw_archive_max_rows", "advanced.judge_backfill_max_rows",
    "advanced.image_list_max_items", "image_phash_enable",
    "advanced.ocr_enable", "advanced.group_policy_enable",
    "advanced.group_binding_enable", "advanced.mute_hard_cap_seconds",
    "advanced.severity_image_black", "image_hash_max",
    "advanced.judge_parallel_enabled", "advanced.judge_model_concurrency",
    "advanced.judge_concurrency_wait_ms",
    "advanced.collect_max_audit_chars", "recall_context",
    "advanced.history_max_per_sender", "advanced.history_ttl_seconds",
}
KEPT_TECHNICAL_KEYS = {
    "dedup_cache_size", "dedup_image_cache_size",
    "advanced.join_request_page_size", "advanced.limits_max_ref_chars",
    "advanced.limits_max_name_chars", "advanced.limits_max_message_id_chars",
    "advanced.limits_max_attachments", "advanced.limits_max_card_fields",
    "advanced.limits_max_nest_depth", "advanced.image_blacklist_min_prefix",
    "advanced.image_list_match_rows", "advanced.ocr_max_images",
    "advanced.ocr_min_confidence", "advanced.ocr_max_chars",
    "advanced.ocr_store_text", "advanced.binding_ttl_minutes",
    "advanced.judge_network_deadline_seconds", "advanced.judge_retry_backoff_seconds",
    "advanced.judge_outage_gate_failures", "advanced.judge_outage_gate_cooldown_seconds",
    "advanced.judge_outage_gate_max_cooldown_seconds",
    "advanced.judge_backfill_interval_seconds", "advanced.judge_backfill_max_attempts",
    "advanced.judge_trace_max_chars", "advanced.judge_trace_max_calls",
    "advanced.judge_severity_min", "advanced.judge_severity_max",
    "advanced.judge_category_len", "advanced.judge_reason_len",
    "advanced.notify_smtp_timeout", "advanced.api_timeout_seconds",
    "advanced.event_dedup_ttl_seconds", "advanced.event_dedup_max_entries",
    "advanced.maintenance_interval_minutes", "advanced.members_flush_after",
    "advanced.members_flush_interval_seconds", "advanced.dedup_fingerprint_len",
}
NEW_ADVANCED_KEYS = {
    "advanced.exempt_users_limit", "advanced.exempt_users_max_chars",
    "advanced.regex_max_rules_per_list", "advanced.wordlist_max_words_per_list",
}


class _Layer:
    def __init__(self, raw: str = ""):
        self.raw = raw

    def overrides(self, _group):
        return {"exempt_users": self.raw}

    async def set_many(self, _group, fields):
        self.raw = str(fields.get("exempt_users") or "")
        return 1, {}


class SchemaCleanupTests(unittest.TestCase):
    def setUp(self):
        self.defaults = default_settings()
        self.page = build_settings_page(Settings(self.defaults))
        self.basic = {f["key"] for t in self.page["themes"] for f in t["basic"]}
        self.advanced = {f["key"] for t in self.page["themes"] for f in t["advanced"]}
        self.notify = {
            f["key"] for b in ("basic", "advanced")
            for f in self.page["notify_fields"][b]
        }
        self.all_visible = self.basic | self.advanced | self.notify

    def test_first_tier_settings_removed(self):
        self.assertFalse(REMOVED_KEYS & set(self.defaults))
        self.assertEqual(len(self.defaults), 142)
        self.assertNotIn("keyword", {t["id"] for t in self.page["themes"]})

    def test_second_tier_technical_settings_remain_configurable(self):
        self.assertEqual(len(KEPT_TECHNICAL_KEYS), 37)
        for key in KEPT_TECHNICAL_KEYS:
            self.assertIn(key, self.defaults, key)
            self.assertIn(key, self.all_visible, key)

    def test_new_internal_limits_live_in_advanced_sections(self):
        advanced_map = {
            f["key"]: f for t in self.page["themes"] for f in t["advanced"]
        }
        for key in NEW_ADVANCED_KEYS:
            self.assertIn(key, advanced_map, key)
            self.assertNotIn(key, self.basic, key)
            self.assertTrue(advanced_map[key]["group"], key)

    def test_enabled_platform_ids_has_one_ui_surface(self):
        self.assertEqual(set(self.page["elsewhere_keys"]["群与绑定"]), {
            keys.ENABLED_PLATFORM_IDS
        })
        self.assertNotIn(keys.ENABLED_PLATFORM_IDS, self.all_visible)
        self.assertIn(keys.ENABLED_PLATFORM_IDS, self.defaults)

    def test_recall_scope_is_single_tri_state_field(self):
        self.assertNotIn("recall_context", self.defaults)
        self.assertEqual(self.defaults["recall_context_scope"], RECALL_SCOPE_OFF)
        self.assertEqual(parse_field("recall_context_scope", "off"), RECALL_SCOPE_OFF)
        self.assertEqual(parse_field("recall_context_scope", "window"), RECALL_SCOPE_WINDOW)
        self.assertEqual(
            parse_field("recall_context_scope", "designated"), RECALL_SCOPE_DESIGNATED
        )
        with self.assertRaises(ValueError):
            parse_field("recall_context_scope", "bad")


class RemovalMigrationTests(unittest.TestCase):
    def _db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            "CREATE TABLE plugin_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL DEFAULT 0);"
            "CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            "CREATE TABLE group_policies (group_ref TEXT NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (group_ref, field));"
            "CREATE TABLE image_list_defs (id INTEGER PRIMARY KEY, phash_enable INTEGER NOT NULL DEFAULT 1);"
        )
        return conn

    def test_removed_settings_are_migrated_and_deleted(self):
        conn = self._db()
        settings = {
            "advanced.limits_max_text_chars": 12000,
            "advanced.collect_max_audit_chars": 30000,
            "image_phash_enable": False,
            "advanced.group_policy_enable": False,
            "advanced.history_max_per_sender": 99,
            "advanced.group_admin_max": 200,
            "advanced.judge_parallel_enabled": True,
            "advanced.judge_model_concurrency": ["a=4@shared", "b=4@shared"],
            "advanced.judge_concurrency_wait_ms": 500,
            "group_template": {
                "recall_context": True, "recall_context_scope": "window", "actions": "warn"
            },
        }
        for key, value in settings.items():
            conn.execute(
                "INSERT INTO plugin_settings(key,value,updated_at) VALUES(?,?,0)",
                (key, json.dumps(value, ensure_ascii=False)),
            )
        # 已运行过上一版清理标记的库也必须再次执行，删除本轮新增废弃键。
        conn.execute("INSERT INTO kv(key,value) VALUES(?, '1')",
                     ("removed_settings_cleanup_2026_12",))
        conn.execute("INSERT INTO image_list_defs(id,phash_enable) VALUES(1,1)")
        conn.executemany(
            "INSERT INTO group_policies(group_ref,field,value,updated_at) VALUES(?,?,?,0)",
            [
                ("g1", "recall_context", "true"),
                ("g1", "recall_context_scope", "designated"),
                ("g2", "recall_context", "false"),
                ("g2", "recall_context_scope", "window"),
                ("g3", "recall_context_scope", "window"),
            ],
        )
        migrate_removed_settings(conn)
        rows = dict(conn.execute("SELECT key,value FROM plugin_settings").fetchall())
        self.assertEqual(json.loads(rows["advanced.limits_max_text_chars"]), 30000)
        self.assertEqual(json.loads(rows.get("enabled", "true")), False)
        self.assertFalse(set(REMOVED_SETTING_KEYS) & set(rows))
        self.assertEqual(conn.execute("SELECT phash_enable FROM image_list_defs").fetchone()[0], 0)
        scopes = dict(conn.execute(
            "SELECT group_ref,value FROM group_policies WHERE field='recall_context_scope'"
        ).fetchall())
        self.assertEqual(scopes, {"g1": "designated", "g2": "off", "g3": "window"})
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM group_policies WHERE field='recall_context'"
        ).fetchone()[0], 0)
        template = json.loads(rows["group_template"])
        self.assertNotIn("recall_context", template)
        self.assertEqual(template["recall_context_scope"], "window")
        self.assertIsNotNone(conn.execute(
            "SELECT 1 FROM kv WHERE key=?", (REMOVED_SETTINGS_MARKER,)
        ).fetchone())
        # Marker makes the migration one-shot after new values start being written.
        conn.execute("UPDATE group_policies SET value='off' WHERE group_ref='g3'")
        migrate_removed_settings(conn)
        self.assertEqual(conn.execute(
            "SELECT value FROM group_policies WHERE group_ref='g3' AND field='recall_context_scope'"
        ).fetchone()[0], "off")
        conn.close()


class ModelChainCleanupTests(unittest.IsolatedAsyncioTestCase):
    async def test_chain_is_strictly_sequential_without_pool_api(self) -> None:
        class Inner:
            last_detail = ""

            def __init__(self):
                self.calls = []

            async def chat_ex(self, *, system_prompt, prompt, timeout,
                              provider_id="", image_urls=()):
                self.calls.append(provider_id)
                if provider_id == "bad":
                    return "", REASON_TIMEOUT
                return "ok", REASON_OK

        self.assertNotIn("pool", inspect.signature(ChainLlm).parameters)
        inner = Inner()
        chain = ChainLlm(inner, breaker=ModelBreaker())
        self.assertFalse(hasattr(chain, "pool"))
        self.assertFalse(hasattr(chain, "bind_pool"))
        text, reason, used = await chain.chat_ex(
            system_prompt="s", prompt="p", timeout=1,
            provider_id="bad", fallbacks=("good",),
        )
        self.assertEqual((text, reason, used), ("ok", REASON_OK, "good"))
        self.assertEqual(inner.calls, ["bad", "good"])
        self.assertEqual(chain.downgrades, 1)


class RemovedBehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.temp.name) / "cleanup.db")
        self.assertTrue(await self.store.initialize())

    async def asyncTearDown(self):
        await self.store.close()
        self.temp.cleanup()

    async def test_image_similarity_scans_all_batches_without_item_cap(self):
        self.assertNotIn("max_items", inspect.signature(self.store.add_image_item).parameters)
        lid = await self.store.create_image_list("相似", warn=True)
        far = "f" * HASH_CHARS
        target = "0" * HASH_CHARS
        for token, probe in (("1" * 64, far), ("2" * 64, far), ("3" * 64, target)):
            self.assertTrue((await self.store.add_image_item(lid, token, phash=probe))[0])
        self.store._conn.executemany(
            "UPDATE image_list_items SET created_at=? WHERE hash=?",
            [(300.0, "1" * 64), (200.0, "2" * 64), (100.0, "3" * 64)],
        )
        self.store._conn.commit()
        hits = await self.store.match_image_lists(
            group_ref="g", digest="a" * 64, phash=target, row_budget=1
        )
        self.assertEqual([hit["id"] for hit in hits], [lid])
        self.assertEqual(hits[0]["via"], "phash")

    async def test_group_member_directory_is_not_auto_deleted(self):
        await self.store.upsert_group_members([{
            "platform_id": "bot", "group_ref": "g", "sender_ref": "u",
            "sender_name": "用户", "last_role": "member",
            "first_seen": time.time() - 10 * 86400,
            "last_seen": time.time() - 10 * 86400, "messages": 1,
        }])
        self.store.set_retention_days(1)
        await run_maintenance({
            "store": self.store, "settings": Settings(default_settings()),
        })
        self.assertEqual(await self.store.count_group_members(group_ref="g"), 1)
        self.assertFalse(hasattr(self.store, "trim_group_members"))

    async def test_backfill_tick_never_calls_queue_drop(self):
        class Store:
            def __init__(self):
                self.ledger_keep = None

            async def expire_backfill_ttl(self, *_a, **_kw):
                return 0

            async def drop_oldest_backfill(self, *_a, **_kw):
                raise AssertionError("按条数丢弃补判队列的路径必须已删除")

            async def prune_backfill_ledger(self, keep):
                self.ledger_keep = keep
                return 0

            async def claim_backfill(self, _moment):
                return None

        store = Store()
        result = await run_backfill_tick({
            "store": store, "settings": Settings(default_settings()),
        })
        self.assertEqual(store.ledger_keep, DEFAULT_LEDGER_KEEP_ROWS)
        self.assertNotIn("dropped", result)

    async def test_group_admin_save_has_no_artificial_count_cap(self):
        class Store:
            ready = True
            def __init__(self):
                self.saved = []

            async def replace_group_admins(self, _group_ref, senders, *, added_by=""):
                self.saved = list(senders)
                return len(self.saved)

            async def list_group_admins(self, _group_ref):
                return []

        store = Store()
        handlers = build_join_handlers({
            "store": store,
            "settings": Settings(default_settings()),
            "group_policies": SimpleNamespace(reload=AsyncMock()),
        })
        senders = [f"member-{i:03d}" for i in range(260)]
        with patch("features.webui_join_routes.json_body", AsyncMock(return_value={})):
            payload, status = await handlers["group_admins/save"](
                group_ref="G" * 32, senders="\n".join(senders)
            )
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["count"], 260)
        self.assertEqual(len(store.saved), 260)

    async def test_exempt_limits_are_configurable_advanced_settings(self):
        base = default_settings()
        layer = _Layer("")
        settings = Settings({
            **base, keys.ADV_EXEMPT_USERS_LIMIT: 2,
            keys.ADV_EXEMPT_USERS_MAX_CHARS: 200,
        })
        services = {"settings": settings, "group_policies": layer}
        ok = await set_exempt(
            services, group_ref="g", refs=["alice", "bob"], action="add"
        )
        self.assertTrue(ok["ok"], ok)
        too_many = await set_exempt(
            services, group_ref="g", refs=["carol"], action="add"
        )
        self.assertFalse(too_many["ok"])
        self.assertIn("2", too_many["error"])

        long_refs = ["u" + "x" * 29, "v" + "y" * 29, "w" + "z" * 29]
        layer.raw = ""
        settings2 = Settings({
            **base, keys.ADV_EXEMPT_USERS_LIMIT: 10,
            keys.ADV_EXEMPT_USERS_MAX_CHARS: 64,
        })
        too_long = await set_exempt(
            {"settings": settings2, "group_policies": layer},
            group_ref="g", refs=long_refs, action="set",
        )
        self.assertFalse(too_long["ok"])
        self.assertIn("64", too_long["error"])

    async def test_regex_and_wordlist_hard_limits_are_configurable(self):
        base = default_settings()
        settings = Settings({**base, keys.ADV_REGEX_MAX_RULES_PER_LIST: 2})
        services = {"settings": settings}
        self.assertEqual(regex_rule_limit(services), 2)
        lid = await self.store.upsert_regex_list(
            name="可调正则", enabled=True, recall=False, warn=True, notify=False,
            mute=False, mute_seconds=0, severity=5, global_scope=True,
            ocr_image_text=False,
        )
        added, _ = await self.store.add_regex_rules(
            lid, [("a", True), ("b", True)], max_rules=regex_rule_limit(services)
        )
        self.assertEqual(added, 2)
        with self.assertRaises(ValueError):
            await self.store.add_regex_rules(
                lid, [("c", True)], max_rules=regex_rule_limit(services)
            )

        word_lid = await self.store.upsert_def(name="可调词表", warn=True)
        await self.store.add_entries(word_lid, ["a", "b", "c", "d"])
        limited = WordMatcher(self.store, settings=Settings({
            **base, keys.ADV_WORDLIST_MAX_WORDS_PER_LIST: 2,
        }))
        self.assertEqual(await limited.effective_count(word_lid), (2, True))
        exact_lid = await self.store.upsert_def(name="恰好达到上限", warn=True)
        await self.store.add_entries(exact_lid, ["a", "b"])
        self.assertEqual(await limited.effective_count(exact_lid), (2, False))
        preview = await limited.preview_hits_for_words(
            ["a", "b", "c"], texts=["a"], level=0
        )
        self.assertTrue(preview["words_capped"])
        default_matcher = WordMatcher(self.store)
        self.assertEqual(await default_matcher.effective_count(word_lid), (4, False))

    async def test_image_severity_is_table_level_with_fixed_fallback(self) -> None:
        class Blacklist:
            def __init__(self, severity: int):
                self.severity = severity

            async def match_lists(self, *_args, **_kwargs):
                return [{
                    "id": 1, "name": "测试表", "severity": self.severity,
                    "hash": "a" * 16, "via": "exact", "distance": 0,
                }]

        settings = Settings({
            **default_settings(), "advanced.severity_image_black": 3,
        })
        envelope = MessageEnvelope(
            platform="qq", platform_id="bot", group_ref="g", sender_ref="u",
            sender_name="测试", message_id="m", text="", timestamp=0.0,
        )
        rule = ImageBlacklistRule()

        table = await rule.evaluate(envelope, RuleContext(
            settings=settings,
            materials={"image_hashes": ["a" * 64]},
            extra={"image_blacklist": Blacklist(6)},
        ))
        self.assertEqual(table.severity, 6)

        fallback = await rule.evaluate(envelope, RuleContext(
            settings=settings,
            materials={"image_hashes": ["a" * 64]},
            extra={"image_blacklist": Blacklist(0)},
        ))
        self.assertEqual(fallback.severity, DEFAULT_SEVERITY)
        self.assertEqual(DEFAULT_SEVERITY, 9)

    async def test_history_bounds_follow_context_policy_without_extra_settings(self):
        history = MessageHistory()
        for i in range(30):
            history.remember(
                SimpleNamespace(
                    text=f"m{i}", platform_id="bot", group_ref="g",
                    sender_ref="u", sender_name="u", message_id=str(i),
                    timestamp=float(i),
                ),
                keep_count=25, keep_ttl=3600,
            )
        self.assertGreaterEqual(history.max_per_sender, 25)
        self.assertGreaterEqual(history.ttl_seconds, 3600)
        history.configure(max_per_sender=20, ttl_seconds=60, text_len=100)
        self.assertGreaterEqual(history.max_per_sender, 25)
        self.assertGreaterEqual(history.ttl_seconds, 3600)


if __name__ == "__main__":
    unittest.main()
