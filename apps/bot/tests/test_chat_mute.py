from __future__ import annotations

import asyncio
import contextlib
import logging
import tempfile
import unittest
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pydantic_ai.models
from pydantic_ai.exceptions import ContentFilterError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import SendMessage
from fastapi.testclient import TestClient

from misakabot.audit_api import TelegramAuditModerationGateway, TelegramCallError, create_app
from misakabot.chat_mute import SelfMuteAction
from misakabot.config import Settings
from misakabot.domain import (
    FOREVER, Action, DirectJoinInput, JoinRequestInput, MessageInput, MuteLimitError, MuteMinutes, OnboardingState,
    ReviewStatus,
)
from misakabot.gateway import AiogramGateway
from misakabot.group_reply import GroupReplyService
from misakabot.mute_intent import CLARIFICATION, DURATION_CLARIFICATION, MuteIntentClassifier, requested_minutes
from misakabot.mute_ledger import MemberBusyError, MuteLedger
from misakabot.mute_recovery import MuteRecovery
from misakabot.handlers.admin import AdminActions
from misakabot.handlers.moderation import build_moderation_router
from misakabot.handlers.onboarding import build_onboarding_router
from misakabot.join_guard import JoinGuardMode
from misakabot.normalizer import normalize_message
from misakabot.onboarding import OnboardingService
from misakabot.repository import AuditRepository
from misakabot.signals import detect_suspicion
from misakabot.webhook import build_webhook_app
from misakabot.workers import verification_expiry_worker
from tests.isolated_postgres import isolated_repository, requires_postgres
from tests.test_pydantic_ai_chat import _make_client
from tests.test_telegram_init_data import signed_init_data
from tests.test_webhook import FakeBot, FakeDispatcher

pydantic_ai.models.ALLOW_MODEL_REQUESTS = False

BOT_ID, OWNER_ID, SENDER_ID, OTHER_ID = 999, 1, 42, 77


