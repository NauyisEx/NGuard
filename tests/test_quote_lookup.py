from __future__ import annotations

import base64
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
    api.logger = logging.getLogger("test.quote_lookup")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core import keys
from core.commands import CommandContext
from core.config import Settings
from core.models import ActionResult, ActionKind, MessageEnvelope, RawInbound, RuleResult
from core.policy import EffectivePolicy
from core.registry import RuleRegistry
from core.validator import Limits, validate_inbound
from core.rules.llm import LlmRule
from core.stages_builtin import CollectStage
from features.image_feature import ImageHashStage, VisionPrepareStage
from features.quoted_lookup import lookup_limits
from features.report_feature import ReportCommand
from features.report_lookup import find_report_target
from infra.storage import SqliteStore
from features.settings_schema import build_settings_page, default_settings


ORIGINAL_REF = "REFIDX_original_record_0123456789"
DIFFERENT_REF = "REFIDX_different_quote_9876543210"


class FakeRule:
    def __init__(self, result: RuleResult) -> None:
        self.result = result
        self.calls = 0
        self.last_envelope = None

    async def evaluate(self, envelope, ctx):
        self.calls += 1
        self.last_envelope = envelope
        return self.result


class FakeRules:
    def __init__(self, rule: FakeRule) -> None:
        self.rule = rule

    def get(self, name: str):
        return self.rule if name == "llm" else None


class FakePlatform:
    name = "qq_official"
    platform_id = "bot-1"

    def supports(self, capability: str) -> bool:
        return False


class FakeNotifier:
    async def send_mail(self, **kwargs):
        return ActionResult("notify", True)


def report_policy(**changes) -> EffectivePolicy:
    values = {
        "group_configured": True,
        "allow_member_report": True,
        "review_enabled": True,
        "llm_enabled": False,
        "rule_flags": {"llm": False},
        "actions": (),
    }
    values.update(changes)
    return EffectivePolicy(**values)


class QuoteLookupSettingsTests(unittest.TestCase):
    def test_lookup_settings_defaults_and_configuration_surface(self) -> None:
        defaults = default_settings()
        self.assertEqual(defaults[keys.ADV_QUOTE_LOOKUP_WINDOW_HOURS], 72)
        self.assertEqual(defaults[keys.ADV_QUOTE_LOOKUP_MAX_MESSAGES], 1000)

        page = build_settings_page(Settings(defaults))
        fields = {
            field["key"]: field
            for theme in page["themes"]
            for bucket in ("basic", "advanced")
            for field in theme[bucket]
        }
        self.assertEqual(
            fields[keys.ADV_QUOTE_LOOKUP_WINDOW_HOURS]["label"],
            "引用反查时间范围（小时）",
        )
        self.assertEqual(
            fields[keys.ADV_QUOTE_LOOKUP_MAX_MESSAGES]["label"],
            "引用反查最多检查消息数",
        )
        self.assertEqual(fields[keys.ADV_QUOTE_LOOKUP_MAX_MESSAGES]["min"], 50)

    def test_lookup_limits_apply_safe_minimums(self) -> None:
        settings = Settings({
            keys.ADV_QUOTE_LOOKUP_WINDOW_HOURS: 0,
            keys.ADV_QUOTE_LOOKUP_MAX_MESSAGES: 1,
        })
        self.assertEqual(lookup_limits(SimpleNamespace(settings=settings)), (1, 50))


class QuoteLookupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.temp_dir.name) / "lookup.db")
        self.assertTrue(await self.store.initialize())
        self.now = time.time()
        self.assertTrue(await self.store.create_binding(
            code_hash="quote-binding",
            label="测试群",
            declared_no="1",
            expires_at=self.now + 600,
        ))
        self.assertTrue(await self.store.consume_binding(
            "quote-binding",
            group_ref="group-1",
            sender_ref="owner-1",
            platform_id="bot-1",
        ))
        self.settings = Settings({**default_settings(), keys.RAW_ARCHIVE_ENABLE: True})
        self.services = {"store": self.store, "notifier": FakeNotifier()}
        self.platform = FakePlatform()
        self.delay_patch = patch(
            "features.report_lookup.REPORT_LOOKUP_RETRY_DELAY", 0.0
        )
        self.delay_patch.start()

    async def asyncTearDown(self) -> None:
        self.delay_patch.stop()
        await self.store.close()
        self.temp_dir.cleanup()

    async def _add_target(
        self,
        *,
        message_id: str = "target-message-1",
        content: str = "被举报的原始正文",
        rendered: str | None = None,
        quote_ref: str = ORIGINAL_REF,
        message_ts: float | None = None,
        payload: dict | None = None,
        direction: str = "in",
    ) -> None:
        result = await self.store.add_raw_message(
            group_ref="group-1",
            platform="qq_official",
            platform_id="bot-1",
            sender_ref="target-sender",
            sender_name="被举报人",
            message_id=message_id,
            quote_ref=quote_ref,
            message_ts=self.now - 5 if message_ts is None else message_ts,
            payload=payload or {"content": content, "message_type": 0},
            rendered=content if rendered is None else rendered,
            max_rows=None,
            now=self.now - 5,
            direction=direction,
        )
        self.assertTrue(result["stored"], result)

    def _context(
        self,
        *,
        quoted_ref: str = DIFFERENT_REF,
        quoted_text: str = "",
        policy: EffectivePolicy | None = None,
        settings: Settings | None = None,
    ) -> CommandContext:
        envelope = MessageEnvelope(
            platform="qq_official",
            platform_id="bot-1",
            group_ref="group-1",
            sender_ref="reporter-1",
            sender_name="举报人",
            message_id="report-command-1",
            text="群守卫举报",
            timestamp=self.now,
            message_type=103,
            quoted_message_id=quoted_ref,
            quoted_ref_kind="refidx" if quoted_ref else "",
            quoted_target_text=quoted_text,
        )
        return CommandContext(
            envelope=envelope,
            policy=policy or report_policy(),
            settings=settings or self.settings,
            now=self.now,
            services=self.services,
            platform=self.platform,
            notifier=FakeNotifier(),
        )

    async def test_different_quote_id_is_resolved_by_exact_content(self) -> None:
        await self._add_target(content="只在这里出现一次的正文")
        rule = FakeRule(RuleResult.passed("llm"))
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(quoted_text="只在这里出现一次的正文")
        )
        self.assertEqual(result.code, "report_clean")
        self.assertEqual(rule.calls, 1)
        self.assertEqual(rule.last_envelope.text, "只在这里出现一次的正文")

    async def test_validator_extracts_quote_ref_and_content_from_platform_shape(self) -> None:
        await self._add_target(content="平台报文里的被引用正文")
        raw = RawInbound(
            platform="qq_official", platform_id="bot-1", group_ref="group-1",
            sender_ref="reporter-1", sender_name="举报人",
            message_id="report-command-1", text="群守卫举报", timestamp=self.now,
            message_type=103,
            msg_elements=[
                {"content": "平台报文里的被引用正文", "message_type": 103,
                 "msg_idx": DIFFERENT_REF}
            ],
            raw_data={"message_type": 103, "message_scene": {"ext": [
                "msg_idx=REFIDX_other_message_0000",
                "ref_msg_idx=" + DIFFERENT_REF,
            ]}},
        )
        envelope = validate_inbound(
            raw, limits=Limits.from_settings(self.settings), now=self.now
        )
        self.assertEqual(envelope.quoted_message_id, DIFFERENT_REF)
        self.assertEqual(envelope.quoted_target_text, "平台报文里的被引用正文")
        rule = FakeRule(RuleResult.passed("llm"))
        ctx = CommandContext(
            envelope=envelope, policy=report_policy(), settings=self.settings,
            now=self.now, services=self.services, platform=self.platform,
            notifier=FakeNotifier(),
        )
        result = await ReportCommand(rules=FakeRules(rule)).run(ctx)
        self.assertEqual(result.code, "report_clean")
        self.assertEqual(rule.calls, 1)

    async def test_content_lookup_works_when_no_reverse_quote_id_exists(self) -> None:
        await self._add_target(content="没有标识但正文唯一")
        rule = FakeRule(RuleResult.passed("llm"))
        command = ReportCommand(rules=FakeRules(rule))
        ctx = self._context(
            quoted_ref="",
            quoted_text="没有标识但正文唯一",
            policy=report_policy(),
        )
        result = await command.run(ctx)
        duplicate = await command.run(ctx)
        self.assertEqual(result.code, "report_clean")
        self.assertEqual(duplicate.code, "report_duplicate")
        self.assertEqual(rule.calls, 1)

    async def test_image_filename_lookup_downloads_real_bytes_for_vision(self) -> None:
        image_url = "https://media.example.invalid/files/cat-source.png"
        await self._add_target(
            message_id="image-target",
            content="",
            rendered="[图片] cat-source.png",
            payload={
                "content": "",
                "message_type": 0,
                "attachments": [{
                    "content_type": "image/png",
                    "url": image_url,
                    "filename": "cat-source.png",
                }],
            },
        )
        media = SimpleNamespace(fetch=AsyncMock(
            return_value=SimpleNamespace(ok=True, data=b"downloaded-image-bytes")
        ))
        calls = []

        class FakeLlm:
            async def chat_ex(self, **kwargs):
                calls.append(kwargs)
                return (
                    '{"violation": false, "severity": 0, "category": "", '
                    '"reason": "图片正常"}',
                    "ok",
                    "vision-model",
                )

        services = {**self.services, "llm": FakeLlm()}
        policy = report_policy(
            vision_provider_id="vision-model",
            image_blacklist_enable=False,
            vision_normalize_enable=False,
        )
        ctx = self._context(quoted_text="[图片] cat-source.png", policy=policy)
        ctx = CommandContext(
            envelope=ctx.envelope,
            policy=ctx.policy,
            settings=ctx.settings,
            now=ctx.now,
            services=services,
            platform=ctx.platform,
            notifier=ctx.notifier,
        )
        command = ReportCommand(
            stages=(CollectStage(), ImageHashStage(media), VisionPrepareStage(media)),
            rules=RuleRegistry([LlmRule()]),
        )
        result = await command.run(ctx)

        self.assertEqual(result.code, "report_clean")
        media.fetch.assert_awaited_once()
        self.assertEqual(media.fetch.await_args.args[0], image_url)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["provider_id"], "vision-model")
        image_uris = calls[0]["image_urls"]
        self.assertEqual(len(image_uris), 1)
        self.assertTrue(image_uris[0].startswith("data:image/"))
        encoded = image_uris[0].split(",", 1)[1]
        self.assertEqual(base64.b64decode(encoded), b"downloaded-image-bytes")

    async def test_duplicate_exact_content_is_rejected_without_model_or_actions(self) -> None:
        await self._add_target(message_id="same-1", content="内容完全一样", quote_ref="REFIDX_a_0001")
        await self._add_target(message_id="same-2", content="内容完全一样", quote_ref="REFIDX_b_0002")
        rule = FakeRule(RuleResult.violation("llm", severity=8, category="辱骂"))
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(
                quoted_text="内容完全一样",
                policy=report_policy(
                    report_same_sender_limit=2,
                    report_multi_sender_limit=2,
                ),
            )
        )
        self.assertEqual(result.code, "report_target_ambiguous")
        self.assertEqual(rule.calls, 0)

    async def test_partial_line_never_counts_as_exact_whole_message(self) -> None:
        await self._add_target(content="第一行\n第二行")
        rule = FakeRule(RuleResult.passed("llm"))
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(quoted_text="第二行")
        )
        self.assertEqual(result.code, "report_target_not_found")
        self.assertEqual(rule.calls, 0)

    async def test_target_outside_time_window_is_not_found(self) -> None:
        settings = Settings({
            **default_settings(),
            keys.ADV_QUOTE_LOOKUP_WINDOW_HOURS: 1,
            keys.ADV_QUOTE_LOOKUP_MAX_MESSAGES: 50,
        })
        await self._add_target(
            content="时间范围之外的正文",
            message_ts=self.now - 7200,
        )
        rule = FakeRule(RuleResult.passed("llm"))
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(quoted_text="时间范围之外的正文", settings=settings)
        )
        self.assertEqual(result.code, "report_target_not_found")
        self.assertEqual(rule.calls, 0)

    async def test_message_limit_only_fails_when_no_unique_match_is_in_scope(self) -> None:
        settings = Settings({
            **default_settings(),
            keys.ADV_QUOTE_LOOKUP_WINDOW_HOURS: 72,
            keys.ADV_QUOTE_LOOKUP_MAX_MESSAGES: 50,
        })
        await self._add_target(
            message_id="target-too-old",
            content="找不到的旧正文",
            message_ts=self.now - 5000,
        )
        for index in range(51):
            await self._add_target(
                message_id=f"newer-{index}",
                content=f"较新的无关正文 {index}",
                quote_ref=f"REFIDX_new_{index:04d}",
                message_ts=self.now - 3000 + index,
            )
        # 举报命令自身的渲染也包含被引用正文；SQL 粗筛会命中它，精确比较必须剔除。
        await self._add_target(
            message_id="report-command-with-quote",
            content=" 群守卫举报",
            rendered="群守卫举报\n[引用内容]\n较新的无关正文 10",
            quote_ref="REFIDX_reporter_own_0001",
            message_ts=self.now - 1,
        )
        rule = FakeRule(RuleResult.passed("llm"))
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(quoted_text="找不到的旧正文", settings=settings)
        )
        self.assertEqual(result.code, "report_lookup_window_exhausted")
        self.assertEqual(rule.calls, 0)

        # 总消息量超过上限只说明还有更早记录未扫描；最近范围内唯一精确命中应处理。
        recent_unique = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(quoted_text="较新的无关正文 10", settings=settings)
        )
        self.assertEqual(recent_unique.code, "report_clean")
        self.assertEqual(rule.calls, 1)

    async def test_retry_recovers_when_the_original_is_archived_after_the_quote(self) -> None:
        row = {
            "row_id": 77,
            "rendered": "异步落盘中的正文",
            "message_id": "race-message",
            "direction": "in",
            "recalled_at": 0.0,
        }

        class RacingStore:
            ready = True

            def __init__(self) -> None:
                self.calls = 0

            async def find_quoted_message(self, **kwargs):
                return None

            async def find_quoted_message_candidates(self, **kwargs):
                self.calls += 1
                rows = [] if self.calls == 1 else [row]
                return {"rows": rows, "truncated": False, "reason": ""}

        race_store = RacingStore()
        ctx = SimpleNamespace(
            settings=self.settings,
            now=self.now,
            envelope=SimpleNamespace(timestamp=self.now),
        )
        found, failure, method = await find_report_target(
            ctx,
            race_store,
            race_store.find_quoted_message,
            group="group-1",
            quote_ref=DIFFERENT_REF,
            quoted_text="异步落盘中的正文",
        )
        self.assertIsNone(failure)
        self.assertEqual(method, "content")
        self.assertEqual(found["row_id"], 77)
        self.assertEqual(race_store.calls, 2)

    async def test_bounded_sql_uses_the_group_time_index_before_content_filter(self) -> None:
        await self._add_target(content="索引查询正文")
        statements: list[str] = []
        self.store._conn.set_trace_callback(statements.append)
        try:
            result = await self.store.find_quoted_message_candidates(
                group_ref="group-1",
                text="索引查询正文",
                since=self.now - 3600,
                until=self.now,
                limit=50,
                include_recalled=False,
            )
        finally:
            self.store._conn.set_trace_callback(None)
        self.assertTrue(result["rows"])
        main_sql = next(sql for sql in statements if sql.lstrip().upper().startswith("WITH RECENT"))
        plan = " | ".join(
            str(row[3])
            for row in self.store._conn.execute("EXPLAIN QUERY PLAN " + main_sql).fetchall()
        )
        self.assertIn("idx_raw_messages_group_effective_time", plan)
        self.assertNotIn("SCAN raw_messages", plan)
        self.assertIn("SCAN recent", plan)


if __name__ == "__main__":
    unittest.main()
