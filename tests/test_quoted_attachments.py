from __future__ import annotations

import logging
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock

try:
    import astrbot.api  # noqa: F401
except ModuleNotFoundError:
    astrbot = ModuleType("astrbot")
    api = ModuleType("astrbot.api")
    api.logger = logging.getLogger("test.quoted_attachments")
    astrbot.api = api
    sys.modules["astrbot"] = astrbot
    sys.modules["astrbot.api"] = api

from core import keys
from core.commands import CommandContext
from core.config import Settings
from core.models import (
    Attachment, AttachmentKind, MessageEnvelope, RawInbound, RuleResult,
)
from core.policy import EffectivePolicy
from core.quoted_locator import quoted_locator_texts
from core.validator import Limits, validate_inbound
from features.image_command_feature import ImageBlacklistCommand
from features.quoted_lookup import lookup_candidates_by_content
from features.recall_commands import RecallQuotedCommand
from features.report_feature import ReportCommand
from features.settings_schema import default_settings
from infra.media import sha256_hex
from infra.storage import SqliteStore

ORIGINAL_REF = "REFIDX_original_quoted_item_0001"
REPORT_REF = "REFIDX_report_quote_token_9999"
FACE_CODE = '<faceType=6,faceId="0",ext="synthetic-metadata">'
FILENAME = "DemoSticker_01.jpg"
IMAGE_URL = "https://media.example.invalid/download/sticker.gif"


class FakeRule:
    def __init__(self) -> None:
        self.calls = 0

    async def evaluate(self, envelope, ctx):
        self.calls += 1
        return RuleResult.passed("llm")


class FakeRules:
    def __init__(self, rule: FakeRule) -> None:
        self.rule = rule

    def get(self, name: str):
        return self.rule if name == "llm" else None


class FakeNotifier:
    async def send_mail(self, **kwargs):
        return SimpleNamespace(ok=True)


class FakeMedia:
    def __init__(self, data: bytes = b"gif-bytes") -> None:
        self.fetch = AsyncMock(return_value=SimpleNamespace(ok=True, data=data))


class FakeImageBlacklist:
    def __init__(self) -> None:
        self.added: list[dict] = []

    async def add(self, digest: str, **kwargs):
        self.added.append({"digest": digest, **kwargs})
        return True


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


class QuotedAttachmentLookupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.store = SqliteStore(Path(self.temp_dir.name) / "quoted.db")
        self.assertTrue(await self.store.initialize())
        self.now = time.time()
        self.assertTrue(await self.store.create_binding(
            code_hash="quoted-binding", label="测试群", declared_no="1",
            expires_at=self.now + 600,
        ))
        self.assertTrue(await self.store.consume_binding(
            "quoted-binding", group_ref="group-1", sender_ref="owner-1",
            platform_id="bot-1",
        ))
        self.settings = Settings({**default_settings(), keys.RAW_ARCHIVE_ENABLE: True})

    async def asyncTearDown(self) -> None:
        await self.store.close()
        self.temp_dir.cleanup()

    def _attachment(self, filename: str = FILENAME, url: str = IMAGE_URL) -> Attachment:
        return Attachment(
            kind=AttachmentKind.IMAGE, content_type="image/gif",
            url=url, filename=filename, size=760000, width=320, height=240,
        )

    def _envelope(
        self,
        *,
        quoted_text: str = FACE_CODE,
        quoted_attachments: tuple[Attachment, ...] = (),
        text: str = "群守卫举报",
    ) -> MessageEnvelope:
        return MessageEnvelope(
            platform="qq_official", platform_id="bot-1", group_ref="group-1",
            sender_ref="reporter-1", sender_name="举报人",
            message_id="report-command-1", text=text, timestamp=self.now,
            message_type=103, quoted_message_id=REPORT_REF,
            quoted_ref_kind="refidx", quoted_target_text=quoted_text,
            quoted_target_attachments=tuple(quoted_attachments),
        )

    def _context(
        self,
        envelope: MessageEnvelope,
        *,
        policy: EffectivePolicy | None = None,
        settings: Settings | None = None,
        services: dict | None = None,
    ) -> CommandContext:
        return CommandContext(
            envelope=envelope, policy=policy or report_policy(),
            settings=settings or self.settings, now=self.now,
            services=services if services is not None else {"store": self.store},
            platform=None, notifier=FakeNotifier(),
        )

    async def _add_original(
        self,
        *,
        message_id: str = "original-1",
        filename: str = FILENAME,
        url: str = IMAGE_URL,
        message_ts: float | None = None,
    ) -> None:
        stem = filename.rsplit(".", 1)[0]
        result = await self.store.add_raw_message(
            group_ref="group-1", platform="qq_official", platform_id="bot-1",
            sender_ref="target-sender", sender_name="原消息作者",
            message_id=message_id, quote_ref=ORIGINAL_REF, message_type=0,
            message_ts=self.now - 5 if message_ts is None else message_ts,
            payload={
                "content": f"<sticker:{stem}>", "message_type": 0,
                "author": {"id": "target-sender", "member_role": "member"},
                "attachments": [{
                    "content_type": "image/gif", "url": url,
                    "filename": filename, "width": 320, "height": 240,
                    "size": 760000,
                }],
            },
            rendered=f"[表情]\n[图片] {filename}",
            max_rows=None, now=self.now - 5,
        )
        self.assertTrue(result["stored"], result)

    def test_validator_extracts_quoted_attachment_and_filename_locator(self) -> None:
        raw = RawInbound(
            platform="qq_official", platform_id="bot-1", group_ref="group-1",
            sender_ref="reporter-1", sender_name="举报人",
            message_id="report-command-1", text="群守卫举报", timestamp=self.now,
            message_type=103,
            msg_elements=[{
                "content": FACE_CODE, "message_type": 103, "msg_idx": REPORT_REF,
                "attachments": [{
                    "content_type": "image/gif", "filename": FILENAME,
                    "url": IMAGE_URL, "width": 320, "height": 240,
                }],
            }],
            raw_data={"message_type": 103, "message_scene": {"ext": [
                f"msg_idx={ORIGINAL_REF}", f"ref_msg_idx={REPORT_REF}",
            ]}, "msg_elements": [{
                "content": FACE_CODE, "message_type": 103, "msg_idx": REPORT_REF,
                "attachments": [{
                    "content_type": "image/gif", "filename": FILENAME,
                    "url": IMAGE_URL, "width": 320, "height": 240,
                }],
            }]},
        )
        envelope = validate_inbound(
            raw, limits=Limits.from_settings(self.settings), now=self.now
        )
        self.assertEqual(envelope.quoted_target_text, FACE_CODE)
        self.assertEqual(len(envelope.quoted_target_attachments), 1)
        self.assertEqual(envelope.quoted_target_attachments[0].filename, FILENAME)
        self.assertEqual(
            quoted_locator_texts(envelope), (FACE_CODE, FILENAME)
        )

    async def test_report_unique_sticker_is_found_by_quoted_filename(self) -> None:
        await self._add_original()
        envelope = self._envelope(quoted_attachments=(self._attachment(),))
        rule = FakeRule()
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(envelope)
        )
        self.assertEqual(result.code, "report_clean")
        self.assertEqual(rule.calls, 1)

    async def test_report_duplicate_stickers_are_reported_as_ambiguous(self) -> None:
        await self._add_original(message_id="original-1", message_ts=self.now - 5)
        await self._add_original(message_id="original-2", message_ts=self.now - 20)
        envelope = self._envelope(quoted_attachments=(self._attachment(),))
        rule = FakeRule()
        result = await ReportCommand(rules=FakeRules(rule)).run(
            self._context(
                envelope,
                policy=report_policy(
                    report_same_sender_limit=2,
                    report_multi_sender_limit=2,
                ),
            )
        )
        self.assertEqual(result.code, "report_target_ambiguous")
        self.assertEqual(rule.calls, 0)

    async def test_recall_lookup_uses_quoted_filename_after_face_code(self) -> None:
        await self._add_original()
        envelope = self._envelope(
            quoted_attachments=(self._attachment(),), text="群守卫撤回"
        )
        ctx = self._context(envelope, services={"store": self.store})
        candidates, truncated = await RecallQuotedCommand()._candidates_by_content(
            ctx, self.store, "group-1", FACE_CODE, (FILENAME,)
        )
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["message_id"], "original-1")
        self.assertFalse(truncated)

    async def test_image_blacklist_uses_quoted_attachment_url_directly(self) -> None:
        media = FakeMedia()
        service = FakeImageBlacklist()
        envelope = self._envelope(
            quoted_attachments=(self._attachment(),), text="群守卫拉黑图片"
        )
        ctx = self._context(
            envelope,
            policy=report_policy(
                image_blacklist_enable=True, image_max_bytes=1024 * 1024,
                image_timeout=5.0,
            ),
            services={"store": self.store, "media": media, "image_blacklist": service},
        )
        answer = await ImageBlacklistCommand().run(ctx)
        self.assertIn("已拉黑引用的图片", answer)
        self.assertEqual(media.fetch.await_args.args[0], IMAGE_URL)
        self.assertEqual(service.added[0]["digest"], sha256_hex(b"gif-bytes"))

    async def test_image_blacklist_falls_back_to_unique_local_record_url(self) -> None:
        fallback_url = "https://media.example.invalid/fallback.gif"
        await self._add_original(url=fallback_url)
        media = FakeMedia(b"fallback-bytes")
        service = FakeImageBlacklist()
        envelope = self._envelope(quoted_text=FILENAME, text="群守卫拉黑图片")
        ctx = self._context(
            envelope,
            policy=report_policy(
                image_blacklist_enable=True, image_max_bytes=1024 * 1024,
                image_timeout=5.0,
            ),
            services={"store": self.store, "media": media, "image_blacklist": service},
        )
        answer = await ImageBlacklistCommand().run(ctx)
        self.assertIn("已拉黑", answer)
        self.assertEqual(media.fetch.await_args.args[0], fallback_url)
        self.assertEqual(service.added[0]["digest"], sha256_hex(b"fallback-bytes"))

    async def test_image_blacklist_fallback_refuses_ambiguous_records(self) -> None:
        await self._add_original(message_id="original-1")
        await self._add_original(message_id="original-2")
        media = FakeMedia(b"unused")
        service = FakeImageBlacklist()
        envelope = self._envelope(quoted_text=FILENAME, text="群守卫拉黑图片")
        ctx = self._context(
            envelope,
            policy=report_policy(
                image_blacklist_enable=True, image_max_bytes=1024 * 1024,
                image_timeout=5.0,
            ),
            services={"store": self.store, "media": media, "image_blacklist": service},
        )
        answer = await ImageBlacklistCommand().run(ctx)
        self.assertIn("多条相同记录", answer)
        media.fetch.assert_not_awaited()
        self.assertEqual(service.added, [])


if __name__ == "__main__":
    unittest.main()
