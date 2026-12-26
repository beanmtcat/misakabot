from __future__ import annotations

import asyncio
import tempfile
import unittest
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import GetChatMember, RestrictChatMember, SendMessage
from aiogram.types import ChatMemberMember, ChatMemberRestricted, Message, ReactionTypeEmoji, Update, User

from misakabot.checkin import (
    CHECKIN_MUTE_FAILED_REACTION,
    CHECKIN_MUTE_MAX_MINUTES,
    CHECKIN_MUTE_MIN_MINUTES,
    CHECKIN_TAUNTS,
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

    def test_service_returns_random_mute_and_taunt(self) -> None:
        svc = ToxicCheckinService()
        for _ in range(200):
            outcome = svc.handle_message(-100, 42, "签到", bot_username="TestBot")
            self.assertTrue(outcome.handled)
            assert outcome.mute_minutes is not None and outcome.reply_text is not None
            self.assertGreaterEqual(outcome.mute_minutes, CHECKIN_MUTE_MIN_MINUTES)
            self.assertLessEqual(outcome.mute_minutes, CHECKIN_MUTE_MAX_MINUTES)
            self.assertIn(f"{outcome.mute_minutes}", outcome.reply_text)
        self.assertEqual((CHECKIN_MUTE_MIN_MINUTES, CHECKIN_MUTE_MAX_MINUTES), (1, 10))
        # Out-of-range picks are clamped
        self.assertEqual(ToxicCheckinService(mute_minutes_picker=lambda: 99).handle_message(
            -100, 42, "签到").mute_minutes, 10)
        self.assertEqual(ToxicCheckinService(mute_minutes_picker=lambda: 0).handle_message(
            -100, 42, "签到").mute_minutes, 1)
        fixed = ToxicCheckinService(mute_minutes_picker=lambda: 7, taunt_picker=lambda t: t[0])
        self.assertEqual(fixed.handle_message(-100, 42, "签到").reply_text, "签到成功，喜提禁言 7 分钟。")

        ignored = svc.handle_message(-100, 42, "昨天忘记签到了", bot_username="TestBot")
        self.assertFalse(ignored.handled)
        self.assertIsNone(ignored.mute_minutes)
        self.assertIsNone(ignored.reply_text)

    def test_every_taunt_mentions_minutes(self) -> None:
        self.assertGreaterEqual(len(CHECKIN_TAUNTS), 5)
        for template in CHECKIN_TAUNTS:
            with self.subTest(template=template):
                self.assertIn("{minutes}", template)
                self.assertIn("13", template.format(minutes=13))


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
            if len(args) >= 2 and isinstance(args[1], RestrictChatMember):
                return True
            if len(args) >= 2 and isinstance(args[1], GetChatMember):
                return self.member_status(args[1].user_id)
            self._next_sent_message_id += 1
            return Message(
                message_id=self._next_sent_message_id,
                date=datetime.now(timezone.utc),
                chat={"id": -100, "type": "supergroup"},
                text="reply",
            )

        self.member_status = lambda user_id: ChatMemberMember(
            user=User(id=user_id, is_bot=False, first_name="Member")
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

    def _writes(self) -> list[object]:
        """Requests that change something, without the member lookups."""
        methods = [call.args[1] for call in self.session.await_args_list]
        return [method for method in methods if not isinstance(method, GetChatMember)]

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

    async def test_checkin_triggers_mute_then_taunt_without_llm_or_deletion(self) -> None:
        for mid, text, uid in (
            (10, "签到", 42),
            (11, "猫猫 签到", 42),
            (12, "/checkin@TestBot", 43),
            (13, "打卡！", 44),
        ):
            await self._feed(text, user_id=uid, message_id=mid)

        self.client.reply.assert_not_awaited()
        methods = self._writes()
        self.assertEqual(len(methods), 8)
        for idx, (expected_mid, expected_uid) in enumerate(((10, 42), (11, 42), (12, 43), (13, 44))):
            restrict, reply = methods[2 * idx], methods[2 * idx + 1]
            self.assertIsInstance(restrict, RestrictChatMember)
            self.assertEqual(restrict.chat_id, -100)
            self.assertEqual(restrict.user_id, expected_uid)
            self.assertFalse(restrict.permissions.can_send_messages)
            assert isinstance(restrict.until_date, datetime)
            remaining = (restrict.until_date - datetime.now(timezone.utc)).total_seconds()
            self.assertGreater(remaining, 50)
            self.assertLessEqual(remaining, 10 * 60 + 5)
            minutes = round(remaining / 60)
            self.assertIsInstance(reply, SendMessage)
            self.assertEqual(reply.chat_id, -100)
            self.assertEqual(reply.reply_parameters.message_id, expected_mid)
            self.assertIn(str(minutes), reply.text)
        # Never schedules deletion of the trigger message
        self.assertEqual(self.repository.query_all("SELECT * FROM scheduled_message_deletions"), [])

        # Casual mention of "签到" and disallowed group get no mute and no reply
        await self._feed("昨天忘记签到了", user_id=45, message_id=14)
        await self._feed("签到", chat_id=-999, user_id=46, message_id=15)
        self.client.reply.assert_not_awaited()
        self.assertEqual(len(self._writes()), 8)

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

    async def test_checkin_works_even_when_bot_reply_client_is_disabled(self) -> None:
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
        self.assertEqual(len(self._writes()), 2)
        self.assertIsInstance(self._writes()[0], RestrictChatMember)
        self.assertIsInstance(self._writes()[1], SendMessage)
        # Even if legacy checkin_delete_after_seconds is set, original message is NOT deleted
        self.assertEqual(self.repository.query_all("SELECT * FROM scheduled_message_deletions"), [])

    async def test_replayed_checkin_never_replaces_a_later_punishment(self) -> None:
        original = self.session.side_effect

        def reply_fails(*args: object, **kwargs: object) -> object:
            if len(args) >= 2 and isinstance(args[1], SendMessage):
                raise RuntimeError("telegram down")
            return original(*args, **kwargs)

        self.session.side_effect = reply_fails
        await self._feed("签到", user_id=70, message_id=40)
        self.session.side_effect = original
        self.member_status = lambda user_id: ChatMemberRestricted.model_construct(
            status="restricted", is_member=True, can_send_messages=False,
            until_date=datetime.now(timezone.utc) + timedelta(hours=5),
        )  # an administrator muted them for longer meanwhile
        await self._feed("签到", user_id=70, message_id=40)
        await self._feed("签到", user_id=70, message_id=41)
        restricts = [method for method in self._writes() if isinstance(method, RestrictChatMember)]
        self.assertEqual(len(restricts), 1)

    async def test_reply_failure_logs_without_raising_or_invoking_llm(self) -> None:
        restrict = AsyncMock()
        service = GroupReplyService(
            bot=Mock(),
            repository=self.repository,
            client=self.client,
            bot_user_id=self.bot.id,
            bot_username="TestBot",
            knowledge_group_ids=frozenset(),
            checkin_enabled=True,
            checkin_service=ToxicCheckinService(mute_minutes_picker=lambda: 5),
            restrict_member=restrict,
        )
        msg = Mock()
        msg.chat.id = -100
        msg.message_id = 77
        msg.text = "猫猫 签到"
        msg.caption = None
        msg.from_user = Mock(id=55, full_name="Alice", username="alice")
        msg.reply = AsyncMock(side_effect=RuntimeError("cannot send"))

        with self.assertLogs("misakabot.group_reply", level="INFO") as logs:
            await service.handle(msg)

        restrict.assert_awaited_once_with(-100, 55, 5)
        msg.reply.assert_awaited_once()
        self.assertIn("5", msg.reply.await_args.args[0])
        self.client.reply.assert_not_awaited()
        self.assertTrue(any("checkin_reply_failed" in line for line in logs.output))


class CheckinMuteFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_mute_failure_rolls_eyes_instead_of_taunting(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        repository = AuditRepository(Path(directory.name) / "m.sqlite3")
        repository.initialize()
        bot = Mock()
        bot.set_message_reaction = AsyncMock(return_value=True)
        restrict = AsyncMock(side_effect=RuntimeError("can't restrict admin"))
        client = AsyncMock(spec=KimiCodingGroupReplyClient)
        service = GroupReplyService(
            bot=bot,
            repository=repository,
            client=client,
            bot_user_id=1,
            bot_username="TestBot",
            knowledge_group_ids=frozenset(),
            checkin_enabled=True,
            checkin_service=ToxicCheckinService(mute_minutes_picker=lambda: 7),
            restrict_member=restrict,
        )
        msg = Mock()
        msg.chat.id = -100
        msg.message_id = 78
        msg.text = "签到"
        msg.caption = None
        msg.from_user = Mock(id=56, full_name="Bob", username="bob")
        msg.reply = AsyncMock()

        with self.assertLogs("misakabot.group_reply", level="INFO") as logs:
            await service.handle(msg)

        restrict.assert_awaited_once_with(-100, 56, 7)
        msg.reply.assert_not_awaited()
        bot.set_message_reaction.assert_awaited_once_with(
            -100, 78, reaction=[ReactionTypeEmoji(emoji=CHECKIN_MUTE_FAILED_REACTION)]
        )
        self.assertEqual(CHECKIN_MUTE_FAILED_REACTION, "🤨")

    async def test_mute_and_reaction_failure_still_handles_quietly(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        repository = AuditRepository(Path(directory.name) / "r.sqlite3")
        repository.initialize()
        bot = Mock()
        bot.set_message_reaction = AsyncMock(side_effect=RuntimeError("reactions disabled"))
        client = AsyncMock(spec=KimiCodingGroupReplyClient)
        service = GroupReplyService(
            bot=bot,
            repository=repository,
            client=client,
            bot_user_id=1,
            bot_username="TestBot",
            knowledge_group_ids=frozenset(),
            checkin_enabled=True,
            restrict_member=AsyncMock(side_effect=RuntimeError("admin")),
        )
        msg = Mock()
        msg.chat.id = -100
        msg.message_id = 79
        msg.text = "签到"
        msg.caption = None
        msg.from_user = Mock(id=57, full_name="Carol", username="carol")
        msg.reply = AsyncMock()

        with self.assertLogs("misakabot.group_reply", level="INFO") as logs:
            await service.handle(msg)

        msg.reply.assert_not_awaited()
        client.reply.assert_not_awaited()
        self.assertTrue(any("checkin_reaction_failed" in line for line in logs.output))
        client.reply.assert_not_awaited()
        self.assertTrue(any("checkin_mute_failed" in line for line in logs.output))
