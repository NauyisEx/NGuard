from __future__ import annotations

import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError as exc:
    if exc.name != "astrbot":
        raise
    astrbot_module = ModuleType("astrbot")
    astrbot_api = ModuleType("astrbot.api")
    astrbot_api.logger = logging.getLogger("test.n_guard")
    astrbot_module.api = astrbot_api
    sys.modules["astrbot"] = astrbot_module
    sys.modules["astrbot.api"] = astrbot_api

from core import review_defaults
from core.collect import compose_audit_text_ex, parse_card
from core.config import Settings
from core.context import ReviewContext
from core.decision import DecisionConfig, decide, mute_seconds_for_decision, wordlist_summary
from core.dispatch import DispatchChain
from core.models import (
    ActionKind, ActionResult, Attachment, AttachmentKind, MessageEnvelope, RawInbound, RuleResult, Verdict,
)
from core.pipeline import GuardPipeline
from core.policy import EffectivePolicy, PolicyResolver, from_global
from core.preempt import PreemptStage, preempt_plan
from core.raw_sink import should_archive
from core.registry import RuleRegistry
from core.rules.image_blacklist import ImageBlacklistRule
from core.rules.llm import LlmRule
from core.rules.wordlist import WordListRule
from core.stages import StagePipeline
from core.stages_builtin import (
    ActStage, CollectStage, DecideStage, JudgeStage, RecordStage, decision_config_from_policy,
)
from core.stages_context import ContextCollectStage
from core.validator import Limits, validate_inbound
from features.backfill_feature import DEFAULT_MAX_ROWS as BACKFILL_MAX_ROWS, _process_row
from features.cache_feature import _build_dedup, _load_cache_settings
from features.context_feature import _build_history, _load_history_settings
from features.cache_feature import DedupWriteStage, ImageRepeatStage
from features.group_feature import ConfiguredGate
from features.group_llm_commands import EnableGroupLlmCommand
from features.image_feature import ImageHashStage, VisionPrepareStage, _apply_byte_budget
from features.services_feature import _load_plugin_settings
from features.settings_schema import default_settings
from features.truncation_mail import build_truncation_mail
from features.webui_actions import build_write_handlers
from features.webui_views import _overview_status
from features.webui_wordlists_export import build_export
from features.webui_wordlists_io import _def_fields, _json_records
from features.wordlist_feature import WordlistStage
from infra.dedup import RepeatDedup
from infra.groupfields import describe_for_panel, parse_field
from infra.grouppolicy import GroupPolicy, GroupPolicyLayer, _daily_review_window_active
from infra.grouptemplate import apply_template_to_group
from infra.imagecache import ImageBlacklist
from infra.model_pool import DEFAULT_WAIT_MS
from infra.perceptual import HASH_CHARS
from infra.storage import SqliteStore
from infra.storage_raw import DEFAULT_MAX_ROWS
from infra.wordlist import DEFAULT_FUZZY_BUDGET_MS, DEFAULT_FUZZY_MAX_CHARS, WordMatcher


def message(**changes):
    values = dict(platform="qq_official", platform_id="bot", group_ref="g", sender_ref="u",
                  sender_name="user", message_id="m1", text="hello", timestamp=time.time())
    return MessageEnvelope(**{**values, **changes})


def raw(**changes):
    values = dict(platform="qq_official", platform_id="bot", group_ref="g", sender_ref="u",
                  sender_name="user", message_id="m1", text="hello", timestamp=time.time())
    return RawInbound(**{**values, **changes})


def pictures(n):
    return tuple(Attachment(AttachmentKind.IMAGE, url=f"image-{i}") for i in range(n))


class ProbeRule:
    name = "llm"
    default_enabled = True

    def __init__(self):
        self.calls = 0

    async def evaluate(self, envelope, ctx):
        self.calls += 1
        return RuleResult.violation("llm", severity=9, category="测试")


class ProbeAction:
    def __init__(self, kind, calls):
        self.kind = kind
        self.name = kind.value
        self.calls = calls

    async def execute(self, ctx):
        self.calls.append((self.kind, ctx.mute_seconds))
        return ActionResult(self.name, True)


