from __future__ import annotations

import asyncio
import tempfile
import unittest
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessage, SendMessage, SetMessageReaction
from aiogram.types import Message, Update, User

from misakabot.checkin import (
    TOXIC_FORTUNES,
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


class _SimpleHTMLBalanceChecker(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "b":
            self.errors.append(f"unexpected tag: {tag}")
        self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"mismatched tag: </{tag}>")
            return
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        if "<" in data:
            self.errors.append(f"unescaped '<' in {data!r}")


class ToxicCheckinUnitTests(unittest.TestCase):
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

    def test_fortune_pool_contains_requested_themes_and_valid_html(self) -> None:
        yi_values = {item.yi for item in TOXIC_FORTUNES}
        for required in ("加班", "离婚"):
            self.assertIn(required, yi_values)
        # Removed on request: funeral jokes read as too harsh for the group.
        self.assertNotIn("出殡", yi_values)

        for idx, fortune in enumerate(TOXIC_FORTUNES):
            rendered_html, rendered_plain = ToxicCheckinService._render_first_checkin("2026-12-11", fortune)
            checker = _SimpleHTMLBalanceChecker()
            checker.feed(rendered_html)
            checker.close()
            self.assertEqual(checker.errors, [], msg=f"fortune #{idx} invalid HTML: {rendered_html!r}")
            self.assertEqual(checker.stack, [], msg=f"fortune #{idx} unclosed tags")
            self.assertIn(fortune.yi, rendered_plain)
            self.assertIn(fortune.ji, rendered_plain)
            self.assertIn(fortune.remark, rendered_plain)

    def test_daily_repeat_cooldown_cap_and_beijing_midnight_rollover(self) -> None:
        # 2026-12-11 23:59:00 Asia/Shanghai == 2026-12-11 15:59:00 UTC
        current_utc = datetime(2026, 12, 11, 15, 59, 0, tzinfo=timezone.utc)
        current_mono = 100.0
        svc = ToxicCheckinService(
            timezone_name="Asia/Shanghai",
            repeat_cooldown_seconds=30.0,
            max_repeat_replies_per_day=3,
            now_utc=lambda: current_utc,
            monotonic_clock=lambda: current_mono,
        )

        # 1. First check-in of the day returns full toxic almanac
        first = svc.handle_message(-100, 42, "签到", bot_username="TestBot")
        self.assertTrue(first.handled)
        self.assertFalse(first.is_repeat)
        assert first.html is not None and first.plain is not None
        self.assertIn("签到成功", first.html)
        self.assertIn("2026-12-11", first.html)
        self.assertIn("今日宜", first.html)

        # 2. Immediate repeat within cooldown is silently consumed
        current_mono += 5.0
        suppressed = svc.handle_message(-100, 42, "签到", bot_username="TestBot")
        self.assertTrue(suppressed.handled)
        self.assertTrue(suppressed.is_repeat)
        self.assertIsNone(suppressed.html)

        # 3. Three repeat check-ins after cooldown produce distinct snarky roasts
        roasts: list[str] = []
        for _ in range(3):
            current_mono += 35.0
            rep = svc.handle_message(-100, 42, "打卡", bot_username="TestBot")
            self.assertTrue(rep.handled)
            self.assertTrue(rep.is_repeat)
            assert rep.html is not None and rep.plain is not None
            self.assertIn("重复签到", rep.html)
            roasts.append(rep.plain)
        self.assertEqual(len(set(roasts)), 3)

        # 4. Fourth repeat on the same day is silently ignored (daily cap reached)
        current_mono += 60.0
        capped = svc.handle_message(-100, 42, "/checkin", bot_username="TestBot")
        self.assertTrue(capped.handled)
        self.assertTrue(capped.is_repeat)
        self.assertIsNone(capped.html)

        # 5. After Beijing midnight (2026-12-12 00:01 Asia/Shanghai == 16:01 UTC), resets cleanly
        current_utc = current_utc + timedelta(minutes=2)
        current_mono += 120.0
        next_day = svc.handle_message(-100, 42, "签到", bot_username="TestBot")
        self.assertTrue(next_day.handled)
        self.assertFalse(next_day.is_repeat)
        assert next_day.html is not None
        self.assertIn("2026-12-12", next_day.html)


class ToxicCheckinRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.repository = AuditRepository(Path(self.directory.name) / "checkin.sqlite3")
        self.repository.initialize()
        self.session = AsyncMock(spec=BaseSession)
        self.bot = Bot("123456:offline-test-token", session=self.session)
        self.bot._me = User(id=self.bot.id, is_bot=True, first_name="Test", username="TestBot")
        self._next_sent_message_id = 500

        def _fake_session_call(*args: object, **kwargs: object) -> Message | bool:
            if len(args) >= 2 and isinstance(args[1], (DeleteMessage, SetMessageReaction)):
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

    async def test_plain_and_slash_checkin_schedule_persistent_deletion_for_both_messages(self) -> None:
        before = datetime.now(timezone.utc)
        await self._feed("签到", user_id=42, message_id=10)
        self.client.reply.assert_not_awaited()
        methods = [call.args[1] for call in self.session.await_args_list]
        self.assertEqual(len(methods), 1)
        self.assertIsInstance(methods[0], SendMessage)
        self.assertEqual(methods[0].parse_mode, ParseMode.HTML)
        self.assertIn("签到成功", methods[0].text)

        # Both trigger message (10) and Bot reply (501) are persisted for ~300s deletion
        self.assertEqual(self.repository.due_message_deletions((before + timedelta(seconds=250)).isoformat()), [])
        due_after_300 = set(self.repository.due_message_deletions((before + timedelta(seconds=310)).isoformat()))
        self.assertEqual(due_after_300, {(-100, 10), (-100, 501)})

        # Immediate repeat ("猫猫 签到") is suppressed: no reply and no LLM, only a 🥱 reaction
        # on the trigger message (11), which is still scheduled for deletion.
        await self._feed("猫猫 签到", user_id=42, message_id=11)
        self.client.reply.assert_not_awaited()
        self.assertEqual(len(self.session.await_args_list), 2)
        reaction = self.session.await_args_list[1].args[1]
        self.assertIsInstance(reaction, SetMessageReaction)
        self.assertEqual((reaction.chat_id, reaction.message_id), (-100, 11))
        self.assertEqual([item.emoji for item in reaction.reaction or []], ["🥱"])
        due_after_repeat = set(self.repository.due_message_deletions((before + timedelta(seconds=310)).isoformat()))
        self.assertEqual(due_after_repeat, {(-100, 10), (-100, 501), (-100, 11)})

        # /checkin@TestBot from another member succeeds and schedules both trigger (12) and reply (502)
        await self._feed("/checkin@TestBot", user_id=43, message_id=12)
        self.client.reply.assert_not_awaited()
        self.assertEqual(len(self.session.await_args_list), 3)
        self.assertIsInstance(self.session.await_args_list[2].args[1], SendMessage)
        due_with_slash = set(self.repository.due_message_deletions((before + timedelta(seconds=310)).isoformat()))
        self.assertEqual(due_with_slash, {(-100, 10), (-100, 501), (-100, 11), (-100, 12), (-100, 502)})

        # Casual mention of "签到" does not trigger check-in or LLM
        await self._feed("昨天忘记签到了", user_id=44, message_id=13)
        self.client.reply.assert_not_awaited()
        self.assertEqual(len(self.session.await_args_list), 3)

        # Disallowed group is ignored completely
        await self._feed("签到", chat_id=-999, user_id=45, message_id=14)
        self.assertEqual(len(self.session.await_args_list), 3)

    async def test_suppressed_checkin_reaction_failure_is_only_logged(self) -> None:
        await self._feed("签到", user_id=42, message_id=30)

        def _reject_reactions(*args: object, **kwargs: object) -> object:
            if len(args) >= 2 and isinstance(args[1], SetMessageReaction):
                raise RuntimeError("reactions are disabled in this group")
            return True

        self.session.side_effect = _reject_reactions
        with self.assertLogs("misakabot.group_reply", level="INFO") as logs:
            await self._feed("签到", user_id=42, message_id=31)
        self.client.reply.assert_not_awaited()
        self.assertTrue(any("checkin_reaction_failed" in line for line in logs.output))
        # The suppressed trigger is still queued for deletion despite the failed reaction.
        due = self.repository.due_message_deletions(
            (datetime.now(timezone.utc) + timedelta(seconds=310)).isoformat()
        )
        self.assertIn((-100, 31), due)

    async def test_c1_checkin_disabled_treats_triggers_as_normal_messages(self) -> None:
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
        # Plain "签到" does not trigger check-in or LLM
        await self._feed("签到", dispatcher=disabled_dispatcher, user_id=42, message_id=20)
        self.client.reply.assert_not_awaited()
        self.assertEqual(len(self.session.await_args_list), 0)
        self.assertEqual(self.repository.query_all("SELECT * FROM scheduled_message_deletions"), [])

        # "猫猫 签到" falls through to the AI reply client as a normal addressed chat message
        await self._feed("猫猫 签到", dispatcher=disabled_dispatcher, user_id=42, message_id=21)
        self.client.reply.assert_awaited_once()
        self.assertEqual(self.client.reply.await_args.args[0], "签到")
        self.assertEqual(len(self.session.await_args_list), 1)
        self.assertEqual(self.session.await_args_list[0].args[1].text, "LLM 回答")
        self.assertEqual(self.repository.query_all("SELECT * FROM scheduled_message_deletions"), [])

    async def test_c1_checkin_works_when_bot_reply_client_is_disabled(self) -> None:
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
            checkin_delete_after_seconds=120,
        )
        before = datetime.now(timezone.utc)
        await self._feed("签到", dispatcher=no_llm_dispatcher, user_id=60, message_id=30)
        self.assertEqual(len(self.session.await_args_list), 1)
        self.assertIn("签到成功", self.session.await_args_list[0].args[1].text)
        due = set(self.repository.due_message_deletions((before + timedelta(seconds=130)).isoformat()))
        self.assertEqual(due, {(-100, 30), (-100, 501)})

    async def test_c2_repeat_roast_and_suppressed_repeat_both_schedule_deletion_and_zero_disables(self) -> None:
        current_utc = datetime(2026, 12, 11, 10, 0, 0, tzinfo=timezone.utc)
        current_mono = 10.0
        checkin = ToxicCheckinService(
            timezone_name="Asia/Shanghai",
            repeat_cooldown_seconds=30.0,
            max_repeat_replies_per_day=1,
            now_utc=lambda: current_utc,
            monotonic_clock=lambda: current_mono,
        )
        service = GroupReplyService(
            bot=self.bot,
            repository=self.repository,
            client=None,
            bot_user_id=self.bot.id,
            bot_username="TestBot",
            knowledge_group_ids=frozenset(),
            checkin_service=checkin,
            checkin_enabled=True,
            checkin_delete_after_seconds=180,
            schedule_message_deletion=self.gateway.schedule_message_deletion,
        )

        def _make_msg(mid: int, text: str, reply_mid: int) -> Mock:
            m = Mock()
            m.chat.id = -100
            m.message_id = mid
            m.text = text
            m.caption = None
            m.from_user = Mock(id=70, full_name="Bob", username="bob")
            m.reply = AsyncMock(return_value=Mock(message_id=reply_mid))
            return m

        before = datetime.now(timezone.utc)
        # 1. First check-in -> trigger (101) + Bot reply (201)
        m1 = _make_msg(101, "签到", 201)
        await service.handle(m1)
        m1.reply.assert_awaited_once()

        # 2. Repeat after cooldown -> roast reply (202) + trigger (102) both scheduled
        current_mono += 35.0
        m2 = _make_msg(102, "打卡", 202)
        await service.handle(m2)
        m2.reply.assert_awaited_once()
        self.assertIn("重复签到", m2.reply.await_args.args[0])

        # 3. Third check-in exceeds max_repeat_replies_per_day (silently suppressed) -> trigger (103) still scheduled
        current_mono += 35.0
        m3 = _make_msg(103, "签到", 203)
        await service.handle(m3)
        m3.reply.assert_not_awaited()

        due = set(self.repository.due_message_deletions((before + timedelta(seconds=190)).isoformat()))
        self.assertEqual(due, {(-100, 101), (-100, 201), (-100, 102), (-100, 202), (-100, 103)})

        # Once due, executing the scheduled deletion invalidates the Bot's stored group_message in 24h context
        self.repository.schedule_message_deletion(-100, 201, (before - timedelta(seconds=1)).isoformat())
        self.assertTrue(await self.gateway._delete_scheduled_message(-100, 201))
        row = self.repository.query_one(
            "SELECT status FROM group_messages WHERE chat_id=%s AND message_id=%s",
            (-100, 201),
        )
        assert row is not None
        self.assertEqual(row["status"], "deleted")

    async def test_c2_delete_after_zero_schedules_no_deletions(self) -> None:
        zero_dispatcher = build_dispatcher(
            self.bot,
            self.service,
            self.onboarding,
            frozenset({-100}),
            frozenset(),
            group_reply_client=None,
            bot_user_id=self.bot.id,
            bot_username="TestBot",
            checkin_enabled=True,
            checkin_delete_after_seconds=0,
        )
        await self._feed("签到", dispatcher=zero_dispatcher, user_id=71, message_id=301)
        await self._feed("签到", dispatcher=zero_dispatcher, user_id=71, message_id=302)
        # The repeat only gets a reaction; nothing is queued for deletion.
        self.assertEqual(len(self.session.await_args_list), 2)
        self.assertIn("签到成功", self.session.await_args_list[0].args[1].text)
        self.assertIsInstance(self.session.await_args_list[1].args[1], SetMessageReaction)
        self.assertEqual(self.repository.query_all("SELECT * FROM scheduled_message_deletions"), [])

    async def test_c2_deletion_scheduler_failure_logs_warning_without_breaking_reply(self) -> None:
        failing_scheduler = AsyncMock(side_effect=RuntimeError("db busy"))
        service = GroupReplyService(
            bot=self.bot,
            repository=self.repository,
            client=None,
            bot_user_id=self.bot.id,
            bot_username="TestBot",
            knowledge_group_ids=frozenset(),
            checkin_enabled=True,
            checkin_delete_after_seconds=300,
            schedule_message_deletion=failing_scheduler,
        )
        msg = Mock()
        msg.chat.id = -100
        msg.message_id = 401
        msg.text = "签到"
        msg.caption = None
        msg.from_user = Mock(id=88, full_name="Carol", username="carol")
        msg.reply = AsyncMock(return_value=Mock(message_id=402))

        with self.assertLogs("misakabot.group_reply", level="WARNING") as logs:
            await service.handle(msg)

        msg.reply.assert_awaited_once()
        self.assertIn("签到成功", msg.reply.await_args.args[0])
        self.assertEqual(failing_scheduler.await_count, 2)
        self.assertTrue(any("checkin_delete_schedule_failed" in line for line in logs.output))

    async def test_checkin_falls_back_to_plain_text_on_telegram_bad_request(self) -> None:
        service = GroupReplyService(
            bot=self.bot,
            repository=self.repository,
            client=None,
            bot_user_id=self.bot.id,
            bot_username="TestBot",
            knowledge_group_ids=frozenset(),
        )
        msg = Mock()
        msg.chat.id = -100
        msg.message_id = 77
        msg.text = "签到"
        msg.caption = None
        msg.from_user = Mock(id=55, full_name="Alice", username="alice")
        bad_req = TelegramBadRequest(
            method=SendMessage(chat_id=-100, text="x"),
            message="Bad Request: can't parse entities",
        )
        msg.reply = AsyncMock(side_effect=[bad_req, Mock(message_id=78)])

        await service.handle(msg)
        self.assertEqual(msg.reply.await_count, 2)
        fallback_args, fallback_kwargs = msg.reply.call_args_list[1]
        self.assertNotIn("parse_mode", fallback_kwargs)
        self.assertIn("签到成功", fallback_args[0])
        self.assertNotIn("<b>", fallback_args[0])