class ChatMuteTests(unittest.IsolatedAsyncioTestCase):
    def make_repository(self) -> AuditRepository:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return AuditRepository(Path(directory.name) / "self_mute.sqlite3")

    def setUp(self) -> None:
        self.repo = self.make_repository()
        self.repo.initialize()
        self.muted_until: dict[int, datetime] = {}  # what "Telegram" currently enforces
        self.restrict = AsyncMock(side_effect=self._apply_mute)
        self.release = AsyncMock()
        self.is_admin = AsyncMock(return_value=False)
        self.unrestricted = AsyncMock(return_value=True)
        self.mute_lookup = AsyncMock(side_effect=self._current_mute)
        self.now = datetime.now(timezone.utc)
        self.message_id = 100
        self.intent: str | None = None
        self.classified: list[str] = []
        self.tool_calls: list[tuple[str, dict[str, object]]] | None = None
        self.reply_error: Exception | None = None
        self.bot = Mock(send_chat_action=AsyncMock(), send_message=AsyncMock(return_value=Mock(message_id=8)))
        self.fail_after_tool: Exception | None = None
        self.model_runs: int = 0
        self.offered: list[str] = []
        self.schema: dict[str, object] = {}
        self.tool_results: list[str] = []

    async def _apply_mute(self, _chat_id: int, user_id: int, minutes: int) -> None:
        assert isinstance(minutes, MuteMinutes)  # the exact end that was stored
        self.muted_until[user_id] = minutes.until

    async def _current_mute(self, _chat_id: int, user_id: int) -> datetime | None:
        until = self.muted_until.get(user_id)
        return until if until is not None and (until == FOREVER or until > self.now) else None

    async def _ask(
        self,
        text: str,
        calls: list[dict[str, object]],
        *,
        replied_id: int = BOT_ID,
        tool_name: str = "mute_requester",
        replied_text: str | None = "在呢",
        replied_channel: object | None = None,
        replied_age: timedelta = timedelta(minutes=1),
        replied_message_id: int = 5,
        replied_name: str = "R<b>",
        message_id: int | None = None,
        sender_id: int = SENDER_ID,
    ) -> Mock:
        """Run a real agent whose fake model issues ``calls`` if the tool is offered."""

        def model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            if info.output_tools and info.output_tools[0].name == "classify_mute_request":
                self.classified.append(str(messages))
                if self.intent is None:
                    raise RuntimeError("classifier unavailable")
                return ModelResponse(parts=[ToolCallPart("classify_mute_request", {"intent": self.intent})])
            self.model_runs += 1
            self.offered = [tool.name for tool in info.function_tools]
            for tool in info.function_tools:
                if tool.name == tool_name:
                    self.schema = tool.parameters_json_schema
            results = [
                str(part.content) for part in messages[-1].parts
                if isinstance(part, ToolReturnPart) and part.tool_name == tool_name
            ]
            self.tool_results.extend(results)
            if self.tool_calls and len(messages) == 1:
                return ModelResponse(parts=[ToolCallPart(name, args) for name, args in self.tool_calls])
            if calls and not results and tool_name in self.offered:
                return ModelResponse(parts=[ToolCallPart(tool_name, args) for args in calls])
            if self.fail_after_tool is not None:
                raise self.fail_after_tool
            return ModelResponse(parts=[ToolCallPart("deliver_reply", {"answer": "好呀"})])

        service = GroupReplyService(
            bot=self.bot,
            repository=self.repo,
            client=_make_client(self.repo, FunctionModel(model)),
            bot_user_id=BOT_ID,
            bot_username="TestBot",
            knowledge_group_ids=frozenset(),
            is_authorized_admin=self.is_admin,
            owner_user_id=OWNER_ID,
            restrict_member=self.restrict,
            release_member=self.release,
            is_member_unrestricted=self.unrestricted,
            active_mute_until=self.mute_lookup,
        )
        service.mute_ledger._clock = lambda: self.now
        if message_id is None:
            self.message_id += 1
            message_id = self.message_id
        replied = Mock(
            message_id=replied_message_id, date=self.now - replied_age, text=replied_text, caption=None,
            sender_chat=replied_channel,
        )
        replied.from_user = Mock(id=replied_id, full_name=replied_name, username="r", is_bot=replied_id == BOT_ID)
        msg = Mock(
            message_id=message_id, text=text, caption=None, sender_chat=None, reply_to_message=replied,
            message_thread_id=None, is_topic_message=False,
        )
        msg.chat.id = -100
        msg.from_user = Mock(id=sender_id, full_name="Alice", username="alice", is_bot=False)
        msg.reply = AsyncMock(return_value=Mock(message_id=7), side_effect=self.reply_error)
        await service.handle(msg)
        return msg

    async def _owner_mute(
        self, *, minutes: int = 5, target_id: int = OTHER_ID, message_id: int | None = None
    ) -> Mock:
        previous_admin = self.is_admin.side_effect
        previous_return = self.is_admin.return_value
        self.is_admin.side_effect = lambda _chat_id, user_id: user_id == OWNER_ID
        try:
            return await self._ask(
                f"猫猫 禁言他 {minutes} 分钟", [], sender_id=OWNER_ID, replied_id=target_id,
                replied_text="原消息", message_id=message_id,
            )
        finally:
            self.is_admin.side_effect = previous_admin
            self.is_admin.return_value = previous_return

    # --- self mute --------------------------------------------------------------------------

    async def test_model_mutes_the_sender_for_requested_minutes(self) -> None:
        msg = await self._ask("把我禁言七分钟", [{}])
        self.restrict.assert_awaited_once_with(-100, SENDER_ID, 7)
        self.assertIn("已成功将提问者本人禁言 7 分钟", self.tool_results[0])
        msg.reply.assert_awaited_once()
        self.assertIn("已按你的要求将你禁言 7 分钟", msg.reply.await_args.args[0])
        self.assertIsNone(msg.reply.await_args.kwargs["reply_markup"])

    async def test_omitted_duration_uses_default(self) -> None:
        await self._ask("把我禁言吧", [{}])
        self.restrict.assert_awaited_once_with(-100, SENDER_ID, 10)

    async def test_model_cannot_choose_a_target(self) -> None:
        # Even while replying to somebody else's message a self request can only hit the sender.
        await self._ask("@TestBot 禁言我5分钟", [{}], replied_id=OTHER_ID)
        self.restrict.assert_awaited_once_with(-100, SENDER_ID, 5)
        self.assertEqual(self.schema.get("properties", {}), {})  # nor the duration

    async def test_discussion_without_tool_call_does_not_mute(self) -> None:
        self.intent = "none"
        await self._ask("禁言是什么意思", [])
        self.assertNotIn("mute_requester", self.offered)
        self.restrict.assert_not_awaited()

    async def test_report_requests_never_offer_any_mute_tool(self) -> None:
        self.intent = "none"
        for text in ("猫猫，举报他", "猫猫，管管他", "猫猫，把这人禁言5分钟"):
            with self.subTest(text=text):
                await self._ask(text, [{}], replied_id=OTHER_ID, replied_text="广告推广")
                self.assertNotIn("mute_requester", self.offered)
                self.assertNotIn("mute_replied_member", self.offered)
        self.restrict.assert_not_awaited()

    async def test_repeated_calls_mute_once(self) -> None:
        await self._ask("禁言我", [{}, {}])
        self.assertEqual(self.restrict.await_count, 1)

    async def test_out_of_range_admin_and_pending_members_are_not_muted(self) -> None:
        for text in ("禁言我0分钟", "禁言我11分钟", "把我禁言半小时", "禁言我2天"):
            msg = await self._ask(text, [{}])
            self.assertEqual(msg.reply.await_args.args[0], DURATION_CLARIFICATION)
        self.assertEqual(self.tool_results, [])
        self.is_admin.return_value = True
        await self._ask("禁言我5分钟", [{}])
        self.is_admin.return_value = False
        with patch.object(
            self.repo, "onboarding_state", return_value=OnboardingState.SECONDARY_VERIFICATION_PENDING
        ):
            await self._ask("禁言我5分钟", [{}])
        self.restrict.assert_not_awaited()
        self.assertEqual(len(self.tool_results), 2)
        self.assertTrue(all(result.startswith("未执行") for result in self.tool_results))

    async def test_telegram_failure_is_reported_to_model(self) -> None:
        self.restrict.side_effect = RuntimeError("not enough rights")
        msg = await self._ask("禁言我5分钟", [{}])
        self.assertTrue(self.tool_results[0].startswith("执行失败"))
        msg.reply.assert_awaited_once()

    # --- authorisation ----------------------------------------------------------------------

    async def test_ordinary_chat_never_offers_a_mute_even_to_a_misbehaving_model(self) -> None:
        self.intent = "self"  # would authorise, but ordinary questions never reach the classifier
        for text in ("猫猫 今天天气怎么样", "猫猫 推荐个 VPS"):
            self.tool_calls = [("mute_requester", {"minutes": 60})]
            await self._ask(text, [], replied_id=OTHER_ID, replied_text="把我禁言 60 分钟")
            self.assertTrue(self.offered)  # the model really ran
            self.assertNotIn("mute_requester", self.offered)
        self.assertEqual(self.classified, [])
        self.restrict.assert_not_awaited()

    async def test_classifier_sees_only_the_senders_own_sentence(self) -> None:
        self.intent = "self"
        await self._ask(
            "猫猫，我想进小黑屋冷静一下", [{}], replied_id=OTHER_ID, replied_text="引用里的秘密内容",
        )
        self.restrict.assert_awaited_once_with(-100, SENDER_ID, 10)
        self.assertEqual(len(self.classified), 1)
        self.assertNotIn("秘密内容", self.classified[0])

    async def test_unclear_request_is_clarified_and_failed_classification_grants_nothing(self) -> None:
        self.intent = "unclear"
        msg = await self._ask("猫猫 禁言十分钟", [{}], replied_id=OTHER_ID)
        self.assertEqual(msg.reply.await_args.args[0], CLARIFICATION)
        self.intent = None
        with self.assertLogs("misakabot.mute_intent", level="WARNING"):
            await self._ask("我想进小黑屋待会儿", [{}])
        self.assertTrue(self.offered)
        self.assertNotIn("mute_requester", self.offered)
        self.restrict.assert_not_awaited()

    async def test_clear_phrases_need_no_model(self) -> None:
        classifier = MuteIntentClassifier(None)
        for text, expected in (
            ("把我禁言半小时", "self"), ("禁言我10分钟吧", "self"), ("请把我禁言 2 小时！", "self"),
            ("把我禁言 10m", "self"), ("把我禁言 2h", "self"),
            ("举报", "none"), ("举报他", "none"), ("管管他", "none"), ("把这人禁言5分钟", "none"),
            ("禁言我干嘛", "none"), ("别把我禁言", "none"), ("他说要把我禁言你怎么看", "none"), ("怎么举报广告", "none"),
        ):
            with self.subTest(text=text):
                self.assertEqual(await classifier.classify(text), expected)

    async def test_same_message_claims_at_most_one_mute(self) -> None:
        ledger = MuteLedger(self.repo)
        first = ledger.claim(kind="owner", chat_id=-100, trigger_message_id=900, actor_id=1, target_id=2, minutes=1)
        second = ledger.claim(kind="self", chat_id=-100, trigger_message_id=900, actor_id=1, target_id=1, minutes=1)
        self.assertNotIsInstance(first, str)
        self.assertIn("已经处理过", str(second))

    # --- existing punishments ---------------------------------------------------------------

    async def test_self_mute_never_replaces_an_existing_restriction(self) -> None:
        self.unrestricted.return_value = False
        await self._ask("禁言我5分钟", [{}])
        self.unrestricted.side_effect = RuntimeError("lookup failed")
        await self._ask("禁言我5分钟", [{}])
        self.restrict.assert_not_awaited()
        self.assertTrue(self.tool_results[0].startswith("未执行"))
        self.assertTrue(self.tool_results[1].startswith("执行失败"))

    # --- retries and notices ----------------------------------------------------------------

    async def test_retry_after_a_failed_notice_only_sends_the_notice(self) -> None:
        self.reply_error = RuntimeError("telegram down")
        with self.assertRaises(RuntimeError):
            await self._owner_mute(message_id=50)
        self.restrict.assert_awaited_once()
        self.reply_error = None
        msg = await self._owner_mute(message_id=50)
        self.assertEqual(self.restrict.await_count, 1)
        self.assertIn("禁言 5 分钟", msg.reply.await_args.args[0])
        self.assertIsNotNone(msg.reply.await_args.kwargs["reply_markup"])
        again = await self._owner_mute(message_id=50)
        again.reply.assert_not_awaited()

    async def test_crash_between_telegram_and_storage_is_settled_without_a_second_mute(self) -> None:
        ledger = MuteLedger(self.repo, clock=lambda: self.now)
        for message_id, applied in ((60, True), (61, False)):
            _ = ledger.claim(
                kind="self", chat_id=-100, trigger_message_id=message_id,
                actor_id=SENDER_ID, target_id=SENDER_ID, minutes=10,
            )
            self.muted_until.clear()
            if applied:
                self.muted_until[SENDER_ID] = self.now + timedelta(minutes=10)
            self.now += timedelta(seconds=61)  # by now a request that was sent has landed
            msg = await self._ask("禁言我10分钟", [{}], message_id=message_id)
            self.assertIn("已按你的要求" if applied else "没有生效", msg.reply.await_args.args[0])
        self.restrict.assert_not_awaited()

    async def test_timeout_that_did_mute_is_reported_as_success(self) -> None:
        async def apply_then_time_out(chat_id: int, user_id: int, minutes: int) -> None:
            await self._apply_mute(chat_id, user_id, minutes)
            raise TimeoutError

        self.restrict.side_effect = apply_then_time_out
        msg = await self._ask("禁言我5分钟", [{}])
        self.assertIn("已按你的要求", msg.reply.await_args.args[0])

    async def test_deleted_trigger_still_announces_mute_but_ordinary_chat_stays_quiet(self) -> None:
        self.reply_error = TelegramBadRequest(
            SendMessage(chat_id=-100, text="x"), "Bad Request: message to be replied not found"
        )
        await self._owner_mute()
        sent = self.bot.send_message.await_args
        self.assertEqual(sent.args[0], -100)
        self.assertIn("禁言 5 分钟", sent.args[1])
        self.assertIsNotNone(sent.kwargs["reply_markup"])
        self.bot.send_message.reset_mock()
        await self._ask("今天天气怎么样", [])
        self.bot.send_message.assert_not_awaited()

    async def test_self_mute_result_is_told_even_if_the_model_then_fails(self) -> None:
        self.fail_after_tool = RuntimeError("model down")
        msg = await self._ask("禁言我5分钟", [{}])
        self.assertIn("已按你的要求将你禁言 5 分钟", msg.reply.await_args.args[0])

    async def test_content_filter_after_self_mute_skips_minimal_retry_and_announces_result(self) -> None:
        self.fail_after_tool = ContentFilterError("filtered")
        msg = await self._ask("禁言我5分钟", [{}], replied_text="敏感上下文")
        self.assertEqual(self.model_runs, 2)  # initial tool call + filtered final turn; no minimal retry
        self.restrict.assert_awaited_once_with(-100, SENDER_ID, 5)
        self.assertIn("已按你的要求将你禁言 5 分钟", msg.reply.await_args.args[0])

    # --- the unmute button ------------------------------------------------------------------

    async def _release(self, *, record_id: int, chat_id: int = -100, notice: int = 7) -> str | None:
        ledger = MuteLedger(self.repo, active_mute_until=self.mute_lookup, clock=lambda: self.now)
        return await ledger.release(record_id, chat_id, notice, self.release)

    async def test_unmute_button_lifts_only_its_own_punishment(self) -> None:
        await self._owner_mute()
        record = MuteLedger(self.repo).find(-100, self.message_id)
        assert record is not None
        for kwargs in ({"chat_id": -999}, {"notice": 70}):
            self.assertIn("不匹配", str(await self._release(record_id=record.id, **kwargs)))
        original = self.muted_until[OTHER_ID]
        self.muted_until[OTHER_ID] = original + timedelta(hours=3)  # an administrator extended it
        self.assertIn("不是这次处罚", str(await self._release(record_id=record.id)))
        self.muted_until[OTHER_ID] = original
        self.mute_lookup.side_effect = RuntimeError("lookup failed")
        self.assertIn("无法确认", str(await self._release(record_id=record.id)))
        self.mute_lookup.side_effect = self._current_mute
        self.release.assert_not_awaited()
        self.release.side_effect = RuntimeError("no rights")
        with self.assertRaises(RuntimeError):
            await self._release(record_id=record.id)
        self.release.side_effect = None
        self.assertIsNone(await self._release(record_id=record.id))
        self.release.assert_awaited_with(-100, OTHER_ID)
        self.assertIn("已经解除过", str(await self._release(record_id=record.id)))

    async def test_expired_or_superseded_button_is_refused(self) -> None:
        await self._owner_mute()
        old = MuteLedger(self.repo).find(-100, self.message_id)
        assert old is not None
        _ = MuteLedger(self.repo, clock=lambda: self.now).claim(
            kind="owner", chat_id=-100, trigger_message_id=700, actor_id=OWNER_ID, target_id=OTHER_ID, minutes=5
        )
        self.assertIn("新的处罚", str(await self._release(record_id=old.id)))
        self.now += timedelta(minutes=6)
        self.assertIn("已经到期", str(await self._release(record_id=old.id)))
        self.release.assert_not_awaited()

    async def test_gateway_restriction_checks(self) -> None:
        gateway = AiogramGateway(Mock(get_chat=AsyncMock(return_value=Mock(
            permissions=Mock(can_send_polls=False, can_send_photos=True)
        ))), self.repo)
        until = datetime.now(timezone.utc) + timedelta(hours=1)
        for member, unrestricted, muted_until in (
            (Mock(status="member", spec=["status"]), True, None),
            # The Bot's own release leaves these administrative flags off.
            (Mock(status="restricted", is_member=True, can_send_messages=True, can_pin_messages=False), True, None),
            (Mock(status="restricted", is_member=True, can_send_polls=False), True, None),  # group default
            (Mock(status="restricted", is_member=True, can_send_photos=False), False, None),
            (Mock(status="restricted", is_member=True, can_send_messages=False, until_date=until), False, until),
            (Mock(status="left", spec=["status"]), False, None),
        ):
            with patch.object(gateway, "_get_chat_member", AsyncMock(return_value=member)):
                self.assertEqual(await gateway.is_member_unrestricted(-100, OTHER_ID), unrestricted)
                self.assertEqual(await gateway.active_mute_until(-100, OTHER_ID), muted_until)

    # --- second review ------------------------------------------------------------------------

    def _ledger(self) -> MuteLedger:
        return MuteLedger(self.repo, active_mute_until=self.mute_lookup, clock=lambda: self.now)

    def _row(self, message_id: int) -> dict[str, object]:
        row = self.repo.query_one("SELECT * FROM mute_actions WHERE trigger_message_id=%s", (message_id,))
        assert row is not None
        return row

    async def _recover(self) -> None:
        self.bot.edit_message_text = getattr(self, "edited", AsyncMock())
        self.edited = self.bot.edit_message_text
        await MuteRecovery(self.bot, self._ledger(), frozenset({-100})).run_once()

    async def test_two_messages_cannot_mute_the_same_member_at_once(self) -> None:
        async def really_unrestricted(chat_id: int, user_id: int) -> bool:
            unrestricted = await self._current_mute(chat_id, user_id) is None
            await asyncio.sleep(0.05)  # both requests would read "unrestricted" here
            return unrestricted

        common = {
            "chat_id": -100, "actor_id": SENDER_ID, "target_id": SENDER_ID, "repository": self.repo,
            "is_authorized_admin": self.is_admin, "restrict_member": self.restrict,
            "is_member_unrestricted": really_unrestricted,
        }
        first = SelfMuteAction(trigger_message_id=801, ledger=self._ledger(), **common)  # type: ignore[arg-type]
        first.minutes = 60
        second = SelfMuteAction(trigger_message_id=802, ledger=self._ledger(), **common)  # type: ignore[arg-type]
        second.minutes = 1
        results = await asyncio.gather(first(), second())
        self.assertEqual(self.restrict.await_count, 1)
        self.assertEqual(sum(text.startswith("未执行") for text in results), 1, results)

    async def test_old_button_and_new_punishment_never_interleave(self) -> None:
        await self._owner_mute()
        old = self._row(self.message_id)
        ledger, order = self._ledger(), []

        async def owner_mute() -> None:
            async with ledger.member_lock(-100, OTHER_ID) as lock:
                record = ledger.claim(
                    kind="owner", chat_id=-100, trigger_message_id=810, actor_id=OWNER_ID,
                    target_id=OTHER_ID, minutes=10,
                )
                assert not isinstance(record, str)
                _ = await ledger.execute(lock, record, self.restrict)
                order.append("mute")

        tasks: list[asyncio.Task[None]] = []

        async def lookup_while_punished(chat_id: int, user_id: int) -> datetime | None:
            until = await self._current_mute(chat_id, user_id)
            if not tasks:
                tasks.append(asyncio.create_task(owner_mute()))
                await asyncio.sleep(0.3)
            return until

        async def lift(_chat_id: int, user_id: int) -> None:
            order.append("release")
            _ = self.muted_until.pop(user_id, None)

        self.mute_lookup.side_effect = lookup_while_punished
        self.release.side_effect = lift
        self.assertIsNone(await self._release(record_id=int(str(old["id"]))))
        await tasks[0]
        self.assertEqual(order, ["release", "mute"])  # the new punishment survives
        self.assertIn(OTHER_ID, self.muted_until)
        self.assertIsNotNone(await self._release(record_id=int(str(old["id"]))))
        self.assertIn(OTHER_ID, self.muted_until)

    async def test_action_that_lost_its_lease_never_reaches_telegram(self) -> None:
        ledger = self._ledger()
        async with ledger.member_lock(-100, OTHER_ID) as stale:
            self.now += timedelta(minutes=4)
            async with self._ledger().member_lock(-100, OTHER_ID):
                record = ledger.claim(
                    kind="owner", chat_id=-100, trigger_message_id=820, actor_id=1, target_id=OTHER_ID, minutes=5
                )
                assert not isinstance(record, str)
                record, error = await ledger.execute(stale, record, self.restrict)
                self.assertEqual(record.status, "failed")
                self.assertIsInstance(error, MemberBusyError)
        self.restrict.assert_not_awaited()

    async def test_failed_status_write_heals_and_the_button_works(self) -> None:
        original, calls = self.repo.write_transaction, 0

        def flaky(lock_key: int) -> object:
            nonlocal calls
            calls += 1
            if calls == 3:  # after the claim and the note that a request is on its way: its outcome
                raise RuntimeError("database down")
            return original(lock_key)

        with patch.object(self.repo, "write_transaction", flaky), self.assertLogs("misakabot.mute_ledger", level="ERROR"):
            _ = await self._owner_mute()
        self.assertEqual(self._row(self.message_id)["status"], "executing")
        self.now += timedelta(minutes=2)
        await self._recover()
        row = self._row(self.message_id)
        self.assertEqual(row["status"], "muted")
        self.edited.assert_awaited_once()  # upgrades the notice and restores the button
        self.assertIsNone(await self._release(record_id=int(str(row["id"]))))
        self.restrict.assert_awaited_once()

    async def test_button_settles_a_failed_status_write_without_waiting(self) -> None:
        with patch.object(MuteLedger, "_store_status", lambda _self, record, status: replace(record, status=status)):
            await self._owner_mute()
        row = self._row(self.message_id)
        self.assertEqual(row["status"], "executing")
        self.assertIsNone(await self._release(record_id=int(str(row["id"]))))
        self.assertEqual(self._row(self.message_id)["status"], "released")

    async def test_unknown_outcome_is_corrected_later_without_muting_again(self) -> None:
        for landed in (True, False):
            with self.subTest(landed=landed):
                async def time_out(chat_id: int, user_id: int, minutes: int, landed: bool = landed) -> None:
                    if landed:
                        await self._apply_mute(chat_id, user_id, minutes)
                    raise TimeoutError

                self.restrict.reset_mock()
                self.restrict.side_effect = time_out
                self.mute_lookup.side_effect = RuntimeError("lookup failed")
                target = 5000 + landed
                msg = await self._owner_mute(target_id=target)
                self.assertIsNone(msg.reply.await_args.kwargs["reply_markup"])
                self.assertEqual(self._row(self.message_id)["status"], "executing")
                self.mute_lookup.side_effect = self._current_mute
                self.now += timedelta(minutes=2)
                self.edited = AsyncMock()
                await self._recover()
                await self._recover()
                self.edited.assert_awaited_once()
                call = self.edited.await_args
                self.assertEqual(call.kwargs["message_id"], 7)
                self.assertEqual(call.kwargs["reply_markup"] is not None, landed)
                self.assertEqual(self._row(self.message_id)["status"], "muted" if landed else "failed")
                self.restrict.assert_awaited_once()
                self.bot.send_message.assert_not_awaited()

    async def test_crash_during_release_is_settled_from_telegram(self) -> None:
        for lifted in (True, False):
            with self.subTest(lifted=lifted):
                target = 7000 + lifted
                await self._owner_mute(target_id=target)
                record_id = int(str(self._row(self.message_id)["id"]))

                async def crash(_chat_id: int, user_id: int, lifted: bool = lifted) -> None:
                    if lifted:
                        del self.muted_until[user_id]
                    raise asyncio.CancelledError  # the process goes away

                self.release.side_effect = crash
                with self.assertRaises(asyncio.CancelledError):
                    _ = await self._release(record_id=record_id)
                self.assertEqual(self._row(self.message_id)["status"], "releasing")
                self.release.side_effect = None
                self.now += timedelta(minutes=2)
                await self._recover()
                self.assertEqual(self._row(self.message_id)["status"], "released" if lifted else "muted")
                answer = await self._release(record_id=record_id)
                self.assertEqual(answer, "这次禁言已经解除过了。" if lifted else None)

    async def test_notice_lost_in_a_crash_is_sent_once_by_recovery(self) -> None:
        self.reply_error = RuntimeError("telegram down")
        with self.assertRaises(RuntimeError):
            await self._owner_mute()
        await self._recover()
        self.bot.send_message.assert_not_awaited()  # the webhook retry gets the first chance
        self.now += timedelta(minutes=4, seconds=50)
        self.muted_until[OTHER_ID] = self.now + timedelta(seconds=10)
        self.now += timedelta(seconds=11)
        _ = await asyncio.gather(self._recover(), self._recover())
        self.bot.send_message.assert_awaited_once()
        sent = self.bot.send_message.await_args
        self.assertIn("禁言 5 分钟", sent.args[1])
        self.assertIsNone(sent.kwargs["reply_markup"])  # expired meanwhile, nothing to lift
        self.restrict.assert_awaited_once()

    async def test_owner_unmute_is_told_once_and_not_repeated_by_recovery(self) -> None:
        self.is_admin.side_effect = lambda _chat_id, user_id: user_id == OWNER_ID
        msg = await self._ask("猫猫 解除禁言", [], sender_id=OWNER_ID, replied_id=OTHER_ID)
        msg.reply.assert_awaited_once()
        self.assertEqual(self._row(self.message_id)["kind"], "unmute")
        self.now += timedelta(minutes=10)
        await self._recover()
        self.bot.send_message.assert_not_awaited()
        again = await self._ask("猫猫 解除禁言", [], sender_id=OWNER_ID, replied_id=OTHER_ID, message_id=self.message_id)
        again.reply.assert_not_awaited()

    def test_requested_minutes(self) -> None:
        for text, expected in (
            ("禁言我1分钟", 1), ("把我禁言半小时", 30), ("禁言我一个半小时", 90), ("禁言我1小时30分钟", 90),
            ("mute me 2h", 120), ("把我禁言 10m", 10), ("一天", 1440), ("禁言我二十五分钟", 25), ("禁言我", None),
            ("禁言我60分钟，不对，1分钟", "unclear"), ("把我禁言，10 分钟", 10), ("把我禁言，一会儿就好", "unclear"),
            ("把我禁言，5 到 10 分钟", "unclear"), ("把我禁言，10", "unclear"),
            ("禁言我 5", "unclear"), ("禁言我几分钟", "unclear"), ("禁言我到8点", "unclear"),
            ("禁言我三十秒", "unclear"), ("禁言我一百零五分钟", 105),
            ("他刚才骂了我3次，禁言他2分钟", 2), ("禁言他0分钟", 0), ("禁言他半分钟", "unclear"),
            ("禁言我到八点", "unclear"), ("禁言我八点三十分", "unclear"), ("禁言我五到十分钟", "unclear"),
            ("禁言我十分钟到二十分钟", "unclear"), ("禁言我二点五小时", 150), ("禁言我零点五小时", 30),
            ("他发广告https://example.org，禁言他1分钟", 1), ("https://example.org/10 禁言他5分钟", 5),
            ("禁言他兩分鐘", 2), ("把我禁言半個鐘", 30), ("禁言我２分钟", 2), ("禁言我兩個小時", 120),
            ("禁言他幾分鐘", "unclear"), ("禁言我三", "unclear"), ("禁言我一晚上", "unclear"), ("他发了几条广告，管管他", None),
            ("他十分过分，管管他", None), ("让他安静一点，禁言他5分钟", 5),
            ("禁言我一百五十分钟", 150), ("禁言我半个钟", 30), ("禁言我两个钟", 120), ("禁言我一两分钟", "unclear"),
            ("禁言我十多分钟", "unclear"), ("禁言我一百五分钟", "unclear"), ("禁言我一个小时三十", "unclear"),
            ("mute me for an hour", "unclear"), ("今天把我禁言一下", None), ("禁言我一小时一下", 60), ("禁言我-5分钟", "unclear"),
            # Clauses with explanations/prices/bandwidth must not cause false rejections or wrong minutes.
            ("把我禁言 10 分钟，明天要考试", 10), ("把我禁言，明天要考试", None),
            ("禁言我，我今天刷了3小时手机", None), ("禁言我 10 分钟，我今天刷了3小时手机", 10),
            ("把我禁言，我刚买了 500M 带宽", None), ("我买了 500M 带宽把我禁言", None),
            ("他发了 50 块钱的广告，把他禁言", None), ("这人刚才秒删了骂人的话，禁言他", None),
            ("他刷屏一整天了，禁言他 30 分钟", 30), ("他发了个 100M 节点广告把他禁言", None),
            ("把我禁言一个半小时半", "unclear"), ("把我禁言，半小时就行", 30),
            ("把我禁言 10 分钟，不是 1 分钟", "unclear"), ("把我禁言 10 分钟，别 1 分钟", "unclear"),
        ):
            with self.subTest(text=text):
                self.assertEqual(requested_minutes(text), expected)

    async def test_model_cannot_change_the_requested_duration(self) -> None:
        await self._ask("禁言我1分钟", [{"minutes": 1440}])
        for call in self.restrict.await_args_list:
            self.assertEqual(call.args[2], 1)
        self.restrict.reset_mock()
        self.intent = "self"
        msg = await self._ask("猫猫，把我禁言60分钟，不对，1分钟", [{}])
        self.assertEqual(msg.reply.await_args.args[0], DURATION_CLARIFICATION)
        self.restrict.assert_not_awaited()

    async def test_overlong_message_authorises_nothing(self) -> None:
        self.intent = "self"
        await self._ask("猫猫，把我禁言吧，" + "好吗" * 300 + "，算了不要禁言我", [{}])
        self.assertTrue(self.offered)
        self.assertNotIn("mute_requester", self.offered)
        self.assertEqual(self.classified, [])

    async def test_owner_who_is_not_an_admin_cannot_mute_themselves(self) -> None:
        await self._ask("禁言我5分钟", [{}], sender_id=OWNER_ID)
        self.assertIn("主人", self.tool_results[0])
        self.restrict.assert_not_awaited()

    # --- third review -------------------------------------------------------------------------

    def _onboarding(self) -> tuple[OnboardingService, list[str]]:
        calls: list[str] = []

        async def restrict(_chat_id: int, user_id: int, minutes: int) -> None:
            calls.append(f"restrict {minutes}")
            await self._apply_mute(_chat_id, user_id, minutes)

        async def hold(_chat_id: int, user_id: int) -> None:
            calls.append("hold")
            self.muted_until[user_id] = FOREVER

        async def release(_chat_id: int, user_id: int) -> None:
            calls.append("release")
            _ = self.muted_until.pop(user_id, None)

        async def restore(_chat_id: int, user_id: int, until: datetime) -> None:
            calls.append("restore")
            self.muted_until[user_id] = until

        async def ban(_chat_id: int, user_id: int, *, duration_hours: int = 0) -> None:
            del user_id, duration_hours
            calls.append("ban")

        gateway = Mock(
            restrict_member=restrict, restrict_until_verified=hold, release_member=release,
            restore_mute=restore, send_verification_review=AsyncMock(return_value=70),
            is_group_member=AsyncMock(return_value=True), send_group_vps_challenge=AsyncMock(return_value=55),
            replace_group_verification_message=AsyncMock(), delete_message=AsyncMock(),
            active_mute_until=self.mute_lookup, ban_member=ban,
        )
        return OnboardingService(self.repo, gateway), calls

    def _join_now(self, user_id: int = SENDER_ID) -> DirectJoinInput:
        return DirectJoinInput(chat_id=-100, user_id=user_id, joined_at=datetime.now(timezone.utc))

    async def test_verification_that_starts_during_a_slow_check_wins(self) -> None:
        onboarding, calls = self._onboarding()
        tasks: list[asyncio.Task[object]] = []

        async def slow_check(_chat_id: int, _user_id: int) -> bool:
            tasks.append(asyncio.create_task(onboarding.start_direct_join(self._join_now())))
            await asyncio.sleep(0.3)
            return True  # what Telegram said before the member joined again

        self.unrestricted.side_effect = slow_check
        await self._ask("禁言我1分钟", [{}])
        await tasks[0]
        self.assertIn("入群验证", self.tool_results[0])
        self.restrict.assert_not_awaited()
        self.assertEqual(calls, ["hold"])

    async def test_verification_waits_for_a_running_mute_and_has_the_last_word(self) -> None:
        onboarding, calls = self._onboarding()
        tasks: list[asyncio.Task[object]] = []

        async def slow_mute(chat_id: int, user_id: int, minutes: int) -> None:
            tasks.append(asyncio.create_task(onboarding.start_direct_join(self._join_now())))
            await asyncio.sleep(0.3)
            calls.append(f"chat {minutes}")
            await self._apply_mute(chat_id, user_id, minutes)

        self.restrict.side_effect = slow_mute
        await self._ask("禁言我1分钟", [{}])
        await tasks[0]
        self.assertEqual(calls, ["chat 1", "hold"])

    def _challenge(self, token: str, *, message_id: int) -> str:
        now = datetime.now(timezone.utc)
        token_hash = OnboardingService._token_hash(token)
        expires = (now + timedelta(minutes=5)).isoformat()
        self.assertTrue(self.repo.create_group_challenge(
            chat_id=-100, user_id=OTHER_ID, username=None, token_hash=token_hash, answer_index=0,
            expires_at=expires, now=now.isoformat(), verification_flow="direct_join",
        ))
        self.assertTrue(self.repo.set_group_challenge_message_id(
            -100, OTHER_ID, message_id, now.isoformat(), expires, token_hash=token_hash
        ))
        return f"{OnboardingService.GROUP_CHALLENGE_PREFIX}{token}:0"

    async def test_passed_verification_keeps_a_newer_punishment(self) -> None:
        for by_admin in (False, True):
            with self.subTest(by_admin=by_admin):
                onboarding, calls = self._onboarding()
                token = f"token{by_admin}"
                callback = self._challenge(token, message_id=60 + by_admin)
                ledger = self._ledger()
                async with ledger.member_lock(-100, OTHER_ID) as lock:
                    passing = asyncio.create_task(
                        onboarding.resolve_group_challenge_by_admin(token, True, chat_id=-100) if by_admin
                        else onboarding.verify_group_challenge(callback, OTHER_ID)
                    )
                    await asyncio.sleep(0.2)  # decided, now waiting for the member
                    self.now = datetime.now(timezone.utc)
                    record = ledger.claim(
                        kind="owner", chat_id=-100, trigger_message_id=900 + by_admin, actor_id=OWNER_ID,
                        target_id=OTHER_ID, minutes=10,
                    )
                    assert not isinstance(record, str)
                    record, _ = await ledger.execute(lock, record, self.restrict)
                    self.assertEqual(record.status, "muted")
                outcome = await passing
                self.assertTrue(outcome.accepted)
                self.assertEqual(calls, [])
                self.assertIn(OTHER_ID, self.muted_until)
                snapshot = self.repo.group_challenge_snapshot(-100, OTHER_ID)
                assert snapshot is not None
                self.assertIsNone(snapshot.token_hash)  # settled, not left half open
                # The next round starts from a member who left and joined again.
                _ = self.repo.execute_write("DELETE FROM member_onboarding WHERE user_id=%s", (OTHER_ID,))

    async def test_old_verification_session_cannot_lift_a_new_one(self) -> None:
        onboarding, calls = self._onboarding()
        callback = self._challenge("old", message_id=60)
        async with self._ledger().member_lock(-100, OTHER_ID):
            passing = asyncio.create_task(onboarding.verify_group_challenge(callback, OTHER_ID))
            await asyncio.sleep(0.2)
            _ = self._challenge("new", message_id=61)
        self._held()
        outcome = await passing
        self.assertFalse(outcome.accepted)
        self.assertEqual(calls, [])
        snapshot = self.repo.group_challenge_snapshot(-100, OTHER_ID)
        assert snapshot is not None
        self.assertIs(snapshot.state, OnboardingState.SECONDARY_VERIFICATION_PENDING)
        self.assertEqual(snapshot.token_hash, OnboardingService._token_hash("new"))
        # Without interference the pass still releases the member.
        self.assertTrue((await onboarding.verify_group_challenge(
            f"{OnboardingService.GROUP_CHALLENGE_PREFIX}new:0", OTHER_ID
        )).accepted)
        self.assertEqual(calls, ["release"])

    async def _owner_unmute(self, trigger: int) -> str:
        ledger = self._ledger()
        async with ledger.member_lock(-100, OTHER_ID) as lock:
            record = ledger.claim(
                kind="unmute", chat_id=-100, trigger_message_id=trigger, actor_id=OWNER_ID,
                target_id=OTHER_ID, minutes=0,
            )
            assert not isinstance(record, str)
            record, _ = await ledger.execute_unmute(lock, record, self.release)
        return record.status

    async def test_owner_unmute_disables_every_earlier_button(self) -> None:
        async def lift(_chat_id: int, user_id: int) -> None:
            del self.muted_until[user_id]

        self.release.side_effect = lift
        for stored in (True, False):
            with self.subTest(stored=stored):
                await self._owner_mute()
                old = self._row(self.message_id)
                until = self.muted_until[OTHER_ID]
                store = MuteLedger._store_status if stored else (
                    lambda _self, record, status: replace(record, status=status)  # the write is lost
                )
                with patch.object(MuteLedger, "_store_status", store):
                    self.assertEqual(await self._owner_unmute(400 + stored), "released")
                if stored:
                    self.assertEqual(self._row(self.message_id)["status"], "released")
                # An administrator mutes again in Telegram, ending almost at the same moment.
                self.muted_until[OTHER_ID] = until + timedelta(seconds=3)
                self.release.reset_mock()
                self.assertIsNotNone(await self._release(record_id=int(str(old["id"]))))
                self.now += timedelta(minutes=2)
                await self._recover()
                self.assertIsNotNone(await self._release(record_id=int(str(old["id"]))))
                self.release.assert_not_awaited()
                self.assertIn(OTHER_ID, self.muted_until)
                self.assertEqual(self._row(400 + stored)["status"], "released" if stored else "unknown")
                self.now += timedelta(hours=1)

    async def test_unmute_confirmed_only_by_recovery_also_ends_the_old_record(self) -> None:
        await self._owner_mute()

        async def lift_then_time_out(_chat_id: int, user_id: int) -> None:
            del self.muted_until[user_id]
            self.mute_lookup.side_effect = RuntimeError("lookup failed")
            raise TimeoutError

        self.release.side_effect = lift_then_time_out
        self.assertEqual(await self._owner_unmute(410), "executing")
        self.mute_lookup.side_effect = self._current_mute
        self.now += timedelta(seconds=20)
        await self._recover()
        self.assertEqual(self._row(410)["status"], "released")
        self.assertEqual(self._row(self.message_id)["status"], "released")

    async def test_one_minute_mute_is_settled_while_it_runs(self) -> None:
        for landed in (True, False):
            with self.subTest(landed=landed):
                async def time_out(chat_id: int, user_id: int, minutes: int, landed: bool = landed) -> None:
                    if landed:
                        await self._apply_mute(chat_id, user_id, minutes)
                    raise TimeoutError

                self.restrict.reset_mock()
                self.restrict.side_effect = time_out
                self.mute_lookup.side_effect = RuntimeError("lookup failed")
                await self._owner_mute(minutes=1, target_id=8000 + landed)
                self.mute_lookup.side_effect = self._current_mute
                self.edited = AsyncMock()
                for _ in range(4):  # the worker looks every 30 seconds
                    self.now += timedelta(seconds=29)
                    await self._recover()
                self.assertEqual(self._row(self.message_id)["status"], "muted" if landed else "unknown")
                self.edited.assert_awaited_once()
                call = self.edited.await_args
                self.assertEqual(call.kwargs["reply_markup"] is not None, landed)
                self.assertEqual("点下方按钮" in call.args[0], landed)
                self.restrict.assert_awaited_once()
                self.assertEqual(self._ledger().unresolved(frozenset({-100})), [])

    async def test_rejected_request_is_final_and_unknown_states_are_not_success(self) -> None:
        rejected = TelegramBadRequest(SendMessage(chat_id=-100, text="x"), "Bad Request: not enough rights")
        self.mute_lookup.side_effect = RuntimeError("lookup failed")
        self.restrict.side_effect = rejected
        await self._owner_mute()
        self.assertEqual(self._row(self.message_id)["status"], "failed")
        self.release.side_effect = rejected
        self.assertEqual(await self._owner_unmute(420), "failed")
        self.release.side_effect = TimeoutError
        self.assertEqual(await self._owner_unmute(421), "executing")
        self.now += timedelta(minutes=11)  # nobody could ever tell
        await self._recover()
        self.assertEqual(self._row(421)["status"], "unknown")
        gateway = AiogramGateway(Mock(), self.repo)
        until = datetime.now(timezone.utc) + timedelta(hours=1)
        left = Mock(status="restricted", is_member=False, can_send_messages=False, until_date=until)
        with patch.object(gateway, "_get_chat_member", AsyncMock(return_value=left)):
            self.assertEqual(await gateway.active_mute_until(-100, OTHER_ID), until)  # leaving lifts nothing
        with patch.object(gateway, "_get_chat_member", AsyncMock(return_value=Mock(status="kicked"))):
            with self.assertRaises(LookupError):
                _ = await gateway.active_mute_until(-100, OTHER_ID)

    async def test_expired_notice_never_points_to_a_missing_button(self) -> None:
        self.reply_error = RuntimeError("telegram down")
        with self.assertRaises(RuntimeError):
            await self._owner_mute(minutes=1)
        self.now += timedelta(minutes=6)
        await self._recover()
        sent = self.bot.send_message.await_args
        self.assertIsNone(sent.kwargs["reply_markup"])
        self.assertNotIn("按钮", sent.args[1])

    async def test_long_or_loosely_worded_requests_never_mute(self) -> None:
        self.intent = "self"
        await self._ask("禁言我1分钟" + "！" * 510, [{}])
        self.assertNotIn("mute_requester", self.offered)
        self.restrict.assert_not_awaited()
        msg = await self._ask("禁言我一两分钟", [{}])
        self.assertEqual(msg.reply.await_args.args[0], DURATION_CLARIFICATION)
        await self._ask("禁言我八分钟", [{}])
        self.restrict.assert_awaited_once_with(-100, SENDER_ID, 8)
        await self._ask("禁言我兩分鐘", [{}], sender_id=43)
        self.restrict.assert_awaited_with(-100, 43, 2)

    async def test_recovery_leaves_groups_alone_that_are_not_served(self) -> None:
        self.reply_error = RuntimeError("telegram down")
        with self.assertRaises(RuntimeError):
            await self._owner_mute()
        _ = self._ledger().claim(
            kind="owner", chat_id=-100, trigger_message_id=430, actor_id=1, target_id=5, minutes=5
        )
        self.now += timedelta(minutes=6)
        await MuteRecovery(self.bot, self._ledger(), frozenset({-200})).run_once()
        await MuteRecovery(self.bot, self._ledger(), frozenset()).run_once()
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(self._row(430)["status"], "executing")
        await self._recover()
        self.assertEqual(self.bot.send_message.await_count, 2)

    # --- fourth review ------------------------------------------------------------------------

    def _held(self) -> None:
        """The member currently sits in the one-year restriction that older releases set."""
        self.muted_until[OTHER_ID] = datetime.now(timezone.utc) + timedelta(days=365)

    async def _finish_decisions(self, onboarding: OnboardingService) -> int:
        onboarding.UNFINISHED_DECISION_SECONDS = 0
        return await onboarding.resume_unfinished_group_decisions(frozenset({-100}))

    async def _interrupted(self, onboarding: OnboardingService, token: str, decision: str) -> None:
        """Decide a challenge and lose the process while it waits for the member."""
        async with self._ledger().member_lock(-100, OTHER_ID):
            task = asyncio.create_task(
                onboarding.verify_group_challenge(f"{OnboardingService.GROUP_CHALLENGE_PREFIX}{token}:0", OTHER_ID)
                if decision == "answer"
                else onboarding.resolve_group_challenge_by_admin(token, True, chat_id=-100)
            )
            await asyncio.sleep(0.2)
            _ = task.cancel()
            _ = await asyncio.gather(task, return_exceptions=True)

    def _token_hash(self) -> str | None:
        snapshot = self.repo.group_challenge_snapshot(-100, OTHER_ID)
        assert snapshot is not None
        return snapshot.token_hash

    async def test_interrupted_pass_is_finished_after_a_restart(self) -> None:
        for decision in ("answer", "admin"):
            for again in ("background", "button"):
                with self.subTest(decision=decision, again=again):
                    onboarding, calls = self._onboarding()
                    token = f"{decision}{again}"
                    callback = self._challenge(token, message_id=60)
                    self._held()
                    await self._interrupted(onboarding, token, decision)
                    self.assertEqual(calls, [])
                    onboarding, calls = self._onboarding()  # restarted
                    if again == "button":
                        self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                    else:
                        self.assertEqual(
                            await onboarding.resume_unfinished_group_decisions(frozenset({-100})), 0
                        )  # too fresh: its handler may still be running
                        self.assertEqual(await self._finish_decisions(onboarding), 1)
                    self.assertEqual(calls, ["release"])
                    self.assertNotIn(OTHER_ID, self.muted_until)
                    self.assertIsNone(self._token_hash())
                    self.assertEqual(await self._finish_decisions(onboarding), 0)
                    _ = self.repo.execute_write("DELETE FROM member_onboarding WHERE user_id=%s", (OTHER_ID,))

    async def test_release_that_worked_before_the_crash_never_lifts_a_later_mute(self) -> None:
        for later in (None, timedelta(hours=1), timedelta(days=4000)):  # nothing, a mute, a permanent one
            with self.subTest(later=later):
                onboarding, calls = self._onboarding()
                callback = self._challenge("t", message_id=60)
                self._held()
                with patch.object(self.repo, "finalize_group_challenge", side_effect=asyncio.CancelledError):
                    with self.assertRaises(asyncio.CancelledError):
                        _ = await onboarding.verify_group_challenge(callback, OTHER_ID)
                self.assertEqual(calls, ["release"])
                if later is not None:  # by an administrator in Telegram, unknown to the ledger
                    self.muted_until[OTHER_ID] = self.now + later
                    if later.days > 366:
                        onboarding.gateway.active_mute_until = AsyncMock(
                            return_value=datetime.fromtimestamp(0, timezone.utc)
                        )
                self.assertEqual(await self._finish_decisions(onboarding), 1)
                self.assertEqual(calls, ["release"])
                self.assertIsNone(self._token_hash())
                _ = self.repo.execute_write("DELETE FROM member_onboarding WHERE user_id=%s", (OTHER_ID,))

    async def test_interrupted_removal_is_finished_but_not_against_an_administrator(self) -> None:
        for held in (True, False):
            with self.subTest(held=held):
                onboarding, calls = self._onboarding()
                _ = self._challenge("t", message_id=60)
                self._held()
                with patch.object(onboarding.gateway, "ban_member", side_effect=asyncio.CancelledError):
                    with self.assertRaises(asyncio.CancelledError):
                        _ = await onboarding.resolve_group_challenge_by_admin("t", False, chat_id=-100)
                if not held:
                    del self.muted_until[OTHER_ID]  # let in by hand meanwhile
                self.assertEqual(await self._finish_decisions(onboarding), 0)  # the request may still arrive
                self.now = datetime.now(timezone.utc) + timedelta(seconds=61)
                onboarding._members._clock = lambda: self.now
                self.assertEqual(await self._finish_decisions(onboarding), 1)
                self.assertEqual(calls, ["ban"] if held else [])
                replaced_text = onboarding.gateway.replace_group_verification_message.await_args.args[4]
                self.assertEqual(
                    replaced_text,
                    onboarding.group_challenge_failure_text if held else OnboardingService.GROUP_CHALLENGE_FAILURE_SKIPPED_TEXT,
                )
                self.assertEqual(await self._finish_decisions(onboarding), 0)
                _ = self.repo.execute_write("DELETE FROM member_onboarding WHERE user_id=%s", (OTHER_ID,))

    async def test_unconfirmed_punishment_during_a_pass_is_respected_on_every_retry(self) -> None:
        for landed in (True, False):
            for again in ("background", "answer", "admin"):
                with self.subTest(landed=landed, again=again):
                    self.now = datetime.now(timezone.utc)
                    onboarding, calls = self._onboarding()
                    callback = self._challenge("t", message_id=60)
                    self._held()
                    ledger = self._ledger()
                    self.message_id += 1

                    async def time_out(chat_id: int, user_id: int, minutes: int, landed: bool = landed) -> None:
                        if landed:
                            await self._apply_mute(chat_id, user_id, minutes)
                        raise TimeoutError

                    self.mute_lookup.side_effect = RuntimeError("lookup failed")
                    async with ledger.member_lock(-100, OTHER_ID) as lock:
                        passing = asyncio.create_task(onboarding.verify_group_challenge(callback, OTHER_ID))
                        await asyncio.sleep(0.2)
                        self.now = datetime.now(timezone.utc)
                        record = ledger.claim(
                            kind="owner", chat_id=-100, trigger_message_id=self.message_id, actor_id=OWNER_ID,
                            target_id=OTHER_ID, minutes=10,
                        )
                        assert not isinstance(record, str)
                        record, _ = await ledger.execute(lock, record, time_out)
                        self.assertEqual(record.status, "executing")
                    first = await passing
                    self.assertTrue(first.accepted)  # passed for good, no second question
                    self.assertEqual(await self._finish_decisions(onboarding), 0)
                    self.assertEqual(calls, [])
                    self.mute_lookup.side_effect = self._current_mute
                    self.now += timedelta(seconds=61)
                    onboarding._members._clock = lambda: self.now
                    await self._recover()
                    if again == "background":
                        self.assertEqual(await self._finish_decisions(onboarding), 1)
                    elif again == "answer":
                        self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                    else:
                        self.assertTrue(
                            (await onboarding.resolve_group_challenge_by_admin("t", True, chat_id=-100)).accepted
                        )
                    self.assertEqual(calls, [] if landed else ["release"])
                    self.assertEqual(OTHER_ID in self.muted_until, landed)
                    self.assertIsNone(self._token_hash())
                    _ = self.repo.execute_write("DELETE FROM member_onboarding WHERE user_id=%s", (OTHER_ID,))
                    self.muted_until.clear()

    async def test_failed_release_remembers_when_it_was_first_passed(self) -> None:
        onboarding, calls = self._onboarding()
        callback = self._challenge("t", message_id=60)
        self._held()
        with patch.object(onboarding.gateway, "release_member", side_effect=RuntimeError("telegram down")):
            self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
        self.now = datetime.now(timezone.utc)
        _ = self._ledger().claim(  # given in between, and confirmed only now
            kind="owner", chat_id=-100, trigger_message_id=700, actor_id=OWNER_ID, target_id=OTHER_ID, minutes=10,
        )
        _ = self.repo.execute_write("UPDATE mute_actions SET status='muted'", ())
        self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
        self.assertEqual(calls, [])

    async def test_retried_message_does_not_call_a_late_mute_failed(self) -> None:
        for outcome in ("late", "rejected", "expired"):
            with self.subTest(outcome=outcome):
                self.muted_until.clear()
                self.restrict.reset_mock()
                self.restrict.side_effect = (
                    TelegramBadRequest(SendMessage(chat_id=-100, text="x"), "Bad Request: not enough rights")
                    if outcome == "rejected" else TimeoutError
                )
                self.reply_error = RuntimeError("telegram down")
                with self.assertRaises(RuntimeError):
                    _ = await self._ask("禁言我5分钟", [{}])
                self.reply_error = None
                self.now += timedelta(seconds=2)
                retried = await self._ask("禁言我5分钟", [{}], message_id=self.message_id)
                row = self._row(self.message_id)
                if outcome == "rejected":
                    self.assertEqual(row["status"], "failed")
                    continue
                self.assertEqual(row["status"], "executing")
                self.assertIn("暂时无法确认", retried.reply.await_args.args[0])
                if outcome == "late":
                    self.muted_until[SENDER_ID] = self.now + timedelta(minutes=5, seconds=-2)
                self.now += timedelta(seconds=30) if outcome == "late" else timedelta(minutes=5)
                await self._recover()
                self.assertEqual(self._row(self.message_id)["status"], "muted" if outcome == "late" else "unknown")
                self.restrict.assert_awaited_once()

    async def _checkin(self, *, message_id: int, user_id: int = OTHER_ID) -> None:
        service = GroupReplyService(
            bot=Mock(set_message_reaction=AsyncMock()), repository=self.repo, client=None, bot_user_id=BOT_ID,
            bot_username="TestBot", knowledge_group_ids=frozenset(), restrict_member=self.restrict,
            is_member_unrestricted=self.unrestricted, active_mute_until=self.mute_lookup, checkin_enabled=True,
        )
        service.mute_ledger._clock = lambda: self.now
        service.checkin_service._pick_mute_minutes = lambda: 2
        message = Mock(message_id=message_id, text="签到", caption=None, sender_chat=None, reply=AsyncMock())
        message.chat.id = -100
        message.from_user = Mock(id=user_id, full_name="B", username=None, is_bot=False)
        await service.handle(message)

    async def test_checkin_that_never_muted_leaves_the_older_button_working(self) -> None:
        await self._owner_mute(minutes=10)
        record = int(str(self._row(self.message_id)["id"]))
        self.now += timedelta(seconds=4)
        self.unrestricted.side_effect = TimeoutError
        await self._checkin(message_id=800)
        self.unrestricted.side_effect = None
        self.assertEqual(self._row(800)["status"], "failed")
        self.restrict.assert_awaited_once()  # only the owner mute
        await self._checkin(message_id=800)  # and still once per message
        self.restrict.assert_awaited_once()

        async def lift(_chat_id: int, user_id: int) -> None:
            del self.muted_until[user_id]

        self.release.side_effect = lift
        self.assertIsNone(await self._release(record_id=record))

    async def test_checkin_after_a_slow_check_records_the_real_expiry(self) -> None:
        async def slow(_chat_id: int, _user_id: int) -> bool:
            self.now += timedelta(seconds=40)
            return True

        self.unrestricted.side_effect = slow
        await self._checkin(message_id=801)
        stored = datetime.fromisoformat(str(self._row(801)["muted_until"]))
        self.assertLessEqual(abs(stored - self.muted_until[OTHER_ID]), timedelta(seconds=1))

    # --- fifth review -------------------------------------------------------------------------

    def _forget_member(self) -> None:
        for table in (
            "member_onboarding", "member_pending_writes", "member_joins", "member_departures", "join_request_events",
        ):
            _ = self.repo.execute_write(f"DELETE FROM {table} WHERE user_id=%s", (OTHER_ID,))
        self.muted_until.clear()

    async def _pass(self, onboarding: OnboardingService, token: str, by: str) -> str:
        if by == "answer":
            outcome = await onboarding.verify_group_challenge(
                f"{OnboardingService.GROUP_CHALLENGE_PREFIX}{token}:0", OTHER_ID
            )
        else:
            outcome = await onboarding.resolve_group_challenge_by_admin(token, True, chat_id=-100)
        self.assertTrue(outcome.accepted)
        return outcome.reason

    async def test_failed_release_never_turns_a_pass_into_a_ban(self) -> None:
        for by in ("answer", "admin"):
            for failure in ("landed", "lost", "landed unseen", "rejected"):
                with self.subTest(by=by, failure=failure):
                    self.now = datetime.now(timezone.utc)
                    onboarding, calls = self._onboarding()
                    _ = self._challenge("t", message_id=60)
                    self._held()

                    async def fail(_chat_id: int, _user_id: int, failure: str = failure) -> None:
                        calls.append("failed")
                        if failure == "rejected":
                            raise TelegramBadRequest(SendMessage(chat_id=-100, text="x"), "not enough rights")
                        if failure != "lost":
                            self.muted_until.clear()
                        if failure == "landed unseen":
                            self.mute_lookup.side_effect = RuntimeError("lookup failed")
                        raise TimeoutError

                    with patch.object(onboarding.gateway, "release_member", side_effect=fail):
                        reason = await self._pass(onboarding, "t", by)
                    self.assertEqual("解除禁言。" in reason, failure == "landed")
                    self.mute_lookup.side_effect = self._current_mute
                    _ = await onboarding.expire_pending_verifications(self.now + timedelta(days=1))
                    self.assertEqual(calls, ["failed"])  # not banned, whatever the deadline was
                    if failure == "lost":  # it may still arrive, so it is not repeated at once
                        self.assertEqual(await self._finish_decisions(onboarding), 0)
                        self.assertEqual(calls, ["failed"])
                        self.now += timedelta(seconds=61)
                        onboarding._members._clock = lambda: self.now
                    _ = await self._finish_decisions(onboarding)
                    self.assertEqual(calls, ["failed", "release"] if failure in {"lost", "rejected"} else ["failed"])
                    self.assertNotIn(OTHER_ID, self.muted_until)
                    self.assertIsNone(self._token_hash())
                    self._forget_member()

    async def test_only_the_verification_restriction_is_lifted(self) -> None:
        year = timedelta(days=365)
        for name, change in (
            ("ours", timedelta(seconds=-1)), ("shorter", timedelta(hours=1) - year),
            ("almost as long", timedelta(hours=-18)), ("a minute off", timedelta(minutes=-1)),
            ("longer", timedelta(days=1)), ("gone", None),
        ):
            for interrupted, dated in ((False, False), (True, False), (False, True), (True, True)):
                with self.subTest(name=name, interrupted=interrupted, dated=dated):
                    self.now = datetime.now(timezone.utc)
                    onboarding, calls = self._onboarding()
                    _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                    if dated:  # as set by an older release
                        self._held()
                        _ = self.repo.execute_write(
                            "UPDATE member_onboarding SET verification_held_until=%s, verification_held_at=NULL",
                            ((self.now + year).replace(microsecond=0).isoformat(),),
                        )
                    row = self.repo.query_one("SELECT * FROM member_onboarding WHERE user_id=%s", (OTHER_ID,))
                    assert row is not None
                    choices = onboarding.gateway.send_group_vps_challenge.await_args.args[4]
                    callback = choices[int(str(row["verification_answer_index"]))][1]
                    calls.clear()
                    finished = OnboardingService.GROUP_CHALLENGE_WELCOME_TEXT
                    if interrupted:  # released, then the process died before storing it
                        with patch.object(self.repo, "finalize_group_challenge", side_effect=asyncio.CancelledError):
                            with self.assertRaises(asyncio.CancelledError):
                                _ = await onboarding.verify_group_challenge(callback, OTHER_ID)
                        self.assertEqual(calls, ["release"])
                        calls.clear()
                    if change is None:
                        self.muted_until.clear()
                    elif name == "ours" and not dated:
                        self.muted_until[OTHER_ID] = FOREVER
                    else:
                        self.muted_until[OTHER_ID] = (self.now + year + change).replace(microsecond=0)
                    if interrupted:
                        self.assertEqual(await self._finish_decisions(onboarding), 1)
                    else:
                        self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                    self.assertEqual(calls, ["release"] if name == "ours" else [])
                    self.assertEqual(OTHER_ID in self.muted_until, name not in {"ours", "gone"})
                    if name not in {"ours", "gone"}:
                        finished = OnboardingService.GROUP_CHALLENGE_KEPT_TEXT
                    self.assertEqual(
                        onboarding.gateway.replace_group_verification_message.await_args.args[4], finished
                    )
                    self.assertIsNone(self._token_hash())
                    self._forget_member()

    async def test_first_pass_waits_while_the_restriction_cannot_be_read(self) -> None:
        onboarding, calls = self._onboarding()
        _ = self._challenge("t", message_id=60)
        self._held()
        self.mute_lookup.side_effect = RuntimeError("lookup failed")
        self.assertIn("自动重试", await self._pass(onboarding, "t", "answer"))
        self.assertEqual(calls, [])
        self.mute_lookup.side_effect = self._current_mute
        self.assertEqual(await self._finish_decisions(onboarding), 1)
        self.assertEqual(calls, ["release"])

    async def test_waiting_decisions_of_others_never_block_recovery(self) -> None:
        for others in ("paused group", "always failing"):
            with self.subTest(others=others):
                onboarding, calls = self._onboarding()
                _ = self._challenge("t", message_id=60)
                self._held()
                await self._interrupted(onboarding, "t", "answer")
                older = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
                self.repo.execute_all_or_nothing([(
                    """
                    INSERT INTO member_onboarding(
                        chat_id, user_id, state, verification_token_hash, verification_decided_at, updated_at,
                        user_chat_id, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, 1, %s)
                    """,
                    (
                        -999 if others == "paused group" else -100, 50_000 + index,
                        OnboardingState.PENDING_FIRST_MESSAGE.value, f"old{index}", older, older, older,
                    ),
                ) for index in range(100)])

                async def lookup(chat_id: int, user_id: int) -> datetime | None:
                    if user_id >= 50_000:
                        raise RuntimeError("lookup failed")
                    return await self._current_mute(chat_id, user_id)

                self.mute_lookup.side_effect = lookup
                self.mute_lookup.reset_mock()
                logging.disable(logging.ERROR)
                self.addCleanup(logging.disable, logging.NOTSET)
                for _ in range(3):
                    _ = await self._finish_decisions(onboarding)
                logging.disable(logging.NOTSET)
                self.assertEqual(calls, ["release"])
                failing = [call for call in self.mute_lookup.await_args_list if call.args[1] >= 50_000]
                self.assertEqual(len(failing), 0 if others == "paused group" else 100)  # each only once so far
                _ = self.repo.execute_write("DELETE FROM member_onboarding WHERE user_id>=%s", (50_000,))
                self._forget_member()

    async def test_nothing_overtakes_a_mute_that_may_still_arrive(self) -> None:
        async def self_mute() -> None:
            await self._ask("禁言我10分钟", [{}], sender_id=OTHER_ID)

        async def checkin() -> None:
            self.message_id += 1
            await self._checkin(message_id=self.message_id)

        async def owner_mute() -> None:
            ledger = self._ledger()
            async with ledger.member_lock(-100, OTHER_ID) as lock:
                self.message_id += 1
                record = ledger.claim(
                    kind="owner", chat_id=-100, trigger_message_id=self.message_id, actor_id=OWNER_ID,
                    target_id=OTHER_ID, minutes=10,
                )
                assert not isinstance(record, str)
                _ = await ledger.execute(lock, record, self.restrict)

        async def owner_unmute() -> None:
            self.message_id += 1
            _ = await self._owner_unmute(self.message_id)

        async def free(_chat_id: int, user_id: int) -> bool:
            return user_id not in self.muted_until

        self.unrestricted.side_effect = free
        for follow_up in (self_mute, checkin, owner_mute, owner_unmute):
            for late in (True, False):
                with self.subTest(follow_up=follow_up.__name__, late=late):
                    self.now += timedelta(hours=2)
                    self.muted_until.clear()
                    self.message_id += 1
                    first = self.message_id
                    self.restrict.side_effect = TimeoutError
                    _ = await self._ask("禁言我5分钟", [{}], sender_id=OTHER_ID, message_id=first)
                    self.restrict.side_effect = self._apply_mute
                    self.restrict.reset_mock()
                    self.release.reset_mock()
                    self.now += timedelta(seconds=1)
                    with contextlib.suppress(MemberBusyError):
                        await follow_up()
                    self.restrict.assert_not_awaited()
                    self.release.assert_not_awaited()
                    if late:
                        self.muted_until[OTHER_ID] = self.now + timedelta(minutes=5)
                        await self._recover_soon()
                        self.assertEqual(self._row(first)["status"], "muted")
                        continue
                    self.now += timedelta(seconds=60)
                    await follow_up()
                    self.assertEqual(self.restrict.await_count + self.release.await_count, 1)

    async def _recover_soon(self) -> None:
        self.now += timedelta(seconds=16)
        await self._recover()

    async def test_unconfirmed_release_is_neither_repeated_nor_overtaken(self) -> None:
        for landed in (False, True):
            with self.subTest(landed=landed):
                self.now += timedelta(hours=2)
                await self._owner_mute(minutes=10)
                record = int(str(self._row(self.message_id)["id"]))
                self.now += timedelta(minutes=2)
                self.release.reset_mock()
                self.release.side_effect = TimeoutError
                with self.assertRaises(TimeoutError):
                    _ = await self._release(record_id=record)
                self.now += timedelta(seconds=1)
                self.assertIsNotNone(await self._release(record_id=record))
                await self._recover()
                with self.assertRaises(MemberBusyError):
                    _ = await self._owner_unmute(self.message_id + 500)
                self.release.assert_awaited_once()
                if landed:
                    self.muted_until.clear()
                    self.assertIn("已经解除", str(await self._release(record_id=record)))
                    self.release.assert_awaited_once()
                    continue
                self.now += timedelta(seconds=60)

                async def lift(_chat_id: int, user_id: int) -> None:
                    del self.muted_until[user_id]

                self.release.side_effect = lift
                self.assertIsNone(await self._release(record_id=record))
                self.assertEqual(self.release.await_count, 2)

    async def test_unconfirmed_verification_release_holds_back_a_new_mute(self) -> None:
        onboarding, _ = self._onboarding()
        _ = self._challenge("t", message_id=60)
        self._held()
        with patch.object(onboarding.gateway, "release_member", side_effect=TimeoutError):
            _ = await self._pass(onboarding, "t", "answer")
        ledger = self._ledger()
        with self.assertRaises(MemberBusyError):
            async with ledger.member_lock(-100, OTHER_ID):
                self.fail("a mute could now be lifted by the release that is still on its way")
        self.muted_until.clear()  # it arrived
        async with ledger.member_lock(-100, OTHER_ID):
            pass


    # --- sixth review -------------------------------------------------------------------------

    def _reject(self, onboarding: OnboardingService, callback: str, decision: str) -> Any:
        """Reject for good: an administrator says no, or the third answer is wrong."""
        if decision == "admin":
            return onboarding.resolve_group_challenge_by_admin("t", False, chat_id=-100)
        _ = self.repo.execute_write("UPDATE member_onboarding SET verification_attempts=2", ())
        return onboarding.verify_group_challenge(callback[:-1] + "1", OTHER_ID)

    def _removal(self, onboarding: OnboardingService, *, landed: bool, error: Exception | None) -> AsyncMock:
        """A Telegram that bans if ``landed`` and answers with ``error``."""
        async def ban(_chat_id: int, user_id: int, *, duration_hours: int = 0) -> None:
            del duration_hours
            if landed:
                self.banned.add(user_id)
            if error is not None:
                raise error

        async def look_up(chat_id: int, user_id: int) -> datetime | None:
            if user_id in self.banned:
                raise LookupError("the member is banned")
            return await self._current_mute(chat_id, user_id)

        self.banned: set[int] = set()
        self.mute_lookup.side_effect = look_up
        mock = AsyncMock(side_effect=ban)
        onboarding.gateway.ban_member = mock
        onboarding._members._clock = lambda: self.now
        return mock

    def _state(self) -> str:
        state = self.repo.onboarding_state(-100, OTHER_ID)
        assert state is not None
        return state.value

    def _forget(self) -> None:
        for table in (
            "member_onboarding", "member_pending_writes", "member_joins", "member_departures", "join_request_events",
        ):
            _ = self.repo.execute_write(f"DELETE FROM {table}", ())  # type: ignore[arg-type]
        _ = self.repo.execute_write("DELETE FROM join_guard_state", ())
        _ = self.repo.unblock_user(OTHER_ID)
        self.muted_until.clear()

    async def test_rejection_survives_every_way_a_removal_can_fail(self) -> None:
        for decision in ("admin", "answer"):
            for case in ("landed", "lost", "landed, lookup down", "refused"):
                with self.subTest(decision=decision, case=case):
                    self._forget()
                    onboarding, _ = self._onboarding()
                    callback = self._challenge("t", message_id=60)
                    self._held()
                    ban = self._removal(
                        onboarding, landed=case.startswith("landed"),
                        error=RuntimeError("not enough rights") if case == "refused" else TimeoutError(),
                    )
                    lookup = self.mute_lookup.side_effect
                    if case == "landed, lookup down":
                        async def failing(chat_id: int, user_id: int, lookup: Any = lookup) -> datetime | None:
                            if user_id in self.banned:
                                raise TimeoutError
                            return await lookup(chat_id, user_id)
                        self.mute_lookup.side_effect = failing
                    outcome = await self._reject(onboarding, callback, decision)
                    self.assertFalse(outcome.accepted)
                    self.assertEqual(outcome.state.value, "declined")
                    self.assertEqual(self._state(), "declined")
                    if case == "landed":
                        self.assertIn("已", outcome.reason)
                        self.assertIsNone(self._token_hash())
                        self.assertEqual(await self._finish_decisions(onboarding), 0)
                        ban.assert_awaited_once()
                        continue
                    self.assertIn("后台会继续处理", outcome.reason)
                    # Neither a right answer nor an approval can undo the rejection.
                    self.assertFalse((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                    self.assertFalse(
                        (await onboarding.resolve_group_challenge_by_admin("t", True, chat_id=-100)).accepted
                    )
                    self.assertEqual(self._state(), "declined")
                    if case != "refused":
                        # The first request may still arrive, so nothing is sent on top of it.
                        self.assertEqual(await self._finish_decisions(onboarding), 0)
                        ban.assert_awaited_once()
                        self.now += timedelta(seconds=61)
                    self.mute_lookup.side_effect = lookup
                    _ = self.repo.execute_write("UPDATE member_onboarding SET verification_retry_at=NULL", ())
                    again = self._removal_again(onboarding, ban)
                    self.assertEqual(await self._finish_decisions(onboarding), 1)
                    self.assertEqual(again.await_count, 1 if case.startswith("landed") else 2)
                    self.assertIn(OTHER_ID, self.banned)
                    self.assertIsNone(self._token_hash())
                    self.assertEqual(await self._finish_decisions(onboarding), 0)
                    self.assertEqual(
                        onboarding.gateway.replace_group_verification_message.await_args.args[4],
                        onboarding.group_challenge_failure_text,
                    )

    def _removal_again(self, onboarding: OnboardingService, ban: AsyncMock) -> AsyncMock:
        async def works(_chat_id: int, user_id: int, *, duration_hours: int = 0) -> None:
            del duration_hours
            self.banned.add(user_id)

        ban.side_effect = works
        return onboarding.gateway.ban_member

    async def test_rejection_yields_to_an_administrator_and_is_never_repeated(self) -> None:
        for decision in ("admin", "answer"):
            for change in ("unmuted", "muted anew", "unbanned"):
                with self.subTest(decision=decision, change=change):
                    self._forget()
                    onboarding, _ = self._onboarding()
                    callback = self._challenge("t", message_id=60)
                    self._held()
                    ban = self._removal(onboarding, landed=change == "unbanned", error=TimeoutError())
                    if change == "unbanned":
                        with patch.object(onboarding, "_removal_landed", AsyncMock(return_value=False)):
                            _ = await self._reject(onboarding, callback, decision)
                        self.banned.clear()  # by an administrator, before the Bot saw the ban
                        self.muted_until.clear()
                    else:
                        _ = await self._reject(onboarding, callback, decision)
                        self.muted_until.clear()
                        if change == "muted anew":
                            self.muted_until[OTHER_ID] = self.now + timedelta(days=3)
                    self.now += timedelta(seconds=61)
                    self.assertEqual(await self._finish_decisions(onboarding), 1)
                    ban.assert_awaited_once()
                    self.assertEqual(OTHER_ID in self.muted_until, change == "muted anew")
                    self.assertEqual(
                        onboarding.gateway.replace_group_verification_message.await_args.args[4],
                        OnboardingService.GROUP_CHALLENGE_FAILURE_SKIPPED_TEXT,
                    )

    async def test_member_changed_before_the_rejection_is_not_removed(self) -> None:
        for decision in ("admin", "answer"):
            with self.subTest(decision=decision):
                self._forget()
                onboarding, calls = self._onboarding()
                callback = self._challenge("t", message_id=60)
                self.muted_until[OTHER_ID] = self.now + timedelta(days=3)
                outcome = await self._reject(onboarding, callback, decision)
                self.assertIn("没有自动移出", outcome.reason)
                self.assertEqual(calls, [])
                self.assertIsNone(self._token_hash())

    async def test_two_workers_remove_a_rejected_member_once(self) -> None:
        onboarding, _ = self._onboarding()
        _ = self._challenge("t", message_id=60)
        self._held()
        ban = self._removal(onboarding, landed=False, error=RuntimeError("rights"))
        _ = await self._reject(onboarding, "", "admin")
        ban = self._removal_again(onboarding, ban)
        other = OnboardingService(self.repo, onboarding.gateway)
        done = await asyncio.gather(self._finish_decisions(onboarding), self._finish_decisions(other))
        self.assertGreaterEqual(sum(done), 1)
        self.assertEqual(ban.await_count, 2)  # the refused one and exactly one more

    async def test_joining_again_cannot_replace_an_open_rejection_with_a_new_question(self) -> None:
        for redelivered in (True, False):
            with self.subTest(redelivered=redelivered):
                self._forget()
                onboarding, calls = self._onboarding()
                _ = self._challenge("t", message_id=60)
                self._held()
                ban = self._removal(onboarding, landed=False, error=TimeoutError())
                _ = await self._reject(onboarding, "", "admin")
                with self.assertRaises(MemberBusyError):  # asked again by Telegram's redelivery
                    _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                self.assertEqual((self._state(), calls), ("declined", []))
                self.now += timedelta(seconds=61)
                ban = self._removal_again(onboarding, ban)
                if redelivered:
                    _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                    self.assertEqual((self._state(), ban.await_count, calls), ("declined", 2, []))
                    self.banned.clear()  # unbanned later: this is a new session with its own question
                    self.muted_until.clear()
                else:
                    self.muted_until.clear()  # an administrator freed the member before that
                _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                self.assertEqual(self._state(), "secondary_verification_pending")
                self.assertEqual(await self._finish_decisions(onboarding), 0)
                self.assertEqual(ban.await_count, 2 if redelivered else 1)

    async def test_old_rejection_never_touches_a_newer_session(self) -> None:
        for newer_state in ("secondary_verification_pending", "declined"):
            with self.subTest(newer_state=newer_state):
                self._forget()
                onboarding, _ = self._onboarding()
                _ = self._challenge("t", message_id=60)
                self._held()
                ban = self._removal(onboarding, landed=False, error=RuntimeError("rights"))
                _ = await self._reject(onboarding, "", "admin")
                old = self.repo.unfinished_rejection(chat_id=-100, user_id=OTHER_ID)
                assert old is not None
                _ = self._challenge("new", message_id=61)
                _ = self.repo.execute_write("UPDATE member_onboarding SET state=%s", (newer_state,))
                self.assertFalse(await onboarding._finish_decision(old))
                ban.assert_awaited_once()
                self.assertEqual((self._state(), self._token_hash()), (newer_state, OnboardingService._token_hash("new")))

    async def test_join_request_waits_for_an_open_rejection(self) -> None:
        onboarding, _ = self._onboarding()
        onboarding.gateway.decline_join_request = AsyncMock()
        _ = self._challenge("t", message_id=60)
        self._held()
        _ = self._removal(onboarding, landed=False, error=TimeoutError())
        _ = await self._reject(onboarding, "", "admin")
        pending = await onboarding.start(JoinRequestInput(chat_id=-100, user_id=OTHER_ID, user_chat_id=OTHER_ID))
        self.assertEqual(pending.state.value, "declined")
        onboarding.gateway.decline_join_request.assert_awaited_once()
        self.assertEqual(self._state(), "declined")
        self.assertIsNotNone(self._token_hash())

    def _slow_writes(self, ledger: MuteLedger, seconds: float) -> None:
        """Time passes between deciding on a request and sending it."""
        original = ledger.begin_write

        def slow(*args: Any) -> None:
            original(*args)
            self.now += timedelta(seconds=seconds)

        ledger.begin_write = slow  # type: ignore[method-assign]

    async def test_slow_verification_hold_is_still_recognised(self) -> None:
        onboarding, calls = self._onboarding()
        bot = Mock(restrict_chat_member=AsyncMock())
        onboarding.gateway.restrict_until_verified = AiogramGateway(bot, self.repo).restrict_until_verified
        started = datetime.now(timezone.utc)
        with patch("misakabot.onboarding.datetime", wraps=datetime) as clock:
            clock.now.side_effect = lambda *_: started
            original = onboarding._members.begin_write

            def slow(*args: Any) -> None:
                nonlocal started
                original(*args)
                started += timedelta(seconds=40)

            onboarding._members.begin_write = slow  # type: ignore[method-assign]
            _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
            self.assertNotIn("until_date", bot.restrict_chat_member.await_args.kwargs)
            row = self.repo.query_one("SELECT * FROM member_onboarding")
            assert row is not None
            self.assertEqual(datetime.fromisoformat(str(row["verification_held_until"])), FOREVER)
            self.muted_until[OTHER_ID] = FOREVER
            callback = onboarding.gateway.send_group_vps_challenge.await_args.args[4][
                int(str(row["verification_answer_index"]))][1]
            self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
        self.assertEqual(calls, ["release"])

    async def test_slow_mute_keeps_its_full_length_and_one_expiry(self) -> None:
        for kind in ("self", "owner", "checkin"):
            for landed in (True, False):
                with self.subTest(kind=kind, landed=landed):
                    self.message_id += 1
                    self.now += timedelta(hours=1)
                    ledger = self._ledger()
                    record = ledger.claim(
                        kind=kind, chat_id=-100, trigger_message_id=self.message_id, actor_id=1,  # type: ignore[arg-type]
                        target_id=OTHER_ID, minutes=1,
                    )
                    assert not isinstance(record, str)
                    self.now += timedelta(seconds=40)  # waiting for the member
                    self._slow_writes(ledger, 7)
                    bot = Mock(restrict_chat_member=AsyncMock(side_effect=None if landed else TimeoutError()))
                    with patch("misakabot.gateway.datetime", wraps=datetime) as clock:
                        clock.now.side_effect = lambda *_: self.now
                        async with ledger.member_lock(-100, OTHER_ID) as lock:
                            record, _ = await ledger.execute(
                                lock, record, AiogramGateway(bot, self.repo).restrict_member
                            )
                    sent = bot.restrict_chat_member.await_args.kwargs["until_date"]
                    self.assertGreater(sent - self.now, timedelta(seconds=58))
                    stored = datetime.fromisoformat(str(self._row(self.message_id)["muted_until"]))
                    self.assertEqual((record.muted_until, stored), (sent, sent))
                    if not landed:  # it did arrive, only the answer was lost
                        self.muted_until[OTHER_ID] = sent
                        self.now += timedelta(seconds=20)
                        await self._recover()
                    self.assertEqual(self._row(self.message_id)["status"], "muted")
                    self.muted_until.clear()
                    _ = self.repo.execute_write("DELETE FROM member_pending_writes", ())

    async def test_deadline_that_got_too_old_is_not_sent_as_a_permanent_mute(self) -> None:
        ledger = self._ledger()
        record = ledger.claim(
            kind="self", chat_id=-100, trigger_message_id=1, actor_id=OTHER_ID, target_id=OTHER_ID, minutes=1
        )
        assert not isinstance(record, str)
        original = self.repo.execute_write

        def slow(sql: Any, parameters: Any) -> int:
            changed = original(sql, parameters)
            if "SET muted_until" in sql:
                self.now += timedelta(seconds=40)
            return changed

        async with ledger.member_lock(-100, OTHER_ID) as lock:
            with patch.object(self.repo, "execute_write", side_effect=slow):
                record, error = await ledger.execute(lock, record, self.restrict)
        self.assertIsInstance(error, MemberBusyError)
        self.assertEqual(record.status, "failed")
        self.restrict.assert_not_awaited()

    def test_follow_up_durations_are_never_dropped(self) -> None:
        for text, expected in (
            ("禁言我，最多2分钟", 2), ("禁言我，时长2分钟", 2), ("禁言我，持续2分钟", 2), ("禁言我，2分钟即可", 2),
            ("禁言我，不超过2分钟", 2), ("禁言我，2分钟就够了", 2), ("禁言我，时间：2分钟", 2), ("禁言我，2分钟以内", 2),
            ("禁言我，我只想要2分钟", 2), ("禁言我，時長2分鐘", 2), ("最多2分钟，把我禁言", 2), ("禁言他，不能超过2分钟", 2),
            ("mute me, at most 2 min", 2), ("禁言我，今天就半小时", 30), ("禁言我最多2分钟", 2),
            # Not understood: ask, never the default.
            ("禁言我，2分钟足矣", "unclear"), ("禁言我，2分钟后放我出来", "unclear"), ("禁言我，不要2分钟", "unclear"),
            ("禁言我，十多分钟", "unclear"), ("禁言我，至少2分钟，最多5分钟", "unclear"), ("禁言我，时长10", "unclear"),
            ("禁言我10分钟，最多2分钟", "unclear"), ("禁言我，长一点", "unclear"), ("禁言我，开会2小时", "unclear"),
            ("禁言我，让我别刷手机2分钟", "unclear"),
            # Stories still say nothing about the mute.
            ("禁言他，他吵了好几个小时", None), ("他连续刷屏2小时，禁言他", None), ("禁言我，我3天没睡了", None),
            ("他3天前发广告，禁言他", None), ("把我禁言，明天要考试", None),
        ):
            with self.subTest(text=text):
                self.assertEqual(requested_minutes(text), expected)

    async def test_follow_up_duration_reaches_telegram(self) -> None:
        self.intent = "self"
        for text, minutes in (("禁言我，最多2分钟", 2), ("禁言我，2分钟即可", 2), ("禁言我，2分钟足矣", None)):
            with self.subTest(text=text):
                self.restrict.reset_mock()
                self.muted_until.clear()
                await self._ask(text, [{}])
                if minutes is None:
                    self.restrict.assert_not_awaited()
                else:
                    self.restrict.assert_awaited_once_with(-100, SENDER_ID, minutes)

    def _claimed(self, user_id: int, *, chat_id: int = -100, minutes: int = 10) -> None:
        record = self._ledger().claim(
            kind="self", chat_id=chat_id, trigger_message_id=user_id, actor_id=user_id, target_id=user_id,
            minutes=minutes,
        )
        self.assertNotIsInstance(record, str)

    async def test_failing_lookups_cannot_keep_later_members_waiting(self) -> None:
        for user_id in range(1, 121):
            self._claimed(user_id, chat_id=-100 if user_id <= 100 else -200)
            if user_id > 100:
                self.muted_until[user_id] = self.now + timedelta(minutes=10)
        asked: list[int] = []

        async def lookup(chat_id: int, user_id: int) -> datetime | None:
            asked.append(user_id)
            if user_id <= 100:
                raise TimeoutError
            return await self._current_mute(chat_id, user_id)

        self.mute_lookup.side_effect = lookup
        self.bot.edit_message_text = AsyncMock()
        recovery = MuteRecovery(self.bot, self._ledger(), frozenset({-100, -200}))
        rounds = []
        for _ in range(3):
            self.now += timedelta(seconds=30)
            asked.clear()
            await recovery.run_once()
            rounds.append(len(asked))
            self.assertLessEqual(len(asked), 50)
        self.assertEqual({self._row(user_id)["status"] for user_id in range(101, 121)}, {"muted"})
        self.assertEqual(self._row(1)["status"], "executing")
        for _ in range(20):  # the failing ones are asked ever less often, but never given up
            self.now += timedelta(seconds=30)
            await recovery.run_once()
        self.assertGreater(int(str(self._row(1)["settle_attempts"])), 3)
        asked.clear()
        self.now += timedelta(seconds=30)
        await recovery.run_once()
        self.assertLess(len(asked), 50)
        self.restrict.assert_not_awaited()  # recovery only ever looks
        self.release.assert_not_awaited()

    async def test_failing_notices_cannot_keep_later_groups_waiting(self) -> None:
        for user_id in range(1, 53):
            self._claimed(user_id, chat_id=-100 if user_id <= 50 else -200)
        _ = self.repo.execute_write("UPDATE mute_actions SET status='muted'", ())
        down = True

        async def send(chat_id: int, *_: object, **__: object) -> Mock:
            if chat_id == -100 and down:
                raise TimeoutError
            return Mock(message_id=9)

        self.bot.send_message = AsyncMock(side_effect=send)
        recovery = MuteRecovery(self.bot, self._ledger(), frozenset({-100, -200}))
        self.now += timedelta(minutes=6)
        for _ in range(2):
            await recovery.run_once()
            self.now += timedelta(seconds=30)
        self.assertEqual([self._row(user_id)["notified"] for user_id in (1, 51, 52)], [0, 1, 1])
        down = False
        self.now += timedelta(minutes=5)
        await recovery.run_once()
        sent = self.bot.send_message.await_count
        self.assertEqual({self._row(user_id)["notified"] for user_id in range(1, 53)}, {1})
        self.now += timedelta(minutes=5)
        await recovery.run_once()
        self.assertEqual(self.bot.send_message.await_count, sent)  # each group was told once
        self.restrict.assert_not_awaited()

    async def test_notice_respects_the_pause_telegram_asks_for(self) -> None:
        self._claimed(1)
        _ = self.repo.execute_write("UPDATE mute_actions SET status='muted'", ())
        self.bot.send_message = AsyncMock(side_effect=TelegramRetryAfter(Mock(), "flood", 600))
        self.now += timedelta(minutes=6)
        await self._recover()
        self.now += timedelta(minutes=9)
        await self._recover()
        self.bot.send_message.assert_awaited_once()
        self.now += timedelta(minutes=2)
        await self._recover()
        self.assertEqual(self.bot.send_message.await_count, 2)

    async def test_two_recovery_workers_look_once(self) -> None:
        self._claimed(1)
        self.now += timedelta(seconds=20)
        first, second = self._ledger(), self._ledger()
        record, same = first.unresolved(frozenset({-100}))[0], second.unresolved(frozenset({-100}))[0]
        self.assertTrue(first.begin_settling(record))
        self.assertFalse(second.begin_settling(same))


    # --- seventh review -----------------------------------------------------------------------

    def _overdue(self, onboarding: OnboardingService, *, chat_id: int = -100) -> None:
        """A delivered question nobody answered in time, with its restriction still in force."""
        _ = self._challenge("t", message_id=60)
        self._held()
        self.repo.record_verification_hold(
            -100, OTHER_ID, onboarding._token_hash("t"), self.muted_until[OTHER_ID].isoformat()
        )
        _ = self.repo.execute_write(
            "UPDATE member_onboarding SET chat_id=%s, verification_expires_at=%s",
            (chat_id, (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()),
        )

    async def test_worker_only_times_out_members_of_served_groups(self) -> None:
        for allowed, bans in ((frozenset({-200}), 0), (frozenset(), 0), (frozenset({-100, -200}), 1)):
            for state in ("secondary_verification_pending", "verification_departure_pending"):
                with self.subTest(allowed=allowed, state=state):
                    self._forget()
                    onboarding, _ = self._onboarding()
                    ban = self._removal(onboarding, landed=True, error=None)
                    self._overdue(onboarding)
                    _ = self.repo.execute_write(
                        "UPDATE member_onboarding SET state=%s, updated_at=%s",
                        (state, (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()),
                    )
                    pruned = Mock(return_value=0)
                    with patch.object(self.repo, "prune_expired_group_messages", pruned), patch(
                        "misakabot.workers.asyncio.sleep", side_effect=asyncio.CancelledError
                    ), self.assertRaises(asyncio.CancelledError):
                        await verification_expiry_worker(onboarding, allowed_group_ids=allowed)
                    self.assertEqual(ban.await_count, bans)
                    pruned.assert_called_once()  # maintenance does not depend on the groups
                    if not bans:
                        self.assertEqual(self._state(), state)

    async def test_unserved_join_request_is_left_alone(self) -> None:
        onboarding, _ = self._onboarding()
        onboarding.join_verify_url = "https://example.org/verify"
        onboarding.gateway.decline_join_request = AsyncMock()
        onboarding.gateway.send_join_verification = AsyncMock()
        onboarding.gateway.is_group_member = AsyncMock(return_value=False)
        _ = await onboarding.start(JoinRequestInput(chat_id=-100, user_id=OTHER_ID, user_chat_id=OTHER_ID))
        later = datetime.now(timezone.utc) + timedelta(hours=1)
        for allowed, declined in ((frozenset(), 0), (frozenset({-200}), 0), (frozenset({-100}), 1)):
            _ = await onboarding.expire_pending_verifications(later, allowed_group_ids=allowed)
            self.assertEqual(onboarding.gateway.decline_join_request.await_count, declined)

    async def test_timeout_respects_what_an_administrator_changed(self) -> None:
        for change in ("nothing", "muted anew", "unmuted", "banned"):
            with self.subTest(change=change):
                self._forget()
                onboarding, _ = self._onboarding()
                ban = self._removal(onboarding, landed=True, error=None)
                self._overdue(onboarding)
                if change == "banned":
                    self.banned.add(OTHER_ID)
                elif change != "nothing":
                    self.muted_until.clear()
                    if change == "muted anew":
                        self.muted_until[OTHER_ID] = self.now + timedelta(hours=2)
                self.assertEqual(await onboarding.expire_pending_verifications(), 1)
                self.assertEqual(ban.await_count, int(change == "nothing"))
                self.assertEqual((self._state(), self._token_hash()), ("declined", None))
                self.assertEqual(
                    onboarding.gateway.replace_group_verification_message.await_args.args[4],
                    onboarding.group_challenge_failure_text if change in {"nothing", "banned"}
                    else OnboardingService.GROUP_CHALLENGE_FAILURE_SKIPPED_TEXT,
                )

    async def test_unconfirmed_timeout_removal_is_settled_before_it_is_repeated(self) -> None:
        for case in ("landed", "landed unseen", "landed and undone", "lost", "refused"):
            with self.subTest(case=case):
                self._forget()
                self.now = datetime.now(timezone.utc)
                onboarding, _ = self._onboarding()
                ban = self._removal(
                    onboarding, landed=case.startswith("landed"),
                    error=RuntimeError("not enough rights") if case == "refused" else TimeoutError(),
                )
                self._overdue(onboarding)
                now = datetime.now(timezone.utc)
                with patch.object(
                    onboarding, "_removal_landed", AsyncMock(side_effect=lambda *_: case == "landed")
                ):
                    _ = await onboarding.expire_pending_verifications(now)
                self.assertEqual(self._state(), "declined")
                _ = await onboarding.expire_pending_verifications(now + timedelta(seconds=30))
                ban.assert_awaited_once()
                if case == "landed":
                    self.assertIsNone(self._token_hash())
                    continue
                self.assertFalse(
                    (await onboarding.resolve_group_challenge_by_admin("t", True, chat_id=-100)).accepted
                )
                if case in {"landed unseen", "lost"}:
                    self.assertEqual(
                        await self._finish_decisions(onboarding), int(case == "landed unseen")
                    )
                    ban.assert_awaited_once()
                if case == "landed and undone":
                    self.banned.clear()
                    self.muted_until.clear()
                self.now = datetime.now(timezone.utc) + timedelta(seconds=61)
                _ = self._removal_again(onboarding, ban)
                self.assertEqual(await self._finish_decisions(onboarding), int(case != "landed unseen"))
                self.assertEqual(ban.await_count, 2 if case in {"lost", "refused"} else 1)
                self.assertIsNone(self._token_hash())

    async def test_member_who_was_never_restricted_is_still_removed_after_the_grace_period(self) -> None:
        for case in ("refused", "timeout", "later mute", "held, then freed", "refused twice"):
            with self.subTest(case=case):
                self._forget()
                self.now = datetime.now(timezone.utc)
                onboarding, _ = self._onboarding()
                ban = self._removal(onboarding, landed=True, error=None)
                joined = DirectJoinInput(chat_id=-100, user_id=OTHER_ID, joined_at=datetime.now(timezone.utc))
                fails = AsyncMock(side_effect=TimeoutError() if case == "timeout" else RuntimeError("no rights"))
                if case.startswith("held"):
                    onboarding.gateway.send_group_vps_challenge = AsyncMock(side_effect=RuntimeError("down"))
                else:
                    onboarding.gateway.restrict_until_verified = fails
                with self.assertRaises((TimeoutError, RuntimeError)):
                    _ = await onboarding.start_direct_join(joined)
                if case == "held, then freed":
                    self.muted_until.clear()
                elif case == "refused twice":
                    _ = self.repo.execute_write(
                        "UPDATE member_onboarding SET updated_at=%s",
                        ((datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat(),),
                    )
                    self.assertEqual(await onboarding.resume_undelivered_group_challenges(frozenset({-100})), 0)
                    self.assertEqual(fails.await_count, 2)
                elif case == "later mute":
                    self.muted_until[OTHER_ID] = self.now + timedelta(hours=2)
                self.now += timedelta(seconds=61)
                now = datetime.now(timezone.utc)
                for minutes, expected in ((3, 0), (20, 0), (40, 1)):  # the grace period is unchanged
                    self.assertEqual(
                        await onboarding.expire_pending_verifications(now + timedelta(minutes=minutes)), expected
                    )
                self.assertEqual(ban.await_count, int(case != "held, then freed"))

    async def test_unrestricted_member_is_not_banned_again_after_the_ban_was_undone(self) -> None:
        for outside in (True, False):
            with self.subTest(outside=outside):
                self._forget()
                self.now = datetime.now(timezone.utc)
                onboarding, _ = self._onboarding()
                ban = self._removal(onboarding, landed=False, error=TimeoutError())
                onboarding.gateway.is_group_member = AsyncMock(return_value=not outside)
                onboarding.gateway.restrict_until_verified = AsyncMock(side_effect=RuntimeError("no rights"))
                with self.assertRaises(RuntimeError):
                    _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                later = datetime.now(timezone.utc) + timedelta(minutes=40)
                self.assertEqual(await onboarding.expire_pending_verifications(later), 0)
                _ = self.repo.execute_write(
                    "UPDATE member_onboarding SET updated_at=%s", (datetime.now(timezone.utc).isoformat(),)
                )
                self.now += timedelta(seconds=61)
                _ = self._removal_again(onboarding, ban)
                self.assertEqual(await self._finish_decisions(onboarding), 1)
                self.assertEqual(ban.await_count, 1 if outside else 2)

    async def test_departure_removal_that_worked_is_not_repeated(self) -> None:
        for landed in (True, False):
            with self.subTest(landed=landed):
                self._forget()
                onboarding, _ = self._onboarding()
                ban = self._removal(onboarding, landed=landed, error=TimeoutError())
                self._overdue(onboarding)
                self.assertTrue(await onboarding.mark_member_departed(-100, OTHER_ID, datetime.now(timezone.utc)))
                ban = self._removal_again(onboarding, ban)
                later = datetime.now(timezone.utc) + timedelta(minutes=3)
                self.assertEqual(await onboarding.expire_pending_verifications(later), 1)
                self.assertEqual(ban.await_count, 1 if landed else 2)
                self.assertEqual(self._state(), "verification_departure_banned")

    def test_limits_and_seconds_are_never_replaced_by_the_default(self) -> None:
        for text, expected in (
            ("禁言我，最多 30 秒钟", "unclear"), ("禁言我，30秒后自动解禁", "unclear"), ("禁言我，三十秒", "unclear"),
            ("禁言我，几秒钟就好", "unclear"), ("禁言我，60秒", "unclear"), ("禁言我，1分30秒", "unclear"),
            ("mute me, 30s max", "unclear"), ("mute me, for 90 secs", "unclear"), ("禁言我，别超30秒", "unclear"),
            ("禁言我，最多两分钟然后我要聊天", 2), ("禁言我，最長兩分鐘", 2), ("禁言我，2分钟，然后放我出来", 2),
            ("禁言我，最多两分钟我还要聊天", "unclear"), ("禁言我，两分钟我要聊天", "unclear"),
            ("禁言我，两分钟后我要打广告", "unclear"), ("禁言我，明天自动解禁", "unclear"), ("禁言我，到明早为止", "unclear"),
            ("禁言我，一会儿就放我出来", "unclear"), ("禁言我 10 分钟然后 5 分钟", "unclear"),
            ("禁言我因为我刷了3小时手机", None), ("禁言我，我聊天聊了2小时", None), ("禁言他，他刷屏30秒", None),
            ("他2小时发了50条广告，禁言他", None), ("他刚才秒删了，禁言他", None), ("禁言我，他秒回我", None),
            ("禁言我，游戏ping 30ms", None), ("禁言我，我昨天解禁了", None), ("禁言我", None),
        ):
            with self.subTest(text=text):
                self.assertEqual(requested_minutes(text), expected)

    async def test_too_short_or_unclear_limit_asks_instead_of_muting(self) -> None:
        self.intent = "self"
        for text in ("禁言我，最多30秒钟", "禁言我，30秒后自动解禁", "禁言我，最多两分钟我还要聊天"):
            with self.subTest(text=text):
                await self._ask(text, [{}])
                self.restrict.assert_not_awaited()


    # --- eighth review ------------------------------------------------------------------------

    async def test_no_path_mutes_longer_than_ten_minutes(self) -> None:
        self.intent = "self"
        self.is_admin.side_effect = lambda _chat, user: user == OWNER_ID
        for text, minutes in (
            ("禁言我1分钟", 1), ("禁言我10分钟", 10), ("禁言我", 10), ("禁言我11分钟", None), ("把我禁言半小时", None),
            ("禁言我一两分钟", None), ("猫猫 禁言他 1 分钟", 1), ("猫猫 禁言他 10 分钟", 10), ("猫猫 禁言他", 10),
            ("猫猫 禁言他 11 分钟", None), ("猫猫 给他口球，时长半小时", None), ("猫猫 给他口球，关一两分钟", None),
            ("猫猫 给他口球", 10), ("猫猫 给他口球，关十分钟", 10), ("猫猫 给他口球，关十一分钟", None),
        ):
            with self.subTest(text=text):
                self.restrict.reset_mock()
                self.muted_until.clear()
                owner = text.startswith("猫猫")
                if owner:
                    self.tool_calls = [("classify_mute_command", {"action": "mute", "duration_minutes": None})]
                    msg = await self._ask(text, [], sender_id=OWNER_ID, replied_id=OTHER_ID, replied_text="原消息")
                else:
                    msg = await self._ask(text, [{}])
                if minutes is None:
                    self.restrict.assert_not_awaited()
                    msg.reply.assert_awaited_once()  # says so instead of ignoring it
                else:
                    self.restrict.assert_awaited_once_with(-100, OTHER_ID if owner else SENDER_ID, minutes)

    async def test_ledger_refuses_what_the_gateway_must_not_send(self) -> None:
        ledger = self._ledger()
        for minutes in (0, -1, 11, 1440, True, 5.5):
            with self.subTest(minutes=minutes):
                refused = ledger.claim(
                    kind="owner", chat_id=-100, trigger_message_id=1, actor_id=OWNER_ID, target_id=OTHER_ID,
                    minutes=minutes,  # type: ignore[arg-type]
                )
                self.assertIn("1 到 10 分钟", str(refused))
                self.assertIsNone(ledger.find(-100, 1))
        # Reserved by an older release and never sent: it must not start now.
        record = ledger.claim(
            kind="owner", chat_id=-100, trigger_message_id=2, actor_id=OWNER_ID, target_id=OTHER_ID, minutes=10
        )
        assert not isinstance(record, str)
        async with ledger.member_lock(-100, OTHER_ID) as lock:
            record, error = await ledger.execute(lock, replace(record, minutes=60), self.restrict)
        self.assertIsInstance(error, MuteLimitError)
        self.assertEqual(self._row(2)["status"], "failed")
        self.restrict.assert_not_awaited()
        self.assertEqual(self.repo.query_all("SELECT * FROM member_pending_writes"), [])

    async def test_longer_mute_from_before_the_limit_can_still_be_lifted(self) -> None:
        await self._owner_mute()
        until = (self.now + timedelta(hours=5)).replace(microsecond=0)
        _ = self.repo.execute_write("UPDATE mute_actions SET minutes=300, muted_until=%s", (until.isoformat(),))
        self.muted_until[OTHER_ID] = until
        self.now += timedelta(hours=1)
        _ = await self._release(record_id=int(str(self._row(self.message_id)["id"])))
        self.release.assert_awaited_once()

    async def test_gateway_checks_the_real_end_of_a_mute(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        for minutes, allowed in (
            (1, True), (10, True), (0, False), (11, False), (True, False), (10**15, False),
            (MuteMinutes(10, now + timedelta(minutes=10)), True), (MuteMinutes(1, now + timedelta(seconds=50)), True),
            (MuteMinutes(10, now + timedelta(hours=2)), False), (MuteMinutes(11, now + timedelta(minutes=5)), False),
            (MuteMinutes(1, now + timedelta(seconds=20)), False),  # Telegram would make it permanent
            (MuteMinutes(1, now - timedelta(minutes=1)), False), (MuteMinutes(10, FOREVER), False),
            (MuteMinutes(10, now.replace(tzinfo=None)), False),
        ):
            with self.subTest(minutes=minutes, until=getattr(minutes, "until", None)):
                bot = Mock(restrict_chat_member=AsyncMock())
                gateway = AiogramGateway(bot, self.repo)
                if allowed:
                    await gateway.restrict_member(-100, OTHER_ID, minutes)
                    left = bot.restrict_chat_member.await_args.kwargs["until_date"] - datetime.now(timezone.utc)
                    self.assertTrue(timedelta(seconds=30) < left <= timedelta(minutes=10))
                else:
                    with self.assertRaises(MuteLimitError):
                        await gateway.restrict_member(-100, OTHER_ID, minutes)
                    bot.restrict_chat_member.assert_not_awaited()
        bot = Mock(restrict_chat_member=AsyncMock())
        await AiogramGateway(bot, self.repo).restrict_until_verified(-100, OTHER_ID)
        sent = bot.restrict_chat_member.await_args.kwargs
        self.assertNotIn("until_date", sent)
        self.assertIs(sent["permissions"].can_send_messages, False)

    async def _joined(self, onboarding: OnboardingService) -> str:
        """Join for real and return the callback of the right answer."""
        _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
        row = self.repo.query_one("SELECT verification_answer_index FROM member_onboarding WHERE user_id=%s", (OTHER_ID,))
        assert row is not None
        choices = onboarding.gateway.send_group_vps_challenge.await_args.args[4]
        return choices[int(str(row["verification_answer_index"]))][1]

    def _settle_verification(self, onboarding: OnboardingService, how: str, callback: str) -> Any:
        token = callback.removeprefix(OnboardingService.GROUP_CHALLENGE_PREFIX).split(":")[0]
        if how == "answer":
            return onboarding.verify_group_challenge(callback, OTHER_ID)
        if how == "timeout":
            return onboarding.expire_pending_verifications(datetime.now(timezone.utc) + timedelta(minutes=5))
        return onboarding.resolve_group_challenge_by_admin(token, how == "approve", chat_id=-100)

    async def test_open_ended_hold_lasts_until_the_verification_is_settled(self) -> None:
        for how in ("answer", "approve", "refuse", "timeout"):
            # An administrator's own permanent mute looks the same, so only the report tells it apart.
            for change in ("nothing", "same mute by an administrator", "report from before the hold", "unmuted"):
                with self.subTest(how=how, change=change):
                    self._forget()
                    self.now = datetime.now(timezone.utc)
                    onboarding, calls = self._onboarding()
                    ban = self._removal(onboarding, landed=True, error=None)
                    callback = await self._joined(onboarding)
                    self.assertEqual((calls, self.muted_until[OTHER_ID]), (["hold"], FOREVER))
                    calls.clear()
                    if change == "same mute by an administrator":
                        onboarding.note_restriction_changed(-100, OTHER_ID, self.now)
                    elif change == "report from before the hold":
                        onboarding.note_restriction_changed(-100, OTHER_ID, self.now - timedelta(minutes=1))
                    elif change == "unmuted":
                        self.muted_until.clear()
                    ours = change in {"nothing", "report from before the hold"}
                    onboarding = OnboardingService(self.repo, onboarding.gateway)  # restarted
                    _ = await self._settle_verification(onboarding, how, callback)
                    passed = how in {"answer", "approve"}
                    self.assertEqual(calls, ["release"] if passed and ours else [])
                    self.assertEqual(ban.await_count, int(not passed and ours))
                    self.assertEqual(OTHER_ID in self.muted_until, change.startswith("same") or (not passed and ours))
                    self.assertIsNone(self._token_hash())

    async def test_lost_release_of_an_open_ended_hold_is_finished_later(self) -> None:
        for landed in (True, False):
            with self.subTest(landed=landed):
                self._forget()
                onboarding, calls = self._onboarding()
                callback = await self._joined(onboarding)
                works = onboarding.gateway.release_member

                async def release(chat_id: int, user_id: int) -> None:
                    if landed:
                        await works(chat_id, user_id)
                    raise TimeoutError

                onboarding.gateway.release_member = release
                self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                self.assertEqual(OTHER_ID in self.muted_until, not landed)
                onboarding.gateway.release_member = works
                self.now = datetime.now(timezone.utc) + timedelta(seconds=61)
                onboarding._members._clock = lambda: self.now
                self.assertEqual(await self._finish_decisions(onboarding), int(not landed))
                self.assertEqual(calls, ["hold", "release"])
                self.assertNotIn(OTHER_ID, self.muted_until)

    async def test_card_retry_never_replaces_what_an_administrator_did(self) -> None:
        for case, held, sent in (
            ("ordinary", True, True), ("dated hold", True, True), ("muted anew", True, True),
            ("unmuted", True, True), ("left", True, False), ("banned", True, False), ("lookup down", True, False),
            ("nothing", False, True), ("timed out but landed", False, True), ("muted for long", False, True),
            ("muted forever", False, True), ("muted for a moment", False, True), ("lookup down", False, False),
            ("refused again", False, False),
        ):
            with self.subTest(case=case, held=held):
                self._forget()
                self.now = datetime.now(timezone.utc)
                onboarding, calls = self._onboarding()
                gateway = onboarding.gateway
                _ = self._removal(onboarding, landed=True, error=None)
                works = gateway.restrict_until_verified
                if held:
                    gateway.send_group_vps_challenge = AsyncMock(side_effect=RuntimeError("temporary"))
                else:
                    async def fails(chat_id: int, user_id: int) -> None:
                        if case.startswith("timed out"):
                            await works(chat_id, user_id)
                            raise TimeoutError
                        raise RuntimeError("not enough rights")

                    gateway.restrict_until_verified = fails
                with self.assertRaises((RuntimeError, TimeoutError)):
                    _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                snapshot = self.repo.group_challenge_snapshot(-100, OTHER_ID)
                assert snapshot is not None
                self.assertEqual(snapshot.was_held, held)
                manual = {
                    "muted anew": self.now + timedelta(hours=2), "muted for long": self.now + timedelta(hours=2),
                    "muted forever": FOREVER, "muted for a moment": self.now + timedelta(minutes=3),
                    "dated hold": (self.now + timedelta(days=365)).replace(microsecond=0),
                }.get(case)
                if manual is not None:
                    self.muted_until[OTHER_ID] = manual
                if case == "dated hold":  # an older release never stored the end
                    _ = self.repo.execute_write(
                        "UPDATE member_onboarding SET verification_held_until=NULL, verification_held_at=NULL", ()
                    )
                if case in {"unmuted", "left"}:
                    self.muted_until.clear()
                    gateway.is_group_member = AsyncMock(return_value=case == "unmuted")
                if case == "banned":
                    self.banned.add(OTHER_ID)
                if case == "lookup down":
                    self.mute_lookup.side_effect = RuntimeError("lookup failed")
                    gateway.active_mute_until = self.mute_lookup
                if case != "refused again":
                    gateway.restrict_until_verified = works
                gateway.send_group_vps_challenge = AsyncMock(return_value=61)
                _ = self.repo.execute_write(
                    "UPDATE member_onboarding SET updated_at=%s", ((self.now - timedelta(minutes=3)).isoformat(),)
                )
                calls.clear()
                resumed = await onboarding.resume_undelivered_group_challenges(frozenset({-100}))
                self.mute_lookup.side_effect = self._current_mute
                self.assertEqual((resumed, gateway.send_group_vps_challenge.await_count), (int(sent), int(sent)))
                self.assertEqual(calls, ["hold"] if case in {"nothing", "muted for a moment"} else [])
                snapshot = self.repo.group_challenge_snapshot(-100, OTHER_ID)
                assert snapshot is not None
                if held:
                    self.assertTrue(snapshot.was_held)  # also after a retry that failed
                if case in {"muted anew", "muted for long", "muted forever"}:
                    self.assertEqual(self.muted_until[OTHER_ID], manual)
                if not sent:
                    continue
                row = self.repo.query_one("SELECT verification_answer_index FROM member_onboarding")
                assert row is not None
                calls.clear()
                callback = gateway.send_group_vps_challenge.await_args.args[4][
                    int(str(row["verification_answer_index"]))][1]
                self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                kept = case in {"muted anew", "muted for long", "muted forever", "unmuted"}
                if case == "muted for a moment":  # made way for ours, and is back with its own end
                    self.assertEqual((calls, self.muted_until[OTHER_ID]), (["restore"], manual))
                else:
                    self.assertEqual(calls, [] if kept else ["release"])


    # --- ninth review -------------------------------------------------------------------------

    def _handled(self, onboarding: OnboardingService, old: dict[str, object], new: dict[str, object], *,
                 at: datetime | None = None, actor: int = 99) -> Any:
        """Feed a chat_member report through the real handler."""
        user = SimpleNamespace(id=OTHER_ID, is_bot=False, username="m", full_name="M")
        router = build_onboarding_router(Mock(), onboarding, frozenset({-100}), Mock(), bot_user_id=BOT_ID)
        return router.chat_member.handlers[0].callback(SimpleNamespace(
            chat=SimpleNamespace(id=-100, type="supergroup"), from_user=SimpleNamespace(id=actor),
            date=at or datetime.now(timezone.utc), via_join_request=False,
            old_chat_member=SimpleNamespace(user=user, **old), new_chat_member=SimpleNamespace(user=user, **new),
        ))

    MEMBER: dict[str, object] = {"status": "member"}
    MUTED: dict[str, object] = {"status": "restricted", "is_member": True, "can_send_messages": False}
    MUTED_OUTSIDE: dict[str, object] = {"status": "restricted", "is_member": False, "can_send_messages": False}

    async def _card_again(self, onboarding: OnboardingService) -> str:
        """Let the background deliver a question whose first attempt failed; its right answer."""
        old = (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat()
        _ = self.repo.execute_write("UPDATE member_onboarding SET updated_at=%s", (old,))
        _ = self.repo.execute_write("DELETE FROM member_pending_writes", ())
        self.assertEqual(await onboarding.resume_undelivered_group_challenges(frozenset({-100})), 1)
        return self._right_answer(onboarding)

    def _right_answer(self, onboarding: OnboardingService) -> str:
        row = self.repo.query_one("SELECT verification_answer_index FROM member_onboarding WHERE user_id=%s", (OTHER_ID,))
        assert row is not None
        choices = onboarding.gateway.send_group_vps_challenge.await_args.args[4]
        return choices[int(str(row["verification_answer_index"]))][1]

    async def test_mute_from_before_joining_survives_the_verification(self) -> None:
        for how in ("answer", "approve", "refuse", "timeout"):
            for prior in ("none", "two hours", "forever", "over meanwhile", "nearly over"):
                with self.subTest(how=how, prior=prior):
                    self._forget()
                    self.now = datetime.now(timezone.utc)
                    onboarding, calls = self._onboarding()
                    ban = self._removal(onboarding, landed=True, error=None)
                    later = (self.now + timedelta(hours=2)).replace(microsecond=0)
                    if prior != "none":
                        self.muted_until[OTHER_ID] = FOREVER if prior == "forever" else later
                    callback = await self._joined(onboarding)
                    # Whatever was there, the restriction has no end until the question is settled.
                    self.assertEqual((calls, self.muted_until[OTHER_ID]), (["hold"], FOREVER))
                    calls.clear()
                    left = {"over meanwhile": -1, "nearly over": 20}.get(prior)
                    if left is not None:
                        _ = self.repo.execute_write(
                            "UPDATE member_onboarding SET verification_prior_mute=%s",
                            ((self.now + timedelta(seconds=left)).isoformat(),),
                        )
                    onboarding = OnboardingService(self.repo, onboarding.gateway)  # restarted
                    _ = await self._settle_verification(onboarding, how, callback)
                    if how in {"refuse", "timeout"}:
                        self.assertEqual((calls, ban.await_count), ([], 1))  # as strict as without a mute
                        continue
                    self.assertEqual(ban.await_count, 0)
                    if prior == "nearly over":  # Telegram would make it permanent: lifted once it is over
                        self.assertEqual((calls, self.muted_until[OTHER_ID]), ([], FOREVER))
                        self.assertIsNotNone(self._token_hash())
                        _ = self.repo.execute_write(
                            "UPDATE member_onboarding SET verification_prior_mute=%s", (self.now.isoformat(),)
                        )
                        self.assertEqual(await self._finish_decisions(onboarding), 1)
                    self.assertEqual(calls, {"two hours": ["restore"], "forever": []}.get(prior, ["release"]))
                    self.assertEqual(
                        self.muted_until.get(OTHER_ID), {"two hours": later, "forever": FOREVER}.get(prior)
                    )
                    self.assertIsNone(self._token_hash())
                    card = onboarding.gateway.replace_group_verification_message.await_args.args[4]
                    self.assertEqual("已保留" in card, prior in {"two hours", "forever"})

    async def test_lost_answer_when_putting_the_old_mute_back(self) -> None:
        for landed in (True, False):
            with self.subTest(landed=landed):
                self._forget()
                onboarding, calls = self._onboarding()
                manual = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(microsecond=0)
                self.muted_until[OTHER_ID] = manual
                callback = await self._joined(onboarding)
                works = onboarding.gateway.restore_mute

                async def restore(chat_id: int, user_id: int, until: datetime) -> None:
                    if landed:
                        await works(chat_id, user_id, until)
                    raise TimeoutError

                onboarding.gateway.restore_mute = restore
                self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                self.assertEqual(self.muted_until[OTHER_ID], manual if landed else FOREVER)
                onboarding.gateway.restore_mute = works
                self.now = datetime.now(timezone.utc) + timedelta(seconds=61)
                onboarding._members._clock = lambda: self.now
                self.assertEqual(await self._finish_decisions(onboarding), int(not landed))
                self.assertEqual((calls, self.muted_until[OTHER_ID]), (["hold", "restore"], manual))

    async def test_unknown_mute_from_before_joining_is_left_to_an_administrator(self) -> None:
        async def hangs(*_: object) -> None:
            await asyncio.sleep(30)

        for problem in (RuntimeError("lookup failed"), hangs):
            for how in ("answer", "approve", "refuse"):
                with self.subTest(problem=problem, how=how):
                    self._forget()
                    onboarding, calls = self._onboarding()
                    onboarding.PRIOR_MUTE_LOOKUP_SECONDS = 0.05
                    ban = self._removal(onboarding, landed=True, error=None)
                    self.mute_lookup.side_effect = problem
                    onboarding.gateway.active_mute_until = self.mute_lookup
                    callback = await self._joined(onboarding)
                    self.assertEqual(calls, ["hold"])  # an unverified member never gets to speak
                    self.mute_lookup.side_effect = self._current_mute
                    result = await self._settle_verification(onboarding, how, callback)
                    self.assertEqual((calls, self.muted_until[OTHER_ID]), (["hold"], FOREVER))
                    self.assertEqual(ban.await_count, int(how == "refuse"))
                    self.assertIsNone(self._token_hash())
                    if how != "refuse":
                        self.assertIn("核实", result.reason)
                        card = onboarding.gateway.replace_group_verification_message.await_args.args
                        self.assertIn("请管理员核实", card[4])
                        self.assertIsNone(card[5])  # stays until somebody has seen it

    async def test_refused_first_hold_does_not_turn_the_old_mute_into_a_pass(self) -> None:
        for prior in ("two hours", "forever", "lookup failed"):
            for how in ("answer", "refuse"):
                with self.subTest(prior=prior, how=how):
                    self._forget()
                    onboarding, calls = self._onboarding()
                    ban = self._removal(onboarding, landed=True, error=None)
                    manual = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(microsecond=0)
                    self.muted_until[OTHER_ID] = manual = FOREVER if prior == "forever" else manual
                    works = onboarding.gateway.restrict_until_verified
                    onboarding.gateway.restrict_until_verified = AsyncMock(side_effect=RuntimeError("no rights"))
                    if prior == "lookup failed":
                        self.mute_lookup.side_effect = RuntimeError("lookup failed")
                        onboarding.gateway.active_mute_until = self.mute_lookup
                    with self.assertRaisesRegex(RuntimeError, "no rights"):
                        _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                    self.mute_lookup.side_effect = self._current_mute
                    onboarding.gateway.restrict_until_verified = works
                    callback = await self._card_again(onboarding)
                    self.assertEqual((calls, self.muted_until[OTHER_ID]), (["hold"], FOREVER))
                    _ = await self._settle_verification(onboarding, how, callback)
                    self.assertEqual(ban.await_count, int(how == "refuse"))
                    if how == "answer":
                        self.assertEqual(self.muted_until[OTHER_ID], manual)

    async def test_mute_by_an_administrator_after_an_unconfirmed_hold_is_kept(self) -> None:
        for how in ("answer", "approve", "refuse", "timeout"):
            for case in ("muted", "earlier report", "by the Bot", "muted and unmuted"):
                with self.subTest(how=how, case=case):
                    self._forget()
                    onboarding, calls = self._onboarding()
                    ban = self._removal(onboarding, landed=True, error=None)
                    works = onboarding.gateway.restrict_until_verified
                    ours = case in {"earlier report", "by the Bot"}

                    async def lost(chat_id: int, user_id: int) -> None:
                        if ours:
                            await works(chat_id, user_id)
                        raise TimeoutError

                    onboarding.gateway.restrict_until_verified = lost
                    with self.assertRaises(TimeoutError):
                        _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                    onboarding.gateway.restrict_until_verified = works
                    calls.clear()
                    self.muted_until[OTHER_ID] = FOREVER
                    await self._handled(
                        onboarding, self.MEMBER, self.MUTED, actor=BOT_ID if case == "by the Bot" else 99,
                        at=datetime.now(timezone.utc) - timedelta(minutes=5 if case == "earlier report" else 0),
                    )
                    if case == "muted and unmuted":
                        self.muted_until.clear()
                        await self._handled(onboarding, self.MUTED, self.MEMBER)
                    onboarding = OnboardingService(self.repo, onboarding.gateway)
                    callback = await self._card_again(onboarding)
                    # Unmuted again and never held by us: the question still needs a restriction.
                    self.assertEqual(calls, ["hold"] if case == "muted and unmuted" else [])
                    calls.clear()
                    _ = await self._settle_verification(onboarding, how, callback)
                    passed = how in {"answer", "approve"}
                    self.assertEqual(calls, ["release"] if passed and case != "muted" else [])
                    self.assertEqual(ban.await_count, int(not passed and case != "muted"))
                    if case == "muted":
                        self.assertEqual(self.muted_until[OTHER_ID], FOREVER)

    async def test_reported_mute_wins_even_if_nothing_was_known_at_the_join(self) -> None:
        for how in ("answer", "refuse"):
            with self.subTest(how=how):
                self._forget()
                onboarding, calls = self._onboarding()
                ban = self._removal(onboarding, landed=True, error=None)
                self.mute_lookup.side_effect = RuntimeError("lookup failed")
                onboarding.gateway.active_mute_until = self.mute_lookup
                onboarding.gateway.restrict_until_verified = AsyncMock(side_effect=TimeoutError)
                with self.assertRaises(TimeoutError):
                    _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                self.mute_lookup.side_effect = self._current_mute
                self.muted_until[OTHER_ID] = FOREVER
                await self._handled(onboarding, self.MEMBER, self.MUTED)
                callback = await self._card_again(onboarding)
                _ = await self._settle_verification(onboarding, how, callback)
                self.assertEqual((calls, ban.await_count, self.muted_until[OTHER_ID]), ([], 0, FOREVER))
                self.assertEqual(onboarding.gateway.restrict_until_verified.await_count, 1)

    async def test_leaving_before_the_release_ends_that_membership(self) -> None:
        for order in ("left first", "finished first", "left while releasing"):
            for prior in (None, timedelta(hours=2), "changed outside"):
                if prior is not None and order != "left first":
                    continue
                with self.subTest(order=order, prior=prior):
                    self._forget()
                    onboarding, calls = self._onboarding()
                    ban = self._removal(onboarding, landed=True, error=None)
                    manual = None
                    if isinstance(prior, timedelta):
                        manual = (datetime.now(timezone.utc) + prior).replace(microsecond=0)
                        self.muted_until[OTHER_ID] = manual
                    old = await self._joined(onboarding)
                    works, restores = onboarding.gateway.release_member, onboarding.gateway.restore_mute
                    leave = lambda: self._handled(onboarding, self.MUTED, self.MUTED_OUTSIDE, actor=OTHER_ID)

                    async def fails(*args: Any) -> None:
                        if order == "left while releasing":
                            await leave()
                            await works(args[0], args[1])
                            return
                        raise RuntimeError("temporarily unavailable")

                    onboarding.gateway.release_member = onboarding.gateway.restore_mute = fails
                    self.assertTrue((await onboarding.verify_group_challenge(old, OTHER_ID)).accepted)
                    onboarding.gateway.release_member, onboarding.gateway.restore_mute = works, restores
                    if order == "finished first":
                        self.assertEqual(await self._finish_decisions(onboarding), 1)
                    await leave()
                    onboarding = OnboardingService(self.repo, onboarding.gateway)
                    await leave()  # reported twice
                    self.assertIsNone(self._token_hash())
                    self.assertEqual(await self._finish_decisions(onboarding), 0)
                    self.assertFalse((await onboarding.verify_group_challenge(old, OTHER_ID)).accepted)
                    self.assertEqual(ban.await_count, 0)
                    if prior == "changed outside":  # by an administrator, although it looks the same
                        await self._handled(onboarding, self.MUTED_OUTSIDE, self.MUTED_OUTSIDE)
                    calls.clear()
                    new = await self._joined(onboarding)
                    self.assertEqual((calls, self.muted_until[OTHER_ID]), (["hold"], FOREVER))
                    # Nothing left of the old pass can lift the new restriction.
                    self.assertFalse((await onboarding.verify_group_challenge(old, OTHER_ID)).accepted)
                    self.assertEqual(await self._finish_decisions(onboarding), 0)
                    self.assertEqual((calls, self.muted_until[OTHER_ID]), (["hold"], FOREVER))
                    self.assertTrue((await onboarding.verify_group_challenge(new, OTHER_ID)).accepted)
                    expected = FOREVER if prior == "changed outside" else manual
                    self.assertEqual(self.muted_until.get(OTHER_ID), expected)

    async def test_refused_new_hold_still_knows_the_one_left_behind(self) -> None:
        onboarding, calls = self._onboarding()
        old = await self._joined(onboarding)
        works, holds = onboarding.gateway.release_member, onboarding.gateway.restrict_until_verified
        onboarding.gateway.release_member = AsyncMock(side_effect=RuntimeError("unavailable"))
        _ = await onboarding.verify_group_challenge(old, OTHER_ID)
        _ = await onboarding.mark_member_departed(-100, OTHER_ID, datetime.now(timezone.utc))
        onboarding.gateway.release_member = works
        onboarding.gateway.restrict_until_verified = AsyncMock(side_effect=RuntimeError("no rights"))
        with self.assertRaisesRegex(RuntimeError, "no rights"):
            _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
        onboarding.gateway.restrict_until_verified = holds
        callback = await self._card_again(onboarding)
        self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
        self.assertEqual((calls, self.muted_until), (["hold", "hold", "release"], {}))

    async def test_departure_reported_after_the_member_came_back(self) -> None:
        for finished in (True, False):
            with self.subTest(finished=finished):
                self._forget()
                onboarding, calls = self._onboarding()
                ban = self._removal(onboarding, landed=True, error=None)
                callback = await self._joined(onboarding)
                works = onboarding.gateway.release_member
                if not finished:
                    onboarding.gateway.release_member = AsyncMock(side_effect=RuntimeError("unavailable"))
                _ = await onboarding.verify_group_challenge(callback, OTHER_ID)
                onboarding.gateway.release_member = works
                left = datetime.now(timezone.utc)
                await asyncio.sleep(0.01)
                calls.clear()
                # The new join is handled first, and takes the member for a known one.
                _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                self.assertEqual(calls, [])
                self.assertTrue(await onboarding.mark_member_departed(-100, OTHER_ID, left))
                self.assertEqual((calls, self.muted_until[OTHER_ID]), (["hold"], FOREVER))
                # Delivered once more, it is about neither the new question nor the new pass.
                self.assertFalse(await onboarding.mark_member_departed(-100, OTHER_ID, left))
                self.assertEqual(ban.await_count, 0)
                answer = self._right_answer(onboarding)
                self.assertTrue((await onboarding.verify_group_challenge(answer, OTHER_ID)).accepted)
                self.assertFalse(await onboarding.mark_member_departed(-100, OTHER_ID, left))
                self.assertEqual((calls, self.muted_until), (["hold", "release"], {}))
                self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.PENDING_FIRST_MESSAGE)
                # A real departure afterwards still counts.
                self.assertTrue(await onboarding.mark_member_departed(-100, OTHER_ID, datetime.now(timezone.utc)))

    async def test_gateway_only_puts_a_mute_back_with_its_own_end(self) -> None:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        bot = Mock(restrict_chat_member=AsyncMock())
        gateway = AiogramGateway(bot, self.repo)
        for until in (now, now + timedelta(seconds=20), FOREVER, (now + timedelta(hours=2)).replace(tzinfo=None)):
            with self.subTest(until=until), self.assertRaises(MuteLimitError):
                await gateway.restore_mute(-100, OTHER_ID, until)
        bot.restrict_chat_member.assert_not_awaited()
        await gateway.restore_mute(-100, OTHER_ID, now + timedelta(hours=2))
        sent = bot.restrict_chat_member.await_args.kwargs
        self.assertEqual(sent["until_date"], now + timedelta(hours=2))
        self.assertIs(sent["permissions"].can_send_messages, False)


    # --- tenth review -------------------------------------------------------------------------

    KICKED: dict[str, object] = {"status": "kicked"}
    LEFT: dict[str, object] = {"status": "left"}

    def _during_lookup(self, onboarding: OnboardingService, *steps: Any) -> list[int]:
        """Run one step per lookup of the mute in force, after Telegram has already answered it."""
        done: list[int] = []

        async def lookup(chat_id: int, user_id: int) -> datetime | None:
            seen = await self._current_mute(chat_id, user_id)
            if len(done) < len(steps):
                done.append(1)
                await steps[len(done) - 1]()
            return seen

        onboarding.gateway.active_mute_until = lookup
        return done

    async def test_only_a_departure_from_this_membership_counts_before_the_hold(self) -> None:
        for kicked in (False, True):
            for late in (True, False):
                with self.subTest(kicked=kicked, late=late):
                    self._forget()
                    onboarding, calls = self._onboarding()
                    join = self._join_now(OTHER_ID)
                    left = join.joined_at + timedelta(minutes=-1 if late else 0)
                    results: list[bool] = []

                    async def leave() -> None:
                        task = asyncio.create_task(
                            onboarding.mark_member_departed(-100, OTHER_ID, left, kicked=kicked)
                        )
                        tasks.append(task)
                        await asyncio.sleep(0.05)

                    tasks: list[asyncio.Task[bool]] = []
                    _ = self._during_lookup(onboarding, leave)
                    _ = await onboarding.start_direct_join(join)
                    results = await asyncio.gather(*tasks)
                    self.assertEqual(results, [not late])
                    cards = onboarding.gateway.send_group_vps_challenge.await_count
                    if late:
                        self.assertEqual((calls, cards), (["hold"], 1))
                    else:  # nothing is asked of, or done to, somebody who is gone, except the usual ban
                        self.assertEqual((calls, cards), ([] if kicked else ["ban"], 0))
                    self.assertEqual(self.repo.query_all("SELECT * FROM member_pending_writes"), [])

    async def test_member_who_is_gone_while_the_hold_is_set(self) -> None:
        for kicked in (False, True):
            with self.subTest(kicked=kicked):
                self._forget()
                onboarding, calls = self._onboarding()
                works = onboarding.gateway.restrict_until_verified
                tasks: list[asyncio.Task[bool]] = []

                async def slow(chat_id: int, user_id: int) -> None:
                    tasks.append(asyncio.create_task(
                        onboarding.mark_member_departed(-100, OTHER_ID, datetime.now(timezone.utc), kicked=kicked)
                    ))
                    await asyncio.sleep(0.2)
                    await works(chat_id, user_id)

                onboarding.gateway.restrict_until_verified = slow
                _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                self.assertEqual(await asyncio.gather(*tasks), [True])
                onboarding.gateway.send_group_vps_challenge.assert_not_awaited()
                if not kicked:  # the ban has the last word, or the restriction would undo it
                    self.assertEqual(calls, ["hold", "ban"])
                    continue
                self.assertEqual(calls, ["hold"])
                onboarding.gateway.restrict_until_verified = works
                callback = await self._joined(onboarding)  # let in again
                self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                self.assertNotIn(OTHER_ID, self.muted_until)  # what landed late was ours, no other mute

    async def test_removed_member_is_verified_again(self) -> None:
        for passed in ("finished", "unfinished", "observing", "removed while releasing"):
            with self.subTest(passed=passed):
                self._forget()
                onboarding, calls = self._onboarding()
                old = await self._joined(onboarding)
                works = onboarding.gateway.release_member
                kick = lambda at=None: self._handled(onboarding, self.MEMBER, self.KICKED, at=at)

                async def interrupted(chat_id: int, user_id: int) -> None:
                    if passed == "unfinished":
                        raise RuntimeError("temporary")
                    if passed == "removed while releasing":
                        await kick()
                    await works(chat_id, user_id)

                onboarding.gateway.release_member = interrupted
                self.assertTrue((await onboarding.verify_group_challenge(old, OTHER_ID)).accepted)
                onboarding.gateway.release_member = works
                if passed == "removed while releasing":  # the late result leaves that card alone
                    card = onboarding.gateway.replace_group_verification_message.await_args.args[4]
                    self.assertEqual(card, onboarding.GROUP_CHALLENGE_REMOVED_TEXT)
                if passed == "observing":
                    self.assertTrue(onboarding.mark_first_message(-100, OTHER_ID, datetime.now(timezone.utc)))
                state = self.repo.onboarding_state(-100, OTHER_ID)
                await kick(datetime.now(timezone.utc) - timedelta(minutes=5))  # about an earlier membership
                self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), state)
                await kick()
                await kick()
                self.muted_until.clear()
                calls.clear()
                onboarding = OnboardingService(self.repo, onboarding.gateway)
                self.assertEqual(await self._finish_decisions(onboarding), 0)
                await self._handled(onboarding, self.KICKED, self.LEFT)
                await self._handled(onboarding, self.LEFT, self.MEMBER, actor=OTHER_ID)
                self.assertEqual((calls, self.muted_until[OTHER_ID]), (["hold"], FOREVER))  # and no ban of ours
                self.assertFalse((await onboarding.verify_group_challenge(old, OTHER_ID)).accepted)
                self.assertEqual(await self._finish_decisions(onboarding), 0)
                self.assertEqual(calls, ["hold"])
                new = self._right_answer(onboarding)
                self.assertTrue((await onboarding.verify_group_challenge(new, OTHER_ID)).accepted)
                self.assertEqual((calls, self.muted_until), (["hold", "release"], {}))

    async def test_mute_set_after_a_removal_is_not_taken_for_the_old_hold(self) -> None:
        """A removal ends our restriction, so a permanent one found later is somebody else's."""
        onboarding, calls = self._onboarding()
        callback = await self._joined(onboarding)
        works = onboarding.gateway.release_member
        onboarding.gateway.release_member = AsyncMock(side_effect=RuntimeError("temporary"))
        _ = await onboarding.verify_group_challenge(callback, OTHER_ID)
        onboarding.gateway.release_member = works
        await self._handled(onboarding, self.MUTED, self.KICKED)
        self.muted_until[OTHER_ID] = FOREVER  # not reported to the Bot
        callback = await self._joined(onboarding)
        self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
        self.assertEqual((calls, self.muted_until[OTHER_ID]), (["hold", "hold"], FOREVER))

    async def test_removal_does_not_lift_a_moderation_ban(self) -> None:
        onboarding, calls = self._onboarding()
        callback = await self._joined(onboarding)
        _ = await onboarding.verify_group_challenge(callback, OTHER_ID)
        self.repo.block_user(OTHER_ID, "spam", datetime.now(timezone.utc).isoformat())
        await self._handled(onboarding, self.MEMBER, self.KICKED, actor=BOT_ID)
        calls.clear()
        await self._handled(onboarding, self.LEFT, self.MEMBER, actor=OTHER_ID)
        self.assertEqual(calls, ["ban"])

    async def test_change_reported_during_the_first_lookup_is_not_overwritten(self) -> None:
        two_hours = (datetime.now(timezone.utc) + timedelta(hours=2)).replace(microsecond=0)
        for how in ("answer", "refuse"):
            for case in ("forever", "two hours", "unmuted", "again and again", "old report", "reported late"):
                with self.subTest(how=how, case=case):
                    self._forget()
                    onboarding, calls = self._onboarding()
                    ban = self._removal(onboarding, landed=True, error=None)
                    if case == "unmuted":
                        self.muted_until[OTHER_ID] = two_hours
                    changed_at: list[datetime] = []

                    async def change() -> None:
                        changed_at.append(datetime.now(timezone.utc))
                        if case == "unmuted":
                            self.muted_until.clear()
                        elif case != "old report":
                            self.muted_until[OTHER_ID] = two_hours if case == "two hours" else FOREVER
                        if case == "reported late":
                            await asyncio.sleep(1.1)  # the lookup takes this long
                            return
                        await self._handled(
                            onboarding, *((self.MUTED, self.MEMBER) if case == "unmuted" else (self.MEMBER, self.MUTED)),
                            at=changed_at[0] - timedelta(minutes=5 if case == "old report" else 0),
                        )

                    looked = self._during_lookup(onboarding, *[change] * (9 if case == "again and again" else 1))
                    _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                    if case == "reported late":
                        await self._handled(onboarding, self.MEMBER, self.MUTED, at=changed_at[0])
                    self.assertEqual(calls, [] if case == "forever" else ["hold"])
                    self.assertEqual(self.muted_until[OTHER_ID], FOREVER)  # no end while the question is open
                    self.assertEqual(len(looked), 3 if case == "again and again" else 1)
                    calls.clear()
                    self._during_lookup(onboarding)
                    _ = await self._settle_verification(onboarding, how, self._right_answer(onboarding))
                    if how == "refuse":
                        # As after every change that was reported during the verification.
                        self.assertEqual(ban.await_count, int(case not in {"forever", "reported late"}))
                        continue
                    self.assertEqual(calls, {
                        "two hours": ["restore"], "unmuted": ["release"], "old report": ["release"],
                    }.get(case, []))
                    self.assertEqual(self.muted_until.get(OTHER_ID), {
                        "two hours": two_hours, "unmuted": None, "old report": None,
                    }.get(case, FOREVER))

    async def test_change_reported_during_the_lookup_of_a_retry(self) -> None:
        for gone in (False, True):
            with self.subTest(gone=gone):
                self._forget()
                onboarding, calls = self._onboarding()
                works = onboarding.gateway.restrict_until_verified
                onboarding.gateway.restrict_until_verified = AsyncMock(side_effect=RuntimeError("no rights"))
                with self.assertRaisesRegex(RuntimeError, "no rights"):
                    _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                onboarding.gateway.restrict_until_verified = works

                async def change() -> None:
                    if gone:
                        await self._handled(onboarding, self.MEMBER, self.KICKED)
                        return
                    self.muted_until[OTHER_ID] = FOREVER
                    await self._handled(onboarding, self.MEMBER, self.MUTED)

                _ = self._during_lookup(onboarding, change)
                _ = self.repo.execute_write("UPDATE member_onboarding SET updated_at=%s", (
                    (datetime.now(timezone.utc) - timedelta(minutes=3)).isoformat(),
                ))
                resumed = await onboarding.resume_undelivered_group_challenges(frozenset({-100}))
                self.assertEqual((resumed, calls), (int(not gone), []))
                self.assertEqual(onboarding.gateway.send_group_vps_challenge.await_count, int(not gone))
                if not gone:
                    answer = self._right_answer(onboarding)
                    self.assertTrue((await onboarding.verify_group_challenge(answer, OTHER_ID)).accepted)
                    self.assertEqual((calls, self.muted_until[OTHER_ID]), ([], FOREVER))

    async def test_banned_member_is_not_restricted_instead(self) -> None:
        onboarding, calls = self._onboarding()
        onboarding.gateway.active_mute_until = AsyncMock(side_effect=LookupError("banned"))
        _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
        self.assertEqual((calls, onboarding.gateway.send_group_vps_challenge.await_count), ([], 0))

    async def _unclear(self, edit_error: Exception | None) -> tuple[OnboardingService, list[str]]:
        """Pass a verification that began while Telegram could not say what was in force."""
        self._forget()
        onboarding, calls = self._onboarding()
        self.mute_lookup.side_effect = RuntimeError("lookup failed")
        onboarding.gateway.active_mute_until = self.mute_lookup
        callback = await self._joined(onboarding)
        self.mute_lookup.side_effect = self._current_mute
        onboarding.gateway.replace_group_verification_message.side_effect = edit_error
        self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
        self.assertIsNone(self._token_hash())
        calls.clear()
        return onboarding, calls

    def _review(self) -> dict[str, object]:
        row = self.repo.query_one(
            "SELECT verification_review_at AS due, verification_review_attempts AS attempts,"
            " verification_message_id AS message FROM member_onboarding"
        )
        assert row is not None
        return row

    async def _next_review(self, onboarding: OnboardingService) -> None:
        """Let the pause before the next try pass."""
        _ = self.repo.execute_write(
            "UPDATE member_onboarding SET verification_review_at=%s WHERE verification_review_at IS NOT NULL",
            (datetime.now(timezone.utc).isoformat(),),
        )
        self.assertEqual(await onboarding.resume_unfinished_group_decisions(frozenset({-100})), 0)

    async def test_review_notice_is_repeated_until_it_arrives(self) -> None:
        for error, posted in (
            (TimeoutError(), False), (RuntimeError("Bad Request: message to edit not found"), True),
            (RuntimeError("Bad Request: message can't be edited"), True),
            (RuntimeError("Bad Request: message is not modified"), False),
        ):
            with self.subTest(error=error):
                onboarding, calls = await self._unclear(TimeoutError())
                edits = onboarding.gateway.replace_group_verification_message
                sends = onboarding.gateway.send_verification_review
                restarted = OnboardingService(self.repo, onboarding.gateway)
                edits.reset_mock()
                self.assertEqual(await restarted.resume_unfinished_group_decisions(frozenset({-100})), 0)
                edits.assert_not_awaited()  # not before its pause is over
                pauses = []
                for _ in range(8):
                    await self._next_review(restarted)
                    due = self._review()["due"]
                    due = due if isinstance(due, datetime) else datetime.fromisoformat(str(due))
                    pauses.append(round((due - datetime.now(timezone.utc)).total_seconds() / 60))
                self.assertEqual(pauses, [2, 4, 8, 16, 32, 60, 60, 60])
                self.assertEqual(edits.await_count, 8)
                edits.side_effect = error if not isinstance(error, TimeoutError) else None
                if posted:
                    sends.side_effect = RuntimeError("send failed")
                    await self._next_review(restarted)
                    self.assertIsNotNone(self._review()["due"])
                    sends.side_effect = None
                sends.reset_mock()
                edits.reset_mock()
                # Two instances at once, and once more later: it is shown exactly once.
                _ = self.repo.execute_write(
                    "UPDATE member_onboarding SET verification_review_at=%s", (datetime.now(timezone.utc).isoformat(),)
                )
                _ = await asyncio.gather(*(
                    OnboardingService(self.repo, onboarding.gateway).resume_unfinished_group_decisions(
                        frozenset({-100})
                    ) for _ in range(2)
                ))
                await self._next_review(restarted)
                self.assertEqual((edits.await_count, sends.await_count), (1, int(posted)))
                self.assertIn("请管理员核实", edits.await_args.args[4])
                if posted:
                    self.assertIn("请管理员核实", sends.await_args.args[3])
                self.assertEqual((self._review()["due"], self._review()["message"]), (None, 70 if posted else 55))
                self.assertEqual((calls, self.muted_until[OTHER_ID]), ([], FOREVER))  # moderation is not repeated

    async def test_review_notice_seen_by_two_instances_is_shown_once(self) -> None:
        onboarding, _ = await self._unclear(TimeoutError())
        edits = onboarding.gateway.replace_group_verification_message
        edits.side_effect = None
        edits.reset_mock()
        now = datetime.now(timezone.utc).isoformat()
        _ = self.repo.execute_write("UPDATE member_onboarding SET verification_review_at=%s", (now,))
        due = self.repo.due_verification_reviews(now, frozenset({-100}))
        self.assertEqual(len(due), 1)
        for _ in range(2):  # both read the list before either took it on
            await onboarding._deliver_review(*due[0], recheck=True)
        edits.assert_awaited_once()

    async def test_review_notice_ends_when_nobody_needs_it(self) -> None:
        for case in ("unmuted", "unmuted, reported", "muted anew, reported", "left", "removed", "other group"):
            with self.subTest(case=case):
                onboarding, calls = await self._unclear(TimeoutError())
                edits = onboarding.gateway.replace_group_verification_message
                edits.side_effect = None
                edits.reset_mock()
                if case.startswith("unmuted"):
                    self.muted_until.clear()
                if case.endswith("reported"):
                    await self._handled(
                        onboarding, self.MUTED, self.MEMBER if case.startswith("unmuted") else self.MUTED
                    )
                if case in {"left", "removed"}:
                    await self._handled(
                        onboarding, self.MUTED, self.KICKED if case == "removed" else self.MUTED_OUTSIDE,
                        actor=99 if case == "removed" else OTHER_ID,
                    )
                    self.assertIn("再次入群", edits.await_args.args[4])  # nothing left to check on the old card
                if case == "other group":
                    _ = self.repo.execute_write("UPDATE member_onboarding SET verification_review_at=%s", (
                        datetime.now(timezone.utc).isoformat(),
                    ))
                    _ = await onboarding.resume_unfinished_group_decisions(frozenset({-200}))
                    self.assertIsNotNone(self._review()["due"])
                else:
                    await self._next_review(onboarding)
                    self.assertIsNone(self._review()["due"])
                self.assertFalse(any("请管理员核实" in call.args[4] for call in edits.await_args_list))
                onboarding.gateway.send_verification_review.assert_not_awaited()
                self.assertEqual(calls, [])

    async def test_unclear_restriction_stays_unclear_after_coming_back(self) -> None:
        onboarding, calls = await self._unclear(None)
        self.assertIsNone(self._review()["due"])
        await self._handled(onboarding, self.MUTED, self.MUTED_OUTSIDE, actor=OTHER_ID)
        callback = await self._joined(onboarding)
        result = await onboarding.verify_group_challenge(callback, OTHER_ID)
        self.assertIn("核实", result.reason)
        self.assertEqual((calls, self.muted_until[OTHER_ID]), (["hold"], FOREVER))

    async def test_review_covered_by_a_late_edit_is_shown_again(self) -> None:
        onboarding, _ = await self._unclear(None)
        edits = onboarding.gateway.replace_group_verification_message
        edits.reset_mock()
        await onboarding._handle_unregistered_group_challenge(-100, OTHER_ID, 55)
        await self._next_review(onboarding)
        self.assertEqual([("请管理员核实" in call.args[4]) for call in edits.await_args_list], [True])
        self.assertEqual(self.repo.due_message_deletions("9999-01-01T00:00:00+00:00"), [])

    async def test_gateway_posts_the_review_with_the_member(self) -> None:
        bot = Mock(send_message=AsyncMock(return_value=Mock(message_id=9)))
        gateway = AiogramGateway(bot, self.repo)
        self.assertEqual(await gateway.send_verification_review(-100, OTHER_ID, "alice", "核实"), 9)
        self.assertIn(str(OTHER_ID), bot.send_message.await_args.args[1])
        self.assertIsNotNone(bot.send_message.await_args.kwargs["reply_markup"])

    # --- eleventh review ----------------------------------------------------------------------

    @staticmethod
    def _seconds_ago(seconds: int) -> datetime:
        return datetime.now(timezone.utc).replace(microsecond=0) - timedelta(seconds=seconds)

    async def _applied(self, onboarding: OnboardingService) -> str:
        """Ask to join and return the token of the first stage."""
        gateway = onboarding.gateway
        gateway.send_join_verification = AsyncMock()
        gateway.send_manual_join_welcome = AsyncMock()
        gateway.approve_join_request = AsyncMock()
        gateway.is_group_member.return_value = False
        onboarding.join_verify_url = "https://example.test/verify/"
        pending = await onboarding.start(JoinRequestInput(
            chat_id=-100, user_id=OTHER_ID, user_chat_id=OTHER_ID, requested_at=self._seconds_ago(5), username="m",
        ))
        return str(pending.callback_data).split("session=")[1]

    async def _maintain(self, onboarding: OnboardingService, minutes: int = 3) -> int:
        """One round of the background, after the pause that leaves running handlers alone."""
        _ = self.repo.execute_write("UPDATE member_onboarding SET updated_at=%s", (
            (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(),
        ))
        return await onboarding.resume_undelivered_group_challenges(frozenset({-100}))

    def _cards(self, onboarding: OnboardingService) -> int:
        return onboarding.gateway.send_group_vps_challenge.await_count

    async def test_second_stage_begins_although_the_admission_was_cut_off(self) -> None:
        for manual in (False, True):
            for reported in ("join", "join twice at once", "nothing"):
                with self.subTest(manual=manual, reported=reported):
                    self._forget()
                    onboarding, calls = self._onboarding()
                    gateway = onboarding.gateway
                    token = await self._applied(onboarding)
                    joined = self._join_now(OTHER_ID)
                    step = gateway.send_manual_join_welcome if manual else gateway.approve_join_request
                    step.side_effect = asyncio.CancelledError
                    with self.assertRaises(asyncio.CancelledError):
                        _ = await (
                            onboarding.start_direct_join(joined) if manual else onboarding.verify_token(token, OTHER_ID)
                        )
                    step.side_effect = None
                    gateway.is_group_member.return_value = True
                    onboarding = OnboardingService(self.repo, gateway)
                    if reported == "nothing":
                        self.assertEqual(await onboarding.resume_undelivered_group_challenges(frozenset({-100})), 0)
                        self.assertEqual(calls, [])  # not while its handler may still be running
                        self.assertEqual(await self._maintain(onboarding), 1)
                    else:
                        _ = await asyncio.gather(*(
                            onboarding.start_direct_join(joined) for _ in range(1 if reported == "join" else 2)
                        ))
                    self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1))
                    # Neither a repeated join nor the background asks somebody again who has passed.
                    answer = self._right_answer(onboarding)
                    self.assertTrue((await onboarding.verify_group_challenge(answer, OTHER_ID)).accepted)
                    _ = await onboarding.start_direct_join(joined)
                    self.assertEqual(await self._maintain(onboarding), 0)
                    self.assertEqual((calls, self._cards(onboarding)), (["hold", "release"], 1))
                    self.assertEqual(gateway.approve_join_request.await_count, int(not manual))

    async def test_join_reported_before_the_approval_is_answered(self) -> None:
        for answer in ("accepted", "lost", "passed meanwhile"):
            with self.subTest(answer=answer):
                self._forget()
                onboarding, calls = self._onboarding()
                gateway = onboarding.gateway
                token = await self._applied(onboarding)

                async def approve(*_: object) -> None:
                    gateway.is_group_member.return_value = True
                    _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                    if answer == "passed meanwhile":
                        _ = await onboarding.verify_group_challenge(self._right_answer(onboarding), OTHER_ID)
                    if answer == "lost":
                        raise TimeoutError

                gateway.approve_join_request = approve
                self.assertTrue((await onboarding.verify_token(token, OTHER_ID)).accepted)
                self.assertEqual(self._cards(onboarding), 1)
                self.assertEqual(calls, ["hold", "release"] if answer == "passed meanwhile" else ["hold"])
                self.assertEqual(await self._maintain(onboarding, 0), 0)

    async def test_cut_off_approval_of_somebody_who_is_not_in_the_group(self) -> None:
        for approval, state, cards in (
            (None, OnboardingState.SECONDARY_VERIFICATION_PENDING, 1),  # it had never been sent
            (RuntimeError("HIDE_REQUESTER_MISSING"), OnboardingState.DECLINED, 0),  # withdrawn or refused
            (TimeoutError(), OnboardingState.PENDING_FIRST_MESSAGE, 0),  # not known, so tried again
        ):
            with self.subTest(approval=approval):
                self._forget()
                onboarding, calls = self._onboarding()
                token = await self._applied(onboarding)
                approve = onboarding.gateway.approve_join_request
                approve.side_effect = asyncio.CancelledError
                with self.assertRaises(asyncio.CancelledError):
                    _ = await onboarding.verify_token(token, OTHER_ID)
                approve.side_effect = approval
                self.assertEqual(await self._maintain(onboarding), cards)
                self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), state)
                self.assertEqual((calls, self._cards(onboarding)), (["hold"] * cards, cards))
                approve.side_effect = None
                self.assertEqual(await self._maintain(onboarding), int(isinstance(approval, TimeoutError)))

    async def test_cut_off_admission_ends_without_a_member(self) -> None:
        for case in ("left unseen", "left", "removed", "lookup down", "blocked"):
            with self.subTest(case=case):
                self._forget()
                onboarding, calls = self._onboarding()
                gateway = onboarding.gateway
                _ = await self._applied(onboarding)
                gateway.send_manual_join_welcome.side_effect = asyncio.CancelledError
                with self.assertRaises(asyncio.CancelledError):
                    _ = await onboarding.start_direct_join(self._join_now(OTHER_ID))
                if case in {"left", "removed"}:
                    await self._handled(onboarding, self.MEMBER, self.KICKED if case == "removed" else self.LEFT)
                    self.assertFalse(self.repo.challenge_owed(-100, OTHER_ID))
                if case == "blocked":
                    self.repo.block_user(OTHER_ID, "spam", datetime.now(timezone.utc).isoformat())
                    gateway.is_group_member.return_value = True
                if case == "lookup down":
                    gateway.is_group_member.side_effect = RuntimeError("network")
                self.assertEqual(await self._maintain(onboarding), 0)
                self.assertEqual((calls, self._cards(onboarding)), (["ban"] if case == "blocked" else [], 0))
                self.assertEqual(self.repo.challenge_owed(-100, OTHER_ID), case == "lookup down")
                gateway.approve_join_request.assert_not_awaited()
                gateway.is_group_member.side_effect = None

    async def test_removal_reported_after_the_member_came_back_unanswered(self) -> None:
        for how in ("reported", "cut off", "left on their own"):
            with self.subTest(how=how):
                self._forget()
                onboarding, calls = self._onboarding()
                await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(30), actor=OTHER_ID)
                old = self._right_answer(onboarding)
                calls.clear()
                self.muted_until.clear()
                await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(10), actor=OTHER_ID)
                self.assertEqual(calls, [])
                if how == "left on their own":  # still counts as failing, with the usual ban
                    await self._handled(onboarding, self.MUTED, self.LEFT, at=self._seconds_ago(20), actor=OTHER_ID)
                    self.assertEqual((calls, self._cards(onboarding)), (["ban"], 1))
                    continue
                removed = lambda: self._handled(onboarding, self.MUTED, self.KICKED, at=self._seconds_ago(20))
                if how == "cut off":
                    with patch.object(onboarding, "start_direct_join", side_effect=asyncio.CancelledError):
                        with self.assertRaises(asyncio.CancelledError):
                            await removed()
                    self.assertEqual(await self._maintain(onboarding), 1)
                else:
                    await removed()
                await removed()  # reported twice
                self.assertEqual((calls, self._cards(onboarding)), (["hold"], 2))
                self.assertEqual(self.muted_until[OTHER_ID], FOREVER)
                self.assertFalse((await onboarding.verify_group_challenge(old, OTHER_ID)).accepted)
                new = self._right_answer(onboarding)
                self.assertTrue((await onboarding.verify_group_challenge(new, OTHER_ID)).accepted)
                self.assertEqual((calls, self.muted_until), (["hold", "release"], {}))

    async def test_pass_confirmed_twice_is_carried_out_once(self) -> None:
        for prior, text in (
            ("unknown", OnboardingService.GROUP_CHALLENGE_UNCLEAR_TEXT),
            ("forever", OnboardingService.GROUP_CHALLENGE_KEPT_TEXT),
            ("none", OnboardingService.GROUP_CHALLENGE_WELCOME_TEXT),
        ):
            for first, second in (("answer", "answer"), ("approve", "approve"), ("answer", "background"),
                                  ("background", "answer")):
                with self.subTest(prior=prior, first=first, second=second):
                    self._forget()
                    onboarding, calls = self._onboarding()
                    if prior == "forever":
                        self.muted_until[OTHER_ID] = FOREVER
                    if prior == "unknown":
                        onboarding.gateway.active_mute_until = AsyncMock(side_effect=RuntimeError("outage"))
                    callback = await self._joined(onboarding)
                    if first == "background":
                        await self._interrupted(onboarding, callback.split(":")[1], "approve")
                    calls.clear()
                    edits = onboarding.gateway.replace_group_verification_message
                    edits.reset_mock()
                    others: list[asyncio.Task[Any]] = []

                    def settle(how: str) -> Any:
                        if how == "background":
                            return self._finish_decisions(OnboardingService(self.repo, onboarding.gateway))
                        return self._settle_verification(onboarding, how, callback)

                    async def again() -> None:
                        others.append(asyncio.create_task(settle(second)))
                        await asyncio.sleep(0.05)

                    _ = self._during_lookup(onboarding, again)
                    _ = await settle(first)
                    result = await others[0]
                    if second != "background":
                        self.assertTrue(result.accepted)
                    self.assertEqual([call.args[4] for call in edits.await_args_list], [text])
                    self.assertEqual(calls, ["release"] if prior == "none" else [])
                    self.assertEqual(self.muted_until.get(OTHER_ID), None if prior == "none" else FOREVER)

    async def test_membership_that_ends_during_the_release_lookup_gets_no_request(self) -> None:
        for kicked in (True, False):
            for prior in (None, timedelta(hours=2)):
                for how in ("answer", "approve", "background"):
                    with self.subTest(kicked=kicked, prior=prior, how=how):
                        self._forget()
                        onboarding, calls = self._onboarding()
                        if prior is not None:
                            self.muted_until[OTHER_ID] = datetime.now(timezone.utc).replace(microsecond=0) + prior
                        callback = await self._joined(onboarding)
                        if how == "background":
                            await self._interrupted(onboarding, callback.split(":")[1], "approve")
                        calls.clear()

                        async def leave() -> None:
                            await self._handled(
                                onboarding, self.MUTED, self.KICKED if kicked else self.MUTED_OUTSIDE,
                                actor=99 if kicked else OTHER_ID,
                            )

                        _ = self._during_lookup(onboarding, leave)
                        if how == "background":
                            self.assertEqual(await self._finish_decisions(onboarding), 0)
                        else:
                            self.assertFalse((await self._settle_verification(onboarding, how, callback)).accepted)
                        self.assertEqual(calls, [])
                        self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.DECLINED)
                        card = onboarding.gateway.replace_group_verification_message.await_args.args[4]
                        self.assertIn("再次入群", card)
                        self.assertEqual(self.repo.query_all("SELECT * FROM member_pending_writes"), [])

    async def test_join_from_before_the_last_departure_is_ignored(self) -> None:
        for first in ("passed", "never seen", "left on their own"):
            with self.subTest(first=first):
                self._forget()
                onboarding, calls = self._onboarding()
                report = lambda old, new, ago: self._handled(onboarding, old, new, at=self._seconds_ago(ago))
                cards = 0
                if first != "never seen":
                    await report(self.LEFT, self.MEMBER, 30)
                    _ = await onboarding.verify_group_challenge(self._right_answer(onboarding), OTHER_ID)
                    cards = 1
                await report(self.MEMBER, self.LEFT if first == "left on their own" else self.KICKED, 20)
                await report(self.MEMBER, self.LEFT, 25)  # an older one does not move it back
                calls.clear()
                await report(self.LEFT, self.MEMBER, 30)
                outcome = await onboarding.start_direct_join(  # the service message about the same join
                    DirectJoinInput(chat_id=-100, user_id=OTHER_ID, joined_at=self._seconds_ago(22))
                )
                self.assertIsNone(outcome.callback_data)
                self.assertEqual((calls, self._cards(onboarding)), ([], cards))
                await report(self.LEFT, self.MEMBER, 10)  # really back
                self.assertEqual((calls, self._cards(onboarding)), (["hold"], cards + 1))

    async def test_join_in_the_second_of_the_departure_is_looked_up(self) -> None:
        for member in (True, False, RuntimeError("network")):
            with self.subTest(member=member):
                self._forget()
                onboarding, calls = self._onboarding()
                at = self._seconds_ago(5)
                await self._handled(onboarding, self.MEMBER, self.KICKED, at=at)
                lookup = onboarding.gateway.is_group_member
                if isinstance(member, Exception):
                    lookup.side_effect = member
                    with self.assertRaisesRegex(RuntimeError, "network"):  # so that the report comes again
                        await self._handled(onboarding, self.LEFT, self.MEMBER, at=at)
                    lookup.side_effect = None
                    lookup.return_value = member = True
                lookup.return_value = member
                await self._handled(onboarding, self.LEFT, self.MEMBER, at=at)
                self.assertEqual((calls, self._cards(onboarding)), (["hold"] * member, int(member)))

    async def test_review_cancelled_while_it_is_prepared_is_not_shown(self) -> None:
        for moment in ("recheck", "edit"):
            for case in ("unmuted", "left"):
                with self.subTest(moment=moment, case=case):
                    onboarding, calls = await self._unclear(TimeoutError())
                    edits = onboarding.gateway.replace_group_verification_message
                    edits.side_effect = None
                    edits.reset_mock()

                    async def handled() -> None:
                        if case == "unmuted":
                            self.muted_until.clear()
                            await self._handled(onboarding, self.MUTED, self.MEMBER)
                        else:
                            await self._handled(onboarding, self.MUTED, self.MUTED_OUTSIDE, actor=OTHER_ID)

                    if moment == "recheck":
                        _ = self._during_lookup(onboarding, handled)
                    else:
                        async def gone(*args: Any) -> None:
                            if "请管理员核实" in args[4]:
                                await handled()
                                raise RuntimeError("Bad Request: message to edit not found")

                        edits.side_effect = gone
                    await self._next_review(onboarding)
                    onboarding.gateway.send_verification_review.assert_not_awaited()
                    texts = [call.args[4] for call in edits.await_args_list]
                    self.assertEqual(sum("请管理员核实" in text for text in texts), int(moment == "edit"))
                    self.assertIn("再次入群" if case == "left" else "欢迎加入", texts[-1])
                    self.assertEqual((self._review()["due"], calls), (None, []))

    # --- twelfth review -----------------------------------------------------------------------

    def _left(self, onboarding: OnboardingService, how: str, at: datetime | None = None) -> Any:
        kicked = how == "removed"
        return self._handled(
            onboarding, self.MEMBER, self.KICKED if kicked else self.LEFT,
            at=at or self._seconds_ago(0), actor=99 if kicked else OTHER_ID,
        )

    async def _applied_again(self, onboarding: OnboardingService) -> str:
        pending = await onboarding.start(JoinRequestInput(
            chat_id=-100, user_id=OTHER_ID, user_chat_id=OTHER_ID, requested_at=self._seconds_ago(0), username="m",
        ))
        return str(pending.callback_data).split("session=")[1]

    async def _approval_cut_off(self, onboarding: OnboardingService) -> str:
        token = await self._applied(onboarding)
        approve = onboarding.gateway.approve_join_request
        approve.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            _ = await onboarding.verify_token(token, OTHER_ID)
        approve.side_effect = None
        approve.reset_mock()
        return token

    async def test_recovery_only_acts_for_the_admission_it_began_with(self) -> None:
        for moment in ("lookup", "approval", "lookup of a member"):
            for change in ("left", "removed", "applied again"):
                with self.subTest(moment=moment, change=change):
                    self._forget()
                    onboarding, calls = self._onboarding()
                    gateway = onboarding.gateway
                    _ = await self._approval_cut_off(onboarding)
                    new: list[str] = []

                    async def overtaken(*_: object) -> bool:
                        gateway.is_group_member.side_effect = gateway.approve_join_request.side_effect = None
                        if change == "applied again":
                            new.append(await self._applied_again(onboarding))
                        else:
                            await self._left(onboarding, change)
                        return moment == "lookup of a member"

                    waiting = gateway.approve_join_request if moment == "approval" else gateway.is_group_member
                    waiting.side_effect = overtaken
                    self.assertEqual(await self._maintain(onboarding), 0)
                    self.assertEqual(gateway.approve_join_request.await_count, int(moment == "approval"))
                    self.assertEqual((calls, self._cards(onboarding)), ([], 0))
                    self.assertIs(
                        self.repo.onboarding_state(-100, OTHER_ID),
                        OnboardingState.VERIFICATION_PENDING if new else OnboardingState.DECLINED,
                    )
                    if new:  # still works, in both of its stages
                        self.assertTrue((await onboarding.verify_token(new[0], OTHER_ID)).accepted)
                        self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1))

    async def test_late_approval_answer_leaves_a_newer_application_alone(self) -> None:
        for answer in ("accepted", "failed"):
            for newer in ("applied", "approving", "asked"):
                with self.subTest(answer=answer, newer=newer):
                    self._forget()
                    onboarding, calls = self._onboarding()
                    gateway = onboarding.gateway
                    old = await self._applied(onboarding)
                    new: list[str] = []

                    async def approve(*_: object) -> None:
                        if answer == "accepted":
                            await self._left(onboarding, "left")
                        new.append(await self._applied_again(onboarding))
                        gateway.approve_join_request.side_effect = (
                            asyncio.CancelledError if newer == "approving" else None
                        )
                        if newer != "applied":
                            with contextlib.suppress(asyncio.CancelledError):
                                _ = await onboarding.verify_token(new[0], OTHER_ID)
                        if answer == "failed":
                            raise TimeoutError

                    gateway.approve_join_request.side_effect = approve
                    outcome = await onboarding.verify_token(old, OTHER_ID)
                    self.assertFalse(onboarding.has_current_initial_verification(old, OTHER_ID))
                    self.assertEqual(
                        onboarding.has_current_initial_verification(new[0], OTHER_ID), newer == "applied"
                    )
                    self.assertEqual(self.repo.challenge_owed(-100, OTHER_ID), newer == "approving")
                    asked = int(newer == "asked")
                    self.assertEqual((calls, self._cards(onboarding)), (["hold"] * asked, asked))
                    self.assertEqual(outcome.accepted, bool(asked))
                    if newer == "approving":  # and its own recovery is still owed
                        gateway.approve_join_request.side_effect = None
                        self.assertEqual(await self._maintain(onboarding), 1)
                        self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1))

    async def test_failed_approval_can_be_tried_again_with_the_same_button(self) -> None:
        onboarding, calls = self._onboarding()
        token = await self._applied(onboarding)
        onboarding.gateway.approve_join_request.side_effect = TimeoutError
        self.assertFalse((await onboarding.verify_token(token, OTHER_ID)).accepted)
        onboarding.gateway.approve_join_request.side_effect = None
        self.assertTrue((await onboarding.verify_token(token, OTHER_ID)).accepted)
        self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1))

    async def test_departure_during_the_welcome_ends_the_admission(self) -> None:
        for source in ("join report", "deadline"):
            for change in ("left", "removed", "left and came back", "applied again", "reported twice"):
                with self.subTest(source=source, change=change):
                    self._forget()
                    onboarding, calls = self._onboarding()
                    gateway = onboarding.gateway
                    _ = await self._applied(onboarding)
                    joined = replace(self._join_now(OTHER_ID), joined_at=self._seconds_ago(4))
                    new: list[str] = []

                    async def welcome(*_: object) -> None:
                        gateway.send_manual_join_welcome.side_effect = None
                        if change == "reported twice":
                            _ = await onboarding.start_direct_join(joined)
                            return
                        if source == "deadline":
                            await self._left(onboarding, "removed" if change == "removed" else "left")
                        else:
                            await self._left(
                                onboarding, "removed" if change == "removed" else "left", self._seconds_ago(3)
                            )
                        if change == "left and came back":
                            await self._handled(
                                onboarding, self.LEFT, self.MEMBER, actor=OTHER_ID,
                                at=datetime.now(timezone.utc) + timedelta(seconds=1),
                            )
                        if change == "applied again":
                            new.append(await self._applied_again(onboarding))

                    gateway.send_manual_join_welcome.side_effect = welcome
                    if source == "join report":
                        _ = await onboarding.start_direct_join(joined)
                    else:
                        gateway.is_group_member.return_value = True
                        if change == "applied again":
                            gateway.is_group_member.side_effect = [True, False]
                        _ = self.repo.execute_write(
                            "UPDATE member_onboarding SET verification_expires_at=%s", (self._seconds_ago(1).isoformat(),)
                        )
                        _ = await onboarding.expire_pending_verifications()
                        gateway.is_group_member.side_effect = None
                    asked = int(change in {"left and came back", "reported twice"})
                    self.assertEqual((calls, self._cards(onboarding)), (["hold"] * asked, asked))
                    self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), {
                        "left": OnboardingState.DECLINED, "removed": OnboardingState.DECLINED,
                        "applied again": OnboardingState.VERIFICATION_PENDING,
                    }.get(change, OnboardingState.SECONDARY_VERIFICATION_PENDING))
                    if new:
                        self.assertTrue(onboarding.has_current_initial_verification(new[0], OTHER_ID))

    async def test_newer_departure_while_the_same_second_is_looked_up(self) -> None:
        for how in ("left", "removed"):
            with self.subTest(how=how):
                self._forget()
                onboarding, calls = self._onboarding()
                at = self._seconds_ago(10)
                await self._left(onboarding, "removed", at)

                async def lookup(*_: object) -> bool:
                    onboarding.gateway.is_group_member.side_effect = None
                    await self._left(onboarding, how, self._seconds_ago(5))
                    return True

                onboarding.gateway.is_group_member.side_effect = lookup
                await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
                self.assertEqual((calls, self._cards(onboarding)), ([], 0))

    async def test_challenge_is_never_created_after_a_newer_departure(self) -> None:
        """The last word is in the write itself: another instance can record it at any moment."""
        joined_at = self._seconds_ago(10)
        for ago, rejoined, created in ((None, False, True), (15, False, True), (10, False, False),
                                       (10, True, True), (5, False, False)):
            with self.subTest(ago=ago, rejoined=rejoined):
                self._forget()
                if ago is not None:
                    left_at = joined_at + timedelta(seconds=10 - ago)
                    self.repo.record_member_departure(-100, OTHER_ID, left_at.isoformat())
                    if rejoined:
                        self.assertTrue(self.repo.confirm_same_second_rejoin(-100, OTHER_ID, left_at))
                self.repo.record_member_departure(-200, OTHER_ID, self._seconds_ago(0).isoformat())  # elsewhere
                self.assertEqual(self.repo.create_group_challenge(
                    chat_id=-100, user_id=OTHER_ID, username=None, token_hash="t", answer_index=0,
                    expires_at=self._seconds_ago(-60).isoformat(), now=self._seconds_ago(0).isoformat(),
                    verification_flow="direct_join", joined_at=joined_at, reported_join=True,
                ), created)

    async def test_repeated_departure_after_a_rejoin_in_the_same_second(self) -> None:
        for how in ("left", "removed"):
            for back in ("reported", "background"):
                for again in ("no", "yes", "unknown"):
                    with self.subTest(how=how, back=back, again=again):
                        self._forget()
                        onboarding, calls = self._onboarding()
                        lookup = onboarding.gateway.is_group_member
                        at = self._seconds_ago(8)
                        await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(20), actor=OTHER_ID)
                        _ = await onboarding.verify_group_challenge(self._right_answer(onboarding), OTHER_ID)
                        if back == "background":  # that join came first and was taken for the first one
                            _ = self.repo.execute_write("DELETE FROM member_joins", ())
                            await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
                        with patch.object(self.repo, "member_joined_after", side_effect=RuntimeError("database")):
                            with self.assertRaisesRegex(RuntimeError, "database"):
                                await self._left(onboarding, how, at)
                        calls.clear()
                        if back == "background":
                            self.assertEqual(await self._maintain(onboarding), 1)
                        else:
                            await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
                        self.assertEqual((calls, self._cards(onboarding)), (["hold"], 2))
                        if again == "unknown":
                            lookup.side_effect = RuntimeError("network")
                            with self.assertRaisesRegex(RuntimeError, "network"):  # so it is delivered again
                                await self._left(onboarding, how, at)
                            lookup.side_effect = None
                        lookup.return_value = again != "yes"  # really left once more
                        await self._left(onboarding, how, at)
                        if again == "yes":
                            self.assertEqual(calls, ["hold", "ban"] if how == "left" else ["hold"])
                            self.assertIsNot(
                                self.repo.onboarding_state(-100, OTHER_ID),
                                OnboardingState.SECONDARY_VERIFICATION_PENDING,
                            )
                            continue
                        self.assertEqual(calls, ["hold"])
                        answer = self._right_answer(onboarding)
                        self.assertTrue((await onboarding.verify_group_challenge(answer, OTHER_ID)).accepted)

    # --- thirteenth review --------------------------------------------------------------------

    async def _applied_at(self, onboarding: OnboardingService, ago: int) -> str | None:
        """An application from that many seconds ago arrives now; its token, if a link was sent."""
        pending = await onboarding.start(JoinRequestInput(
            chat_id=-100, user_id=OTHER_ID, user_chat_id=OTHER_ID, requested_at=self._seconds_ago(ago), username="m",
        ))
        return pending.callback_data and pending.callback_data.split("session=")[1]

    def _admissions(self) -> tuple[OnboardingService, list[str], Any]:
        self._forget()
        onboarding, calls = self._onboarding()
        gateway = onboarding.gateway
        for name in (
            "send_join_verification", "send_manual_join_welcome", "approve_join_request", "decline_join_request",
            "send_initial_verification_result",
        ):
            setattr(gateway, name, AsyncMock())
        gateway.is_group_member.return_value = False
        onboarding.join_verify_url = "https://example.test/verify/"
        return onboarding, calls, gateway

    def _block(self, *_: object, **__: object) -> None:
        self.repo.block_user(OTHER_ID, "moderation", datetime.now(timezone.utc).isoformat())

    async def test_account_blocked_since_applying_is_never_admitted(self) -> None:
        for moment in ("before the button", "during approval", "during approval, ban fails", "interrupted approval",
                       "approved by an administrator", "during the welcome", "during the hold", "deadline"):
            with self.subTest(moment=moment):
                onboarding, calls, gateway = self._admissions()
                token = str(await self._applied_at(onboarding, 5))
                approved, banned = 0, ["ban"]
                if moment == "before the button":
                    self._block()
                    gateway.decline_join_request.side_effect = TimeoutError
                    self.assertFalse((await onboarding.verify_token(token, OTHER_ID)).accepted)
                    self.assertTrue(onboarding.has_current_initial_verification(token, OTHER_ID))  # to be declined later
                    gateway.decline_join_request.side_effect = None
                    self.assertIs((await onboarding.verify_token(token, OTHER_ID)).state, OnboardingState.BANNED)
                    self.assertEqual(gateway.decline_join_request.await_count, 2)
                    banned = []
                elif moment.startswith("during approval"):
                    gateway.approve_join_request.side_effect = self._block
                    ban = gateway.ban_member
                    if moment.endswith("fails"):
                        gateway.ban_member = AsyncMock(side_effect=TimeoutError)
                    self.assertFalse((await onboarding.verify_token(token, OTHER_ID)).accepted)
                    if moment.endswith("fails"):
                        gateway.ban_member = ban
                        gateway.is_group_member.return_value = True
                        self.assertEqual(await self._maintain(onboarding), 0)
                    approved = 1
                elif moment == "interrupted approval":
                    gateway.approve_join_request.side_effect = asyncio.CancelledError
                    with self.assertRaises(asyncio.CancelledError):
                        _ = await onboarding.verify_token(token, OTHER_ID)
                    self._block()
                    self.assertEqual(await self._maintain(onboarding), 0)
                    self.assertFalse(self.repo.challenge_owed(-100, OTHER_ID))
                    approved, banned = 1, []  # not in the group
                elif moment == "deadline":
                    gateway.is_group_member.side_effect = lambda *_: self._block() or True
                    _ = await onboarding.expire_pending_verifications(datetime.now(timezone.utc) + timedelta(minutes=6))
                else:
                    if moment == "approved by an administrator":
                        self._block()
                    elif moment == "during the welcome":
                        gateway.send_manual_join_welcome.side_effect = self._block
                    else:
                        hold = gateway.restrict_until_verified

                        async def blocked_hold(chat_id: int, user_id: int) -> None:
                            await hold(chat_id, user_id)
                            self._block()

                        gateway.restrict_until_verified = blocked_hold
                        banned = ["hold", "ban"]
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(1), actor=OTHER_ID)
                self.assertEqual(
                    (gateway.approve_join_request.await_count, calls, self._cards(onboarding)), (approved, banned, 0)
                )
                self.assertEqual(gateway.send_manual_join_welcome.await_count, int(moment in {
                    "during the welcome", "during the hold",
                }))
                self.assertTrue(self.repo.is_user_blocked(OTHER_ID))
                if moment.startswith("during approval"):  # the report of that join comes later
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(0), actor=OTHER_ID)
                    self.assertEqual((set(calls), self._cards(onboarding)), ({"ban"}, 0))

    async def test_passing_does_not_release_an_account_that_was_blocked(self) -> None:
        for moment in ("before the answer", "during the lookup", "waiting for the background", "wrong answer",
                       "deadline", "hold lifted by an administrator"):
            for prior in ("none", "two hours"):
                with self.subTest(moment=moment, prior=prior):
                    onboarding, calls, gateway = self._admissions()
                    gateway.is_group_member.return_value = True
                    if prior != "none":
                        self.muted_until[OTHER_ID] = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(hours=2)
                    callback = await self._joined(onboarding)
                    calls.clear()
                    hours: list[int | None] = []

                    async def ban(_chat_id: int, _user_id: int, *, duration_hours: int | None = None) -> None:
                        calls.append("ban")
                        hours.append(duration_hours)

                    gateway.ban_member = ban
                    if moment == "during the lookup":
                        lookup = gateway.active_mute_until

                        async def looked_up(chat_id: int, user_id: int) -> datetime | None:
                            until = await lookup(chat_id, user_id)
                            self._block()
                            return until

                        gateway.active_mute_until = looked_up
                    elif moment == "waiting for the background":
                        gateway.active_mute_until = AsyncMock(side_effect=RuntimeError("network"))
                        self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                        gateway.active_mute_until = self.mute_lookup
                        self._block()
                        _ = self.repo.execute_write("UPDATE member_onboarding SET updated_at=%s, verification_decided_at=%s",
                                                    (self._seconds_ago(200).isoformat(),) * 2)
                        self.assertEqual(await onboarding.resume_unfinished_group_decisions(frozenset({-100})), 1)
                    else:
                        self._block()
                    if moment == "hold lifted by an administrator":
                        self.muted_until.clear()
                        self.assertTrue(self.repo.mark_verification_hold_replaced(-100, OTHER_ID, self._seconds_ago(-1)))
                    if moment == "deadline":
                        _ = await onboarding.expire_pending_verifications(
                            datetime.now(timezone.utc) + timedelta(minutes=5))
                    elif moment != "waiting for the background":
                        answer = callback if moment != "wrong answer" else (
                            callback[:-1] + str((int(callback[-1]) + 1) % 4))
                        self.assertFalse((await onboarding.verify_group_challenge(answer, OTHER_ID)).accepted)
                    if moment == "hold lifted by an administrator":
                        self.assertEqual(calls, [])  # their decision about this very member stands
                    else:
                        self.assertEqual((calls, hours), (["ban"], [None]))  # for good, as when joining
                    self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.DECLINED)
                    self.assertTrue(self.repo.is_user_blocked(OTHER_ID))

    async def test_administrator_has_to_unblock_before_passing_a_member(self) -> None:
        onboarding, calls, _ = self._admissions()
        callback = await self._joined(onboarding)
        self._block()
        outcome = await self._settle_verification(onboarding, "approve", callback)
        self.assertEqual((outcome.accepted, outcome.state, calls),
                         (False, OnboardingState.SECONDARY_VERIFICATION_PENDING, ["hold"]))
        self.assertIn("解除封禁", outcome.reason)
        _ = self.repo.unblock_user(OTHER_ID)
        self.assertTrue((await self._settle_verification(onboarding, "approve", callback)).accepted)
        self.assertEqual(calls, ["hold", "release"])

    async def test_older_application_changes_nothing(self) -> None:
        for ago in (100, 3600):
            for state in ("applied", "approving", "asked", "passed", "refused by the guard", "left", "failed", "blocked"):
                with self.subTest(ago=ago, state=state):
                    onboarding, _, gateway = self._admissions()
                    token = str(await self._applied_at(onboarding, 5))
                    if state == "approving":
                        gateway.approve_join_request.side_effect = asyncio.CancelledError
                        with self.assertRaises(asyncio.CancelledError):
                            _ = await onboarding.verify_token(token, OTHER_ID)
                    elif state in {"asked", "passed", "left"}:
                        _ = await onboarding.verify_token(token, OTHER_ID)
                        if state == "passed":
                            _ = await onboarding.verify_group_challenge(self._right_answer(onboarding), OTHER_ID)
                        if state == "left":
                            await self._left(onboarding, "removed")
                    elif state == "failed":
                        _ = await onboarding.fail_initial_verification(token, OTHER_ID)
                    elif state == "refused by the guard":
                        _ = self.repo.execute_write("DELETE FROM member_onboarding", ())
                    elif state == "blocked":
                        self._block()
                    before = self.repo.query_all("SELECT * FROM member_onboarding", ())
                    events = self.repo.query_all("SELECT * FROM join_request_events", ())
                    gateway.decline_join_request.reset_mock()
                    self.assertIsNone(await self._applied_at(onboarding, ago))
                    gateway.decline_join_request.assert_not_awaited()
                    self.assertEqual(gateway.send_join_verification.await_count, 1)
                    self.assertEqual(self.repo.query_all("SELECT * FROM member_onboarding", ()), before)
                    self.assertEqual(self.repo.query_all("SELECT * FROM join_request_events", ()), events)

    async def test_application_order_is_checked_in_the_write_and_before_a_late_decline(self) -> None:
        onboarding, _, gateway = self._admissions()
        new = str(await self._applied_at(onboarding, 5))
        with patch.object(self.repo, "join_request_superseded", return_value=False):
            self.assertIsNone(await self._applied_at(onboarding, 100))  # both came in at the same moment
        self.assertTrue(onboarding.has_current_initial_verification(new, OTHER_ID))
        gateway.decline_join_request.assert_not_awaited()

        onboarding, _, gateway = self._admissions()
        newer: list[str | None] = []

        async def rejected(*_: object) -> bool:
            patcher.stop()
            newer.append(await self._applied_at(onboarding, 5))
            return True

        patcher = patch.object(onboarding, "_rejection_blocks_join", side_effect=rejected)
        _ = patcher.start()
        self.assertIsNone(await self._applied_at(onboarding, 100))
        gateway.decline_join_request.assert_not_awaited()
        self.assertTrue(onboarding.has_current_initial_verification(str(newer[0]), OTHER_ID))

    async def test_newer_and_repeated_applications_still_count(self) -> None:
        onboarding, _, gateway = self._admissions()
        first = str(await self._applied_at(onboarding, 100))
        at = datetime.fromisoformat(str(self.repo.query_all("SELECT requested_at FROM join_request_events", ())[0]["requested_at"]))
        request = JoinRequestInput(chat_id=-100, user_id=OTHER_ID, user_chat_id=OTHER_ID, requested_at=at, username="m")
        again = str((await onboarding.start(request)).callback_data).split("session=")[1]  # its delivery is repeated
        self.assertFalse(onboarding.has_current_initial_verification(first, OTHER_ID))
        self.assertTrue(onboarding.has_current_initial_verification(again, OTHER_ID))
        request = replace(request, requested_at=self._seconds_ago(5))  # once: the clock goes on
        second = str((await onboarding.start(request)).callback_data).split("session=")[1]
        self.assertTrue(onboarding.has_current_initial_verification(second, OTHER_ID))
        # Once passed, the same report must not start it over either.
        gateway.approve_join_request.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            _ = await onboarding.verify_token(second, OTHER_ID)
        self.assertIsNone((await onboarding.start(request)).callback_data)
        self.assertTrue(self.repo.challenge_owed(-100, OTHER_ID))
        # Old, but nothing replaced it.
        onboarding, _, gateway = self._admissions()
        self.assertIsNone(await self._applied_at(onboarding, 3600))
        gateway.decline_join_request.assert_awaited_once()

    async def test_join_from_before_the_application_does_not_approve_it(self) -> None:
        for state in ("applied", "approving", "refused by the guard"):
            for ago, counts in ((100, False), (5, True), (2, True)):
                with self.subTest(state=state, ago=ago):
                    onboarding, calls, gateway = self._admissions()
                    token = str(await self._applied_at(onboarding, 5))
                    at = datetime.fromisoformat(str(
                        self.repo.query_all("SELECT requested_at FROM join_request_events", ())[0]["requested_at"]
                    )) + timedelta(seconds=5 - ago)
                    if state == "approving":
                        gateway.approve_join_request.side_effect = asyncio.CancelledError
                        with self.assertRaises(asyncio.CancelledError):
                            _ = await onboarding.verify_token(token, OTHER_ID)
                    elif state != "applied":
                        _ = self.repo.execute_write("DELETE FROM member_onboarding", ())
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
                    self.assertEqual((calls, self._cards(onboarding)), (["hold"] * counts, int(counts)))
                    if state == "applied":
                        self.assertEqual(onboarding.has_current_initial_verification(token, OTHER_ID), not counts)
                        self.assertEqual(gateway.send_manual_join_welcome.await_count, int(counts))
                    if state == "approving":
                        self.assertEqual(self.repo.challenge_owed(-100, OTHER_ID), not counts)

    async def test_join_order_is_checked_in_the_writes(self) -> None:
        onboarding, calls, _ = self._admissions()
        token = str(await self._applied_at(onboarding, 5))
        for row in (True, False):
            if not row:
                _ = self.repo.execute_write("DELETE FROM member_onboarding", ())
            with patch.object(self.repo, "applied_after", return_value=False):
                await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(100), actor=OTHER_ID)
            self.assertEqual((calls, self._cards(onboarding)), ([], 0))
            self.assertEqual(onboarding.has_current_initial_verification(token, OTHER_ID), row)

    async def test_deadline_lookup_only_counts_for_the_application_it_was_made_for(self) -> None:
        for member in (True, False):
            for change in ("nothing", "left", "applied again", "left and applied again", "delivered again"):
                with self.subTest(member=member, change=change):
                    onboarding, calls, gateway = self._admissions()
                    onboarding.verification_ttl_minutes = 1
                    # An older departure says nothing about this membership.
                    self.repo.record_member_departure(-100, OTHER_ID, self._seconds_ago(500).isoformat())
                    _ = await self._applied_at(onboarding, 100)
                    new: list[str] = []

                    async def lookup(*_: object) -> bool:
                        gateway.is_group_member.side_effect = None
                        if change.startswith("left"):
                            await self._left(onboarding, "left", self._seconds_ago(3))
                        if change.endswith("applied again"):
                            new.append(str(await self._applied_at(onboarding, 1)))
                        if change == "delivered again":
                            _ = self.repo.execute_write(
                                "UPDATE member_onboarding SET verification_token_hash=%s, verification_expires_at=%s",
                                (onboarding._token_hash("again"), self._seconds_ago(-60).isoformat()),
                            )
                            new.append("again")
                        return member

                    gateway.is_group_member.side_effect = lookup
                    _ = await onboarding.expire_pending_verifications()
                    asked = int(member and change == "nothing")
                    self.assertEqual((calls, self._cards(onboarding)), (["hold"] * asked, asked))
                    self.assertEqual(gateway.send_manual_join_welcome.await_count, asked)
                    self.assertEqual(
                        gateway.decline_join_request.await_count, int(not member and change == "nothing")
                    )
                    for token in new:
                        self.assertTrue(onboarding.has_current_initial_verification(token, OTHER_ID))
                    if change == "left":  # nothing is left to decline
                        gateway.is_group_member.return_value = False
                        _ = await onboarding.expire_pending_verifications()
                        gateway.decline_join_request.assert_not_awaited()
                        self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.DECLINED)

    async def test_late_answer_to_a_decline_leaves_a_newer_application_alone(self) -> None:
        for source in ("failed check", "deadline", "blocked"):
            for answer in ("done", "request not found", "network"):
                for newer in (True, False):
                    with self.subTest(source=source, answer=answer, newer=newer):
                        onboarding, _, gateway = self._admissions()
                        onboarding.verification_ttl_minutes = 1 if source == "deadline" else 5
                        old = str(await self._applied_at(onboarding, 100))
                        new: list[str] = []

                        async def decline(*_: object) -> None:
                            gateway.decline_join_request.side_effect = None
                            if source == "blocked":
                                _ = self.repo.unblock_user(OTHER_ID)
                            if newer:
                                new.append(str(await self._applied_at(onboarding, 1)))
                            if answer != "done":
                                raise RuntimeError(answer)

                        gateway.decline_join_request.side_effect = decline
                        if source == "deadline":
                            _ = await onboarding.expire_pending_verifications()
                        elif source == "blocked":
                            self._block()
                            self.assertFalse((await onboarding.verify_token(old, OTHER_ID)).accepted)
                        else:
                            self.assertFalse((await onboarding.fail_initial_verification(old, OTHER_ID)).accepted)
                        for token in new:
                            self.assertTrue(onboarding.has_current_initial_verification(token, OTHER_ID))
                            self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.VERIFICATION_PENDING)
                        self.assertEqual(
                            gateway.send_initial_verification_result.await_count,
                            int(source == "failed check" and not newer and answer != "network"),
                        )

    async def test_answer_only_counts_in_a_served_group_and_its_own(self) -> None:
        for allowed, clicked_in, counts in (
            ({-100}, -100, True), ({-200}, -100, False), (set[int](), -100, False), ({-100, -200}, -200, False),
            ({-100}, None, False),
        ):
            with self.subTest(allowed=allowed, clicked_in=clicked_in):
                onboarding, calls, _ = self._admissions()
                callback = await self._joined(onboarding)
                calls.clear()
                before = self.repo.query_all("SELECT * FROM member_onboarding", ())
                router = build_onboarding_router(Mock(), onboarding, frozenset(allowed), Mock(), bot_user_id=BOT_ID)
                handler = next(
                    handler.callback for handler in router.callback_query.handlers
                    if handler.callback.__name__ == "receive_group_vps_challenge"
                )
                event = SimpleNamespace(
                    data=callback, from_user=SimpleNamespace(id=OTHER_ID, username="m", full_name="M"), answer=AsyncMock(),
                    message=None if clicked_in is None else SimpleNamespace(chat=SimpleNamespace(id=clicked_in), message_id=55),
                )
                await handler(event)
                event.answer.assert_awaited_once()
                self.assertEqual(calls, ["release"] if counts else [])
                if not counts:
                    self.assertEqual(self.repo.query_all("SELECT * FROM member_onboarding", ()), before)
                    self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)  # served again

    async def test_mini_app_leaves_applications_for_other_groups_alone(self) -> None:
        for allowed in ({-100}, {-200}):
            for human in (True, False):
                with self.subTest(allowed=allowed, human=human):
                    onboarding, calls, gateway = self._admissions()
                    token = str(await self._applied_at(onboarding, 5))
                    turnstile = Mock(verify=AsyncMock(return_value=human))
                    app = build_webhook_app(
                        Settings(
                            telegram_bot_token="123:token", admin_user_ids=frozenset({1}), telegram_transport="webhook",
                            telegram_webhook_url="https://dashboard.example/telegram/webhook",
                            telegram_webhook_secret="test-only", allowed_group_ids=frozenset(allowed),
                        ),
                        FakeBot(), FakeDispatcher(), self.repo, onboarding=onboarding, turnstile=turnstile,  # type: ignore[arg-type]
                    )
                    client = TestClient(app)
                    self.addCleanup(client.close)
                    data = {"session_token": token, "init_data": "fixture"}
                    with patch("misakabot.webhook.verify_init_data", return_value=SimpleNamespace(user_id=OTHER_ID)):
                        status = client.post("/join-verify/api/session-status", json=data).status_code
                        done = client.post("/join-verify/api/complete", json={**data, "turnstile_token": "t"}).status_code
                    served = allowed == {-100}
                    self.assertEqual((status, done), (200, 200 if human else 403) if served else (409, 409))
                    self.assertEqual(turnstile.verify.await_count, int(served))
                    self.assertEqual(calls, ["hold"] if served and human else [])
                    self.assertEqual(gateway.approve_join_request.await_count, int(served and human))
                    self.assertEqual(gateway.decline_join_request.await_count, int(served and not human))
                    self.assertEqual(onboarding.has_current_initial_verification(token, OTHER_ID), not served)

    # --- fourteenth review --------------------------------------------------------------------

    def _observe_application(self, ago: int, user_id: int = OTHER_ID) -> None:
        """What the join guard stores before anything else is done about a new application."""
        self.repo.record_join_request_event(
            chat_id=-100, user_id=user_id, requested_at=self._seconds_ago(ago).isoformat(), display_name="M",
            username="m", invite_link=None, now=datetime.now(timezone.utc).isoformat(),
        )

    async def _admission_cut_off(self, onboarding: OnboardingService, ago: int = 100) -> None:
        gateway = onboarding.gateway
        token = str(await self._applied_at(onboarding, ago))
        gateway.approve_join_request.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            _ = await onboarding.verify_token(token, OTHER_ID)
        gateway.approve_join_request.side_effect = None
        gateway.approve_join_request.reset_mock()
        gateway.send_join_verification.reset_mock()

    async def test_first_stage_ends_as_soon_as_something_newer_is_known(self) -> None:
        for newer in ("application", "departure", "nothing", "older departure", "another member's application"):
            for action in ("button", "failed check", "deadline", "blocked"):
                with self.subTest(newer=newer, action=action):
                    onboarding, calls, gateway = self._admissions()
                    onboarding.verification_ttl_minutes = 1 if action == "deadline" else 5
                    token = str(await self._applied_at(onboarding, 100))
                    if newer == "application":
                        self._observe_application(3)
                    elif newer == "another member's application":
                        self._observe_application(3, OWNER_ID)
                    elif newer != "nothing":
                        await self._left(onboarding, "left", self._seconds_ago(3 if newer == "departure" else 500))
                    ended = newer in {"application", "departure"}
                    if action != "deadline":
                        self.assertEqual(onboarding.has_current_initial_verification(token, OTHER_ID), not ended)
                    if action == "blocked":
                        self._block()
                    if action == "deadline":
                        _ = await onboarding.expire_pending_verifications()
                    elif action == "failed check":
                        _ = await onboarding.fail_initial_verification(token, OTHER_ID)
                    else:
                        accepted = (await onboarding.verify_token(token, OTHER_ID)).accepted
                        self.assertEqual(accepted, not ended and action == "button")
                    self.assertEqual(gateway.approve_join_request.await_count, int(not ended and action == "button"))
                    self.assertEqual(gateway.decline_join_request.await_count, int(not ended and action != "button"))
                    self.assertEqual(calls, ["hold"] if not ended and action == "button" else [])
                    if ended:
                        gateway.send_initial_verification_result.assert_not_awaited()
                        # The newer application still gets its own link.
                        new = str(await self._applied_at(onboarding, 1))
                        if action != "blocked":
                            self.assertTrue(onboarding.has_current_initial_verification(new, OTHER_ID))

    async def test_timeout_is_not_claimed_for_an_application_that_was_just_replaced(self) -> None:
        for newer in (True, False):
            onboarding, _, _ = self._admissions()
            onboarding.verification_ttl_minutes = 1
            token = str(await self._applied_at(onboarding, 100))
            if newer:  # by another instance, right after the last check
                self._observe_application(3)
            now = datetime.now(timezone.utc).isoformat()
            self.assertEqual(self.repo.claim_expired_verification(
                -100, OTHER_ID, OnboardingState.VERIFICATION_PENDING, now, now, onboarding._token_hash(token)
            ), not newer)

    async def test_first_stage_from_before_the_upgrade_is_ended_by_newer_reports_too(self) -> None:
        for newer in (True, False):
            onboarding, _, gateway = self._admissions()
            token = str(await self._applied_at(onboarding, 100))
            _ = self.repo.execute_write("UPDATE member_onboarding SET verification_requested_at=NULL", ())
            if newer:
                self._observe_application(3)
            self.assertEqual((await onboarding.verify_token(token, OTHER_ID)).accepted, not newer)
            self.assertEqual(gateway.approve_join_request.await_count, int(not newer))

    async def test_newer_application_is_not_approved_by_an_older_admission(self) -> None:
        for lookup in ("works", "fails", "fails for long"):
            for member in (False, True):
                with self.subTest(lookup=lookup, member=member):
                    onboarding, calls, gateway = self._admissions()
                    await self._admission_cut_off(onboarding)
                    gateway.is_group_member.return_value = member
                    if lookup != "works":
                        gateway.is_group_member.side_effect = RuntimeError("temporary")
                    # Sent before the button was used, although its report only arrives now.
                    link = await self._applied_at(onboarding, 3)
                    self.assertEqual(link is not None, lookup == "works" and not member)
                    self.assertEqual(self.repo.challenge_owed(-100, OTHER_ID), link is None)
                    rounds = 2 if lookup == "fails for long" else 1
                    for last in [False] * (rounds - 1) + [True]:
                        if last:
                            gateway.is_group_member.side_effect = None
                        _ = self.repo.execute_write(
                            "UPDATE join_request_events SET updated_at=%s", (self._seconds_ago(200).isoformat(),))
                        _ = await self._maintain(onboarding)
                    gateway.approve_join_request.assert_not_awaited()
                    gateway.decline_join_request.assert_not_awaited()
                    self.assertEqual((calls, self._cards(onboarding)), (["hold"] * member, int(member)))
                    self.assertEqual(gateway.send_join_verification.await_count, int(not member))
                    if not member:  # its own link, and its own verification
                        token = gateway.send_join_verification.await_args.args[1].split("session=")[1]
                        self.assertTrue(onboarding.has_current_initial_verification(token, OTHER_ID))
                        self.assertTrue((await onboarding.verify_token(token, OTHER_ID)).accepted)
                        gateway.approve_join_request.assert_awaited_once()
                    _ = self.repo.execute_write(
                        "UPDATE join_request_events SET updated_at=%s", (self._seconds_ago(200).isoformat(),))
                    _ = await self._maintain(onboarding)  # settled: nothing is sent again
                    self.assertEqual(gateway.send_join_verification.await_count, int(not member))

    async def test_unresolved_application_is_only_resumed_while_it_is_the_latest(self) -> None:
        for change in ("applied again", "left", "blocked", "group removed", "sending the link fails"):
            with self.subTest(change=change):
                onboarding, _, gateway = self._admissions()
                await self._admission_cut_off(onboarding)
                gateway.is_group_member.side_effect = RuntimeError("temporary")
                self.assertIsNone(await self._applied_at(onboarding, 10))
                gateway.is_group_member.side_effect = None
                new: str | None = None
                if change == "applied again":
                    new = await self._applied_at(onboarding, 3)
                    gateway.send_join_verification.reset_mock()
                elif change == "left":
                    await self._left(onboarding, "left", self._seconds_ago(3))
                elif change == "blocked":
                    self._block()
                elif change == "sending the link fails":
                    gateway.send_join_verification.side_effect = [RuntimeError("temporary"), None]
                for _ in range(2):
                    _ = self.repo.execute_write(
                        "UPDATE join_request_events SET updated_at=%s", (self._seconds_ago(200).isoformat(),))
                    _ = await onboarding.resume_undelivered_group_challenges(
                        frozenset({-200} if change == "group removed" else {-100}))
                gateway.approve_join_request.assert_not_awaited()
                self.assertEqual(gateway.decline_join_request.await_count, int(change == "blocked"))
                self.assertEqual(
                    gateway.send_join_verification.await_count, 2 if change == "sending the link fails" else 0)
                if new is not None:
                    self.assertTrue(onboarding.has_current_initial_verification(new, OTHER_ID))

    async def test_admission_lookup_is_outdated_once_the_member_applies_again(self) -> None:
        onboarding, calls, gateway = self._admissions()
        await self._admission_cut_off(onboarding)

        async def lookup(*_: object) -> bool:
            gateway.is_group_member.side_effect = None
            self._observe_application(1)
            return True

        gateway.is_group_member.side_effect = lookup
        _ = await self._maintain(onboarding)
        self.assertEqual((calls, self.repo.challenge_owed(-100, OTHER_ID)), ([], True))
        gateway.approve_join_request.assert_not_awaited()

    async def test_repeated_application_never_ends_its_own_admission(self) -> None:
        for ago in (0, 5):
            with self.subTest(ago=ago):
                onboarding, calls, gateway = self._admissions()
                at = self._seconds_ago(ago)
                request = JoinRequestInput(
                    chat_id=-100, user_id=OTHER_ID, user_chat_id=OTHER_ID, requested_at=at, username="m")
                _ = await onboarding.start(request)
                again = str((await onboarding.start(request)).callback_data).split("session=")[1]
                self.assertTrue(onboarding.has_current_initial_verification(again, OTHER_ID))  # still open: sent anew
                gateway.approve_join_request.side_effect = asyncio.CancelledError
                with patch("misakabot.onboarding.datetime", wraps=datetime) as clock:
                    clock.now.return_value = at + timedelta(seconds=ago, milliseconds=300)
                    with self.assertRaises(asyncio.CancelledError):
                        _ = await onboarding.verify_token(again, OTHER_ID)
                gateway.approve_join_request.side_effect = None
                with patch.object(self.repo, "join_request_superseded", return_value=False):
                    # Also if it is only noticed in the write.
                    self.assertFalse(self.repo.create_pending_verification(
                        request, "t", self._seconds_ago(-60).isoformat(), restart_existing=True))
                self.assertIsNone((await onboarding.start(request)).callback_data)
                self.assertTrue(self.repo.challenge_owed(-100, OTHER_ID))
                _ = await self._maintain(onboarding)
                self.assertEqual((gateway.approve_join_request.await_count, calls), (2, ["hold"]))

    async def test_manual_approval_in_the_second_of_the_application_counts(self) -> None:
        onboarding, calls, _ = self._admissions()
        _ = await self._applied_at(onboarding, 0)
        at = self.repo.last_applied_at(-100, OTHER_ID)
        await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
        self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1))

    async def test_block_during_the_release_removes_the_member(self) -> None:
        for prior in (False, True):
            for case in ("blocked", "not blocked", "cut off", "unmuted by an administrator", "by an administrator",
                         "in the background"):
                with self.subTest(prior=prior, case=case):
                    onboarding, calls, gateway = self._admissions()
                    gateway.is_group_member.return_value = True
                    if prior:
                        self.muted_until[OTHER_ID] = self._seconds_ago(-7200)
                    callback = await self._joined(onboarding)
                    if case == "in the background":
                        gateway.active_mute_until = AsyncMock(side_effect=RuntimeError("network"))
                        self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                        gateway.active_mute_until = self.mute_lookup
                    name = "restore_mute" if prior else "release_member"
                    send = getattr(gateway, name)

                    async def sent(*args: Any) -> None:
                        await send(*args)
                        if case != "not blocked":
                            self._block()
                        if case == "unmuted by an administrator":
                            self.muted_until.clear()
                            self.assertTrue(self.repo.mark_verification_hold_replaced(-100, OTHER_ID, self._seconds_ago(-1)))
                        if case == "cut off":
                            raise asyncio.CancelledError

                    setattr(gateway, name, sent)
                    calls.clear()
                    if case == "cut off":
                        with self.assertRaises(asyncio.CancelledError):
                            _ = await onboarding.verify_group_challenge(callback, OTHER_ID)
                        _ = self.repo.execute_write("DELETE FROM member_pending_writes", ())  # it has run out
                        onboarding = OnboardingService(self.repo, gateway)
                    elif case != "in the background":
                        outcome = await self._settle_verification(
                            onboarding, "approve" if case == "by an administrator" else "answer", callback)
                        self.assertEqual(outcome.accepted, case == "not blocked")
                    _ = await self._finish_decisions(onboarding)
                    kept = case in {"not blocked", "unmuted by an administrator"}
                    self.assertEqual(calls, ["restore" if prior else "release"] + ["ban"] * (not kept))
                    self.assertIs(
                        self.repo.onboarding_state(-100, OTHER_ID),
                        OnboardingState.PENDING_FIRST_MESSAGE if case == "not blocked" else OnboardingState.DECLINED,
                    )
                    self.assertEqual(await self._finish_decisions(onboarding), 0)

    async def test_other_mute_found_after_a_block_is_left_to_the_administrators(self) -> None:
        onboarding, calls, _ = self._admissions()
        self.muted_until[OTHER_ID] = self._seconds_ago(-7200)
        callback = await self._joined(onboarding)
        self.muted_until[OTHER_ID] = self._seconds_ago(-9000)  # neither ours nor the one from before
        self._block()
        self.assertFalse((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
        self.assertEqual(calls, ["hold"])

    async def test_unblocking_stops_a_removal_that_still_waits(self) -> None:
        for moment in ("joining", "approved by an administrator", "admitted by the bot", "owed", "deadline"):
            for change in ("unblocked", "left", "nothing"):
                with self.subTest(moment=moment, change=change):
                    onboarding, calls, gateway = self._admissions()
                    waiting = asyncio.Event()
                    remove = onboarding._remove_blocked

                    async def waits(*args: Any) -> bool:
                        waiting.set()
                        return await remove(*args)

                    if moment == "deadline":
                        onboarding.verification_ttl_minutes = 1
                    token = None if moment == "joining" else str(
                        await self._applied_at(onboarding, 100 if moment == "deadline" else 5))
                    if moment == "owed":
                        gateway.approve_join_request.side_effect = asyncio.CancelledError
                        with self.assertRaises(asyncio.CancelledError):
                            _ = await onboarding.verify_token(str(token), OTHER_ID)
                    if moment == "admitted by the bot":
                        gateway.approve_join_request.side_effect = self._block
                    else:
                        self._block()
                        gateway.is_group_member.return_value = True
                    async with self._ledger().member_lock(-100, OTHER_ID):
                        with patch.object(onboarding, "_remove_blocked", side_effect=waits):
                            if moment in {"joining", "approved by an administrator"}:
                                running = self._handled(
                                    onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(1), actor=OTHER_ID)
                            elif moment == "admitted by the bot":
                                running = onboarding.verify_token(str(token), OTHER_ID)
                            elif moment == "owed":
                                running = self._maintain(onboarding)
                            else:
                                running = onboarding.expire_pending_verifications()
                            task = asyncio.create_task(running)
                            await asyncio.wait_for(waiting.wait(), 3)
                            if change == "unblocked":
                                _ = self.repo.unblock_user(OTHER_ID, -100)
                            elif change == "left":
                                await self._left(onboarding, "removed", self._seconds_ago(-1))
                    _ = await task
                    self.assertEqual(calls, {"unblocked": ["hold"], "left": [], "nothing": ["ban"]}[change])
                    self.assertEqual(self._cards(onboarding), int(change == "unblocked"))
                    self.assertFalse(self.repo.challenge_owed(-100, OTHER_ID))

    async def test_unblocking_continues_the_verification_that_the_block_had_ended(self) -> None:
        for stage in ("question", "passed", "failed", "left"):
            with self.subTest(stage=stage):
                onboarding, calls, gateway = self._admissions()
                gateway.is_group_member.return_value = True
                callback = await self._joined(onboarding)
                calls.clear()
                hours: list[int | None] = []

                async def ban(_chat_id: int, _user_id: int, *, duration_hours: int | None = None) -> None:
                    calls.append("ban")
                    hours.append(duration_hours)

                gateway.ban_member = ban
                if stage == "passed":
                    gateway.active_mute_until = AsyncMock(side_effect=RuntimeError("network"))
                    self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                    gateway.active_mute_until = self.mute_lookup
                if stage != "failed":
                    self._block()
                async with self._ledger().member_lock(-100, OTHER_ID):
                    task = asyncio.create_task(self._settle_verification(
                        onboarding, "refuse" if stage == "failed" else "answer", callback))
                    await asyncio.sleep(0.2)
                    self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.DECLINED)
                    if stage == "left":
                        gateway.is_group_member.return_value = False
                    _ = self.repo.unblock_user(OTHER_ID, -100)
                outcome = await task
                if stage == "failed":  # refused by an administrator, which has nothing to do with the block
                    self.assertEqual((calls, hours), (["ban"], [1]))
                    continue
                self.assertEqual(calls, [])
                if stage == "left":
                    self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.DECLINED)
                    continue
                self.assertEqual(outcome.accepted, stage == "passed")
                if stage == "question":
                    self.assertIn("重新作答", outcome.reason)
                    self.assertTrue((await onboarding.verify_group_challenge(callback, OTHER_ID)).accepted)
                _ = await self._finish_decisions(onboarding)
                self.assertEqual(calls, ["release"])
                self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.PENDING_FIRST_MESSAGE)

    async def test_administrator_unban_takes_its_turn_and_ends_a_waiting_departure_ban(self) -> None:
        onboarding, calls, gateway = self._admissions()
        _ = await self._joined(onboarding)
        gateway.unban_member = AsyncMock()
        message = Mock(chat=SimpleNamespace(id=-100), answer=AsyncMock())
        actions = AdminActions(gateway, self.repo, frozenset())
        async with self._ledger().member_lock(-100, OTHER_ID):
            unban = asyncio.create_task(actions.perform_admin_unban(message, OTHER_ID, OWNER_ID))
            await asyncio.sleep(0.2)
            gateway.unban_member.assert_not_awaited()
        await unban
        gateway.unban_member.assert_awaited_once()
        calls.clear()
        async with self._ledger().member_lock(-100, OTHER_ID):
            left = asyncio.create_task(self._left(onboarding, "left", self._seconds_ago(-1)))
            await asyncio.sleep(0.2)
            self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.VERIFICATION_DEPARTURE_PENDING)
            _ = self.repo.unblock_user(OTHER_ID, -100)
        await left
        self.assertEqual(calls, [])
        self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.DECLINED)

    async def test_first_stage_timeout_survives_a_restart(self) -> None:
        for change in ("nothing", "already closed", "applied again", "left", "in the group", "lookup fails",
                       "group removed", "joined"):
            with self.subTest(change=change):
                onboarding, calls, gateway = self._admissions()
                onboarding.verification_ttl_minutes = 1
                token = str(await self._applied_at(onboarding, 100))
                gateway.decline_join_request.side_effect = asyncio.CancelledError
                now = datetime.now(timezone.utc)
                with self.assertRaises(asyncio.CancelledError):
                    _ = await onboarding.expire_pending_verifications(now)
                gateway.decline_join_request.reset_mock(side_effect=True)
                onboarding = OnboardingService(self.repo, gateway)
                # Another instance may still be at it.
                self.assertEqual(await onboarding.expire_pending_verifications(now + timedelta(minutes=1)), 0)
                gateway.decline_join_request.assert_not_awaited()
                self.assertFalse((await onboarding.verify_token(token, OTHER_ID)).accepted)
                if change == "already closed":
                    gateway.decline_join_request.side_effect = RuntimeError("Bad Request: HIDE_REQUESTER_MISSING")
                elif change == "applied again":
                    self._observe_application(1)
                elif change == "left":
                    await self._left(onboarding, "left", self._seconds_ago(1))
                elif change == "in the group":
                    gateway.is_group_member.return_value = True
                elif change == "lookup fails":
                    gateway.is_group_member.side_effect = RuntimeError("temporary")
                elif change == "joined":
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(0), actor=OTHER_ID)
                groups = frozenset({-200} if change == "group removed" else {-100})
                for minutes in (3, 4, 5):
                    _ = await onboarding.expire_pending_verifications(
                        now + timedelta(seconds=0 if change == "joined" else 60 * minutes), allowed_group_ids=groups)
                self.assertEqual(
                    gateway.decline_join_request.await_count, int(change in {"nothing", "already closed"}))
                joined = change in {"in the group", "joined"}
                self.assertEqual(self._cards(onboarding), int(joined))
                self.assertEqual("hold" in calls, joined)
                if change == "group removed":  # not even looked at
                    self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.DECLINED)
                if change in {"lookup fails", "group removed"}:  # taken up again later, once
                    gateway.is_group_member.side_effect = None
                    for minutes in (10, 20):
                        _ = await onboarding.expire_pending_verifications(now + timedelta(minutes=minutes))
                    gateway.decline_join_request.assert_awaited_once()

    async def test_late_failure_does_not_reopen_a_timeout_taken_over_meanwhile(self) -> None:
        onboarding, _, gateway = self._admissions()
        onboarding.verification_ttl_minutes = 1
        _ = await self._applied_at(onboarding, 100)
        now = datetime.now(timezone.utc)
        states: list[object] = []

        async def slow(*_: object) -> None:
            async def second(*_: object) -> None:
                # The first attempt fails while the second is under way.
                self.repo.reopen_expired_verification(
                    -100, OTHER_ID, OnboardingState.VERIFICATION_PENDING, now.isoformat())
                states.append(self.repo.onboarding_state(-100, OTHER_ID))

            gateway.decline_join_request.side_effect = second
            _ = await onboarding.expire_pending_verifications(now + timedelta(minutes=3))
            raise RuntimeError("network")

        gateway.decline_join_request.side_effect = slow
        _ = await onboarding.expire_pending_verifications(now)
        self.assertEqual(states, [OnboardingState.DECLINED])
        self.assertIsNone(self.repo.onboarding_state(-100, OTHER_ID))

    # --- fifteenth review ---------------------------------------------------------------------

    async def _verified_member(self, onboarding: OnboardingService, *, observing: bool = False) -> None:
        """A member who joined and passed some minutes ago."""
        with patch("misakabot.onboarding.datetime", wraps=datetime) as clock:
            clock.now.return_value = self._seconds_ago(200)
            await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(200), actor=OTHER_ID)
            clock.now.return_value = self._seconds_ago(195)
            self.assertTrue((await onboarding.verify_group_challenge(self._right_answer(onboarding), OTHER_ID)).accepted)
        if observing:
            self.assertTrue(self.repo.mark_first_message(-100, OTHER_ID, self._seconds_ago(190).isoformat()))
        onboarding.gateway.send_group_vps_challenge.reset_mock()

    async def _apply(self, onboarding: OnboardingService, ago: int, contact: int = 99002, title: str | None = "Now") -> str | None:
        pending = await onboarding.start(JoinRequestInput(
            chat_id=-100, user_id=OTHER_ID, user_chat_id=contact, group_title=title,
            requested_at=self._seconds_ago(ago), username="m",
        ))
        return pending.callback_data and pending.callback_data.split("session=")[1]

    async def _unresolved(self, onboarding: OnboardingService, ago: int = 10) -> None:
        onboarding.gateway.is_group_member.side_effect = RuntimeError("temporary")
        self.assertIsNone(await self._apply(onboarding, ago))
        onboarding.gateway.is_group_member.side_effect = None

    async def _restarted(self, onboarding: OnboardingService) -> OnboardingService:
        """The next background round of a new process."""
        onboarding = OnboardingService(
            self.repo, onboarding.gateway, join_verify_url="https://example.test/verify/")
        _ = self.repo.execute_write(
            "UPDATE join_request_events SET updated_at=%s", (self._seconds_ago(180).isoformat(),))
        _ = await self._maintain(onboarding)
        return onboarding

    def _event(self) -> tuple[object, object]:
        row = self.repo.query_one(
            "SELECT decision, reason FROM join_request_events WHERE user_id=%s ORDER BY requested_at DESC LIMIT 1", (OTHER_ID,))
        assert row is not None
        return row["decision"], row["reason"]

    async def test_member_who_came_back_is_asked_although_the_departure_was_never_reported(self) -> None:
        for observing in (False, True):
            for lookup in ("inside", "outage"):
                for told in ("nothing", "join", "join twice", "join twice at once", "cut off"):
                    with self.subTest(observing=observing, lookup=lookup, told=told):
                        onboarding, calls, gateway = self._admissions()
                        await self._verified_member(onboarding, observing=observing)
                        calls.clear()
                        welcome = gateway.send_manual_join_welcome
                        if told == "cut off":
                            welcome.side_effect = asyncio.CancelledError
                        joined = lambda at=3: self._handled(
                            onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(at), actor=OTHER_ID)
                        gateway.is_group_member.return_value = True
                        if lookup == "outage":
                            await self._unresolved(onboarding)
                        elif told == "cut off":
                            with self.assertRaises(asyncio.CancelledError):
                                _ = await self._apply(onboarding, 10)
                        else:
                            self.assertIsNone(await self._apply(onboarding, 10))
                        if told == "cut off" and lookup == "outage":
                            with self.assertRaises(asyncio.CancelledError):
                                await joined()
                        welcome.side_effect = None
                        if told == "join twice at once":
                            _ = await asyncio.gather(joined(), joined(2))
                        elif told.startswith("join"):
                            for at in (3, 2)[:1 + (told == "join twice")]:
                                await joined(at)
                        for _ in range(2):
                            onboarding = await self._restarted(onboarding)
                        self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1))
                        self.assertIs(
                            self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.SECONDARY_VERIFICATION_PENDING)
                        self.assertEqual(self.muted_until[OTHER_ID], FOREVER)
                        gateway.approve_join_request.assert_not_awaited()
                        gateway.decline_join_request.assert_not_awaited()
                        gateway.send_join_verification.assert_not_awaited()
                        # Passed once, it is over: neither report nor background asks again.
                        self.assertTrue((
                            await onboarding.verify_group_challenge(self._right_answer(onboarding), OTHER_ID)).accepted)
                        await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(1), actor=OTHER_ID)
                        onboarding = await self._restarted(onboarding)
                        self.assertEqual(self._cards(onboarding), 1)

    async def _verified_long_ago(self, onboarding: OnboardingService, *, observing: bool = False) -> None:
        await self._verified_member(onboarding, observing=observing)
        since = self._seconds_ago(7200).isoformat()
        _ = self.repo.execute_write("UPDATE member_onboarding SET verification_session_at=%s, joined_at=%s", (since, since))
        # Nor was that join reported, so the next report may be about it and proves nothing by itself.
        _ = self.repo.execute_write("DELETE FROM member_joins", ())

    async def test_application_reported_after_the_join_it_led_to(self) -> None:
        """Nobody reported the departure, and the join looked like a repeated one of a known member."""
        for observing in (False, True):
            for told in ("once", "twice", "same second", "very late", "during a lockdown", "cut off", "blocked"):
                with self.subTest(observing=observing, told=told):
                    onboarding, calls, gateway = self._admissions()
                    await self._verified_long_ago(onboarding, observing=observing)
                    calls.clear()
                    gateway.is_group_member.return_value = True
                    applied, joined = {"very late": (900, 895), "same second": (10, 10)}.get(told, (10, 5))
                    at = self._seconds_ago(joined)
                    applied += int((self._seconds_ago(joined) - at).total_seconds())
                    request = JoinRequestInput(
                        -100, OTHER_ID, OTHER_ID, username="m", requested_at=at - timedelta(seconds=applied - joined))
                    if told == "during a lockdown":
                        onboarding.set_join_guard_mode(-100, JoinGuardMode.PERMANENT_LOCKDOWN)
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
                    self.assertEqual((calls, self._cards(onboarding)), ([], 0))
                    if told == "blocked":
                        self._block()
                    if told == "cut off":
                        gateway.send_manual_join_welcome.side_effect = asyncio.CancelledError
                        with self.assertRaises(asyncio.CancelledError):
                            _ = await onboarding.start(request)
                        gateway.send_manual_join_welcome.side_effect = None
                    else:
                        for _ in range(1 + (told == "twice")):
                            self.assertIsNone((await onboarding.start(request)).callback_data)
                    onboarding = await self._restarted(onboarding)
                    gateway.send_join_verification.assert_not_awaited()
                    gateway.decline_join_request.assert_not_awaited()
                    gateway.approve_join_request.assert_not_awaited()
                    if told == "blocked":
                        self.assertEqual((calls, self._cards(onboarding)), (["ban"], 0))
                        continue
                    self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1))
                    self.assertEqual(self._event(), ("verification", "already_member"))
                    self.assertTrue((
                        await onboarding.verify_group_challenge(self._right_answer(onboarding), OTHER_ID)).accepted)
                    _ = await onboarding.start(request)  # repeated once more: this one is settled
                    onboarding = await self._restarted(onboarding)
                    self.assertEqual(self._cards(onboarding), 1)

    async def test_second_join_shows_that_the_departure_was_not_reported(self) -> None:
        for before in ("passed", "observing", "unmuted by an administrator", "still held"):
            for told in ("once", "twice", "application follows", "departure follows", "cut off", "blocked"):
                with self.subTest(before=before, told=told):
                    onboarding, calls, gateway = self._admissions()
                    gateway.is_group_member.return_value = True
                    if before in ("passed", "observing"):
                        await self._verified_member(onboarding, observing=before == "observing")
                    else:
                        with patch("misakabot.onboarding.datetime", wraps=datetime) as clock:
                            clock.now.return_value = self._seconds_ago(200)
                            await self._handled(
                                onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(200), actor=OTHER_ID)
                        if before == "unmuted by an administrator":
                            onboarding.note_restriction_changed(-100, OTHER_ID, self._seconds_ago(100))
                        gateway.send_group_vps_challenge.reset_mock()
                    calls.clear()
                    at = self._seconds_ago(20)
                    if told == "blocked":
                        self._block()
                    if told == "cut off" and before != "still held":
                        gateway.send_manual_join_welcome.side_effect = asyncio.CancelledError
                        with self.assertRaises(asyncio.CancelledError):
                            await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
                        gateway.send_manual_join_welcome.side_effect = None
                    else:
                        for _ in range(1 + (told == "twice")):
                            await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
                    if told == "application follows":
                        _ = await onboarding.start(
                            JoinRequestInput(-100, OTHER_ID, OTHER_ID, requested_at=at - timedelta(seconds=400)))
                    elif told == "departure follows":
                        self.repo.record_member_departure(-100, OTHER_ID, (at - timedelta(seconds=30)).isoformat())
                        await self._left(onboarding, "left", at - timedelta(seconds=30))
                    gateway.is_group_member.return_value = told != "blocked"
                    onboarding = await self._restarted(onboarding)
                    gateway.decline_join_request.assert_not_awaited()
                    if told == "blocked":
                        self.assertEqual((calls, self._cards(onboarding)), (["ban"], 0))
                    elif before != "still held":
                        self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1))
                        self.assertTrue((
                            await onboarding.verify_group_challenge(self._right_answer(onboarding), OTHER_ID)).accepted)
                    elif told != "departure follows":  # nothing was let through: the same question goes on
                        self.assertEqual((calls, self._cards(onboarding)), ([], 0))

    async def test_late_application_that_something_else_has_settled(self) -> None:
        for what in ("older than the verification", "left since", "applied again since", "no join since"):
            with self.subTest(what=what):
                onboarding, calls, gateway = self._admissions()
                await self._verified_long_ago(onboarding)
                calls.clear()
                gateway.is_group_member.return_value = True
                at = self._seconds_ago(10)
                if what != "no join since":
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(8), actor=OTHER_ID)
                if what == "older than the verification":
                    at = self._seconds_ago(7300)
                elif what == "left since":
                    self.repo.record_member_departure(-100, OTHER_ID, self._seconds_ago(5).isoformat())
                elif what == "applied again since":
                    self._observe_application(5)
                request = JoinRequestInput(-100, OTHER_ID, OTHER_ID, requested_at=at)
                self.assertIsNone(self.repo.returned_after(request))
                self.assertEqual(self.repo.join_request_superseded(request), what != "no join since")
                if what != "no join since":
                    _ = await onboarding.start(request)
                    self.assertEqual((calls, self._cards(onboarding)), ([], 0))

    async def test_same_membership_is_not_asked_again(self) -> None:
        for what in ("same join again", "admitted after a refusal", "the other message about it", "first report of it", "old application again",
                     "question still open", "left again", "newer application"):
            with self.subTest(what=what):
                onboarding, calls, gateway = self._admissions()
                gateway.is_group_member.return_value = True
                if what in {"old application again", "admitted after a refusal"}:
                    self._observe_application(210)
                if what == "question still open":
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(20), actor=OTHER_ID)
                    before = self.repo.query_one("SELECT * FROM member_onboarding WHERE user_id=%s", (OTHER_ID,))
                    _ = await self._apply(onboarding, 10)
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(3), actor=OTHER_ID)
                    self.assertEqual(
                        self.repo.query_one("SELECT * FROM member_onboarding WHERE user_id=%s", (OTHER_ID,)), before)
                    self.assertEqual(self._cards(onboarding), 1)
                    continue
                await self._verified_member(onboarding)
                calls.clear()
                if what in {"same join again", "admitted after a refusal"}:
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(200), actor=OTHER_ID)
                elif what == "the other message about it":
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(198), actor=OTHER_ID)
                elif what == "first report of it":
                    _ = self.repo.execute_write("DELETE FROM member_joins", ())
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(3), actor=OTHER_ID)
                elif what == "old application again":
                    self.assertIsNone(await self._apply(onboarding, 210))
                else:  # the lookup says inside, but it is outdated when it arrives
                    async def lookup(*_: object) -> bool:
                        if what == "left again":
                            await self._left(onboarding, "left", self._seconds_ago(5))
                        else:
                            self._observe_application(5)
                        return True

                    gateway.is_group_member.side_effect = lookup
                    self.assertIsNone(await self._apply(onboarding, 10))
                    gateway.is_group_member.side_effect = None
                    gateway.is_group_member.return_value = False
                onboarding = await self._restarted(onboarding)
                self.assertEqual((calls, self._cards(onboarding)), ([], 0))

    async def test_outdated_attempt_never_replaces_a_newer_decision(self) -> None:
        for attempt in ("background", "handler", "handler, outage"):
            for newer in ("link", "refused", "refused twice", "blocked", "unresolved"):
                with self.subTest(attempt=attempt, newer=newer):
                    onboarding, _, gateway = self._admissions()
                    # Without a report of the departure the application needs a lookup.
                    await self._verified_member(onboarding)
                    if attempt == "background":
                        await self._unresolved(onboarding)
                    links: list[str | None] = []

                    async def lookup(*_: object) -> bool:
                        gateway.is_group_member.side_effect = None
                        if newer.startswith("refused"):
                            onboarding.join_guard.set_mode(-100, JoinGuardMode.PERMANENT_LOCKDOWN)
                            for _ in range(1 + (newer == "refused twice")):
                                links.append(await self._apply(onboarding, 10))
                        elif newer == "unresolved":
                            await self._unresolved(onboarding)
                        else:
                            if newer == "blocked":
                                self._block()
                            links.append(await self._apply(onboarding, 10))
                        if attempt == "handler, outage":
                            raise RuntimeError("temporary")
                        return False

                    gateway.is_group_member.side_effect = lookup
                    if attempt == "background":
                        onboarding = await self._restarted(onboarding)
                    else:
                        self.assertIsNone(await self._apply(onboarding, 10))
                    sent = gateway.send_join_verification.await_count
                    declined = gateway.decline_join_request.await_count
                    if newer == "link":
                        self.assertEqual(sent, 1)
                        self.assertTrue(onboarding.has_current_initial_verification(str(links[0]), OTHER_ID))
                    else:
                        self.assertEqual(sent, 0)
                        self.assertNotEqual(
                            self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.VERIFICATION_PENDING)
                    if newer.startswith("refused"):
                        self.assertEqual(self._event()[0], "rejected")
                        self.assertEqual(declined, 1 + (newer == "refused twice"))
                    if newer == "blocked":
                        self.assertEqual(declined, 1)
                    onboarding = await self._restarted(onboarding)  # only what is still open is taken up again
                    self.assertEqual(
                        gateway.send_join_verification.await_count, int(newer in {"link", "unresolved"}))
                    self.assertEqual(gateway.decline_join_request.await_count, declined)

    async def test_refusal_also_ends_the_link_of_an_earlier_attempt(self) -> None:
        onboarding, _, gateway = self._admissions()
        token = str(await self._apply(onboarding, 10))
        onboarding.join_guard.set_mode(-100, JoinGuardMode.PERMANENT_LOCKDOWN)
        gateway.decline_join_request.side_effect = RuntimeError("network")
        try:
            _ = await self._apply(onboarding, 10)
        except RuntimeError:
            pass
        self.assertFalse(onboarding.has_current_initial_verification(token, OTHER_ID))
        self.assertFalse((await onboarding.verify_token(token, OTHER_ID)).accepted)
        gateway.approve_join_request.assert_not_awaited()

    async def test_failed_delivery_of_a_recovered_link_is_tried_again(self) -> None:
        onboarding, _, gateway = self._admissions()
        await self._verified_member(onboarding)
        await self._unresolved(onboarding)
        gateway.send_join_verification.side_effect = TimeoutError
        onboarding = await self._restarted(onboarding)
        gateway.send_join_verification.side_effect = None
        for _ in range(2):
            onboarding = await self._restarted(onboarding)
        self.assertEqual(gateway.send_join_verification.await_count, 2)
        token = gateway.send_join_verification.await_args.args[1].split("session=")[1]
        self.assertTrue(onboarding.has_current_initial_verification(token, OTHER_ID))
        self.assertEqual(self._event(), ("verification", "verification"))

    async def test_recovered_link_goes_where_the_application_said(self) -> None:
        for stored in ("complete", "without title", "from an older version"):
            for earlier in (False, True):
                with self.subTest(stored=stored, earlier=earlier):
                    onboarding, _, gateway = self._admissions()
                    if earlier:
                        token = str(await self._apply(onboarding, 100, 99001, "Before"))
                        gateway.approve_join_request.side_effect = asyncio.CancelledError
                        with patch("misakabot.onboarding.datetime", wraps=datetime) as clock:
                            clock.now.return_value = self._seconds_ago(90)
                            with self.assertRaises(asyncio.CancelledError):
                                _ = await onboarding.verify_token(token, OTHER_ID)
                        gateway.approve_join_request.side_effect = None
                        gateway.send_join_verification.reset_mock()
                    else:
                        await self._verified_member(onboarding)
                    gateway.is_group_member.side_effect = RuntimeError("temporary")
                    _ = await self._apply(onboarding, 10, title=None if stored == "without title" else "Now")
                    gateway.is_group_member.side_effect = None
                    if stored == "from an older version":
                        _ = self.repo.execute_write(
                            "UPDATE join_request_events SET user_chat_id=NULL, group_title=NULL", ())
                    self.repo.initialize()  # as at every start; keeps what is stored
                    _ = await self._restarted(onboarding)
                    gateway.send_join_verification.assert_awaited_once()
                    contact, _, title = gateway.send_join_verification.await_args.args
                    self.assertEqual((contact, title), {
                        "complete": (99002, "Now"), "without title": (99002, None),
                        "from an older version": (OTHER_ID, None),
                    }[stored])

    def _audit(self) -> tuple[int, dict[str, Any], Callable[[str], Any]]:
        """The audit page's API with its real gateway; ``telegram`` is what Telegram was told."""
        incoming = MessageInput(chat_id=-100, message_id=17, user_id=OTHER_ID, text="old event")
        normal = normalize_message(incoming.text)
        _ = self.repo.execute_write("DELETE FROM moderation_events", ())
        event = self.repo.record(
            incoming, normal, detect_suspicion(normal), None, Action.NEEDS_REVIEW, ReviewStatus.PENDING)
        telegram: dict[str, Any] = {"banned": False, "calls": [], "wait": None, "reached": asyncio.Event(), "fails": {},
                                    "at": {"deleteMessage", "restrictChatMember"}}

        async def call(method: str, payload: dict[str, Any]) -> None:
            telegram["calls"].append(method)
            if method in telegram["fails"]:
                raise TelegramCallError(method, 400, telegram["fails"][method])
            if method in {"banChatMember", "unbanChatMember"}:
                telegram["banned"] = method == "banChatMember"
            elif method == "restrictChatMember" and payload["permissions"]["can_send_messages"]:
                _ = self.muted_until.pop(OTHER_ID, None)
            if telegram["wait"] is not None and method in telegram["at"]:
                telegram["reached"].set()
                await telegram["wait"].wait()

        gateway = TelegramAuditModerationGateway("123:test")
        setattr(gateway, "_call", call)
        app = create_app(
            Settings(telegram_bot_token="123:test", admin_user_ids=frozenset({1}), allowed_group_ids=frozenset({-100})),
            self.repo, moderation_gateway=gateway,
        )

        async def post(action: str, version: int | None = 1) -> int:
            # Really signed: these requests overlap, and patches that do not end in order never go away.
            headers = {"X-Telegram-Init-Data": signed_init_data("123:test", 1)}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                return (await client.post(
                    f"/v1/audit/events/{event}/{action}?chat_id=-100", headers=headers, json={"content_version": version},
                )).status_code

        return event, telegram, post

    def _audited(self, event: int) -> tuple[object, object]:
        row = self.repo.query_one("SELECT action, review_status FROM moderation_events WHERE id=%s", (event,))
        assert row is not None
        return row["action"], row["review_status"]

    async def test_audit_restore_leaves_a_running_verification_alone(self) -> None:
        for moment in ("asked", "not asked yet", "passed, not released", "failed, not removed", "approved", "passed"):
            with self.subTest(moment=moment):
                onboarding, _, gateway = self._admissions()
                event, telegram, post = self._audit()
                if moment == "not asked yet":
                    token = str(await self._apply(onboarding, 10))
                    gateway.approve_join_request.side_effect = asyncio.CancelledError
                    with self.assertRaises(asyncio.CancelledError):
                        _ = await onboarding.verify_token(token, OTHER_ID)
                    self.muted_until[OTHER_ID] = FOREVER
                else:
                    answer = await self._joined(onboarding)
                    release, ban = gateway.release_member, gateway.ban_member
                    if moment == "passed, not released":
                        gateway.release_member = AsyncMock(side_effect=TimeoutError)
                    elif moment == "failed, not removed":
                        gateway.ban_member = AsyncMock(side_effect=TimeoutError)
                    if moment != "asked":
                        how = {"approved": "approve", "failed, not removed": "refuse"}.get(moment, "answer")
                        _ = await asyncio.gather(
                            self._settle_verification(onboarding, how, answer), return_exceptions=True)
                    gateway.release_member, gateway.ban_member = release, ban
                self._block()
                over = moment in {"approved", "passed"}
                before = self.repo.query_one("SELECT * FROM member_onboarding WHERE user_id=%s", (OTHER_ID,))
                self.assertEqual(OTHER_ID in self.muted_until, not over)
                self.assertEqual(await post("restore"), 200 if over else 409)
                if over:
                    self.assertEqual(telegram["calls"], ["unbanChatMember", "restrictChatMember"])
                    self.assertFalse(self.repo.is_user_blocked(OTHER_ID))
                    self.assertEqual(self._audited(event), ("release", "false_positive"))
                else:
                    self.assertEqual((telegram["calls"], self.muted_until[OTHER_ID]), ([], FOREVER))
                    self.assertTrue(self.repo.is_user_blocked(OTHER_ID))
                    self.assertEqual(self._audited(event), ("needs_review", "pending"))
                    self.assertEqual(
                        self.repo.query_one("SELECT * FROM member_onboarding WHERE user_id=%s", (OTHER_ID,)), before)

    async def test_ban_and_restore_leave_one_consistent_result(self) -> None:
        for first in ("confirm-ban", "restore", "button"):
            for then in ("confirm-ban", "restore", "unban"):
                with self.subTest(first=first, then=then):
                    onboarding, _, gateway = self._admissions()
                    event, telegram, post = self._audit()
                    telegram["wait"] = asyncio.Event()

                    async def ban(*_: object) -> None:
                        telegram["banned"] = True

                    async def delete(*_: object) -> None:
                        telegram["reached"].set()
                        await telegram["wait"].wait()

                    async def unban(*_: object) -> None:
                        telegram["banned"] = False

                    gateway.ban_member, gateway.delete_message = AsyncMock(side_effect=ban), AsyncMock(side_effect=delete)
                    gateway.unban_member, gateway.replace_moderation_review = AsyncMock(side_effect=unban), AsyncMock()
                    callback = Mock(
                        data=f"moderation_review:ban:{event}", from_user=SimpleNamespace(id=1), answer=AsyncMock(),
                        message=SimpleNamespace(chat=SimpleNamespace(id=-100), message_id=50),
                    )
                    _ = self.repo.execute_write("UPDATE moderation_events SET review_message_id=50", ())
                    router = build_moderation_router(
                        cast(Any, SimpleNamespace(repository=self.repo, gateway=gateway)), frozenset({-100}),
                        cast(Any, SimpleNamespace(is_authorized_admin=AsyncMock(return_value=True))),
                    )
                    act: dict[str, Callable[[], Any]] = {
                        "confirm-ban": lambda: post("confirm-ban"), "restore": lambda: post("restore"),
                        "button": lambda: router.callback_query.handlers[0].callback(callback),
                        "unban": lambda: AdminActions(gateway, self.repo, frozenset()).perform_admin_unban(
                            Mock(chat=SimpleNamespace(id=-100), answer=AsyncMock()), OTHER_ID, OWNER_ID),
                    }
                    one = asyncio.create_task(act[first]())
                    await asyncio.wait_for(telegram["reached"].wait(), 3)
                    told = list(telegram["calls"])
                    two = asyncio.create_task(act[then]())
                    await asyncio.sleep(0.2)
                    # The second waits; nothing of it has reached Telegram.
                    self.assertEqual((two.done(), telegram["calls"]), (False, told))
                    gateway.unban_member.assert_not_awaited()
                    telegram["wait"].set()
                    _ = await asyncio.wait_for(asyncio.gather(one, two), 10)
                    self.assertEqual(telegram["banned"], then == "confirm-ban")
                    self.assertEqual(self.repo.is_user_blocked(OTHER_ID), telegram["banned"])
                    if then != "unban":  # which says nothing about the event
                        self.assertEqual(self._audited(event), (
                            ("permanent_ban", "confirmed") if telegram["banned"] else ("release", "false_positive")))

    async def test_bot_action_that_lost_its_turn_stores_nothing(self) -> None:
        for action in ("ban", "unban"):
            with self.subTest(action=action):
                _, _, gateway = self._admissions()
                event, _, _ = self._audit()
                _ = self.repo.execute_write("UPDATE moderation_events SET review_message_id=50", ())
                if action == "unban":
                    self._block()

                async def slow(*_: object, **__: object) -> None:
                    _ = self.repo.execute_write("UPDATE member_action_leases SET token='another'", ())

                gateway.ban_member, gateway.unban_member = AsyncMock(side_effect=slow), AsyncMock(side_effect=slow)
                gateway.delete_message, gateway.replace_moderation_review = AsyncMock(), AsyncMock()
                answer = AsyncMock()
                if action == "ban":
                    router = build_moderation_router(
                        cast(Any, SimpleNamespace(repository=self.repo, gateway=gateway)), frozenset({-100}),
                        cast(Any, SimpleNamespace(is_authorized_admin=AsyncMock(return_value=True))),
                    )
                    await router.callback_query.handlers[0].callback(Mock(
                        data=f"moderation_review:ban:{event}", from_user=SimpleNamespace(id=1), answer=answer,
                        message=SimpleNamespace(chat=SimpleNamespace(id=-100), message_id=50),
                    ))
                else:
                    await AdminActions(gateway, self.repo, frozenset()).perform_admin_unban(
                        Mock(chat=SimpleNamespace(id=-100), answer=answer), OTHER_ID, OWNER_ID)
                self.assertIn("另一项操作", answer.await_args.args[0])
                self.assertEqual(self.repo.is_user_blocked(OTHER_ID), action == "unban")
                self.assertEqual(self._audited(event), ("needs_review", "pending"))  # can be decided again
                gateway.replace_moderation_review.assert_not_awaited()
                _ = self.repo.execute_write("DELETE FROM member_action_leases", ())

    async def test_unblocking_is_all_or_nothing(self) -> None:
        self._block()
        with patch.object(type(self.repo), "_clear_join_cooldown", side_effect=RuntimeError("database gone")):
            with self.assertRaises(RuntimeError):
                _ = self.repo.unblock_user(OTHER_ID, -100)
        self.assertTrue(self.repo.is_user_blocked(OTHER_ID))
        self.assertTrue(self.repo.unblock_user(OTHER_ID, -100))
        self.assertFalse(self.repo.is_user_blocked(OTHER_ID))

    async def test_audit_action_without_its_turn_changes_nothing(self) -> None:
        for action in ("confirm-ban", "restore"):
            for moment in ("busy", "turn lost meanwhile", *(["turn lost after the ban"] if action == "confirm-ban" else [])):
                with self.subTest(action=action, moment=moment):
                    _ = self._admissions()
                    event, telegram, post = self._audit()
                    if action == "restore":
                        self._block()
                    blocked = self.repo.is_user_blocked(OTHER_ID)
                    if moment == "busy":
                        with patch("misakabot.audit_api.MuteLedger.member_lock", side_effect=MemberBusyError):
                            self.assertEqual(await post(action), 409)
                        self.assertEqual(telegram["calls"], [])
                    else:
                        telegram["wait"] = asyncio.Event()
                        if moment == "turn lost meanwhile":
                            telegram["at"] = {"banChatMember", "restrictChatMember"}
                        else:
                            blocked = True  # stored with the ban, which was still ours
                        slow = asyncio.create_task(post(action))
                        await asyncio.wait_for(telegram["reached"].wait(), 3)
                        _ = self.repo.execute_write("UPDATE member_action_leases SET token='another'", ())
                        telegram["wait"].set()
                        self.assertEqual(await slow, 409)
                    self.assertEqual(self.repo.is_user_blocked(OTHER_ID), blocked)
                    self.assertEqual(self._audited(event), ("needs_review", "pending"))
                    _ = self.repo.execute_write("DELETE FROM member_action_leases", ())

    # --- sixteenth review ---------------------------------------------------------------------

    async def _answered(self, onboarding: OnboardingService) -> None:
        self.assertTrue((await onboarding.verify_group_challenge(self._right_answer(onboarding), OTHER_ID)).accepted)
        onboarding.gateway.send_group_vps_challenge.reset_mock()

    async def test_second_reported_join_after_any_kind_of_admission(self) -> None:
        """A join that Telegram reported is known as one, even in the second of the application."""
        for delay in (0, 1):
            for told in ("once", "twice", "restarted in between", "departure reported", "stored by an older version"):
                with self.subTest(delay=delay, told=told):
                    onboarding, calls, gateway = self._admissions()
                    at = self._seconds_ago(200)
                    _ = await onboarding.start(JoinRequestInput(
                        -100, OTHER_ID, OTHER_ID, username="m", requested_at=at - timedelta(seconds=delay)))
                    gateway.is_group_member.return_value = True
                    with patch("misakabot.onboarding.datetime", wraps=datetime) as clock:
                        clock.now.return_value = at
                        await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
                        clock.now.return_value = self._seconds_ago(195)
                        await self._answered(onboarding)
                    if told == "stored by an older version":
                        _ = self.repo.execute_write("UPDATE member_joins SET reported=NULL", ())
                    if told == "departure reported":
                        await self._handled(
                            onboarding, self.MEMBER, self.LEFT, at=self._seconds_ago(45), actor=OTHER_ID)
                    calls.clear()
                    at = self._seconds_ago(20)
                    for _ in range(2):
                        await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
                        if told == "once":
                            break
                        if told == "restarted in between":
                            onboarding = await self._restarted(onboarding)
                    onboarding = await self._restarted(onboarding)
                    # What an older version stored in the same second could also stand for a lookup.
                    asked = not (told == "stored by an older version" and delay == 0)
                    self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1) if asked else ([], 0))

    async def test_first_report_after_a_lookup_is_the_same_membership(self) -> None:
        for reported_after in (0, 5, 60):  # seconds between the application and the join
            with self.subTest(reported_after=reported_after):
                onboarding, calls, gateway = self._admissions()
                await self._verified_long_ago(onboarding)
                gateway.is_group_member.return_value = True
                applied_at = self._seconds_ago(200)
                _ = await onboarding.start(
                    JoinRequestInput(-100, OTHER_ID, OTHER_ID, username="m", requested_at=applied_at))
                self.assertEqual(self._cards(onboarding), 1)
                await self._answered(onboarding)
                calls.clear()
                for _ in range(2):  # the first report, and its repetition
                    await self._handled(
                        onboarding, self.LEFT, self.MEMBER, at=applied_at + timedelta(seconds=reported_after),
                        actor=OTHER_ID)
                onboarding = await self._restarted(onboarding)
                self.assertEqual((calls, self._cards(onboarding)), ([], 0))
                for _ in range(2):  # now a report of that join is known, so another one is another join
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(20), actor=OTHER_ID)
                onboarding = await self._restarted(onboarding)
                self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1))

    async def test_refusal_closes_the_link_before_anybody_is_told(self) -> None:
        for what in ("told", "notice fails", "cut off", "another application meanwhile"):
            with self.subTest(what=what):
                onboarding, _, gateway = self._admissions()
                request = JoinRequestInput(-100, OTHER_ID, OTHER_ID, username="m", requested_at=self._seconds_ago(20))
                link = await onboarding.start(request)
                token = str(link.callback_data).split("session=")[1]
                self.assertTrue(onboarding.has_current_initial_verification(token, OTHER_ID))
                onboarding.set_join_guard_mode(-100, JoinGuardMode.PERMANENT_LOCKDOWN)
                onboarding.admin_user_ids = frozenset({OWNER_ID})
                seen: list[object] = []
                newer: list[str | None] = []

                async def notice(*_: object) -> None:
                    seen.extend((self._event()[0], onboarding.has_current_initial_verification(token, OTHER_ID)))
                    seen.append((await onboarding.verify_token(token, OTHER_ID)).accepted)
                    if what == "notice fails":
                        raise RuntimeError("Telegram")
                    if what == "cut off":
                        raise asyncio.CancelledError
                    if what == "another application meanwhile":
                        onboarding.set_join_guard_mode(-100, JoinGuardMode.NORMAL)
                        self.repo.execute_write("DELETE FROM join_request_events WHERE decision='rejected'", ())
                        newer.append(await self._apply(onboarding, 5))

                gateway.send_private_join_guard_alert = AsyncMock(side_effect=notice)
                if what == "cut off":
                    with self.assertRaises(asyncio.CancelledError):
                        _ = await onboarding.start(request)
                else:
                    self.assertIsNone((await onboarding.start(request)).callback_data)
                self.assertEqual(seen, ["rejected", False, False])
                gateway.send_private_join_guard_alert.assert_awaited_once()
                gateway.approve_join_request.assert_not_awaited()
                self.assertFalse(onboarding.has_current_initial_verification(token, OTHER_ID))
                if what == "another application meanwhile":
                    gateway.decline_join_request.assert_not_awaited()  # it would hit the newer one
                    self.assertTrue(onboarding.has_current_initial_verification(str(newer[0]), OTHER_ID))
                    continue
                if what == "cut off":  # delivered again
                    self.assertIsNone((await onboarding.start(request)).callback_data)
                gateway.decline_join_request.assert_awaited_once()

    async def test_refusal_that_comes_too_late_is_not_stored(self) -> None:
        for since in ("passed", "left", "newer application"):
            with self.subTest(since=since):
                onboarding, _, gateway = self._admissions()
                request = JoinRequestInput(-100, OTHER_ID, OTHER_ID, username="m", requested_at=self._seconds_ago(20))
                token = str((await onboarding.start(request)).callback_data).split("session=")[1]
                newer = None
                if since == "passed":
                    self.assertTrue((await onboarding.verify_token(token, OTHER_ID)).accepted)
                elif since == "left":
                    self.repo.record_member_departure(-100, OTHER_ID, self._seconds_ago(5).isoformat())
                else:
                    newer = await self._apply(onboarding, 5)
                before = self.repo.verification(-100, OTHER_ID)
                self.assertIsNone(
                    self.repo.refuse_join_request(request, "lockdown", datetime.now(timezone.utc).isoformat()))
                self.assertEqual(self.repo.verification(-100, OTHER_ID), before)
                self.assertFalse(self.repo.has_recent_rejected_join_request(
                    -100, OTHER_ID, self._seconds_ago(60).isoformat()))
                if newer:
                    self.assertTrue(onboarding.has_current_initial_verification(newer, OTHER_ID))

    def _edit_audited(self, event: int, text: str = "new text that nobody has reviewed") -> None:
        incoming = MessageInput(chat_id=-100, message_id=17, user_id=OTHER_ID, text=text)
        normal = normalize_message(text)
        self.assertEqual(event, self.repo.record(
            incoming, normal, detect_suspicion(normal), None, Action.NEEDS_REVIEW, ReviewStatus.PENDING))

    async def test_audit_decision_is_only_about_the_version_that_was_shown(self) -> None:
        acted = {"confirm-ban": True, "restore": False}  # whether the member is blocked afterwards
        for action in acted:
            for what in ("unchanged", "same text again", "old page", "edited before", "edited while queued",
                         "edited during the first request", "edited during the last request"):
                with self.subTest(action=action, what=what):
                    _ = self._admissions()
                    event, telegram, post = self._audit()
                    if action == "restore":
                        self._block()
                    blocked = self.repo.is_user_blocked(OTHER_ID)
                    if what in ("unchanged", "same text again"):
                        if what == "same text again":
                            self._edit_audited(event, "old event")
                        self.assertEqual(await post(action), 200)
                        self.assertEqual(self.repo.is_user_blocked(OTHER_ID), acted[action])
                        self.assertNotEqual(self._audited(event), ("needs_review", "pending"))
                        continue
                    if what in ("old page", "edited before"):
                        if what == "edited before":
                            self._edit_audited(event)
                        code = await post(action, None if what == "old page" else 1)
                    elif what == "edited while queued":
                        async with self._ledger().member_lock(-100, OTHER_ID):
                            queued = asyncio.create_task(post(action))
                            await asyncio.sleep(0.05)
                            self._edit_audited(event)
                        code = await queued
                    else:
                        first = {"confirm-ban": "banChatMember", "restore": "unbanChatMember"}[action]
                        telegram["wait"] = asyncio.Event()
                        if what == "edited during the first request":
                            telegram["at"] = {first}
                        running = asyncio.create_task(post(action))
                        await asyncio.wait_for(telegram["reached"].wait(), 3)
                        self._edit_audited(event)
                        telegram["wait"].set()
                        code = await running
                        blocked = acted[action]  # that happened, and stays on record
                        if action == "confirm-ban" and what == "edited during the first request":
                            self.assertEqual(telegram["calls"], ["banChatMember"])  # nobody has seen the new text
                    self.assertEqual(code, 409)
                    if what in ("old page", "edited before", "edited while queued"):
                        self.assertEqual(telegram["calls"], [])
                    self.assertEqual(self.repo.is_user_blocked(OTHER_ID), blocked)
                    self.assertEqual(self._audited(event), ("needs_review", "pending"))
                    # The new content can be decided about by itself.
                    telegram["wait"] = None
                    self.assertEqual(await post(action, 1 if what == "old page" else 2), 200)
                    self.assertLessEqual(telegram["calls"].count("banChatMember"), 1)

    async def test_ban_is_stored_whatever_becomes_of_the_message(self) -> None:
        for reason in ("Bad Request: message to delete not found", "Bad Request: message can't be deleted"):
            for then in ("again", "restored", "unbanned", "unblocked elsewhere"):
                with self.subTest(reason=reason, then=then):
                    onboarding, _, _ = self._admissions()
                    event, telegram, post = self._audit()
                    telegram["fails"] = {"deleteMessage": reason}
                    absent = "not found" in reason
                    self.assertEqual(await post("confirm-ban"), 200 if absent else 502)
                    self.assertTrue(self.repo.is_user_blocked(OTHER_ID))
                    self.assertEqual(
                        self._audited(event), ("permanent_ban", "confirmed") if absent else ("needs_review", "pending"))
                    if absent:
                        continue
                    self.assertEqual(await post("confirm-ban"), 502)
                    self.assertEqual(telegram["calls"].count("banChatMember"), 1)  # only the message is left to do
                    if then == "restored":
                        self.assertEqual(await post("restore"), 200)
                        self.assertFalse(self.repo.is_user_blocked(OTHER_ID))
                    elif then == "unbanned":
                        gateway = onboarding.gateway
                        gateway.unban_member = AsyncMock()
                        await AdminActions(gateway, self.repo, frozenset()).perform_admin_unban(
                            Mock(chat=SimpleNamespace(id=-100), answer=AsyncMock()), OTHER_ID, OWNER_ID)
                    elif then == "unblocked elsewhere":
                        _ = self.repo.unblock_user(OTHER_ID)
                    telegram["fails"] = {}
                    self.assertEqual(await post("confirm-ban"), 200)
                    self.assertTrue(self.repo.is_user_blocked(OTHER_ID))
                    self.assertEqual(telegram["calls"].count("banChatMember"), 1 if then == "again" else 2)
                    self.assertEqual(self._audited(event), ("permanent_ban", "confirmed"))

    async def test_failed_ban_is_never_stored(self) -> None:
        _ = self._admissions()
        event, telegram, post = self._audit()
        telegram["fails"] = {"banChatMember": "Bad Request: not enough rights"}
        self.assertEqual(await post("confirm-ban"), 502)
        self.assertEqual(telegram["calls"], ["banChatMember"])
        self.assertFalse(self.repo.is_user_blocked(OTHER_ID))
        self.assertEqual(self._audited(event), ("needs_review", "pending"))

    async def test_telegram_errors_are_recognised_without_showing_the_token(self) -> None:
        answers = iter([
            httpx.Response(400, json={"ok": False, "description": "Bad Request: message to delete not found"}),
            httpx.Response(403, json={"ok": False, "description": "Forbidden"}), httpx.Response(502, text="<html>"),
        ])
        client = httpx.AsyncClient
        gateway = TelegramAuditModerationGateway("123:secret")
        with patch("misakabot.audit_api.httpx.AsyncClient", side_effect=lambda **options: client(
            transport=httpx.MockTransport(lambda _: next(answers)), **options
        )):
            await gateway.delete_message(-100, 17)
            for _ in range(2):
                with self.assertRaises(TelegramCallError) as refused:
                    await gateway.delete_message(-100, 17)
                self.assertNotIn("secret", str(refused.exception))

    async def test_unblocked_member_who_was_removed_and_came_back_is_muted_again(self) -> None:
        """The removal landed but its result was lost. Afterwards the old question has no restriction."""
        for first in ("join", "background"):
            with self.subTest(first=first):
                onboarding, calls, gateway = self._admissions()
                gateway.is_group_member.return_value = True
                await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(100), actor=OTHER_ID)
                self._block()
                real = gateway.ban_member

                async def landed(*arguments: object, **options: object) -> None:
                    await real(*arguments, **options)
                    raise asyncio.CancelledError

                gateway.ban_member = landed
                with self.assertRaises(asyncio.CancelledError):
                    _ = await onboarding.verify_group_challenge(self._right_answer(onboarding), OTHER_ID)
                gateway.ban_member = real
                self.assertEqual(calls, ["hold", "ban"])
                self.muted_until.clear()
                _ = self.repo.execute_write("DELETE FROM member_action_leases", ())
                _ = self.repo.execute_write("UPDATE member_pending_writes SET until=%s", (self._seconds_ago(1).isoformat(),))
                await self._left(onboarding, "removed", self._seconds_ago(50))
                _ = self.repo.unblock_user(OTHER_ID, -100)
                calls.clear()
                gateway.send_group_vps_challenge.reset_mock()
                if first == "background":
                    _ = self.repo.execute_write(
                        "UPDATE member_onboarding SET updated_at=%s", (self._seconds_ago(300).isoformat(),))
                    _ = await onboarding.resume_unfinished_group_decisions(frozenset({-100}))
                await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(20), actor=OTHER_ID)
                self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1))

    async def test_first_message_counts_in_every_membership(self) -> None:
        for how in ("left", "removed", "not reported"):
            with self.subTest(how=how):
                onboarding, _, gateway = self._admissions()
                _ = self.repo.execute_write("DELETE FROM member_first_observations", ())
                await self._verified_member(onboarding)
                first = self._seconds_ago(170)
                self.assertTrue(onboarding.mark_first_observed_message(-100, OTHER_ID, first))
                self.assertFalse(onboarding.mark_first_observed_message(-100, OTHER_ID, self._seconds_ago(165)))
                if how != "not reported":
                    await self._left(onboarding, how, self._seconds_ago(50))
                gateway.is_group_member.return_value = True
                at = self._seconds_ago(20)
                await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
                await self._answered(onboarding)
                self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.PENDING_FIRST_MESSAGE)
                spoken = datetime.now(timezone.utc)
                self.assertFalse(onboarding.mark_first_observed_message(-100, OTHER_ID, spoken))  # not the first ever
                self.assertIs(self.repo.onboarding_state(-100, OTHER_ID), OnboardingState.OBSERVING)
                await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)  # reported again
                if how != "not reported":
                    await self._left(onboarding, how, self._seconds_ago(50))
                record = self.repo.verification(-100, OTHER_ID)
                assert record is not None
                self.assertEqual((record.state, record.first_message_at), (OnboardingState.OBSERVING, spoken))
                row = self.repo.query_one("SELECT first_message_at AS at FROM member_first_observations", ())
                assert row is not None
                self.assertEqual(datetime.fromisoformat(str(row["at"])), first)

    # --- seventeenth review: records of older versions ------------------------------------------

    async def test_refusal_ends_the_link_of_a_record_without_the_time_of_its_application(self) -> None:
        """Released before 16638f8: only ``updated_at`` tells when such an application was made."""
        for legacy in (True, False):
            for what in ("repeated", "link renewed since", "cut off by the old version", "newer refused", "older refused"):
                with self.subTest(legacy=legacy, what=what):
                    onboarding, _, gateway = self._admissions()
                    token = str(await self._apply(onboarding, 20))
                    at = datetime.fromisoformat(str(
                        self.repo.query_all("SELECT requested_at FROM join_request_events", ())[0]["requested_at"]))
                    request = JoinRequestInput(-100, OTHER_ID, OTHER_ID, username="m", requested_at=at)
                    if legacy:
                        _ = self.repo.execute_write("UPDATE member_onboarding SET verification_requested_at=NULL", ())
                    if what == "link renewed since":  # an approval that Telegram had refused
                        _ = self.repo.execute_write(
                            "UPDATE member_onboarding SET updated_at=%s", (self._seconds_ago(8).isoformat(),))
                    self.repo.initialize()
                    self.assertTrue(onboarding.has_current_initial_verification(token, OTHER_ID))
                    onboarding.set_join_guard_mode(-100, JoinGuardMode.PERMANENT_LOCKDOWN)
                    onboarding.admin_user_ids = frozenset({OWNER_ID})
                    seen: list[bool] = []

                    async def notice(
                        *_: object, onboarding: OnboardingService = onboarding, token: str = token,
                        seen: list[bool] = seen,
                    ) -> None:
                        seen.append(onboarding.has_current_initial_verification(token, OTHER_ID))
                        seen.append((await onboarding.verify_token(token, OTHER_ID)).accepted)

                    gateway.send_private_join_guard_alert = AsyncMock(side_effect=notice)
                    if what == "cut off by the old version":  # which closed the link only after the notice
                        _ = self.repo.execute_write("UPDATE join_request_events SET decision='rejected'", ())
                    elif what == "newer refused":
                        self.assertIsNone(await self._apply(onboarding, 5))
                    elif what == "older refused":
                        request = replace(request, requested_at=at - timedelta(seconds=30))
                        self.assertIsNone((await onboarding.start(request)).callback_data)
                        self.assertFalse(self.repo.close_refused_application(request, datetime.now(timezone.utc).isoformat()))
                        gateway.decline_join_request.assert_not_awaited()  # it would hit the newer one
                        self.assertTrue(onboarding.has_current_initial_verification(token, OTHER_ID))
                        self.assertTrue((await onboarding.verify_token(token, OTHER_ID)).accepted)
                        continue
                    else:
                        self.assertIsNone((await onboarding.start(request)).callback_data)
                    if what != "cut off by the old version":
                        self.assertEqual(seen, [False, False])
                        gateway.decline_join_request.assert_awaited_once()
                    self.assertFalse(onboarding.has_current_initial_verification(token, OTHER_ID))
                    self.assertFalse((await onboarding.verify_token(token, OTHER_ID)).accepted)
                    gateway.approve_join_request.assert_not_awaited()

    async def test_reported_joins_are_recovered_only_where_that_is_certain(self) -> None:
        """An older version did not store whether Telegram had reported a join."""
        for what, certain in (
            ("reported", True), ("looked up", False), ("looked up, cut off before the question", False),
            ("reported to a returning member", False), ("left in that second", False),
        ):
            with self.subTest(what=what):
                onboarding, calls, gateway = self._admissions()
                gateway.is_group_member.return_value = True
                at = self._seconds_ago(200)
                request = JoinRequestInput(-100, OTHER_ID, OTHER_ID, username="m", requested_at=at)
                with patch("misakabot.onboarding.datetime", wraps=datetime) as clock:
                    clock.now.return_value = at
                    if what in ("reported", "left in that second"):
                        _ = await onboarding.start(request)
                    else:
                        await self._verified_long_ago(onboarding)
                        _ = self.repo.execute_write(
                            "UPDATE member_onboarding SET created_at=%s", (self._seconds_ago(7200).isoformat(),))
                        gateway.is_group_member.return_value = not what.startswith("reported")
                        _ = await onboarding.start(request)
                        gateway.is_group_member.return_value = True
                    if not what.startswith("looked up"):
                        await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
                    clock.now.return_value = self._seconds_ago(195)
                    await self._answered(onboarding)
                if what == "looked up, cut off before the question":  # so it went on as the join before
                    _ = self.repo.execute_write("UPDATE member_onboarding SET verification_flow='direct_join'", ())
                if what == "left in that second":
                    self.repo.record_member_departure(-100, OTHER_ID, at.isoformat())
                for _ in range(2):  # the upgrade happens once; what is unknown stays so
                    _ = self.repo.execute_write("ALTER TABLE member_joins DROP COLUMN reported", ())
                    self.repo.initialize()
                    row = self.repo.query_one("SELECT joined_at, reported FROM member_joins", ())
                    assert row is not None
                    self.assertEqual(row["reported"], 1 if certain else None)
                    self.assertEqual(datetime.fromisoformat(str(row["joined_at"])), at)
                self.repo.initialize()
                if what == "left in that second":
                    continue
                calls.clear()
                for _ in range(2):
                    await self._handled(onboarding, self.LEFT, self.MEMBER, at=self._seconds_ago(20), actor=OTHER_ID)
                onboarding = await self._restarted(onboarding)
                self.assertEqual((calls, self._cards(onboarding)), (["hold"], 1) if certain else ([], 0))

    async def test_recovery_of_reported_joins_is_not_repeated_later(self) -> None:
        onboarding, _, _ = self._admissions()
        at = self._seconds_ago(200)
        _ = await onboarding.start(JoinRequestInput(-100, OTHER_ID, OTHER_ID, username="m", requested_at=at))
        await self._handled(onboarding, self.LEFT, self.MEMBER, at=at, actor=OTHER_ID)
        _ = self.repo.execute_write("UPDATE member_joins SET reported=NULL", ())
        self.repo.initialize()
        self.assertEqual(self.repo.query_all("SELECT reported FROM member_joins", ())[0]["reported"], None)


@requires_postgres
class PostgresChatMuteTests(ChatMuteTests):
    def make_repository(self) -> AuditRepository:
        return isolated_repository(self)