class ScheduleTests(unittest.IsolatedAsyncioTestCase):
    def test_windows_and_validation(self):
        for clock, answer in (("22:59", False), ("23:00", True), ("00:00", True),
                              ("05:59", True), ("06:00", False), ("12:00", False)):
            self.assertEqual(_daily_review_window_active("23:00", "06:00", clock), answer)
        for clock, answer in (("07:59", False), ("08:00", True), ("14:59", True), ("15:00", False)):
            self.assertEqual(_daily_review_window_active("08:00", "15:00", clock), answer)
        self.assertTrue(_daily_review_window_active("00:00", "00:00", "12:00"))
        for value in ("", "6:30", "24:00", "01:60", "01:10:00", "０１:００"):
            with self.assertRaises(ValueError):
                parse_field("review_schedule_start", value)

    async def test_closed_or_paused_never_enters_history_or_review(self):
        history = Mock()
        rule = ProbeRule()
        layer = GroupPolicyLayer({
            "g": {"review_schedule_enabled": True},
            "off": {"review_schedule_enabled": True, "review_enabled": False},
            "other": {"review_enabled": True},
        })
        pipe = GuardPipeline(
            settings=Settings(), policy_resolver=PolicyResolver([layer]),
            services={"history": history}, chain=DispatchChain([ConfiguredGate()]),
            stages=StagePipeline([JudgeStage(RuleRegistry([rule])), DecideStage()]),
        )
        with patch("infra.grouppolicy._daily_review_window_active", return_value=False):
            for group, expected in (("g", "group_review_schedule_inactive"),
                                    ("off", "group_review_disabled")):
                result = await pipe.handle(raw(group_ref=group))
                self.assertEqual(result.skip_reason, expected)
                self.assertTrue(should_archive(expected))
                self.assertEqual(rule.calls, 0)
                history.remember.assert_not_called()
            await pipe.handle(raw(group_ref="other"))
            self.assertEqual(rule.calls, 1)
            history.remember.assert_called_once()
        with patch("infra.grouppolicy._daily_review_window_active", return_value=True):
            self.assertEqual((await pipe.handle(raw(group_ref="off"))).skip_reason, "group_review_disabled")
            await pipe.handle(raw())
            self.assertEqual(rule.calls, 2)

    async def test_overview_distinguishes_paused_disabled_and_record_only(self):
        groups = GroupPolicy()
        groups.layer.update({"g": {"review_schedule_enabled": True},
                             "off": {"review_enabled": False},
                             "open": {"actions": ()}})
        bindings = SimpleNamespace(list_records=AsyncMock(return_value=[
            {"status": "bound", "group_ref": name} for name in ("g", "off", "open")
        ]))
        with patch("infra.grouppolicy._daily_review_window_active", return_value=False):
            data = await _overview_status({"settings": Settings(), "group_policies": groups,
                                           "bindings": bindings})
        for field in ("review_enabled", "review_disabled", "review_scheduled_pause", "record_only_groups"):
            self.assertEqual(data["groups"][field], 1, field)

    async def test_backfill_respects_paused_schedule(self):
        layer = GroupPolicyLayer({"g": {"review_schedule_enabled": True}})
        store = SimpleNamespace(mark_backfill_dropped=AsyncMock())
        with patch("infra.grouppolicy._daily_review_window_active", return_value=False):
            result = await _process_row({"id": 7, "group_ref": "g", "sender_ref": "u"}, {},
                                        stages=[], layers=[layer], settings=Settings(),
                                        store=store, now=time.time())
        self.assertEqual(result["reason"], "group_review_schedule_inactive")
        store.mark_backfill_dropped.assert_awaited_once()


class DatabaseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = SqliteStore(Path(directory.name) / "review.sqlite")
        self.assertTrue(await self.store.initialize())
        self.addAsyncCleanup(self.store.close)

    async def test_empty_actions_round_trip_and_atomic_schedule_validation(self):
        store = self.store
        self.assertTrue(await store.create_binding(code_hash="b", label="测试群",
                                                  declared_no="1", expires_at=time.time()+600))
        self.assertTrue(await store.consume_binding("b", group_ref="g", sender_ref="u", platform_id="bot"))
        group = GroupPolicy(store)
        fields = {"review_schedule_enabled": "1", "review_schedule_start": "23:15",
                  "review_schedule_end": "06:25", "actions": ""}
        self.assertEqual(await group.save_template(fields), (4, {}))
        self.assertEqual(await apply_template_to_group(store, "g"), 4)
        await group.reload()
        self.assertEqual(group.overrides("g")["actions"], ())
        self.assertEqual(group.template["actions"], ())
        self.assertEqual((await group.set_many("g", {"review_schedule_enabled": "0",
                                                     "review_schedule_end": "24:00"}))[0], 0)
        self.assertEqual((await group.save_template({"review_schedule_start": "",
                                                      "review_schedule_enabled": "0"}))[0], 0)
        self.assertTrue(group.overrides("g")["review_schedule_enabled"])
        self.assertEqual(group.template["review_schedule_start"], "23:15")
        self.assertEqual(await group.set_many("g", {"review_schedule_enabled": "0",
                                                     "actions": ""}), (2, {}))
        snapshot = group.layer.apply(EffectivePolicy(), message(), None)
        self.assertTrue(snapshot.review_enabled)
        self.assertEqual(snapshot.actions, ())
        panel = {f["name"]: f for f in describe_for_panel(group.overrides("g"))}
        self.assertEqual(panel["actions"]["value"], "")
        self.assertTrue(panel["actions"]["primary"])
        self.assertEqual(panel["review_schedule_start"]["kind"], "time")
        self.assertNotIn("enforcement_mode", panel)

    async def test_group_policy_batch_rolls_back_all_fields_on_write_failure(self):
        store = self.store
        self.assertTrue(await store.create_binding(code_hash="test", label="测试",
                                                   declared_no="", expires_at=time.time() + 600))
        self.assertTrue(await store.consume_binding("test", group_ref="g", sender_ref="u", platform_id="bot"))
        group = GroupPolicy(store)
        values = {"review_schedule_enabled": "1", "review_schedule_end": "05:35", "actions": ""}
        self.assertEqual((await group.set_many("unbound", values))[0], 0)
        self.assertEqual((await group.set_many("g", {**values, "actions": "bad"}))[0], 0)
        version = await store.group_policy_version()
        store._conn.execute("""CREATE TRIGGER simulate_failure BEFORE INSERT ON group_policies
            WHEN NEW.field='review_schedule_end' BEGIN SELECT RAISE(ABORT,'test'); END""")
        with self.assertLogs(level="WARNING"):
            self.assertEqual((await group.set_many("g", values))[0], 0)
        self.assertEqual(await store.group_policy_version(), version)
        self.assertEqual(await store.list_group_policies("g"), [])
        store._conn.execute("DROP TRIGGER simulate_failure")
        self.assertEqual(await group.set_many("g", values), (3, {}))
        self.assertEqual(await store.group_policy_version(), version + 1)
        self.assertEqual(group.overrides("g")["actions"], ())

    async def test_upgrade_preserves_email_without_reactivating_hidden_actions(self):
        store = self.store
        await store.save_settings({"group_template": {"enforcement_mode": "notify_only",
                                                       "actions": "warn,recall", "min_severity": "7"},
                                   "enforcement_mode": "notify_only",
                                   "advanced.limits_max_text_chars": 5678})
        for g, mode, actions in (("g", "notify_only", "recall,mute"), ("inherits", "", "mute"),
                                 ("full", "full", ""), ("explicit", "full", "warn")):
            self.assertTrue(await store.create_binding(
                code_hash=g, label=g, declared_no="", expires_at=time.time() + 600
            ))
            self.assertTrue(await store.consume_binding(g, group_ref=g, sender_ref="u", platform_id="bot"))
            if mode:
                self.assertTrue(await store.set_group_policy(g, "enforcement_mode", mode))
            if actions:
                self.assertTrue(await store.set_group_policy(g, "actions", actions))
        for _ in range(2):
            await store.close()
            self.assertTrue(await store.initialize())
            group = GroupPolicy(store)
            await group.reload()
            expected = {"g": ("notify",), "inherits": ("notify",),
                        "full": ("warn", "recall"), "explicit": ("warn",)}
            for ref, actions in expected.items():
                self.assertEqual(group.overrides(ref)["actions"], actions)
            saved = await store.load_settings()
            self.assertEqual(saved["actions"], ["notify"])
            self.assertEqual(saved["group_template"], {"actions": "notify", "min_severity": "7"})
            self.assertNotIn("enforcement_mode", saved)
            self.assertEqual(saved["advanced.limits_max_text_chars"], 5678)
            self.assertFalse(any(row["field"] == "enforcement_mode"
                                 for row in await store.list_group_policies()))

    async def test_full_mode_migration_preserves_inherited_actions_and_template_refresh(self):
        store = self.store
        await store.save_settings({"group_template": {"actions": "warn", "enforcement_mode": "full"}})
        for ref in ("g", "only_mode"):
            self.assertTrue(await store.create_binding(code_hash=ref, label=ref, declared_no="",
                                                       expires_at=time.time() + 600))
            self.assertTrue(await store.consume_binding(ref, group_ref=ref, sender_ref="u", platform_id="bot"))
            self.assertTrue(await store.set_group_policy(ref, "enforcement_mode", "full"))
        self.assertTrue(await store.set_group_policy("g", "review_enabled", "1"))
        await store.close()
        self.assertTrue(await store.initialize())
        group = GroupPolicy(store)
        await group.reload()
        self.assertNotIn("actions", group.overrides("g"))
        self.assertTrue(group.is_configured("only_mode"))
        self.assertEqual(group.layer.apply(EffectivePolicy(), message(), None).actions,
                         (ActionKind.WARN,))
        cache = RepeatDedup()
        cache.store(message())
        save = build_write_handlers({"store": store, "group_policies": group,
                                     "dedup": cache})["groups/template/save"]
        with patch("features.webui_group_actions.json_body", AsyncMock(return_value={})), \
                patch("features.webui_group_actions.json_ok", side_effect=lambda data: data):
            result = await save(fields={"actions": "", "vision_image_max": "8"})
        self.assertEqual(result["saved"], 2, result)
        self.assertFalse(cache.check(message()).suppress)
        self.assertEqual(group.layer.apply(EffectivePolicy(), message(), None).actions, ())

    async def test_upgrade_keeps_unreadable_template_and_handles_plain_text_mode(self):
        store = self.store
        store._conn.executemany("INSERT OR REPLACE INTO plugin_settings(key,value) VALUES (?,?)", [
            ("group_template", "{bad"), ("enforcement_mode", " NOTIFY_ONLY "),
        ])
        store._conn.commit()
        await store.close()
        self.assertTrue(await store.initialize())
        settings = dict(store._conn.execute("SELECT key,value FROM plugin_settings"))
        self.assertEqual(settings["group_template"], "{bad")
        self.assertEqual(settings["actions"], '["notify"]')
        self.assertNotIn("enforcement_mode", settings)

    async def test_model_violation_no_actions_still_records(self):
        calls = []
        actions = [ProbeAction(kind, calls) for kind in ActionKind]
        ctx = ReviewContext(message(), EffectivePolicy(actions=()), now=time.time(), strike_count=100)
        pipeline = StagePipeline([JudgeStage(RuleRegistry([ProbeRule()])), DecideStage(),
                                  ActStage(actions, store=self.store), RecordStage(self.store)])
        ctx = await pipeline.run(ctx)
        self.assertTrue(ctx.decision.violated)
        self.assertEqual(ctx.decision.actions, ())
        self.assertFalse(ctx.should_act)
        self.assertTrue(ctx.should_record)
        self.assertIn("act:skipped:no_actions", ctx.diagnostics)
        self.assertEqual(calls, [])
        self.assertEqual(len(await self.store.recent(group_ref="g")), 1)
        for selected in ((ActionKind.RECALL,), (ActionKind.NOTIFY,), (ActionKind.WARN,)):
            decision = decide(ctx.rule_results, config=DecisionConfig(actions=selected), strike_count=100)
            self.assertEqual(decision.actions, selected)
        self.assertEqual(from_global(Settings({"actions": []})).actions, ())

    async def test_legacy_table_columns_ignored_and_no_second_model_review(self):
        store = self.store
        for table in ("word_list_defs", "image_list_defs"):
            store._conn.execute(f"ALTER TABLE {table} ADD COLUMN force INTEGER NOT NULL DEFAULT 0")
            store._conn.execute(f"ALTER TABLE {table} ADD COLUMN escalate_llm INTEGER NOT NULL DEFAULT 1")
        store._conn.commit()
        lid = await store.upsert_def(name="测试词表", recall=True, mute=True, mute_seconds=30, severity=2)
        self.assertEqual(await store.add_entries(lid, ["测试触发词"]), 1)
        iid = await store.create_image_list("测试图片", recall=False, warn=True, mute=True,
                                            mute_seconds=90, severity=3)
        digest = "a" * 64
        self.assertTrue((await store.add_image_item(iid, digest))[0])
        for row in (await store.get_def(lid), await store.get_image_list(iid),
                    _def_fields({"force": False, "escalate_llm": True, "warn": True})):
            self.assertNotIn("force", row)
            self.assertNotIn("escalate_llm", row)
        legacy = _json_records({"name": "过去的表", "words": ["word"], "recall": True,
                                "force": False, "escalate_llm": True, "match_level": 0})
        self.assertEqual(legacy[0]["fields"], {"recall": True, "match_level": 0})
        exported = await build_export({"store": store}, list_id=lid)
        self.assertNotIn("escalate_llm", exported["text"])
        self.assertNotIn('"force"', exported["text"])
        self.assertTrue(await store.update_image_list(iid, notify=True))
        rule = ProbeRule()
        calls = []
        actions = [ProbeAction(kind, calls) for kind in ActionKind]
        judge = JudgeStage(RuleRegistry([rule, WordListRule(), ImageBlacklistRule()]),
                           rule_extra={"image_blacklist": ImageBlacklist(store)})
        ctx = ReviewContext(message(text="测试触发词"), EffectivePolicy(actions=(), min_severity=10),
                            now=time.time(), materials={"image_hashes": [digest]})
        processed = await StagePipeline([
            WordlistStage(WordMatcher(store), store.defs_for_group),
            PreemptStage(actions, store=store), judge, DecideStage(), ActStage(actions, store=store),
            RecordStage(store),
        ]).run(ctx)
        self.assertEqual(rule.calls, 0, processed.diagnostics)
        self.assertEqual(set(processed.decision.rule_names), {"wordlist", "image_blacklist"})
        self.assertCountEqual([kind for kind, _ in calls], list(ActionKind))
        self.assertEqual([duration for kind, duration in calls if kind == ActionKind.MUTE], [90])
        self.assertEqual(len(await store.recent(group_ref="g")), 1)

    async def test_ocr_reuses_download_takes_priority_and_respects_switch(self):
        store = self.store
        lid = await store.upsert_def(name="本地识别", warn=True, ocr_image_text=True)
        await store.add_entries(lid, ["本地测试词"])
        media = SimpleNamespace(fetch=AsyncMock(return_value=SimpleNamespace(ok=True, data=b"image")))
        ocr = SimpleNamespace(recognize=AsyncMock(return_value=[{"status": "ok", "text": "本地测试词"}]))
        for enabled in (True, False):
            media.fetch.reset_mock()
            ocr.recognize.reset_mock()
            settings = Settings({"advanced.ocr_enable": enabled})
            rule = ProbeRule()
            ctx = ReviewContext(message(text="", attachments=pictures(1)),
                                EffectivePolicy(actions=(), vision_normalize_enable=False,
                                                image_blacklist_enable=False), settings=settings)
            result = await StagePipeline([
                CollectStage(), ImageHashStage(media),
                WordlistStage(WordMatcher(store), store.defs_for_group,
                              media=media, ocr=ocr, settings=settings),
                VisionPrepareStage(), JudgeStage(RuleRegistry([rule, WordListRule()])), DecideStage(),
            ]).run(ctx)
            media.fetch.assert_awaited_once()
            self.assertEqual(ocr.recognize.await_count, int(enabled), result.diagnostics)
            self.assertEqual(rule.calls, int(not enabled))
            self.assertEqual(result.decision.actions, (ActionKind.WARN,) if enabled else ())
            if enabled:
                self.assertTrue(result.materials["wl_hits"][0]["ocr"])

    async def test_old_image_matches_are_independent_of_similarity_budget(self):
        store = self.store
        first = await store.create_image_list("原图", recall=True)
        second = await store.create_image_list("前缀", mute=True)
        third = await store.create_image_list("相似", warn=True)
        disabled = await store.create_image_list("停用", enabled=False)
        other = await store.create_image_list("其他群", global_scope=False)
        digest = "1" * 64
        phash = "b" * HASH_CHARS
        for lid, token, fingerprint in [
            (first, digest, phash), (second, digest[:16], ""), (third, "2" * 64, phash),
            (disabled, digest, ""), (other, digest, ""), (first, "3" * 64, ""),
        ]:
            self.assertTrue((await store.add_image_item(lid, token, phash=fingerprint))[0])
        hits = await store.match_image_lists(group_ref="g", digest=digest, phash=phash, row_budget=1)
        self.assertEqual({hit["id"]: hit["via"] for hit in hits},
                         {first: "exact", second: "exact", third: "phash"})
        await store.update_image_list(third, phash_enable=False)
        hits = await store.match_image_lists(group_ref="g", digest=digest, phash=phash, row_budget=1)
        self.assertEqual({hit["id"] for hit in hits}, {first, second})

    async def test_panel_limits_apply_immediately_and_after_restart(self):
        def services():
            out = {"settings": Settings(default_settings()), "store": self.store}
            out.update(dedup=_build_dedup(out), history=_build_history(out))
            return out

        def check_limits(current):
            self.assertEqual(current["dedup"].max_hits, 3)
            self.assertEqual(current["dedup"].image_ttl_seconds, 120 * 60)
            self.assertEqual(current["dedup"].image_max_hits, 4)
            self.assertEqual(current["history"].text_len, 5678)
            self.assertEqual(current["history"].max_per_sender, 2)

        s = services()
        for i in range(5):
            s["history"].remember(message(message_id=str(i)))
        save = build_write_handlers(s)["settings/save"]
        with patch("features.webui_actions.json_body", AsyncMock(return_value={})), \
                patch("features.webui_actions.json_ok", side_effect=lambda data: data):
            result = await save(values={
                "dedup_max_hits": 3, "dedup_image_ttl_minutes": 120, "dedup_image_max_hits": 4,
                "advanced.limits_max_text_chars": 5678, "advanced.history_max_per_sender": 2,
            })
        self.assertEqual(result["saved"], 5, result)
        self.assertFalse(result["needs_restart"])
        self.assertEqual(s["history"].stats()["entries"], 2)
        check_limits(s)
        await self.store.close()
        self.assertTrue(await self.store.initialize())
        restored = services()
        await _load_plugin_settings(restored)
        await _load_history_settings(restored)
        await _load_cache_settings(restored)
        check_limits(restored)

    async def test_raw_trim_uses_transactional_counter(self):
        db = self.store._conn
        db.executemany("INSERT INTO raw_messages(ts,group_ref) VALUES (?, 'g')",
                       [(i,) for i in range(201)])
        db.commit()
        trace = []
        db.set_trace_callback(trace.append)
        self.assertEqual(self.store._trim_raw(200), 1)
        self.assertEqual(self.store._trim_raw(200), 0)
        db.set_trace_callback(None)
        self.assertFalse(any("count(*) from raw_messages" in sql.lower() for sql in trace))
        self.assertEqual(await self.store.count_raw_messages(group_ref="g"), 200)
        self.assertEqual(db.execute("SELECT MIN(id) FROM raw_messages").fetchone()[0], 2)


class LocalReviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_any_local_hit_uses_only_checked_table_actions(self):
        for fields, expected in [({}, ()), ({"notify": True}, (ActionKind.NOTIFY,)),
                                 ({"recall": True}, (ActionKind.RECALL,)),
                                 ({"ocr": True, "warn": True}, (ActionKind.WARN,))]:
            rule = ProbeRule()
            hit = dict(name="旧表", list_id=7, force=False, escalate_llm=True, severity=1,
                       hits=("test",), **fields)
            ctx = ReviewContext(message(), EffectivePolicy(min_severity=10),
                                materials={"wl_hits": [hit]}, strike_count=80)
            ctx = await StagePipeline([JudgeStage(RuleRegistry([rule, WordListRule()])),
                                       DecideStage()]).run(ctx)
            self.assertEqual(rule.calls, 0)
            self.assertTrue(ctx.decision.violated)
            self.assertEqual(ctx.decision.actions, expected)
            self.assertTrue(ctx.should_record)
            self.assertEqual(ctx.should_act, bool(expected))

    async def test_preempt_and_final_stage_never_duplicate_actions(self):
        hit = dict(name="表", recall=True, mute=True, mute_seconds=15, severity=1)
        self.assertEqual(set(preempt_plan([hit])), {ActionKind.RECALL, ActionKind.MUTE})
        for options, count in [({}, 2), ({"dry_run": True}, 0), ({"review_enabled": False}, 0)]:
            calls = []
            actions = [ProbeAction(kind, calls) for kind in ActionKind]
            ctx = ReviewContext(message(), EffectivePolicy(actions=(), **options),
                                now=time.time(), materials={"wl_hits": [hit]})
            output = await StagePipeline([PreemptStage(actions),
                                          JudgeStage(RuleRegistry([WordListRule()])),
                                          DecideStage(), ActStage(actions)]).run(ctx)
            self.assertEqual(len(calls), count, output.diagnostics)
            self.assertEqual(len(set(calls)), count)

    def test_ladder_only_changes_selected_mute_duration(self):
        ctx = ReviewContext(message(), EffectivePolicy(actions=(ActionKind.MUTE,), punish_threshold=3))
        cfg = decision_config_from_policy(ctx)
        self.assertEqual(mute_seconds_for_decision({}, strike_count=4, config=cfg), 300)
        combined = wordlist_summary([{"mute": True, "mute_seconds": 35}, {"mute_seconds": 600}])
        self.assertEqual(mute_seconds_for_decision(combined, strike_count=4, config=cfg), 35)
        for hit in ({"mute": True, "mute_seconds": 0}, {"notify": True}):
            self.assertEqual(mute_seconds_for_decision(wordlist_summary([hit]), strike_count=4,
                                                       config=cfg), 0)
        self.assertEqual(parse_field("actions", ""), ())
        with self.assertRaises(ValueError):
            parse_field("actions", "notify,unknown")


