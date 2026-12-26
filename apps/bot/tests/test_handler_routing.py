from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import Message, Update, User

from misakabot.domain import Action, JoinVerificationOutcome, ModerationOutcome, ModerationVerdict, OnboardingState
from misakabot.gateway import AiogramGateway
from misakabot.handlers import build_dispatcher
from misakabot.handlers.messages import review_reason
from misakabot.llm import KimiCodingGroupReplyClient, RuleBasedModerationClient
from misakabot.onboarding import OnboardingService
from misakabot.repository import AuditRepository
from misakabot.service import ModerationService
from misakabot.signals import detect_suspicion
from misakabot.normalizer import normalize_message


class HandlerRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.repository = AuditRepository(Path(self.directory.name) / "routing.sqlite3")
        self.repository.initialize()
        self.session = AsyncMock(spec=BaseSession)
        self.bot = Bot("123456:offline-test-token", session=self.session)
        # Command filters resolve "/cmd@bot" mentions against the Bot identity.
        self.bot._me = User(id=self.bot.id, is_bot=True, first_name="Test", username="TestBot")
        self.session.return_value = Message(
            message_id=100, date=datetime.now(timezone.utc),
            chat={"id": -100, "type": "supergroup"}, text="reply",
        )
        self.gateway = AiogramGateway(self.bot, self.repository)
        self.gateway.is_group_administrator = AsyncMock(return_value=False)
        self.service = ModerationService(
            self.repository, self.gateway, RuleBasedModerationClient()
        )
        self.service.moderate = AsyncMock(return_value=ModerationOutcome(
            Action.ALLOW, None, detect_suspicion(normalize_message("你好")), 1,
        ))
        self.service.record_administrator_message = Mock(return_value=2)
        self.onboarding = OnboardingService(self.repository, self.gateway)
        self.onboarding.start_direct_join = AsyncMock()
        self.onboarding.start = AsyncMock()
        self.onboarding.mark_member_departed = AsyncMock(return_value=True)
        self.client = AsyncMock(spec=KimiCodingGroupReplyClient)
        self.client.reply.return_value = "测试回答"
        self.dispatcher = build_dispatcher(
            self.bot, self.service, self.onboarding, frozenset({-100}), frozenset(),
            group_reply_client=self.client, bot_user_id=self.bot.id, bot_username="TestBot",
        )

    async def asyncTearDown(self) -> None:
        await self.bot.session.close()
        self.directory.cleanup()

    async def test_review_card_reason_prefers_ai_verdict(self) -> None:
        outcome = ModerationOutcome(
            Action.NEEDS_REVIEW,
            ModerationVerdict(True, "account_trade", 0.92, (), "持续提供账号代付服务"),
            detect_suspicion(normalize_message("代付")),
            1,
        )
        self.assertEqual(review_reason(outcome), "AI 判定「account_trade」92%：持续提供账号代付服务")

    async def test_admin_callback_passes_its_bound_chat_and_message_id(self) -> None:
        self.gateway.is_group_administrator.return_value = True
        self.onboarding.resolve_group_challenge_by_admin = AsyncMock(return_value=JoinVerificationOutcome(
            True, OnboardingState.PENDING_FIRST_MESSAGE, "已通过",
        ))
        update = Update.model_validate({"update_id": 50, "callback_query": {
            "id": "admin-test", "chat_instance": "group-instance", "data": "vps_admin_approve:test-token",
            "from": {"id": 42, "is_bot": False, "first_name": "Admin"},
            "message": {
                "message_id": 567, "date": int(datetime.now(timezone.utc).timestamp()),
                "chat": {"id": -100, "type": "supergroup"}, "text": "验证题卡",
            },
        }})
        await self.dispatcher.feed_update(self.bot, update)
        self.onboarding.resolve_group_challenge_by_admin.assert_awaited_once_with(
            "test-token", True, chat_id=-100, callback_message_id=567,
        )

    async def feed_message(self, text: str, *, chat_id: int = -100, **extra: object) -> None:
        message = {
            "message_id": 1, "date": int(datetime.now(timezone.utc).timestamp()),
            "chat": {"id": chat_id, "type": "private" if chat_id > 0 else "supergroup"},
            "from": {"id": 42, "is_bot": False, "first_name": "Member"},
            "text": text, **extra,
        }
        update = Update.model_validate({"update_id": 1, "message": message})
        await self.dispatcher.feed_update(self.bot, update)

    def sent_methods(self) -> list[str]:
        return [type(call.args[1]).__name__ for call in self.session.await_args_list]

    async def test_non_admin_memory_command_is_moderated_then_deleted(self) -> None:
        self.session.reset_mock()
        await self.feed_message("/memory on")
        self.assertFalse(self.repository.assistant_memory_enabled(-100, 42))
        # Command text must not bypass ad moderation.
        self.service.moderate.assert_awaited_once()
        self.client.reply.assert_not_awaited()
        self.assertEqual(self.sent_methods(), ["DeleteMessage"])

    async def test_non_admin_memory_wake_command_is_silently_ignored(self) -> None:
        self.session.reset_mock()
        for text in (
            "猫猫 /memory on", "@TestBot /memory off", "猫猫 /memory clear",
            "猫猫 /memory", "猫猫 /memory invalid",
        ):
            await self.feed_message(text)
        self.assertFalse(self.repository.assistant_memory_enabled(-100, 42))
        self.client.reply.assert_not_awaited()
        self.assertEqual(self.service.moderate.await_count, 5)
        self.assertEqual(self.sent_methods(), ["DeleteMessage"] * 5)

    async def test_admin_memory_wake_command_is_applied_without_llm(self) -> None:
        self.gateway.is_group_administrator.return_value = True
        await self.feed_message("猫猫 /memory on")
        self.assertTrue(self.repository.assistant_memory_enabled(-100, 42))
        self.client.reply.assert_not_awaited()
        self.service.moderate.assert_not_awaited()

    async def test_admin_memory_command_does_not_reach_moderation_or_llm(self) -> None:
        self.gateway.is_group_administrator.return_value = True
        await self.feed_message("/memory on")
        self.assertTrue(self.repository.assistant_memory_enabled(-100, 42))
        self.service.moderate.assert_not_awaited()
        self.client.reply.assert_not_awaited()

    async def test_non_admin_management_commands_never_send_group_replies(self) -> None:
        self.session.reset_mock()
        for command in ("/audit", "/unban 99", "/join_guard", "/memory", "/audit@TestBot"):
            await self.feed_message(command)
        self.assertEqual(self.sent_methods(), ["DeleteMessage"] * 5)
        self.assertEqual(self.service.moderate.await_count, 5)

    async def test_non_admin_ad_hidden_behind_command_is_still_moderated(self) -> None:
        self.service.moderate.return_value = ModerationOutcome(
            Action.NEEDS_REVIEW, None, detect_suspicion(normalize_message("加V")), 7,
        )
        self.gateway.send_moderation_review = AsyncMock(return_value=200)
        await self.feed_message("/memory 加V看片 t.me/spam")
        self.service.moderate.assert_awaited_once()
        self.gateway.send_moderation_review.assert_awaited_once()

    async def test_other_bot_commands_are_not_deleted(self) -> None:
        self.session.reset_mock()
        await self.feed_message("/audit@OtherBot")
        self.assertEqual(self.sent_methods(), [])

    async def test_new_member_service_message_routes_to_onboarding(self) -> None:
        await self.feed_message("", new_chat_members=[
            {"id": 43, "is_bot": False, "first_name": "New member"}
        ])
        self.onboarding.start_direct_join.assert_awaited_once()
        self.service.moderate.assert_not_awaited()

    async def test_join_request_preserves_telegram_timestamp_and_display_name(self) -> None:
        requested_at = datetime(2026, 10, 8, 10, 30, tzinfo=timezone.utc)
        update = Update.model_validate({
            "update_id": 3,
            "chat_join_request": {
                "chat": {"id": -100, "type": "supergroup", "title": "测试群"},
                "from": {
                    "id": 55,
                    "is_bot": False,
                    "first_name": "SingleEnglish",
                    "username": "applicant",
                },
                "user_chat_id": 5500,
                "date": int(requested_at.timestamp()),
            },
        })

        await self.dispatcher.feed_update(self.bot, update)

        self.onboarding.start.assert_awaited_once()
        request = self.onboarding.start.await_args.args[0]
        self.assertEqual(request.requested_at, requested_at)
        self.assertEqual(request.display_name, "SingleEnglish")

    async def test_private_and_disabled_group_messages_never_invoke_llm(self) -> None:
        await self.feed_message("猫猫 你好", chat_id=42)
        await self.feed_message("猫猫 你好", chat_id=-200)
        self.client.reply.assert_not_awaited()
        self.service.moderate.assert_not_awaited()

    async def test_allowed_mention_is_reviewed_then_replied_and_saved(self) -> None:
        await self.feed_message("猫猫 你好")
        self.service.moderate.assert_awaited_once()
        self.assertTrue(self.service.moderate.await_args.kwargs["force_llm_review"])
        self.client.reply.assert_awaited_once()
        self.assertEqual(self.client.reply.await_args.args[0], "你好")
        self.assertEqual(self.repository.assistant_context(-100, 42),
                         [("user", "你好"), ("assistant", "测试回答")])

    async def test_flagged_message_does_not_receive_ai_reply(self) -> None:
        self.service.moderate.return_value = ModerationOutcome(
            Action.NEEDS_REVIEW, None, detect_suspicion(normalize_message("你好")), 1,
        )
        await self.feed_message("猫猫 你好")
        self.client.reply.assert_not_awaited()

    async def test_admin_can_address_bot_without_moderation(self) -> None:
        self.gateway.is_group_administrator.return_value = True
        await self.feed_message("@TestBot 你好")
        self.service.moderate.assert_not_awaited()
        self.service.record_administrator_message.assert_called_once()
        self.client.reply.assert_awaited_once()

    async def test_unaddressed_message_is_reviewed_without_ai_reply(self) -> None:
        await self.feed_message("普通聊天")
        self.service.moderate.assert_awaited_once()
        self.client.reply.assert_not_awaited()

    async def test_moderation_outage_does_not_send_ad_review_or_touch_messages(self) -> None:
        class FailingClient:
            async def judge(self, message, signals):
                raise TimeoutError("Kimi unavailable")

        self.service.llm = FailingClient()
        self.service.moderate = ModerationService.moderate.__get__(self.service)
        self.gateway.send_moderation_review = AsyncMock()
        self.gateway.delete_message = AsyncMock()
        self.gateway.restrict_member = AsyncMock()
        self.gateway.ban_member = AsyncMock()
        self.session.reset_mock()
        await self.feed_message("大家好", message_id=42)
        await self.feed_message("出 微信号 抖音号 快手号 QQ号", message_id=43)
        await self.feed_message("猫猫 出 微信号 抖音号 快手号 QQ号", message_id=44)
        self.gateway.send_moderation_review.assert_not_awaited()
        self.gateway.delete_message.assert_not_awaited()
        self.gateway.restrict_member.assert_not_awaited()
        self.gateway.ban_member.assert_not_awaited()
        self.client.reply.assert_not_awaited()
        self.assertEqual(self.sent_methods(), [])
        rows = self.repository.query_all("SELECT action,review_status FROM moderation_events ORDER BY id")
        self.assertEqual(rows, [{"action": "allow", "review_status": "not_required"}] * 3)

    async def test_member_update_invalidates_cache_and_is_subscribed(self) -> None:
        self.assertIn("chat_member", self.dispatcher.resolve_used_update_types())
        self.gateway._admin_cache[(-100, 42)] = (True, float("inf"))
        user = {"id": 42, "is_bot": False, "first_name": "Member"}
        update = Update.model_validate({"update_id": 2, "chat_member": {
            "chat": {"id": -100, "type": "supergroup"}, "from": user,
            "date": int(datetime.now(timezone.utc).timestamp()),
            "old_chat_member": {"status": "member", "user": user},
            "new_chat_member": {"status": "left", "user": user},
        }})
        await self.dispatcher.feed_update(self.bot, update)
        self.assertNotIn((-100, 42), self.gateway._admin_cache)
        self.onboarding.mark_member_departed.assert_awaited_once()
        self.assertFalse(self.onboarding.mark_member_departed.await_args.kwargs["kicked"])
        self.service.moderate.assert_not_awaited()

    async def test_restricted_member_flag_turning_false_marks_departure(self) -> None:
        user = {"id": 42, "is_bot": False, "first_name": "Member"}
        permissions = {
            "can_send_messages": False,
            "can_send_audios": False,
            "can_send_documents": False,
            "can_send_photos": False,
            "can_send_videos": False,
            "can_send_video_notes": False,
            "can_send_voice_notes": False,
            "can_send_polls": False,
            "can_send_other_messages": False,
            "can_add_web_page_previews": False,
            "can_react_to_messages": False,
            "can_edit_tag": False,
            "can_change_info": False,
            "can_invite_users": False,
            "can_pin_messages": False,
            "can_manage_topics": False,
            "until_date": 0,
        }
        update = Update.model_validate({"update_id": 4, "chat_member": {
            "chat": {"id": -100, "type": "supergroup"},
            "from": {"id": 99, "is_bot": False, "first_name": "Admin"},
            "date": int(datetime.now(timezone.utc).timestamp()),
            "old_chat_member": {
                "status": "restricted", "user": user, "is_member": True, **permissions,
            },
            "new_chat_member": {
                "status": "restricted", "user": user, "is_member": False, **permissions,
            },
        }})

        await self.dispatcher.feed_update(self.bot, update)

        self.onboarding.mark_member_departed.assert_awaited_once()
        self.onboarding.start_direct_join.assert_not_awaited()

    async def test_only_restriction_changes_by_others_are_noted(self) -> None:
        self.onboarding.note_restriction_changed = Mock()
        user = {"id": 43, "is_bot": False, "first_name": "Member"}
        allowed = {name: True for name in (
            "can_send_messages", "can_send_audios", "can_send_documents", "can_send_photos", "can_send_videos",
            "can_send_video_notes", "can_send_voice_notes", "can_send_polls", "can_send_other_messages",
            "can_add_web_page_previews", "can_react_to_messages", "can_edit_tag", "can_change_info",
            "can_invite_users", "can_pin_messages", "can_manage_topics",
        )}
        free = {"status": "restricted", "user": user, "is_member": True, "until_date": 0, **allowed}
        muted = {**free, "can_send_messages": False}
        for index, (actor, old, new, noted) in enumerate((
            (99, muted, {**muted, "can_invite_users": False}, True), (99, muted, free, True),
            (99, muted, {"status": "member", "user": user}, True), (99, free, muted, True),
            (99, {"status": "member", "user": user}, muted, True), (99, free, {**free, "can_send_polls": False}, False),
            (99, {**muted, "is_member": False}, {**free, "is_member": False}, True),  # after leaving
            (self.bot.id, muted, free, False), (self.bot.id, free, muted, False),
            (43, muted, {**muted, "is_member": False}, False), (99, muted, {**muted, "is_member": False}, False),
        )):
            with self.subTest(index=index):
                self.onboarding.note_restriction_changed.reset_mock()
                await self.dispatcher.feed_update(self.bot, Update.model_validate({
                    "update_id": 500 + index, "chat_member": {
                        "chat": {"id": -100, "type": "supergroup"},
                        "from": {"id": actor, "is_bot": actor == self.bot.id, "first_name": "Actor"},
                        "date": int(datetime.now(timezone.utc).timestamp()),
                        "old_chat_member": old, "new_chat_member": new,
                    },
                }))
                self.assertEqual(self.onboarding.note_restriction_changed.call_count, int(noted))

    async def test_kicked_status_is_forwarded_separately_from_voluntary_departure(self) -> None:
        user = {"id": 43, "is_bot": False, "first_name": "Member"}
        update = Update.model_validate({"update_id": 41, "chat_member": {
            "chat": {"id": -100, "type": "supergroup"},
            "from": {"id": 99, "is_bot": False, "first_name": "Admin"},
            "date": int(datetime.now(timezone.utc).timestamp()),
            "old_chat_member": {"status": "member", "user": user},
            "new_chat_member": {"status": "kicked", "user": user, "until_date": 0},
        }})
        await self.dispatcher.feed_update(self.bot, update)
        self.onboarding.mark_member_departed.assert_awaited_once()
        self.assertTrue(self.onboarding.mark_member_departed.await_args.kwargs["kicked"])
        self.onboarding.start_direct_join.assert_not_awaited()

    async def test_member_join_status_starts_second_stage_on_admin_approval(self) -> None:
        user = {
            "id": 43,
            "is_bot": False,
            "first_name": "New member",
            "username": "new_member",
        }
        update = Update.model_validate({"update_id": 3, "chat_member": {
            "chat": {"id": -100, "type": "supergroup"},
            "from": {"id": 99, "is_bot": False, "first_name": "Admin"},
            "date": int(datetime.now(timezone.utc).timestamp()),
            "old_chat_member": {"status": "left", "user": user},
            "new_chat_member": {"status": "member", "user": user},
            "via_join_request": True,
        }})

        await self.dispatcher.feed_update(self.bot, update)

        self.onboarding.start_direct_join.assert_awaited_once()
        joined = self.onboarding.start_direct_join.await_args.args[0]
        self.assertEqual(joined.chat_id, -100)
        self.assertEqual(joined.user_id, 43)
        self.assertEqual(joined.username, "new_member")
        self.service.moderate.assert_not_awaited()
