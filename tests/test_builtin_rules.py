from __future__ import annotations

import hashlib
import logging
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import date
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError:
    astrbot = ModuleType("astrbot")
    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("test.builtin_rules")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core.actions.base import ActionContext
from core.actions.notify import build_attachments, build_mail
from core.actions.warn import render_template
from core.builtin_rules import evaluate_builtin_rule
from core.config import Settings
from core.context import MATERIAL_LOCAL_CHECK_INCOMPLETE, ReviewContext
from core.idcard import count_valid_id_cards, normalize_for_id_card, validate_id_card18
from core.models import ActionKind, Attachment, AttachmentKind, Decision, MessageEnvelope, Verdict
from core.policy import EffectivePolicy
from core.rules.wordlist import WordListRule
from core.stages_builtin import DecideStage, RecordStage
from core.wordlist_detectors import (
    DETECTOR_ID_CARD_18,
    ID_CARD_TABLE_NAME,
    PUBLIC_PERSONAL_INFO_CATEGORY,
)
from features.cache_feature import DedupWriteStage
from features.settings_schema import default_settings
from features.wordlist_feature import WordlistStage
from infra.dedup import RepeatDedup
from infra.ocr import OcrService
from infra.regex_runtime import BuiltinRuleService
from infra.storage import SqliteStore
from infra.storage_builtin_rules import migrate_builtin_rules_from_wordlist
from infra.wordlist import WordMatcher

VALID_ID = "11010519491231002X"
REPORTED = "abc420984200705150318"


def message(*, text: str = "", attachments: tuple[Attachment, ...] = ()) -> MessageEnvelope:
    return MessageEnvelope(
        platform="qq_official", platform_id="bot-1", group_ref="group-1",
        sender_ref="member-1", sender_name="成员", message_id="message-1",
        text=text, timestamp=time.time(), attachments=attachments,
    )


class IdCardCoreTests(unittest.TestCase):
    def test_normalization_and_validation(self) -> None:
        raw = "１１０１０５\u200b１９４９１２３１００２\u00adＸ\u2060\x07"
        self.assertEqual(normalize_for_id_card(raw), VALID_ID)
        self.assertTrue(validate_id_card18(VALID_ID, today=date(2026, 12, 27)))
        self.assertEqual(count_valid_id_cards("编号：" + raw + "。", today=date(2026, 12, 27)), 1)
        self.assertEqual(count_valid_id_cards(REPORTED), 1)
        self.assertEqual(count_valid_id_cards("9" + VALID_ID), 0)

    def test_invalid_dates_checksums_and_long_number_runs(self) -> None:
        self.assertFalse(validate_id_card18("11010519900230001X", today=date(2026, 12, 27)))
        self.assertFalse(validate_id_card18("110105194912310021", today=date(2026, 12, 27)))
        self.assertEqual(count_valid_id_cards("A" + VALID_ID + "Z"), 1)
        self.assertEqual(count_valid_id_cards(VALID_ID + "1"), 0)

    def test_default_ocr_concurrency_is_four(self) -> None:
        self.assertEqual(default_settings()["advanced.ocr_concurrency"], 4)
        self.assertEqual(OcrService()._sem._value, 4)


class BuiltinRuleIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.temp.name) / "builtin.db")
        self.assertTrue(await self.store.initialize())

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.temp.cleanup()

    async def _enable(self, *, group: str = "group-1", ocr: bool = True) -> None:
        await self.store.ensure_builtin_rule_configs()
        await self.store.save_builtin_config(
            "id_card_18", enabled=True, recall=True, warn=True, notify=False,
            mute=True, mute_seconds=120, severity=10, global_scope=False,
            targets=[group],
        )

    def _stage(self, *, ocr=None, settings=None) -> WordlistStage:
        service = BuiltinRuleService(self.store)
        return WordlistStage(
            WordMatcher(self.store), self.store.defs_for_group,
            ocr=ocr, store=self.store,
            settings=settings or Settings({**default_settings(), "advanced.ocr_enable": True}),
            builtin_rule_defs=service.definitions_for_group,
        )

    async def test_builtin_lives_outside_wordlists_and_defaults_disabled(self) -> None:
        self.assertFalse(any(
            d.get("detector_type") == DETECTOR_ID_CARD_18
            for d in await self.store.list_defs()
        ))
        await self.store.ensure_builtin_rule_configs()
        cfg = await self.store.get_builtin_config("id_card_18")
        self.assertFalse(cfg["enabled"])
        self.assertEqual(cfg["targets"], [])
        self.assertEqual(await self.store.builtin_configs_for_group("group-1"), [])

    async def test_exact_reported_message_hits_and_uses_builtin_actions(self) -> None:
        await self._enable()
        ctx = ReviewContext(
            envelope=message(text=REPORTED),
            policy=EffectivePolicy(), settings=Settings(default_settings()),
            now=time.time(), materials={"audit_text": REPORTED},
        )
        out = await self._stage().run(ctx)
        hits = out.context.materials["wl_hits"]
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["hit_key"], "builtin:id_card_18")
        self.assertEqual(hit["hit_type"], "builtin")
        self.assertEqual(hit["hit_count"], 1)
        self.assertEqual(hit["hits"], ())
        self.assertEqual(hit["public_category"], PUBLIC_PERSONAL_INFO_CATEGORY)
        verdict = await WordListRule().evaluate(ctx.envelope, SimpleNamespace(materials=out.context.materials))
        self.assertEqual(verdict.verdict, Verdict.VIOLATION)
        self.assertIn("系统内置规则", verdict.category)
        self.assertNotIn(REPORTED, verdict.reason)
        decided = await DecideStage().run(out.context.evolve(rule_results=(verdict,)))
        self.assertEqual(
            decided.context.decision.actions,
            (ActionKind.RECALL, ActionKind.WARN, ActionKind.MUTE),
        )

    async def test_only_current_body_triggers_id_card(self) -> None:
        await self._enable()
        ctx = ReviewContext(
            envelope=message(text="普通正文"), policy=EffectivePolicy(),
            settings=Settings(default_settings()), now=time.time(),
            materials={"audit_text": f"普通正文\n[引用内容] {VALID_ID}"},
        )
        out = await self._stage().run(ctx)
        self.assertEqual(out.context.materials["wl_hits"], [])

    async def test_ocr_text_hits_once_and_failed_ocr_blocks_pass_cache(self) -> None:
        await self._enable()
        attachment = Attachment(AttachmentKind.IMAGE, url="https://example.invalid/a.jpg")
        good = SimpleNamespace(recognize=AsyncMock(return_value=[{
            "status": "ok", "text": f"图中 {VALID_ID}", "confidence": 0.9,
            "engine": "rapidocr", "engine_version": "1", "profile": "auto",
            "elapsed_ms": 5, "detail": "", "truncated": False,
        }]))
        base = ReviewContext(
            envelope=message(attachments=(attachment,)), policy=EffectivePolicy(),
            settings=Settings({**default_settings(), "advanced.ocr_enable": True}),
            now=time.time(), materials={
                "image_bytes": ((attachment.url, b"img"),), "image_slots": 1,
            },
        )
        out = await self._stage(ocr=good).run(base)
        self.assertTrue(out.context.materials["wl_hits"][0]["ocr"])
        self.assertFalse(out.context.materials.get(MATERIAL_LOCAL_CHECK_INCOMPLETE))

        bad = SimpleNamespace(recognize=AsyncMock(return_value=[{
            "status": "timeout", "text": "", "confidence": None,
            "engine": "rapidocr", "engine_version": "1", "profile": "auto",
            "elapsed_ms": 5000, "detail": "timeout", "truncated": False,
        }]))
        failed = await self._stage(ocr=bad).run(base)
        self.assertTrue(failed.context.materials.get(MATERIAL_LOCAL_CHECK_INCOMPLETE))

    async def test_group_warning_email_and_record_hide_sensitive_content(self) -> None:
        await self._enable()
        ctx = ReviewContext(
            envelope=message(text=REPORTED), policy=EffectivePolicy(),
            settings=Settings(default_settings()), now=time.time(),
            materials={"audit_text": REPORTED},
        )
        out = await self._stage().run(ctx)
        hit = out.context.materials["wl_hits"][0]
        decision = Decision(
            violated=True, severity=10, category="命中系统内置规则「18位身份证号防护」",
            reason="命中系统内置规则「18位身份证号防护」",
            actions=(ActionKind.WARN, ActionKind.NOTIFY), rule_names=("wordlist",),
        )
        actx = ActionContext(
            envelope=ctx.envelope, decision=decision, settings=Settings(default_settings()),
            policy=EffectivePolicy(), materials={**out.context.materials, "raw_rendered_text": REPORTED,
            "raw_payload_text": REPORTED, "image_bytes": (("u", b"img"),)},
        )
        warning = render_template("已处理（{category}，{reason}）", actx)
        self.assertIn("个人信息防护", warning)
        self.assertNotIn(REPORTED, warning)
        _subject, body = build_mail(actx)
        self.assertNotIn(REPORTED, body)
        self.assertIn("原始内容仅保存在原始记录中", body)
        self.assertEqual(build_attachments(actx), [])

        class Sink:
            envelope = None
            async def add_violation(self, **kwargs):
                self.envelope = kwargs["envelope"]
                return True
        sink = Sink()
        rec = await RecordStage(sink).run(
            ReviewContext(
                envelope=message(text=REPORTED), policy=EffectivePolicy(),
                materials={"wl_hits": [hit]}, decision=decision,
            )
        )
        self.assertEqual(sink.envelope.text, "")
        self.assertIn("record:stored", rec.context.diagnostics)

    async def test_legacy_wordlist_idcard_configuration_migrates(self) -> None:
        conn = self.store._conn
        with self.store._lock:
            conn.execute("DELETE FROM builtin_rule_targets")
            conn.execute("DELETE FROM builtin_rule_configs")
            conn.execute("DELETE FROM kv WHERE key='builtin_idcard_from_wordlist_v1'")
            now = time.time()
            cur = conn.execute(
                "INSERT INTO word_list_defs (name,enabled,recall,notify,mute,mute_seconds,"
                "severity,global_scope,builtin,created_at,updated_at,match_level,"
                "ocr_image_text,detector_type) VALUES (?,?,?,?,?,?,?,?,1,?,?,?,?,?)",
                ("18位身份证号防护", 1, 1, 0, 1, 120, 9, 0, now, now, -1, 1, "id_card_18"),
            )
            lid = int(cur.lastrowid)
            conn.execute(
                "INSERT INTO word_list_targets(list_id,group_ref) VALUES (?,?)",
                (lid, "g-migrate"),
            )
            conn.commit()
            self.assertTrue(migrate_builtin_rules_from_wordlist(conn))
            conn.commit()
            cfg = conn.execute(
                "SELECT enabled,recall,notify,mute,mute_seconds,severity FROM builtin_rule_configs "
                "WHERE rule_key='id_card_18'"
            ).fetchone()
            self.assertEqual(tuple(cfg), (1, 1, 0, 1, 120, 9))
            self.assertEqual(
                conn.execute("SELECT group_ref FROM builtin_rule_targets").fetchall(),
                [("g-migrate",)],
            )
            self.assertIsNone(conn.execute(
                "SELECT 1 FROM word_list_defs WHERE detector_type='id_card_18'"
            ).fetchone())


if __name__ == "__main__":
    unittest.main()
