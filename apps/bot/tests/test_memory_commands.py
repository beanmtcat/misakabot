"""Offline regression tests for natural-language group alias & memory management."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pydantic_ai.models
from aiogram import Bot
from aiogram.types import Chat, Message, Update, User
from pydantic_ai.messages import ModelMessage, ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from misakabot.ai_models import ModelBundle
from misakabot.context_builder import ContextBuilder
from misakabot.domain import ModerationVerdict, ReplyRequest
from misakabot.group_reply import GroupReplyService
from misakabot.handlers import build_dispatcher
from misakabot.memory_command import MemoryActionPlan, MemoryCommandService, might_be_memory_command
from misakabot.onboarding import OnboardingService
from misakabot.pydantic_chat import PydanticGroupReplyClient
from misakabot.repository import AuditRepository
from misakabot.service import ModerationService

# Strictly guarantee zero real network / model calls in tests.
pydantic_ai.models.ALLOW_MODEL_REQUESTS = False


def _user(uid: int, first_name: str, username: str | None = None, is_bot: bool = False) -> User:
    return User(id=uid, is_bot=is_bot, first_name=first_name, username=username)


def _message(
    *,
    chat_id: int = -1001,
    message_id: int = 100,
    sender: User,
    text: str,
    reply_to: Message | None = None,
    date: datetime | None = None,
) -> Message:
    return Message(
        message_id=message_id,
        date=date or datetime(2026, 4, 18, 12, 0, tzinfo=timezone.utc),
        chat=Chat(id=chat_id, type="supergroup", title="Test Group"),
        from_user=sender,
        text=text,
        reply_to_message=reply_to,
    )


def _extract_last_user_prompt(messages: list[ModelMessage]) -> str:
    for msg in reversed(messages):
        for part in msg.parts:
            content = getattr(part, "content", None)
            if isinstance(content, str):
                return content
    return ""


def _plan_response(plan: MemoryActionPlan) -> ModelResponse:
    return ModelResponse(
        parts=[
            ToolCallPart(
                tool_name="plan_memory_action",
                args=plan.model_dump(mode="json"),
                tool_call_id="plan-1",
            )
        ]
    )


def _make_plan_bundle(plan_fn) -> ModelBundle:
    """Build a ModelBundle with a deterministic FunctionModel returning MemoryActionPlan."""

    def _model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        prompt = _extract_last_user_prompt(messages)
        plan = plan_fn(prompt)
        return _plan_response(plan)

    return ModelBundle(
        model=FunctionModel(_model_fn),
        model_settings=None,
        output_mode="tool",
        provider_name="test",
        model_name="fake-plan",
    )


class FakeGateway:
    def __init__(self, admin_ids: set[int] | None = None, *, fail_admin_check: bool = False) -> None:
        self.admin_ids: set[int] = set(admin_ids or ())
        self.fail_admin_check: bool = fail_admin_check
        self.review_cards: list[tuple[int, int, int, str]] = []
        self.deleted_messages: list[tuple[int, int]] = []
        self._next_msg_id = 9000

    async def is_group_administrator(self, chat_id: int, user_id: int) -> bool:
        if self.fail_admin_check:
            raise RuntimeError("telegram gateway unavailable")
        return user_id in self.admin_ids

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        self.deleted_messages.append((chat_id, message_id))

    async def send_moderation_review(
        self, chat_id: int, source_message_id: int, event_id: int, reason: str
    ) -> int:
        self._next_msg_id += 1
        self.review_cards.append((chat_id, source_message_id, event_id, reason))
        return self._next_msg_id


class FakeModerationLLM:
    def __init__(self, *, flag_ads: bool = True) -> None:
        self.flag_ads = flag_ads
        self.calls: list[str] = []

    async def judge(self, normalized, signals) -> ModerationVerdict:
        text = normalized.raw_text
        self.calls.append(text)
        if self.flag_ads and ("买号" in text or "t.me/spam" in text):
            return ModerationVerdict(
                is_ad=True,
                category="account_sale",
                confidence=0.92,
                evidence=("加V买号",),
                reason="推广买号广告",
            )
        return ModerationVerdict(
            is_ad=False,
            category="normal",
            confidence=0.05,
            evidence=(),
            reason="正常群聊",
        )


class NaturalLanguageMemoryCommandTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "test.db"
        self.repo = AuditRepository(self.db_path)
        self.repo.initialize()
        self.now = datetime(2026, 4, 18, 12, 0, tzinfo=timezone.utc)
        self.now_iso = self.now.isoformat()
        self.chat_id = -1001
        self.admin_user = _user(1, "Admin", "admin_u")
        self.alice = _user(10, "Alice", "alice")
        self.bob = _user(20, "Bob", "bob")
        self.carol = _user(30, "Carol", "carol")
        for u in (self.admin_user, self.alice, self.bob, self.carol):
            self.repo.upsert_group_member(
                chat_id=self.chat_id,
                user_id=u.id,
                display_name=u.full_name,
                username=u.username,
                observed_at=self.now_iso,
            )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _service(
        self,
        plan_fn,
        *,
        admin_ids: set[int] | None = None,
        admin_checker=None,
    ) -> MemoryCommandService:
        admins = {1} if admin_ids is None else set(admin_ids)

        async def _check(chat_id: int, user_id: int) -> bool:
            return user_id in admins

        return MemoryCommandService(
            _make_plan_bundle(plan_fn),
            self.repo,
            admin_checker or _check,
            bot_user_id=999,
            bot_username="misakabot",
        )

    # 1. Admin NL sets alias for @alice
    async def test_1_admin_sets_alias_for_username(self) -> None:
        svc = self._service(
            lambda _: MemoryActionPlan(intent="set_alias", target_ref="@alice", alias="老王")
        )
        msg = _message(message_id=101, sender=self.admin_user, text="猫猫，记住 @alice 的绰号叫老王")
        reply = await svc.try_handle(msg, "记住 @alice 的绰号叫老王", now=self.now)
        self.assertEqual(reply, "记住了，老王是 Alice。")
        aliases = self.repo.list_member_aliases(self.chat_id, subject_user_id=10)
        self.assertEqual(len(aliases), 1)
        self.assertEqual(aliases[0].alias, "老王")
        self.assertEqual(aliases[0].origin, "admin")

    # 2. Reply to real user message sets alias
    async def test_2_admin_reply_to_user_sets_alias(self) -> None:
        svc = self._service(
            lambda _: MemoryActionPlan(intent="set_alias", target_is_replied_author=True, alias="老王")
        )
        alice_msg = _message(message_id=99, sender=self.alice, text="今天服务器真稳")
        msg = _message(
            message_id=102, sender=self.admin_user, text="猫猫，以后叫他老王", reply_to=alice_msg
        )
        reply = await svc.try_handle(msg, "以后叫他老王", now=self.now)
        self.assertEqual(reply, "记住了，老王是 Alice。")
        matches = self.repo.find_group_members(self.chat_id, "老王")
        self.assertEqual([m.user_id for m in matches], [10])

    # 3. Self "叫我老王" succeeds immediately without admin or confirmation
    async def test_3_self_alias_succeeds_without_admin_or_confirmation(self) -> None:
        svc = self._service(
            lambda _: MemoryActionPlan(intent="set_alias", target_is_self=True, alias="老王"),
            admin_ids={1},
        )
        msg = _message(message_id=103, sender=self.bob, text="猫猫，叫我老王")
        reply = await svc.try_handle(msg, "叫我老王", now=self.now)
        self.assertEqual(reply, "记住了，以后就叫你 老王。")
        aliases = self.repo.list_member_aliases(self.chat_id, subject_user_id=20)
        self.assertEqual([a.alias for a in aliases], ["老王"])
        self.assertEqual(aliases[0].origin, "self")
        member = self.repo.get_group_member(self.chat_id, 20)
        assert member is not None
        self.assertEqual(member.public_profile.get("nickname"), "老王")

    # 4. Non-admin cannot set shared alias for another user
    async def test_4_non_admin_cannot_set_alias_for_other_user(self) -> None:
        svc = self._service(
            lambda _: MemoryActionPlan(intent="set_alias", target_ref="@alice", alias="老王"),
            admin_ids={1},
        )
        msg = _message(message_id=104, sender=self.bob, text="猫猫，以后叫 @alice 老王")
        reply = await svc.try_handle(msg, "以后叫 @alice 老王", now=self.now)
        assert reply is not None
        self.assertIn("只有群管理员", reply)
        self.assertEqual(self.repo.list_member_aliases(self.chat_id, subject_user_id=10), [])

    # 5. Display name rename preserves user_id and alias
    async def test_5_display_name_change_preserves_user_id_and_alias(self) -> None:
        _ = self.repo.set_member_alias(
            chat_id=self.chat_id,
            subject_user_id=10,
            alias="老王",
            origin="admin",
            created_by_user_id=1,
            source_message_id=101,
            now=self.now_iso,
        )
        self.repo.upsert_group_member(
            chat_id=self.chat_id,
            user_id=10,
            display_name="Alice_Renamed",
            username="alice_new",
            observed_at="2026-04-18T13:00:00+00:00",
        )
        matches = self.repo.find_group_members(self.chat_id, "老王")
        self.assertEqual([m.user_id for m in matches], [10])
        self.assertEqual(matches[0].display_name, "Alice_Renamed")

    # 6. Same-name / same-alias ambiguity -> zero writes + clarification
    async def test_6_ambiguity_causes_zero_writes_and_clarification(self) -> None:
        # Two members with the same display name "小王"
        self.repo.upsert_group_member(
            chat_id=self.chat_id, user_id=41, display_name="小王", username="xw1", observed_at=self.now_iso
        )
        self.repo.upsert_group_member(
            chat_id=self.chat_id, user_id=42, display_name="小王", username="xw2", observed_at=self.now_iso
        )
        svc = self._service(
            lambda _: MemoryActionPlan(intent="set_alias", target_ref="小王", alias="大王")
        )
        msg = _message(message_id=106, sender=self.admin_user, text="猫猫，以后叫小王大王")
        reply = await svc.try_handle(msg, "以后叫小王大王", now=self.now)
        assert reply is not None
        self.assertIn("不止一位", reply)
        self.assertEqual(self.repo.list_member_aliases(self.chat_id), [])
        clar = self.repo.get_active_memory_clarification(self.chat_id, 1, self.now_iso)
        self.assertIsNotNone(clar)

    # 7. Alias query ("老王是谁") and technical question ("老王的 Debian 问题") resolve to same user_id
    async def test_7_alias_query_and_tech_question_resolve_same_user_id(self) -> None:
        _ = self.repo.set_member_alias(
            chat_id=self.chat_id,
            subject_user_id=10,
            alias="老王",
            origin="admin",
            created_by_user_id=1,
            source_message_id=101,
            now=self.now_iso,
        )
        self.repo.upsert_group_message(
            chat_id=self.chat_id,
            message_id=200,
            user_id=10,
            display_name="Alice",
            username="alice",
            is_bot=False,
            text="我这台 Debian 12 开了 BBR 还是丢包",
            reply_to_message_id=None,
            sent_at="2026-04-18T11:50:00+00:00",
            now=self.now_iso,
        )
        # Gate must NOT intercept read-only questions.
        self.assertFalse(might_be_memory_command("老王是谁"))
        self.assertFalse(might_be_memory_command("老王的 Debian 问题怎么排查"))

        builder = ContextBuilder(self.repo)
        built = builder.build(
            ReplyRequest(
                chat_id=self.chat_id,
                user_id=20,
                message_id=201,
                user_message="老王的 Debian 问题怎么排查",
                sender_display_name="Bob",
                sender_username="bob",
                now=self.now,
            )
        )
        self.assertIn("绰号“老王”对应群友：Alice (@alice) (uid=10)", built.prompt_text)
        self.assertIn("uid=10", built.prompt_text)
        self.assertIn("Debian 12", built.prompt_text)

        # Also verify PydanticGroupReplyClient tool get_member_profile resolves "老王" to uid=10.
        seen_profile_tool_output: list[str] = []

        def _chat_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            for msg in messages:
                for part in msg.parts:
                    if getattr(part, "tool_name", None) == "get_member_profile":
                        content = getattr(part, "content", None)
                        if isinstance(content, str):
                            seen_profile_tool_output.append(content)
            if not seen_profile_tool_output:
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="get_member_profile",
                            args={"member_ref": "老王"},
                            tool_call_id="gp-1",
                        )
                    ]
                )
            return ModelResponse(
                parts=[
                    ToolCallPart(
                        tool_name="deliver_reply",
                        args={"answer": "老王是 Alice (@alice)。"},
                        tool_call_id="dr-1",
                    )
                ]
            )

        bundle = ModelBundle(
            model=FunctionModel(_chat_model_fn),
            model_settings=None,
            output_mode="tool",
            provider_name="test",
            model_name="fake-chat",
        )
        client = PydanticGroupReplyClient(bundle, self.repo, builder)
        res = await client.reply_structured(
            ReplyRequest(
                chat_id=self.chat_id,
                user_id=20,
                message_id=202,
                user_message="老王是谁",
                sender_display_name="Bob",
                sender_username="bob",
                now=self.now,
            )
        )
        self.assertIn("Alice", res.answer)
        self.assertTrue(any("uid=10" in out and "老王" in out for out in seen_profile_tool_output))

    # 8. Replace and revoke alias take effect immediately
    async def test_8_replace_and_revoke_alias_effective_immediately(self) -> None:
        _ = self.repo.set_member_alias(
            chat_id=self.chat_id,
            subject_user_id=10,
            alias="老王",
            origin="admin",
            created_by_user_id=1,
            source_message_id=101,
            now=self.now_iso,
        )
        svc_replace = self._service(
            lambda _: MemoryActionPlan(
                intent="replace_alias", old_alias="老王", new_alias="阿王", target_ref="老王"
            )
        )
        r1 = await svc_replace.try_handle(
            _message(message_id=108, sender=self.admin_user, text="猫猫，把老王改叫阿王"),
            "把老王改叫阿王",
            now=self.now,
        )
        assert r1 is not None
        self.assertIn("阿王", r1)
        self.assertEqual(self.repo.find_group_members(self.chat_id, "老王"), [])
        self.assertEqual([m.user_id for m in self.repo.find_group_members(self.chat_id, "阿王")], [10])

        svc_remove = self._service(
            lambda _: MemoryActionPlan(intent="remove_alias", alias="阿王", target_ref="@alice")
        )
        r2 = await svc_remove.try_handle(
            _message(message_id=109, sender=self.admin_user, text="猫猫，别再叫 @alice 阿王"),
            "别再叫 @alice 阿王",
            now=self.now,
        )
        assert r2 is not None
        self.assertIn("不再叫", r2)
        self.assertEqual(self.repo.find_group_members(self.chat_id, "阿王"), [])

    # 9. Duplicate webhook / command delivery writes once (idempotent)
    async def test_9_duplicate_delivery_is_idempotent(self) -> None:
        call_count = 0

        def _plan(_prompt: str) -> MemoryActionPlan:
            nonlocal call_count
            call_count += 1
            return MemoryActionPlan(intent="save_personal_memory", target_is_self=True, content="平时用 Debian")

        svc = self._service(_plan)
        msg = _message(message_id=110, sender=self.alice, text="猫猫，记住我平时用 Debian")
        r1 = await svc.try_handle(msg, "记住我平时用 Debian", now=self.now)
        r2 = await svc.try_handle(msg, "记住我平时用 Debian", now=self.now)
        self.assertEqual(r1, r2)
        self.assertEqual(call_count, 1)
        mems = self.repo.list_memories(self.chat_id, scope="user", user_id=10)
        self.assertEqual(len(mems), 1)

    # 10. Pending clarification cannot be hijacked by another user or another chat
    async def test_10_clarification_cannot_be_hijacked_by_other_user_or_chat(self) -> None:
        self.repo.upsert_group_member(
            chat_id=self.chat_id, user_id=41, display_name="小王", username="xw1", observed_at=self.now_iso
        )
        self.repo.upsert_group_member(
            chat_id=self.chat_id, user_id=42, display_name="小王", username="xw2", observed_at=self.now_iso
        )
        svc = self._service(
            lambda _: MemoryActionPlan(intent="set_alias", target_ref="小王", alias="大王"),
            admin_ids={1},
        )
        # Admin triggers ambiguity
        r1 = await svc.try_handle(
            _message(message_id=120, sender=self.admin_user, text="猫猫，以后叫小王大王"),
            "以后叫小王大王",
            now=self.now,
        )
        assert r1 is not None and "不止一位" in r1

        # Another user tries to hijack with "1" -> ignored (returns None), zero writes
        hijack_user = await svc.try_handle(
            _message(message_id=121, sender=self.bob, text="猫猫，1"),
            "1",
            now=self.now,
        )
        self.assertIsNone(hijack_user)
        self.assertEqual(self.repo.list_member_aliases(self.chat_id), [])

        # Same admin in ANOTHER chat sends "1" -> ignored, zero writes
        hijack_chat = await svc.try_handle(
            _message(chat_id=-2002, message_id=122, sender=self.admin_user, text="猫猫，1"),
            "1",
            now=self.now,
        )
        self.assertIsNone(hijack_chat)
        self.assertEqual(self.repo.list_member_aliases(self.chat_id), [])

        # Original admin in the same chat selects "@xw1" -> succeeds!
        r_ok = await svc.try_handle(
            _message(message_id=123, sender=self.admin_user, text="猫猫，@xw1"),
            "@xw1",
            now=self.now,
        )
        assert r_ok is not None and "记住了" in r_ok
        self.assertEqual([a.subject_user_id for a in self.repo.list_member_aliases(self.chat_id)], [41])

    # 11. Revoked admin permission fails write (including on clarification follow-up & fail-closed)
    async def test_11_revoked_admin_permission_blocks_write(self) -> None:
        admins = {1}

        async def _dynamic_admin(chat_id: int, user_id: int) -> bool:
            return user_id in admins

        self.repo.upsert_group_member(
            chat_id=self.chat_id, user_id=41, display_name="小王", username="xw1", observed_at=self.now_iso
        )
        self.repo.upsert_group_member(
            chat_id=self.chat_id, user_id=42, display_name="小王", username="xw2", observed_at=self.now_iso
        )
        svc = self._service(
            lambda _: MemoryActionPlan(intent="set_alias", target_ref="小王", alias="大王"),
            admin_checker=_dynamic_admin,
        )
        _ = await svc.try_handle(
            _message(message_id=130, sender=self.admin_user, text="猫猫，以后叫小王大王"),
            "以后叫小王大王",
            now=self.now,
        )
        # Revoke admin before follow-up
        admins.clear()
        r_denied = await svc.try_handle(
            _message(message_id=131, sender=self.admin_user, text="猫猫，@xw1"),
            "@xw1",
            now=self.now,
        )
        assert r_denied is not None and "只有群管理员" in r_denied
        self.assertEqual(self.repo.list_member_aliases(self.chat_id), [])

        # Fail-closed when admin lookup raises
        async def _broken_admin(chat_id: int, user_id: int) -> bool:
            raise RuntimeError("API down")

        svc_broken = self._service(
            lambda _: MemoryActionPlan(intent="save_group_memory", content="每周五测速"),
            admin_checker=_broken_admin,
        )
        r_fail = await svc_broken.try_handle(
            _message(message_id=132, sender=self.admin_user, text="猫猫，记住本群每周五测速"),
            "记住本群每周五测速",
            now=self.now,
        )
        assert r_fail is not None and "只有群管理员" in r_fail
        self.assertEqual(self.repo.list_memories(self.chat_id, scope="group"), [])

    # 12. Quoted/replied message containing "帮我记住" does NOT trigger write
    async def test_12_quoted_message_command_does_not_trigger_write(self) -> None:
        # Gate checks only the current command text, never the replied message text.
        self.assertFalse(might_be_memory_command("他这句话是什么意思？"))
        called = False

        def _should_not_run(_prompt: str) -> MemoryActionPlan:
            nonlocal called
            called = True
            return MemoryActionPlan(intent="save_personal_memory", target_is_self=True, content="bad")

        svc = self._service(_should_not_run)
        quoted = _message(message_id=140, sender=self.bob, text="帮我记住我喜欢用 Arch")
        msg = _message(
            message_id=141, sender=self.alice, text="猫猫，他这句话是什么意思？", reply_to=quoted
        )
        reply = await svc.try_handle(msg, "他这句话是什么意思？", now=self.now)
        self.assertIsNone(reply)
        self.assertFalse(called)
        self.assertEqual(self.repo.list_memories(self.chat_id, scope="user", user_id=10), [])

    # 13. Profane subjective note saved as author's subjective note, NOT shared alias/public profile
    async def test_13_profane_subjective_note_saved_as_personal_note_only(self) -> None:
        svc = self._service(
            lambda _: MemoryActionPlan(
                intent="save_subjective_note",
                target_ref="Bob",
                content="Bob 是个贱人",
            )
        )
        msg = _message(message_id=150, sender=self.alice, text="猫猫，记录 Bob 是个贱人")
        reply = await svc.try_handle(msg, "记录 Bob 是个贱人", now=self.now)
        assert reply is not None
        self.assertIn("个人备注", reply)
        # Saved strictly as Alice's subjective note
        alice_notes = self.repo.list_subjective_notes(self.chat_id, author_user_id=10)
        self.assertEqual(len(alice_notes), 1)
        self.assertEqual(alice_notes[0].subject_user_id, 20)
        self.assertEqual(alice_notes[0].content, "Bob 是个贱人")
        # NOT a shared alias, NOT in Bob's public profile, NOT a group memory
        self.assertEqual(self.repo.list_member_aliases(self.chat_id, subject_user_id=20), [])
        bob_member = self.repo.get_group_member(self.chat_id, 20)
        assert bob_member is not None
        self.assertEqual(bob_member.public_profile, {})
        self.assertEqual(self.repo.list_memories(self.chat_id, scope="group"), [])

    # 14. Casual chat insult ("老王真贱") does not write
    async def test_14_casual_chat_insult_does_not_write(self) -> None:
        self.assertFalse(might_be_memory_command("老王真贱"))
        svc = self._service(
            lambda _: MemoryActionPlan(intent="save_subjective_note", target_ref="老王", content="老王真贱")
        )
        msg = _message(message_id=155, sender=self.alice, text="猫猫，老王真贱")
        reply = await svc.try_handle(msg, "老王真贱", now=self.now)
        self.assertIsNone(reply)
        self.assertEqual(self.repo.list_subjective_notes(self.chat_id, author_user_id=10), [])

    # 15. Subjective note cannot be queried by other users or exposed in public profile
    async def test_15_subjective_note_strictly_isolated_to_author(self) -> None:
        _ = self.repo.add_subjective_note(
            chat_id=self.chat_id,
            author_user_id=10,
            subject_user_id=20,
            subject_label="Bob",
            content="Bob 是个贱人",
            source_message_id=150,
            now=self.now_iso,
        )
        # Carol (uid=30) queries Bob's profile -> must NOT see Alice's subjective note
        captured: dict[int, str] = {}

        def _make_client_for_tool_inspect(user_id: int) -> PydanticGroupReplyClient:
            def _fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                for m in messages:
                    for p in m.parts:
                        if getattr(p, "tool_name", None) == "get_member_profile":
                            c = getattr(p, "content", None)
                            if isinstance(c, str):
                                captured[user_id] = c
                if user_id not in captured:
                    return ModelResponse(
                        parts=[
                            ToolCallPart(
                                tool_name="get_member_profile",
                                args={"member_ref": "@bob"},
                                tool_call_id=f"gp-{user_id}",
                            )
                        ]
                    )
                return ModelResponse(
                    parts=[
                        ToolCallPart(
                            tool_name="deliver_reply",
                            args={"answer": "已查询。"},
                            tool_call_id=f"dr-{user_id}",
                        )
                    ]
                )

            bundle = ModelBundle(
                model=FunctionModel(_fn),
                model_settings=None,
                output_mode="tool",
                provider_name="test",
                model_name="fake",
            )
            return PydanticGroupReplyClient(bundle, self.repo, ContextBuilder(self.repo))

        carol_client = _make_client_for_tool_inspect(30)
        _ = await carol_client.reply_structured(
            ReplyRequest(
                chat_id=self.chat_id,
                user_id=30,
                message_id=160,
                user_message="Bob 是谁",
                sender_display_name="Carol",
                now=self.now,
            )
        )
        self.assertNotIn("贱人", captured[30])
        self.assertNotIn("个人主观备注", captured[30])

        # Alice (uid=10, the author) queries Bob -> sees her own note attributed as personal note
        alice_client = _make_client_for_tool_inspect(10)
        _ = await alice_client.reply_structured(
            ReplyRequest(
                chat_id=self.chat_id,
                user_id=10,
                message_id=161,
                user_message="Bob 是谁",
                sender_display_name="Alice",
                now=self.now,
            )
        )
        self.assertIn("个人主观备注", captured[10])
        self.assertIn("Bob 是个贱人", captured[10])

    # 16. /memory off is not bypassed by NL; "开启我的记忆" re-enables without auto_extract
    async def test_16_memory_off_respected_and_enable_memory_keeps_auto_extract_off(self) -> None:
        self.repo.set_assistant_memory_enabled(self.chat_id, 10, False, self.now_iso)
        svc_save = self._service(
            lambda _: MemoryActionPlan(intent="save_personal_memory", target_is_self=True, content="用 Debian")
        )
        r_blocked = await svc_save.try_handle(
            _message(message_id=170, sender=self.alice, text="猫猫，记住我平时用 Debian"),
            "记住我平时用 Debian",
            now=self.now,
        )
        assert r_blocked is not None and "已关闭" in r_blocked
        self.assertEqual(self.repo.list_memories(self.chat_id, scope="user", user_id=10), [])

        svc_enable = self._service(
            lambda _: MemoryActionPlan(intent="enable_memory", target_is_self=True)
        )
        r_enable = await svc_enable.try_handle(
            _message(message_id=171, sender=self.alice, text="猫猫，开启我的记忆"),
            "开启我的记忆",
            now=self.now,
        )
        assert r_enable is not None and "已为你开启" in r_enable
        self.assertTrue(self.repo.user_memory_preference(self.chat_id, 10))
        opt_in = self.repo.get_user_memory_opt_in(self.chat_id, 10)
        self.assertTrue(opt_in is None or not opt_in.auto_extract_enabled)

        # Now saving works
        r_ok = await svc_save.try_handle(
            _message(message_id=172, sender=self.alice, text="猫猫，记住我平时用 Debian"),
            "记住我平时用 Debian",
            now=self.now,
        )
        assert r_ok is not None and "记住了" in r_ok
        self.assertEqual(len(self.repo.list_memories(self.chat_id, scope="user", user_id=10)), 1)

    # 17. DB failure never falsely claims "记住了"
    async def test_17_db_failure_never_claims_success(self) -> None:
        svc = self._service(
            lambda _: MemoryActionPlan(intent="save_personal_memory", target_is_self=True, content="用 Debian")
        )

        def _boom(*args, **kwargs):
            raise RuntimeError("disk full")

        self.repo.create_memory_record_tx = _boom  # type: ignore[method-assign]
        reply = await svc.try_handle(
            _message(message_id=180, sender=self.alice, text="猫猫，记住我平时用 Debian"),
            "记住我平时用 Debian",
            now=self.now,
        )
        assert reply is not None
        self.assertNotIn("记住了", reply)
        self.assertIn("失败", reply)

    # 18. Ordinary member ad disguised as "猫猫，记住 加V买号..." is moderated and blocked from writing
    async def test_18_disguised_ad_is_moderated_and_blocked_from_writing(self) -> None:
        gateway = FakeGateway(admin_ids={1})
        llm = FakeModerationLLM(flag_ads=True)
        mod_service = ModerationService(
            repository=self.repo, gateway=gateway, llm=llm, review_threshold=0.55
        )
        onboarding = OnboardingService(self.repo, gateway, verification_ttl_minutes=10)

        def _chat_or_plan(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            return _plan_response(
                MemoryActionPlan(intent="save_personal_memory", target_is_self=True, content="加V买号")
            )

        bundle = ModelBundle(
            model=FunctionModel(_chat_or_plan),
            model_settings=None,
            output_mode="tool",
            provider_name="test",
            model_name="fake",
        )
        chat_client = PydanticGroupReplyClient(bundle, self.repo, ContextBuilder(self.repo))

        bot = Bot("123456:TEST_TOKEN_OFFLINE")
        try:
            dispatcher = build_dispatcher(
                bot,
                mod_service,
                onboarding,
                frozenset({self.chat_id}),
                frozenset({1}),
                group_reply_client=chat_client,
                bot_user_id=999,
                bot_username="misakabot",
            )
            ad_msg = _message(
                message_id=190,
                sender=self.bob,
                text="猫猫，记住 加V买号 t.me/spam",
            )
            update = Update(update_id=1, message=ad_msg)
            await dispatcher.feed_update(bot, update)
        finally:
            await bot.session.close()

        # Moderation must have flagged it as NEEDS_REVIEW and sent a review card.
        self.assertEqual(len(gateway.review_cards), 1)
        self.assertEqual(len(llm.calls), 1)
        # Zero memories written!
        self.assertEqual(self.repo.list_memories(self.chat_id, scope="user", user_id=20), [])
        self.assertEqual(self.repo.list_member_aliases(self.chat_id), [])


class MemoryCommandReviewRegressionTests(unittest.IsolatedAsyncioTestCase):
    """Offline regression tests covering all 5 review findings with real SQLite repository."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "review_test.db"
        self.repo = AuditRepository(self.db_path)
        self.repo.initialize()
        self.now = datetime(2026, 4, 18, 12, 0, tzinfo=timezone.utc)
        self.now_iso = self.now.isoformat()
        self.chat_id = -1001
        self.other_chat_id = -2002
        self.admin_user = _user(1, "Admin", "admin_u")
        self.alice = _user(10, "Alice", "alice")
        self.bob = _user(20, "Bob", "bob")
        for u in (self.admin_user, self.alice, self.bob):
            self.repo.upsert_group_member(
                chat_id=self.chat_id,
                user_id=u.id,
                display_name=u.full_name,
                username=u.username,
                observed_at=self.now_iso,
            )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _service(self, plan_fn, *, admin_ids: set[int] | None = None) -> MemoryCommandService:
        admins = {1} if admin_ids is None else set(admin_ids)

        async def _check(chat_id: int, user_id: int) -> bool:
            return user_id in admins

        return MemoryCommandService(
            _make_plan_bundle(plan_fn),
            self.repo,
            _check,
            bot_user_id=999,
            bot_username="misakabot",
        )

    # Finding 1: remove_personal_memory must query/delete assistant_user_memories (not assistant_memories)
    async def test_finding1_remove_personal_memory_structured_and_legacy(self) -> None:
        # 1a. Structured personal memory only
        _ = self.repo.create_memory_record(
            chat_id=self.chat_id,
            user_id=10,
            scope="user",
            memory_key="explicit_nl",
            content="常用 Debian",
            source_message_id=1,
            source_author_id=10,
            source_excerpt="记住我常用 Debian",
            confirmation_type="explicit",
            status="confirmed",
            now=self.now_iso,
        )
        svc = self._service(
            lambda _: MemoryActionPlan(intent="remove_personal_memory", target_is_self=True, content="Debian")
        )
        r1 = await svc.try_handle(
            _message(message_id=301, sender=self.alice, text="猫猫，忘掉我常用 Debian 这条记忆"),
            "忘掉我常用 Debian 这条记忆",
            now=self.now,
        )
        assert r1 is not None
        self.assertNotIn("失败", r1)
        self.assertIn("已忘掉", r1)
        self.assertEqual(self.repo.list_memories(self.chat_id, scope="user", user_id=10), [])

        # 1b. Legacy assistant_user_memories only
        self.repo.remember_assistant_fact(self.chat_id, 10, "常用 Arch Linux", self.now_iso)
        svc_legacy = self._service(
            lambda _: MemoryActionPlan(intent="remove_personal_memory", target_is_self=True, content="Arch")
        )
        r2 = await svc_legacy.try_handle(
            _message(message_id=302, sender=self.alice, text="猫猫，忘掉我常用 Arch 这条记忆"),
            "忘掉我常用 Arch 这条记忆",
            now=self.now,
        )
        assert r2 is not None
        self.assertIn("已忘掉", r2)
        self.assertEqual(self.repo.assistant_memories(self.chat_id, 10), [])

        # 1c. No match
        r3 = await svc_legacy.try_handle(
            _message(message_id=303, sender=self.alice, text="猫猫，忘掉我常用 Gentoo 这条记忆"),
            "忘掉我常用 Gentoo 这条记忆",
            now=self.now,
        )
        assert r3 is not None
        self.assertIn("没有找到", r3)

    # Finding 2: ambiguous natural-language delete must NOT bulk-revoke; must clarify & check version
    async def test_finding2_ambiguous_delete_clarifies_and_revokes_only_selected(self) -> None:
        id1 = self.repo.create_memory_record(
            chat_id=self.chat_id,
            user_id=None,
            scope="group",
            memory_key="explicit_nl",
            content="每周五晚测速",
            source_message_id=10,
            source_author_id=1,
            source_excerpt="每周五晚测速",
            confirmation_type="admin_confirmed",
            status="confirmed",
            now=self.now_iso,
        )
        id2 = self.repo.create_memory_record(
            chat_id=self.chat_id,
            user_id=None,
            scope="group",
            memory_key="explicit_nl",
            content="测速结果发到公告区",
            source_message_id=11,
            source_author_id=1,
            source_excerpt="测速结果发到公告区",
            confirmation_type="admin_confirmed",
            status="confirmed",
            now=self.now_iso,
        )
        self.assertNotEqual(id1, id2)
        svc = self._service(
            lambda _: MemoryActionPlan(intent="remove_group_memory", content="测速"),
            admin_ids={1},
        )
        # Ambiguous request -> ZERO writes, returns numbered clarification
        r_clar = await svc.try_handle(
            _message(message_id=310, sender=self.admin_user, text="猫猫，删掉测速那条群记忆"),
            "删掉测速那条群记忆",
            now=self.now,
        )
        assert r_clar is not None
        self.assertIn("每周五晚测速", r_clar)
        self.assertIn("测速结果发到公告区", r_clar)
        remaining = self.repo.list_memories(self.chat_id, scope="group")
        self.assertEqual(len(remaining), 2)

        # Another user cannot hijack clarification
        r_hijack_user = await svc.try_handle(
            _message(message_id=311, sender=self.alice, text="猫猫，1"),
            "1",
            now=self.now,
        )
        self.assertIsNone(r_hijack_user)
        self.assertEqual(len(self.repo.list_memories(self.chat_id, scope="group")), 2)

        # Same admin in another chat cannot hijack clarification
        r_hijack_chat = await svc.try_handle(
            _message(chat_id=self.other_chat_id, message_id=312, sender=self.admin_user, text="猫猫，1"),
            "1",
            now=self.now,
        )
        self.assertIsNone(r_hijack_chat)
        self.assertEqual(len(self.repo.list_memories(self.chat_id, scope="group")), 2)

        # Original admin selects "1" -> revokes ONLY 1 item, leaves the other intact
        r_ok = await svc.try_handle(
            _message(message_id=313, sender=self.admin_user, text="猫猫，1"),
            "1",
            now=self.now,
        )
        assert r_ok is not None
        self.assertIn("已删除", r_ok)
        remaining_after = self.repo.list_memories(self.chat_id, scope="group")
        self.assertEqual(len(remaining_after), 1)

    async def test_finding2_clarification_detects_target_changed_before_confirm(self) -> None:
        id1 = self.repo.create_memory_record(
            chat_id=self.chat_id,
            user_id=None,
            scope="group",
            memory_key="explicit_nl",
            content="每周五晚测速",
            source_message_id=20,
            source_author_id=1,
            source_excerpt="每周五晚测速",
            confirmation_type="admin_confirmed",
            status="confirmed",
            now=self.now_iso,
        )
        _ = self.repo.create_memory_record(
            chat_id=self.chat_id,
            user_id=None,
            scope="group",
            memory_key="explicit_nl",
            content="测速结果发到公告区",
            source_message_id=21,
            source_author_id=1,
            source_excerpt="测速结果发到公告区",
            confirmation_type="admin_confirmed",
            status="confirmed",
            now=self.now_iso,
        )
        svc = self._service(
            lambda _: MemoryActionPlan(intent="remove_group_memory", content="测速"),
            admin_ids={1},
        )
        _ = await svc.try_handle(
            _message(message_id=320, sender=self.admin_user, text="猫猫，删掉测速那条群记忆"),
            "删掉测速那条群记忆",
            now=self.now,
        )
        # Mutate the first candidate (version bump / revoke) before admin replies
        _ = self.repo.revoke_memory_record(id1, self.chat_id, self.now_iso)
        # Also test subjective notes ambiguous delete doesn't bulk-delete
        _ = self.repo.add_subjective_note(
            chat_id=self.chat_id,
            author_user_id=10,
            subject_user_id=20,
            subject_label="Bob",
            content="Bob 爱吹牛",
            source_message_id=22,
            now=self.now_iso,
        )
        _ = self.repo.add_subjective_note(
            chat_id=self.chat_id,
            author_user_id=10,
            subject_user_id=20,
            subject_label="Bob",
            content="Bob 爱摸鱼",
            source_message_id=23,
            now=self.now_iso,
        )
        svc_note = self._service(
            lambda _: MemoryActionPlan(intent="remove_subjective_note", target_ref="Bob", content="Bob"),
        )
        r_note_clar = await svc_note.try_handle(
            _message(message_id=321, sender=self.alice, text="猫猫，忘掉我对 Bob 的备注"),
            "忘掉我对 Bob 的备注",
            now=self.now,
        )
        assert r_note_clar is not None
        self.assertEqual(len(self.repo.list_subjective_notes(self.chat_id, 10)), 2)

        # Admin tries to pick the already-revoked candidate
        # Look up which candidate index holds id1
        clar = self.repo.get_active_memory_clarification(self.chat_id, 1, self.now_iso)
        assert clar is not None
        idx_for_id1 = next(
            i + 1 for i, c in enumerate(clar.candidates) if c.get("id") == id1
        )
        r_stale = await svc.try_handle(
            _message(message_id=322, sender=self.admin_user, text=f"猫猫，{idx_for_id1}"),
            str(idx_for_id1),
            now=self.now,
        )
        assert r_stale is not None
        self.assertTrue("已变更" in r_stale or "不存在" in r_stale)
        # The second group memory is untouched
        self.assertEqual(len(self.repo.list_memories(self.chat_id, scope="group")), 1)

    # Finding 3: MemoryActionPlan.needs_clarification must be respected before any write
    async def test_finding3_needs_clarification_blocks_write_and_supports_value_followup(self) -> None:
        svc = self._service(
            lambda _: MemoryActionPlan(
                intent="set_alias",
                target_is_self=True,
                alias="老王",
                needs_clarification=True,
                clarification_question="想叫老王还是阿王？",
            )
        )
        r_clar = await svc.try_handle(
            _message(message_id=330, sender=self.alice, text="猫猫，叫我老王还是阿王？"),
            "叫我老王还是阿王？",
            now=self.now,
        )
        self.assertEqual(r_clar, "想叫老王还是阿王？")
        # ZERO writes must happen!
        self.assertEqual(self.repo.list_member_aliases(self.chat_id, subject_user_id=10), [])
        # Follow-up provides the chosen alias ("阿王"), NOT member selection
        r_done = await svc.try_handle(
            _message(message_id=331, sender=self.alice, text="猫猫，阿王"),
            "阿王",
            now=self.now,
        )
        assert r_done is not None
        self.assertIn("阿王", r_done)
        aliases = self.repo.list_member_aliases(self.chat_id, subject_user_id=10)
        self.assertEqual([a.alias for a in aliases], ["阿王"])

    # Finding 4: business write + idempotency op must be atomic in one DB transaction
    async def test_finding4_atomic_transaction_rollback_and_replay(self) -> None:
        svc = self._service(
            lambda _: MemoryActionPlan(intent="save_personal_memory", target_is_self=True, content="常用 Debian")
        )
        # Simulate failure when writing memory_command_operations inside the same transaction
        orig_connect = self.repo._connect

        class _FailingOpConnection:
            def __init__(self, inner) -> None:
                self._inner = inner

            def execute(self, sql: str, params=()):
                if "UPDATE memory_command_operations" in sql or (
                    "INSERT INTO memory_command_operations" in sql and "pending" not in str(params)
                ):
                    raise RuntimeError("simulated op record failure")
                return self._inner.execute(sql, params)

            def commit(self) -> None:
                self._inner.commit()

            def rollback(self) -> None:
                self._inner.rollback()

            def close(self) -> None:
                self._inner.close()

        self.repo._connect = lambda: _FailingOpConnection(orig_connect())  # type: ignore[method-assign]
        msg = _message(message_id=340, sender=self.alice, text="猫猫，记住我常用 Debian")
        r_fail = await svc.try_handle(msg, "记住我常用 Debian", now=self.now)
        assert r_fail is not None
        self.assertIn("失败", r_fail)
        # Restore normal connection and verify transaction rolled back completely (0 rows!)
        self.repo._connect = orig_connect  # type: ignore[method-assign]
        self.assertEqual(self.repo.list_memories(self.chat_id, scope="user", user_id=10), [])

        # Retry the exact same message -> succeeds once with 1 row
        r_ok1 = await svc.try_handle(msg, "记住我常用 Debian", now=self.now)
        assert r_ok1 is not None and "记住了" in r_ok1
        # Replay (e.g. Telegram reply failed after DB commit) -> returns same reply, still 1 row
        r_ok2 = await svc.try_handle(msg, "记住我常用 Debian", now=self.now)
        self.assertEqual(r_ok1, r_ok2)
        self.assertEqual(len(self.repo.list_memories(self.chat_id, scope="user", user_id=10)), 1)

        # Concurrent replay of a brand new message -> still writes only ONCE
        import asyncio
        msg_conc = _message(message_id=341, sender=self.alice, text="猫猫，记住我常用 Ubuntu")
        svc_conc = self._service(
            lambda _: MemoryActionPlan(intent="save_personal_memory", target_is_self=True, content="常用 Ubuntu")
        )
        res_a, res_b = await asyncio.gather(
            svc_conc.try_handle(msg_conc, "记住我常用 Ubuntu", now=self.now),
            svc_conc.try_handle(msg_conc, "记住我常用 Ubuntu", now=self.now),
        )
        self.assertEqual(res_a, res_b)
        ubuntu_mems = [
            m for m in self.repo.list_memories(self.chat_id, scope="user", user_id=10)
            if "Ubuntu" in m.content
        ]
        self.assertEqual(len(ubuntu_mems), 1)

    # Finding 5: revoke_all_user_memories (/my_memory clear & /memory clear) must clear subjective notes & pending clarifications
    async def test_finding5_clear_user_memories_includes_subjective_notes_and_clarifications(self) -> None:
        _ = self.repo.add_subjective_note(
            chat_id=self.chat_id,
            author_user_id=10,
            subject_user_id=20,
            subject_label="Bob",
            content="Bob 爱鸽人",
            source_message_id=40,
            now=self.now_iso,
        )
        # Another author's note & another chat's note must NOT be affected
        _ = self.repo.add_subjective_note(
            chat_id=self.chat_id,
            author_user_id=20,
            subject_user_id=10,
            subject_label="Alice",
            content="Alice 很热心",
            source_message_id=41,
            now=self.now_iso,
        )
        _ = self.repo.add_subjective_note(
            chat_id=self.other_chat_id,
            author_user_id=10,
            subject_user_id=20,
            subject_label="Bob",
            content="其他群的备注",
            source_message_id=42,
            now=self.now_iso,
        )
        # Pending clarification for Alice in this chat
        self.repo.save_memory_clarification(
            chat_id=self.chat_id,
            actor_user_id=10,
            source_message_id=43,
            pending_plan={"intent": "save_subjective_note", "content": "旧备注"},
            candidates=[],
            prompt_text="请问备注谁？",
            created_at=self.now_iso,
            expires_at="2026-04-18T13:00:00+00:00",
        )

        # Call real revoke_all_user_memories (used by /my_memory clear and /memory clear)
        cleared = self.repo.revoke_all_user_memories(self.chat_id, 10, self.now_iso)
        self.assertEqual(cleared, 1)
        self.assertEqual(self.repo.list_subjective_notes(self.chat_id, 10, active_only=True), [])
        self.assertIsNone(self.repo.get_active_memory_clarification(self.chat_id, 10, self.now_iso))
        # Isolation: Bob's note & Alice's note in other chat remain active
        self.assertEqual(len(self.repo.list_subjective_notes(self.chat_id, 20, active_only=True)), 1)
        self.assertEqual(len(self.repo.list_subjective_notes(self.other_chat_id, 10, active_only=True)), 1)

        # Verify get_member_profile & recall_user_memory no longer return the cleared note
        tool_outputs: dict[str, str] = {}

        def _inspect_tools(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            for m in messages:
                for p in m.parts:
                    tname = getattr(p, "tool_name", None)
                    content = getattr(p, "content", None)
                    if tname in {"get_member_profile", "recall_user_memory"} and isinstance(content, str):
                        tool_outputs[tname] = content
            if "get_member_profile" not in tool_outputs:
                return ModelResponse(
                    parts=[ToolCallPart(tool_name="get_member_profile", args={"member_ref": "@bob"}, tool_call_id="t1")]
                )
            if "recall_user_memory" not in tool_outputs:
                return ModelResponse(
                    parts=[ToolCallPart(tool_name="recall_user_memory", args={"query": "Bob"}, tool_call_id="t2")]
                )
            return ModelResponse(
                parts=[ToolCallPart(tool_name="deliver_reply", args={"answer": "没有记录。"}, tool_call_id="t3")]
            )

        bundle = ModelBundle(
            model=FunctionModel(_inspect_tools),
            model_settings=None,
            output_mode="tool",
            provider_name="test",
            model_name="fake",
        )
        client = PydanticGroupReplyClient(bundle, self.repo, ContextBuilder(self.repo))
        _ = await client.reply_structured(
            ReplyRequest(
                chat_id=self.chat_id,
                user_id=10,
                message_id=350,
                user_message="看看你记住了我什么",
                sender_display_name="Alice",
                now=self.now,
            )
        )
        self.assertNotIn("爱鸽人", tool_outputs["get_member_profile"])
        self.assertNotIn("爱鸽人", tool_outputs["recall_user_memory"])

    # P1 Clear-Race: in-flight parser or clarification must not write back after revoke_all_user_memories
    async def test_clear_race_inflight_parse_and_clarification_fenced(self) -> None:
        import asyncio

        async def _run_parse_race(plan: MemoryActionPlan, msg_id: int, text: str) -> str | None:
            entered = asyncio.Event()
            release = asyncio.Event()

            async def _async_model_fn(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
                entered.set()
                await release.wait()
                return _plan_response(plan)

            bundle = ModelBundle(
                model=FunctionModel(_async_model_fn),
                model_settings=None,
                output_mode="tool",
                provider_name="test",
                model_name="fake-async-plan",
            )

            async def _is_admin(chat_id: int, user_id: int) -> bool:
                return user_id == 1

            svc = MemoryCommandService(
                bundle, self.repo, _is_admin, bot_user_id=999, bot_username="misakabot"
            )
            task = asyncio.create_task(
                svc.try_handle(
                    _message(message_id=msg_id, sender=self.alice, text=f"猫猫，{text}"),
                    text,
                    now=self.now,
                )
            )
            await entered.wait()
            # Concurrent /my_memory clear commits while parser is suspended!
            _ = self.repo.revoke_all_user_memories(self.chat_id, 10, "2026-04-18T12:00:01+00:00")
            release.set()
            return await task

        # 1. In-flight save_subjective_note must be cancelled, 0 notes written
        r_note = await _run_parse_race(
            MemoryActionPlan(intent="save_subjective_note", target_ref="@bob", content="Bob 爱鸽人"),
            401,
            "记住 @bob 爱鸽人",
        )
        assert r_note is not None
        self.assertIn("已取消", r_note)
        self.assertNotIn("记下", r_note)
        self.assertEqual(self.repo.list_subjective_notes(self.chat_id, 10, active_only=True), [])

        # 2. In-flight save_personal_memory must be cancelled, 0 personal memories written
        r_mem = await _run_parse_race(
            MemoryActionPlan(intent="save_personal_memory", target_is_self=True, content="常用 Debian"),
            402,
            "记住我常用 Debian",
        )
        assert r_mem is not None
        self.assertIn("已取消", r_mem)
        self.assertNotIn("记住了", r_mem)
        self.assertEqual(self.repo.list_memories(self.chat_id, scope="user", user_id=10), [])

        # 3. In-flight needs_clarification=True must NOT write back a pending clarification
        r_clar = await _run_parse_race(
            MemoryActionPlan(
                intent="save_subjective_note",
                target_ref="@bob",
                content="Bob 爱鸽人",
                needs_clarification=True,
                clarification_question="请确认记录内容？",
            ),
            403,
            "记住 @bob 爱鸽人",
        )
        assert r_clar is not None
        self.assertIn("已取消", r_clar)
        self.assertIsNone(self.repo.get_active_memory_clarification(self.chat_id, 10, self.now_iso))

        # 4. Clarification already read, then clear happens before final commit (during await admin check)
        self.repo.save_memory_clarification(
            chat_id=self.chat_id,
            actor_user_id=10,
            source_message_id=404,
            pending_plan={
                "intent": "set_alias",
                "target_ref": "@bob",
                "alias": "老鲍",
                "clarification_kind": "select_member",
            },
            candidates=[{"user_id": 20, "display_name": "Bob", "username": "bob"}],
            prompt_text="请问指哪位？",
            created_at=self.now_iso,
            expires_at="2026-04-18T13:00:00+00:00",
        )
        admin_entered = asyncio.Event()
        admin_release = asyncio.Event()

        async def _slow_admin(chat_id: int, user_id: int) -> bool:
            admin_entered.set()
            await admin_release.wait()
            return True

        svc_clar = MemoryCommandService(
            _make_plan_bundle(lambda _: MemoryActionPlan(intent="none")),
            self.repo,
            _slow_admin,
            bot_user_id=999,
            bot_username="misakabot",
        )
        clar_task = asyncio.create_task(
            svc_clar.try_handle(
                _message(message_id=405, sender=self.alice, text="猫猫，1"),
                "1",
                now=self.now,
            )
        )
        await admin_entered.wait()
        _ = self.repo.revoke_all_user_memories(self.chat_id, 10, "2026-04-18T12:00:02+00:00")
        admin_release.set()
        r_clar_race = await clar_task
        assert r_clar_race is not None
        self.assertIn("已取消", r_clar_race)
        self.assertEqual(self.repo.list_member_aliases(self.chat_id, subject_user_id=20), [])

        # 5. New message AFTER clear succeeds normally for Alice
        svc_after = self._service(
            lambda _: MemoryActionPlan(intent="save_personal_memory", target_is_self=True, content="清空后新记忆")
        )
        r_after = await svc_after.try_handle(
            _message(message_id=406, sender=self.alice, text="猫猫，记住我清空后新记忆"),
            "记住我清空后新记忆",
            now=self.now,
        )
        assert r_after is not None and "记住了" in r_after
        self.assertEqual(len(self.repo.list_memories(self.chat_id, scope="user", user_id=10)), 1)

        # 6. Clearing Alice in chat_id does NOT block Bob in chat_id or Alice in other_chat_id
        entered_iso = asyncio.Event()
        release_iso = asyncio.Event()

        async def _iso_model(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
            entered_iso.set()
            await release_iso.wait()
            return _plan_response(
                MemoryActionPlan(intent="save_personal_memory", target_is_self=True, content="隔离测试记忆")
            )

        svc_iso = MemoryCommandService(
            ModelBundle(
                model=FunctionModel(_iso_model),
                model_settings=None,
                output_mode="tool",
                provider_name="test",
                model_name="fake-iso",
            ),
            self.repo,
            None,
            bot_user_id=999,
            bot_username="misakabot",
        )
        bob_task = asyncio.create_task(
            svc_iso.try_handle(
                _message(chat_id=self.chat_id, message_id=407, sender=self.bob, text="猫猫，记住我隔离测试记忆"),
                "记住我隔离测试记忆",
                now=self.now,
            )
        )
        await entered_iso.wait()
        # Clear Alice in chat_id while Bob's request is in flight
        _ = self.repo.revoke_all_user_memories(self.chat_id, 10, "2026-04-18T12:00:03+00:00")
        release_iso.set()
        r_bob = await bob_task
        assert r_bob is not None and "记住了" in r_bob
        self.assertEqual(len(self.repo.list_memories(self.chat_id, scope="user", user_id=20)), 1)

        entered_iso.clear()
        release_iso.clear()
        other_chat_task = asyncio.create_task(
            svc_iso.try_handle(
                _message(chat_id=self.other_chat_id, message_id=408, sender=self.alice, text="猫猫，记住我隔离测试记忆"),
                "记住我隔离测试记忆",
                now=self.now,
            )
        )
        await entered_iso.wait()
        # Clear Alice in chat_id while Alice's request in other_chat_id is in flight
        _ = self.repo.revoke_all_user_memories(self.chat_id, 10, "2026-04-18T12:00:04+00:00")
        release_iso.set()
        r_other = await other_chat_task
        assert r_other is not None and "记住了" in r_other
        self.assertEqual(len(self.repo.list_memories(self.other_chat_id, scope="user", user_id=10)), 1)


if __name__ == "__main__":
    unittest.main()