class LimitTests(unittest.IsolatedAsyncioTestCase):
    def test_runtime_and_panel_limits_agree(self):
        defaults = default_settings()
        settings = Settings()
        settings.replace_values(defaults)
        limits = Limits.from_settings(settings)
        self.assertEqual(limits, Limits())
        policy = from_global(settings)
        for field in ("vision_image_max", "vision_total_max_mb", "vision_convert_max_side",
                      "image_hash_max", "image_max_bytes", "collect_max_audit_chars"):
            self.assertEqual(getattr(policy, field), getattr(EffectivePolicy(), field))
        self.assertEqual(defaults["advanced.raw_archive_max_rows"], DEFAULT_MAX_ROWS)
        self.assertEqual(defaults["advanced.wordlist_fuzzy_max_chars"], policy.collect_max_audit_chars)
        self.assertEqual(DEFAULT_FUZZY_MAX_CHARS, policy.collect_max_audit_chars)
        self.assertEqual(defaults["advanced.wordlist_fuzzy_budget_ms"], DEFAULT_FUZZY_BUDGET_MS)
        self.assertEqual(defaults["advanced.judge_concurrency_wait_ms"], DEFAULT_WAIT_MS)
        self.assertEqual(defaults["advanced.judge_backfill_max_rows"], BACKFILL_MAX_ROWS)
        for key, actual in (("dedup_max_hits", RepeatDedup().max_hits),
                            ("dedup_image_ttl_minutes", RepeatDedup().image_ttl_seconds // 60),
                            ("dedup_image_max_hits", RepeatDedup().image_max_hits)):
            self.assertEqual(defaults[key], actual, key)
        self.assertEqual(defaults["advanced.judge_timeout_seconds"], review_defaults.JUDGE_TIMEOUT)
        self.assertLessEqual(policy.vision_image_max, limits.max_attachments)
        self.assertEqual(policy.image_hash_max, limits.max_attachments)
        self.assertGreaterEqual(policy.vision_total_max_mb * 1048576, policy.image_max_bytes)
        self.assertNotIn("enforcement_mode", defaults)

    async def test_long_text_and_twelfth_image_survive_collection(self):
        body = "正" * 15148 + "尾"
        envelope = validate_inbound(raw(text=body, attachments=[
            {"content_type": "image/png", "url": f"https://example.invalid/{i}"}
            for i in range(12)
        ]))
        self.assertEqual(envelope.text, body)
        self.assertFalse(envelope.text_truncated)
        self.assertEqual(len(envelope.attachments), 12)
        collected = (await CollectStage().run(ReviewContext(envelope, EffectivePolicy()))).context
        self.assertIn(body, collected.materials["audit_text"])
        long_text = validate_inbound(raw(text="长" * (review_defaults.TEXT_CHARS + 1)))
        self.assertTrue(long_text.text_truncated)
        self.assertEqual(len(long_text.text), review_defaults.TEXT_CHARS)

    async def test_context_keeps_recent_complete_messages_and_correct_recall_ids(self):
        entries = tuple(SimpleNamespace(text="测" * size, message_id=str(i))
                        for i, size in enumerate((8000, 8000, 12000)))
        history = SimpleNamespace(recent=Mock(return_value=entries))
        ctx = ReviewContext(message(text="正文" * 8000), EffectivePolicy(context_enabled=True))
        result = await StagePipeline([CollectStage(), ContextCollectStage(history)]).run(ctx)
        self.assertEqual(len(result.materials["audit_text"]), 16000)
        self.assertEqual(result.materials["context"], tuple(e.text for e in entries[1:]))
        self.assertEqual([e.message_id for e in result.materials["context_entries"]], ["1", "2"])
        self.assertIn("context:over_limit:1", result.diagnostics)

    async def test_over_limit_attachments_are_reported_and_never_cached(self):
        env = validate_inbound(raw(text="", attachments=[
            {"content_type": "image/png", "url": f"https://example.invalid/{i}"} for i in range(14)
        ]))
        self.assertEqual(env.omitted_attachments, 2)
        ctx = (await CollectStage().run(ReviewContext(env, EffectivePolicy()))).context
        self.assertEqual(ctx.materials["audit_incomplete"], ("attachments_limit",))
        _, body = build_truncation_mail(ctx, ctx.materials["audit_incomplete"])
        self.assertIn("2 个附件", body)
        self.assertIn("12 个附件", body)
        dedup = Mock()
        ctx = ctx.evolve(materials={**ctx.materials, "image_hashes": ["h"] * 12},
                         decision=decide([], config=DecisionConfig()),
                         rule_results=(RuleResult("wordlist", Verdict.PASS),))
        await ImageRepeatStage(dedup).run(ctx)
        await DedupWriteStage(dedup).run(ctx)
        dedup.check_images.assert_not_called()
        dedup.store_images.assert_not_called()
        dedup.store.assert_not_called()

    async def test_vision_independent_of_image_blacklist_and_shared_limits(self):
        media = SimpleNamespace(fetch=AsyncMock(return_value=SimpleNamespace(ok=True, data=b"image")))
        stage = ImageHashStage(media)
        for blacklist, llm, expected in ((False, True, 8), (True, True, 12),
                                          (True, False, 12), (False, False, 0)):
            media.fetch.reset_mock()
            ctx = ReviewContext(message(attachments=pictures(12)),
                                EffectivePolicy(image_blacklist_enable=blacklist,
                                                image_phash_enable=False, llm_enabled=llm,
                                                vision_normalize_enable=False))
            if expected:
                self.assertGreater(stage.timeout_budget(ctx), expected * ctx.policy.image_timeout)
            result = await StagePipeline([stage, VisionPrepareStage()]).run(ctx)
            self.assertEqual(media.fetch.await_count, expected, result.diagnostics)
            self.assertEqual(len(result.materials.get("vision_images", ())), 8 if llm else 0)
            if llm:
                self.assertIn("4 张", result.materials["image_disclosure"])
        self.assertGreater(WordlistStage(ocr=object()).timeout_budget(ctx), 12 * 15)

    async def test_pure_images_call_vision_model_and_failed_downloads_are_undecided(self):
        media = SimpleNamespace(fetch=AsyncMock(return_value=SimpleNamespace(ok=True, data=b"jpeg")))
        llm = SimpleNamespace(chat=AsyncMock(return_value='{"violation":false,"severity":0,"reason":"ok"}'))
        policy = EffectivePolicy(vision_provider_id="visual", image_blacklist_enable=False,
                                 vision_normalize_enable=False)
        stages = StagePipeline([CollectStage(), ImageHashStage(media), VisionPrepareStage(),
                                JudgeStage(RuleRegistry([LlmRule()])), DecideStage()])
        ctx = ReviewContext(message(text="", attachments=pictures(8)), policy, settings=Settings(),
                            extra={"llm": llm})
        result = await stages.run(ctx)
        self.assertEqual(result.rule_results[0].verdict, Verdict.PASS, result.diagnostics)
        llm.chat.assert_awaited_once()
        kwargs = llm.chat.await_args.kwargs
        self.assertEqual(len(kwargs["image_urls"]), 8)
        self.assertEqual(kwargs["provider_id"], "visual")
        self.assertEqual(kwargs["timeout"], 20)
        llm.chat.reset_mock()
        media.fetch.return_value = SimpleNamespace(ok=False, code="failed")
        for items in (pictures(1), (Attachment(AttachmentKind.IMAGE, filename="file.png"),)):
            ctx = ctx.evolve(envelope=message(text="", attachments=items))
            result = await stages.run(ctx)
            self.assertEqual(result.rule_results[0].verdict, Verdict.UNDECIDED, result.diagnostics)
            llm.chat.assert_not_called()

    async def test_mixed_content_never_reuses_single_component_cache(self):
        cache = RepeatDedup()
        cache.store(message())
        self.assertTrue(cache.check(message()).suppress)
        self.assertFalse(cache.check(message(text_truncated=True)).suppress)
        pure = message(text="", attachments=pictures(2))
        cache.store_images(pure, ["a", "b"], has_text=False)
        self.assertTrue(cache.check_images(pure, ["a", "b"], has_text=False).suppress)
        self.assertFalse(cache.check_images(pure, ["b", "a"], has_text=False).suppress)
        for item in (message(attachments=pictures(2)),
                     message(text="", attachments=pictures(2), quoted=("new",))):
            cache.store(item)
            self.assertFalse(cache.check(item).suppress)
            ctx = ReviewContext(item, EffectivePolicy(), materials={"image_hashes": ["a", "b"]})
            result = await StagePipeline([ImageRepeatStage(cache)]).run(ctx)
            self.assertFalse(result.short_circuit)

    async def test_reenabling_model_discards_group_local_only_passes(self):
        cache = RepeatDedup()
        cache.store(message())
        cache.store(message(group_ref="other"))
        ctx = SimpleNamespace(envelope=message(), policy=SimpleNamespace(
            group_configured=True, llm_enabled=False), services={
                "dedup": cache, "group_policies": SimpleNamespace(set=AsyncMock(return_value=True)),
            })
        await EnableGroupLlmCommand().run(ctx)
        self.assertFalse(cache.check(message()).suppress)
        self.assertTrue(cache.check(message(group_ref="other")).suppress)

    def test_card_fallback_and_exact_text_budget(self):
        fields = {"logo": "https://example.invalid/asset.png"}
        fields.update({f"k{i}": "值" * 800 for i in range(30)})
        card = parse_card({"fields": fields})
        self.assertEqual(len(card.fields), 24)
        self.assertEqual(card.fields[-1], ("k23", "值" * 800))
        self.assertEqual(len(parse_card({"fields": fields}, max_fields=2).fields), 2)
        self.assertEqual(compose_audit_text_ex(message(), max_len=5), ("hello", ()))
        self.assertEqual(compose_audit_text_ex(message(quoted=("q",)), max_len=5),
                         ("hello", ("quoted_dropped",)))

    async def test_partial_picture_set_does_not_replace_a_complete_review(self):
        dedup = Mock()
        ctx = ReviewContext(message(attachments=pictures(2)), EffectivePolicy(),
                            materials={"image_hashes": ["hash"], "image_slots": 2},
                            decision=decide([], config=DecisionConfig()),
                            rule_results=(RuleResult("wordlist", Verdict.PASS),))
        await ImageRepeatStage(dedup).run(ctx)
        await DedupWriteStage(dedup).run(ctx)
        dedup.check_images.assert_not_called()
        dedup.store.assert_not_called()
        dedup.store_images.assert_not_called()

    def test_byte_budget_keeps_smaller_images_and_never_exceeds_limit(self):
        images = [("large", b"a" * 1048577, "jpeg"), ("small", b"small", "jpeg")]
        with patch("features.image_feature.normalize_image_bytes", return_value=None):
            kept, dropped = _apply_byte_budget(EffectivePolicy(vision_total_max_mb=1), images)
        self.assertEqual(kept, images[1:])
        self.assertEqual(dropped, 1)
