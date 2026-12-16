from __future__ import annotations

import asyncio
import tempfile
import unittest
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage, SetMessageReaction
from aiogram.types import Message, ReactionTypeEmoji, Update, User

from misakabot.checkin import (
    CHECKIN_REACTION_EMOJI,
    ToxicCheckinService,
    is_checkin_trigger,
)
from misakabot.domain import Action, ModerationOutcome
from misakabot.gateway import AiogramGateway
from misakabot.group_reply import GroupReplyService
from misakabot.handlers import build_dispatcher
from misakabot.llm import KimiCodingGroupReplyClient, RuleBasedModerationClient
from misakabot.normalizer import normalize_message
from misakabot.onboarding import OnboardingService
from misakabot.repository import AuditRepository
from misakabot.service import ModerationService
from misakabot.signals import detect_suspicion


class CheckinUnitTests(unittest.TestCase):
    def test_trigger_matching_exact_and_safe(self) -> None:
        should_match = (
            "签到",
            "  签到！ ",
            "打卡",
            "打卡~",
            "/签到",
            "/签到！",
            "/checkin",
            "/CHECKIN",
            "/checkin@TestBot",
            "/签到@testbot",
            "@TestBot 签到",
            "签到 @testbot",
            "猫猫 签到",
            "猫猫，打卡！",
        )
        for text in should_match:
            with self.subTest(match=text):
                self.assertTrue(is_checkin_trigger(text, bot_username="TestBot"))

        should_not_match = (
            "",
            "   ",
            "昨天忘记签到了",
            "签到有什么用",
            "猫猫，今天签到怎么领积分",
            "/checkin@OtherBot",
            "/签到@OtherBot",
            "@OtherBot 签到",
            "/checkin 123",
            "打卡上班好累",
        )
        for text in should_not_match:
            with self.subTest(no_match=text):
                self.assertFalse(is_checkin_trigger(text, bot_username="TestBot"))

    def test_service_returns_yawn_reaction_only(self) -> None:
        svc = ToxicCheckinService()
        outcome = svc.handle_message(-100, 42, "签到", bot_username="TestBot")
        self.assertTrue(outcome.handled)
        self.assertEqual(outcome.reaction_emoji, CHECKIN_REACTION_EMOJI)
        self.assertEqual(outcome.reaction_emoji, "🥱")

        ignored = svc.handle_message(-100, 42, "昨天忘记签到了", bot_username="TestBot")
        self.assertFalse(ignored.handled)
        self.assertIsNone(ignored.reaction_emoji)


class CheckinRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.repository = AuditRepository(Path(self.directory.name) / "checkin.sqlite3")
        self.repository.initialize()
        self.session = AsyncMock(spec=BaseSession)
        self.bot = Bot("123456:offline-test-token", session=self.session)
        self.bot._me = User(id=self.bot.id, is_bot=True, first_name="Test", username="TestBot")
        self._next_sent_message_id = 500

        def _fake_session_call(*args: object, **kwargs: object) -> Message | bool:
            if len(args) >= 2 and isinstance(args[1], SetMessageReaction):
                return True
            self._next_sent_message_id += 1
            return Message(
                message_id=self._next_sent_message_id,
                date=datetime.now(timezone.utc),
                chat={"id": -100, "type": "supergroup"},
                text="reply",
            )

        self.session.side_effect = _fake_session_call
        self.gateway = AiogramGateway(self.bot, self.repository)
        self.gateway.is_group_administrator = AsyncMock(return_value=False)
        self.service = ModerationService(self.repository, self.gateway, RuleBasedModerationClient())
        self.service.moderate = AsyncMock(
            return_value=ModerationOutcome(
                Action.ALLOW, None, detect_suspicion(normalize_message("签到")), 1
            )
        )
        self.onboarding = OnboardingService(self.repository, self.gateway)
        self.client = AsyncMock(spec=KimiCodingGroupReplyClient)
        self.client.reply.return_value = "LLM 回答"
        self.dispatcher = build_dispatcher(
            self.bot,
            self.service,
            self.onboarding,
            frozenset({-100}),
            frozenset(),
            group_reply_client=self.client,
            bot_user_id=self.bot.id,
            bot_username="TestBot",
        )

    async def asyncTearDown(self) -> None:
        for task in list(self.gateway._background_tasks):
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
        await self.bot.session.close()
        self.directory.cleanup()

    async def _feed(
        self,
        text: str,
        *,
        dispatcher: object | None = None,
        chat_id: int = -100,
        user_id: int = 42,
        message_id: int = 10,
    ) -> None:
        target = dispatcher or self.dispatcher
        update = Update.model_validate(
            {
                "update_id": message_id,
                "message": {
                    "message_id": message_id,
                    "date": int(datetime.now(timezone.utc).timestamp()),
                    "chat": {"id": chat_id, "type": "supergroup"},
                    "from": {"id": user_id, "is_bot": False, "first_name": "Member"},
                    "text": text,
                },
            }
        )
        await target.feed_update(self.bot, update)  # type: ignore[union-attr]

    async def test_checkin_triggers_only_react_with_yawn_without_reply_llm_or_deletion(self) -> None:
        for mid, text, uid in (
            (10, "签到", 42),
            (11, "猫猫 签到", 42),
            (12, "/checkin@TestBot", 43),
            (13, "打卡！", 44),
        ):
            await self._feed(text, user_id=uid, message_id=mid)

        self.client.reply.assert_not_awaited()
        methods = [call.args[1] for call in self.session.await_args_list]
        self.assertEqual(len(methods), 4)
        for expected_mid, method in zip((10, 11, 12, 13), methods):
            self.assertIsInstance(method, SetMessageReaction)
            self.assertEqual(method.chat_id, -100)
            self.assertEqual(method.message_id, expected_mid)
            self.assertEqual(method.reaction, [ReactionTypeEmoji(emoji="🥱")])
        # Never sends any text reply and never schedules deletion of the trigger message
        self.assertFalse(any(isinstance(m, SendMessage) for m in methods))
        self.assertEqual(self.repository.query_all("SELECT * FROM scheduled_message_deletions"), [])

        # Casual mention of "签到" and disallowed group get no reaction and no reply
        await self._feed("昨天忘记签到了", user_id=45, message_id=14)
        await self._feed("签到", chat_id=-999, user_id=46, message_id=15)
        self.client.reply.assert_not_awaited()
        self.assertEqual(len(self.session.await_args_list), 4)

    async def test_checkin_disabled_treats_triggers_as_normal_messages(self) -> None:
        disabled_dispatcher = build_dispatcher(
            self.bot,
            self.service,
            self.onboarding,
            frozenset({-100}),
            frozenset(),
            group_reply_client=self.client,
            bot_user_id=self.bot.id,
            bot_username="TestBot",
            checkin_enabled=False,
        )
        await self._feed("签到", dispatcher=disabled_dispatcher, user_id=42, message_id=20)
        self.client.reply.assert_not_awaited()
        self.assertEqual(len(self.session.await_args_list), 0)

        await self._feed("猫猫 签到", dispatcher=disabled_dispatcher, user_id=42, message_id=21)
        self.client.reply.assert_awaited_once()
        self.assertEqual(self.client.reply.await_args.args[0], "签到")
        self.assertEqual(len(self.session.await_args_list), 1)
        self.assertIsInstance(self.session.await_args_list[0].args[1], SendMessage)
        self.assertEqual(self.session.await_args_list[0].args[1].text, "LLM 回答")

    async def test_checkin_reacts_even_when_bot_reply_client_is_disabled(self) -> None:
        no_llm_dispatcher = build_dispatcher(
            self.bot,
            self.service,
            self.onboarding,
            frozenset({-100}),
            frozenset(),
            group_reply_client=None,
            bot_user_id=self.bot.id,
            bot_username="TestBot",
            checkin_enabled=True,
            checkin_delete_after_seconds=300,
        )
        await self._feed("签到", dispatcher=no_llm_dispatcher, user_id=60, message_id=30)
        self.assertEqual(len(self.session.await_args_list), 1)
        method = self.session.await_args_list[0].args[1]
        self.assertIsInstance(method, SetMessageReaction)
        self.assertEqual(method.reaction, [ReactionTypeEmoji(emoji="🥱")])
        # Even if legacy checkin_delete_after_seconds is set, original message is NOT deleted
        self.assertEqual(self.repository.query_all("SELECT * FROM scheduled_message_deletions"), [])

    async def test_reaction_failure_logs_without_raising_or_invoking_llm(self) -> None:
        bot = Mock()
        bot.set_message_reaction = AsyncMock(side_effect=RuntimeError("reactions disabled"))
        service = GroupReplyService(
            bot=bot,
            repository=self.repository,
            client=self.client,
            bot_user_id=self.bot.id,
            bot_username="TestBot",
            knowledge_group_ids=frozenset(),
            checkin_enabled=True,
        )
        msg = Mock()
        msg.chat.id = -100
        msg.message_id = 77
        msg.text = "猫猫 签到"
        msg.caption = None
        msg.from_user = Mock(id=55, full_name="Alice", username="alice")
        msg.reply = AsyncMock()

        with self.assertLogs("misakabot.group_reply", level="INFO") as logs:
            await service.handle(msg)

        bot.set_message_reaction.assert_awaited_once()
        msg.reply.assert_not_awaited()
        self.client.reply.assert_not_awaited()
        self.assertTrue(any("checkin_reaction_failed" in line for line in logs.output))
