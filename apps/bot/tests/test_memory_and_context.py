from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pydantic_ai.models
from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.types import Message, Update, User
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from misakabot.ai_models import ModelBundle
from misakabot.context_builder import ContextBuilder
from misakabot.domain import ReplyRequest
from misakabot.gateway import AiogramGateway
from misakabot.handlers import build_dispatcher
from misakabot.llm import RuleBasedModerationClient
from misakabot.memory_agent import MemoryExtractionService
from misakabot.onboarding import OnboardingService
from misakabot.pydantic_chat import PydanticGroupReplyClient
from misakabot.repository import AuditRepository, POSTGRES_SCHEMA
from misakabot.service import ModerationService

pydantic_ai.models.ALLOW_MODEL_REQUESTS = False


class MemoryExtractionAndGovernanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.repo = AuditRepository(Path(self.tempdir.name) / "mem.sqlite3")
        self.repo.initialize()
        self.now = datetime(2026, 11, 22, 12, 0, tzinfo=timezone.utc)

    async def test_hearsay_and_unopted_user_rejected_while_opted_user_and_group_enter_candidate(self) -> None:
        t1 = (self.now - timedelta(minutes=10)).isoformat()
        t2 = (self.now - timedelta(minutes=9)).isoformat()
        t3 = (self.now - timedelta(minutes=8)).isoformat()
        # User 10 opted in; User 20 did NOT opt in; User 30 makes a joke about User 10
        self.repo.set_user_auto_extract(-100, 10, True, t1)
        self.repo.upsert_group_message(
            chat_id=-100, message_id=1, user_id=10, display_name="Alice", username="alice",
            is_bot=False, text="我平时主要用 Debian 12 + Docker", reply_to_message_id=None, sent_at=t1, now=t1,
        )
        self.repo.upsert_group_message(
            chat_id=-100, message_id=2, user_id=30, display_name="Bob", username="bob",
            is_bot=False, text="哈哈 Alice 其实是卖机场服务器的", reply_to_message_id=None, sent_at=t2, now=t2,
        )
        self.repo.upsert_group_message(
            chat_id=-100, message_id=3, user_id=20, display_name="Carol", username="carol",
            is_bot=False, text="本群每周五晚做网络测试", reply_to_message_id=None, sent_at=t3, now=t3,
        )

        def extraction_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[
                ToolCallPart("propose_memory_candidates", {
                    "candidates": [
                        # Valid opted-in self fact
                        {
                            "scope": "user", "subject_user_id": 10, "memory_key": "os",
                            "content": "常用 Debian 12 和 Docker", "source_message_id": 1,
                        },
                        # Invalid: Bob joking about Alice (source_author_id=30 != subject_user_id=10)
                        {
                            "scope": "user", "subject_user_id": 10, "memory_key": "job",
                            "content": "卖机场服务器", "source_message_id": 2,
                        },
                        # Invalid: Carol did not opt in for user memory
                        {
                            "scope": "user", "subject_user_id": 20, "memory_key": "note",
                            "content": "未授权个人记忆", "source_message_id": 3,
                        },
                        # Valid group candidate (must stay status='candidate' until admin confirms!)
                        {
                            "scope": "group", "subject_user_id": None, "memory_key": "schedule",
                            "content": "本群每周五晚做网络测试", "source_message_id": 3,
                        },
                    ]
                })
            ])

        bundle = ModelBundle(
            model=FunctionModel(extraction_model),
            model_settings=None,
            output_mode="tool",
            provider_name="test",
            model_name="test-ext",
        )
        extractor = MemoryExtractionService(bundle, self.repo)
        stored = await extractor.extract_for_chat(-100, now=self.now)
        self.assertEqual(stored, 2)

        # User 10 has ONLY the self-authored candidate, never Bob's joke, and nothing auto-confirmed!
        u10_confirmed = self.repo.list_memories(-100, scope="user", user_id=10, status="confirmed")
        u10_candidates = self.repo.list_memories(-100, scope="user", user_id=10, status="candidate")
        self.assertEqual(u10_confirmed, [])
        self.assertEqual([m.content for m in u10_candidates], ["常用 Debian 12 和 Docker"])

        # Group candidate stays pending until admin confirms
        g_confirmed = self.repo.list_memories(-100, scope="group", status="confirmed")
        g_candidates = self.repo.list_memories(-100, scope="group", status="candidate")
        self.assertEqual(g_confirmed, [])
        self.assertEqual([m.content for m in g_candidates], ["本群每周五晚做网络测试"])

    async def test_clear_fences_in_flight_extraction_from_resurrecting_memory(self) -> None:
        t1 = (self.now - timedelta(minutes=5)).isoformat()
        self.repo.set_user_auto_extract(-100, 10, True, t1)
        self.repo.upsert_group_message(
            chat_id=-100, message_id=10, user_id=10, display_name="Alice", username="alice",
            is_bot=False, text="我喜欢用 Ubuntu 24.04", reply_to_message_id=None, sent_at=t1, now=t1,
        )

        def extraction_model_with_concurrent_clear(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            # Simulate user running /my_memory clear while extraction LLM call is in flight!
            self.repo.revoke_all_user_memories(-100, 10, datetime.now(timezone.utc).isoformat())
            return ModelResponse(parts=[
                ToolCallPart("propose_memory_candidates", {
                    "candidates": [{
                        "scope": "user", "subject_user_id": 10, "memory_key": "os",
                        "content": "喜欢用 Ubuntu 24.04", "source_message_id": 10,
                    }]
                })
            ])

        bundle = ModelBundle(
            model=FunctionModel(extraction_model_with_concurrent_clear),
            model_settings=None,
            output_mode="tool",
            provider_name="test",
            model_name="test-ext",
        )
        extractor = MemoryExtractionService(bundle, self.repo)
        stored = await extractor.extract_for_chat(-100, now=self.now)
        self.assertEqual(stored, 0)
        self.assertEqual(self.repo.list_memories(-100, scope="user", user_id=10, status="candidate"), [])
        self.assertEqual(self.repo.list_memories(-100, scope="user", user_id=10, status="confirmed"), [])

    def test_expired_and_revoked_memories_are_not_recalled_and_cross_user_isolated(self) -> None:
        now_iso = self.now.isoformat()
        past_iso = (self.now - timedelta(minutes=1)).isoformat()
        future_iso = (self.now + timedelta(days=7)).isoformat()
        m_valid = self.repo.create_memory_record(
            chat_id=-100, user_id=10, scope="user", memory_key="os", content="常用 Debian",
            source_message_id=1, source_author_id=10, source_excerpt="Debian",
            confirmation_type="explicit_user", status="confirmed", now=now_iso, expires_at=future_iso,
        )
        _ = self.repo.create_memory_record(
            chat_id=-100, user_id=10, scope="user", memory_key="tmp", content="临时排障 Debian",
            source_message_id=2, source_author_id=10, source_excerpt="tmp",
            confirmation_type="explicit_user", status="confirmed", now=now_iso, expires_at=past_iso,
        )
        _ = self.repo.create_memory_record(
            chat_id=-100, user_id=20, scope="user", memory_key="os", content="用户20私人偏好 Debian",
            source_message_id=3, source_author_id=20, source_excerpt="u20",
            confirmation_type="explicit_user", status="confirmed", now=now_iso,
        )
        found_u10 = self.repo.search_memories(-100, {"debian"}, scope="user", user_id=10, now_iso=now_iso)
        self.assertEqual([m.id for m in found_u10], [m_valid])
        # Revoking immediately excludes from recall
        self.assertTrue(self.repo.revoke_memory_record(m_valid, -100, now_iso, user_id=10))
        self.assertEqual(self.repo.search_memories(-100, {"debian"}, scope="user", user_id=10, now_iso=now_iso), [])

    def test_postgres_schema_contains_all_new_tables_and_indexes(self) -> None:
        for marker in (
            "CREATE TABLE IF NOT EXISTS group_messages",
            "idx_group_messages_chat_sent_msg",
            "CREATE TABLE IF NOT EXISTS group_members",
            "idx_group_members_chat_username",
            "CREATE TABLE IF NOT EXISTS long_term_memories",
            "idx_long_term_memories_scope",
            "CREATE TABLE IF NOT EXISTS user_memory_opt_in",
            "CREATE TABLE IF NOT EXISTS memory_extraction_cursors",
        ):
            self.assertIn(marker, POSTGRES_SCHEMA)

    async def test_member_self_service_my_memory_and_admin_group_memory_commands(self) -> None:
        session = AsyncMock(spec=BaseSession)
        bot = Bot("123456:offline-test-token", session=session)
        bot._me = User(id=bot.id, is_bot=True, first_name="Test", username="TestBot")
        session.return_value = Message(
            message_id=700, date=datetime.now(timezone.utc),
            chat={"id": -100, "type": "supergroup"}, text="ok",
        )
        gateway = AiogramGateway(bot, self.repo)
        gateway.is_group_administrator = AsyncMock(return_value=False)
        service = ModerationService(self.repo, gateway, RuleBasedModerationClient())
        onboarding = OnboardingService(self.repo, gateway)
        dispatcher = build_dispatcher(
            bot, service, onboarding, frozenset({-100}), frozenset({999}),
            bot_user_id=bot.id, bot_username="TestBot",
        )
        try:
            # Non-admin can use /my_memory remember without being deleted
            await dispatcher.feed_update(bot, Update.model_validate({
                "update_id": 10,
                "message": {
                    "message_id": 100, "date": int(self.now.timestamp()),
                    "chat": {"id": -100, "type": "supergroup"},
                    "from": {"id": 42, "is_bot": False, "first_name": "Member"},
                    "text": "/my_memory remember 我习惯用中文简短回复",
                },
            }))
            saved = self.repo.list_memories(-100, scope="user", user_id=42, status="confirmed")
            self.assertEqual([m.content for m in saved], ["我习惯用中文简短回复"])
            methods = [type(call.args[1]).__name__ for call in session.await_args_list]
            self.assertNotIn("DeleteMessage", methods)

            # Admin confirms a group memory candidate via callback
            cand_id = self.repo.create_memory_record(
                chat_id=-100, user_id=None, scope="group", memory_key="rule", content="禁止刷屏",
                source_message_id=5, source_author_id=42, source_excerpt="禁止刷屏",
                confirmation_type="candidate_extracted", status="candidate", now=self.now.isoformat(),
            )
            gateway.is_group_administrator = AsyncMock(return_value=True)
            await dispatcher.feed_update(bot, Update.model_validate({
                "update_id": 11,
                "callback_query": {
                    "id": "cb-1", "chat_instance": "ci-1", "data": f"gmem:confirm:{cand_id}",
                    "from": {"id": 999, "is_bot": False, "first_name": "Admin"},
                    "message": {
                        "message_id": 701, "date": int(self.now.timestamp()),
                        "chat": {"id": -100, "type": "supergroup"}, "text": "候选",
                    },
                },
            }))
            confirmed = self.repo.list_memories(-100, scope="group", status="confirmed")
            self.assertEqual([m.content for m in confirmed], ["禁止刷屏"])
        finally:
            await bot.session.close()

    async def test_memory_off_blocks_structured_recall_context_injection_and_extraction(self) -> None:
        now_iso = self.now.isoformat()
        self.repo.set_assistant_memory_enabled(-100, 10, True, now_iso)
        self.repo.set_user_auto_extract(-100, 10, True, now_iso)
        _ = self.repo.create_memory_record(
            chat_id=-100, user_id=10, scope="user", memory_key="os", content="我常用 Arch Linux",
            source_message_id=1, source_author_id=10, source_excerpt="Arch Linux",
            confirmation_type="explicit_user", status="confirmed", now=now_iso,
        )
        # Turn memory OFF via /memory off
        self.repo.set_assistant_memory_enabled(-100, 10, False, now_iso)

        # 1. ContextBuilder must NOT inject structured user memories
        builder = ContextBuilder(self.repo)
        built = builder.build(
            ReplyRequest(chat_id=-100, user_id=10, message_id=20, user_message="Arch Linux 怎么更新", now=self.now)
        )
        self.assertNotIn("我常用 Arch Linux", built.prompt_text)

        # 2. recall_user_memory tool must refuse recall when memory is off
        tool_returns: list[str] = []

        def fake_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            for msg in messages:
                for part in msg.parts:
                    if getattr(part, "part_kind", "") == "tool-return":
                        tool_returns.append(str(part.content))
            if not tool_returns:
                return ModelResponse(parts=[ToolCallPart("recall_user_memory", {"query": "Arch"})])
            return ModelResponse(parts=[
                ToolCallPart("deliver_reply", {
                    "answer": "好的。", "source_message_ids": [], "needs_clarification": False, "cited_doc_urls": [],
                })
            ])

        bundle = ModelBundle(
            model=FunctionModel(fake_model), model_settings=None,
            output_mode="tool", provider_name="test", model_name="test-chat",
        )
        chat_client = PydanticGroupReplyClient(bundle, self.repo, builder)
        _ = await chat_client.reply_structured(
            ReplyRequest(chat_id=-100, user_id=10, message_id=21, user_message="Arch Linux", now=self.now)
        )
        self.assertTrue(tool_returns)
        self.assertNotIn("我常用 Arch Linux", "\n".join(tool_returns))
        self.assertIn("已关闭个人记忆", "\n".join(tool_returns))

        # 3. Background extraction must NOT store user candidates when memory is off
        self.repo.upsert_group_message(
            chat_id=-100, message_id=30, user_id=10, display_name="Alice", username="alice",
            is_bot=False, text="我也常用 FreeBSD", reply_to_message_id=None, sent_at=now_iso, now=now_iso,
        )

        def ext_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return ModelResponse(parts=[
                ToolCallPart("propose_memory_candidates", {
                    "candidates": [{
                        "scope": "user", "subject_user_id": 10, "memory_key": "os2",
                        "content": "常用 FreeBSD", "source_message_id": 30,
                    }]
                })
            ])

        ext_bundle = ModelBundle(
            model=FunctionModel(ext_model), model_settings=None,
            output_mode="tool", provider_name="test", model_name="test-ext",
        )
        stored = await MemoryExtractionService(ext_bundle, self.repo).extract_for_chat(-100, now=self.now)
        self.assertEqual(stored, 0)
        self.assertEqual(self.repo.list_memories(-100, scope="user", user_id=10, status="candidate"), [])

    def test_group_memory_confirm_and_revoke_cannot_modify_personal_memory(self) -> None:
        now_iso = self.now.isoformat()
        user_cand_id = self.repo.create_memory_record(
            chat_id=-100, user_id=42, scope="user", memory_key="pref", content="个人候选记忆",
            source_message_id=1, source_author_id=42, source_excerpt="个人候选",
            confirmation_type="candidate_extracted", status="candidate", now=now_iso,
        )
        user_conf_id = self.repo.create_memory_record(
            chat_id=-100, user_id=42, scope="user", memory_key="pref2", content="个人已确认记忆",
            source_message_id=2, source_author_id=42, source_excerpt="个人已确认",
            confirmation_type="explicit_user", status="confirmed", now=now_iso,
        )
        # Group-scope confirm/revoke (user_id=None) must NOT touch scope='user' rows!
        self.assertFalse(self.repo.confirm_memory_record(user_cand_id, -100, "admin_confirmed", now_iso))
        self.assertFalse(self.repo.revoke_memory_record(user_conf_id, -100, now_iso))
        self.assertEqual(
            [m.id for m in self.repo.list_memories(-100, scope="user", user_id=42, status="candidate")],
            [user_cand_id],
        )
        self.assertEqual(
            [m.id for m in self.repo.list_memories(-100, scope="user", user_id=42, status="confirmed")],
            [user_conf_id],
        )
