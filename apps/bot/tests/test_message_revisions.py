"""One message and its edits through the real routes, while the model is slow and administrators decide.

Updates go through a dispatcher as from Telegram; the card and the audit page are those of
``AuditDecisionCase``. Every update is handled by a new repository, as by another instance.
"""

from __future__ import annotations

import asyncio
import unittest
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from itertools import permutations, product
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.types import Update

from misakabot.domain import ModerationVerdict, Picture
from misakabot.gateway import AiogramGateway
from misakabot.handlers import build_dispatcher
from misakabot.handlers.messages import build_channel_post_router, build_message_router
from misakabot.onboarding import OnboardingService
from misakabot.repository import AuditRepository
from misakabot.service import ModerationService
from tests.isolated_postgres import isolated_repository, requires_postgres
from tests.test_audit_decisions import (
    BAN, CHAT, DELETE, MEMBER, MESSAGE, PERMIT, REFUSED, UNBAN, AuditDecisionCase,
)

AD, CLEAN = "出 微信号 抖音号 QQ号 广告", "出 微信号 抖音号 QQ号 正常"  # both are suspicious, so the model is asked
CHANNEL = -100777
AS_CHANNEL: dict[str, Any] = {
    "from": {"id": 136817688, "is_bot": True, "first_name": "Channel", "username": "Channel_Bot"},
    "sender_chat": {"id": CHANNEL, "type": "channel", "title": "spam", "username": "spam_channel"},
}
Step = tuple[str, int, int]  # text, seconds after the message (0 with no edit), update number


class MessageRevisionTests(AuditDecisionCase):
    EVERY: int = 1

    def _begin(self) -> None:
        for table in ("moderation_events", "blocked_indicators", "group_messages", "member_action_leases", "message_revisions",
                      "member_first_observations"):
            _ = self.repo.execute_write(cast(Any, f"DELETE FROM {table}"), ())
        self.calls: list[str] = []
        self.banned = False
        self.fails: dict[str, str] = {}
        self.lands = False
        self.during = {}
        self.deleted: list[int] = []
        self.edited = 0
        self.sent = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(minutes=1)
        self.gates: dict[str, asyncio.Event] = {}  # texts the model has not finished with
        self.asked: dict[str, asyncio.Event] = defaultdict(asyncio.Event)
        self.cards: dict[int, str] = {}  # card: the text it was sent for
        self.removed: list[int] = []
        self.answered: list[str] = []
        self.remembered: list[str] = []
        self.is_admin = False
        self.model_error: Exception | None = None
        self.lookup_error: Exception | None = None
        self.event = 0

    async def _judge(self, normalized: Any, *_: Any) -> ModerationVerdict:
        text = normalized.raw_text
        self.asked[text].set()
        if self.model_error is not None:
            raise self.model_error
        shown = b" ".join(picture.data for picture in normalized.pictures).decode()
        if "broken" in shown:
            raise ValueError("simulated refusal of a picture")
        if text in self.gates:
            await self.gates[text].wait()
        return ModerationVerdict("广告" in text + shown, "ad", 0.98, (), "fixture")

    async def _download(self, file_id: str) -> Picture | None:
        if file_id == "gone":
            raise RuntimeError("simulated download failure")
        return None if file_id == "huge" else Picture("image/png", file_id.encode())

    async def _deliver(self, step: Step, *, by: AuditRepository | None = None, **extra: Any) -> None:
        text, after, number = step
        name = extra.get("caption", text)

        async def send_card(chat: int, message: int, event: int, reason: str) -> int:
            self.cards[len(self.cards) + 50] = name
            return len(self.cards) + 49

        async def delete(chat: int, message: int) -> None:
            self.removed.append(message)

        async def answer(message: Any) -> None:
            self.answered.append(message.text)

        async def remember(message: Any, arguments: str) -> None:
            self.remembered.append(arguments)

        gateway = SimpleNamespace(
            is_group_administrator=AsyncMock(side_effect=self.lookup_error, return_value=self.is_admin),
            send_moderation_review=send_card, delete_message=delete, download_picture=self._download,
        )
        service = ModerationService(
            by or self._another_repository(), cast(Any, gateway), cast(Any, SimpleNamespace(judge=self._judge)))
        dispatcher = Dispatcher()
        _ = dispatcher.include_router(build_channel_post_router(service, frozenset({CHAT})))
        _ = dispatcher.include_router(build_message_router(
            service, OnboardingService(service.repository, cast(Any, gateway)), frozenset({CHAT}),
            cast(Any, SimpleNamespace(
                handle=answer, handle_personal_memory_command=remember, bot_username="TestBot", addressed_memory_action=Mock(return_value=None))),
        ))
        sent = int(self.sent.timestamp())
        message = {
            "message_id": MESSAGE, "date": sent, "chat": {"id": CHAT, "type": "supergroup"}, "text": text,
            "from": {"id": MEMBER, "is_bot": False, "first_name": "M", "username": "m"},
            **extra,
        }
        edit = {} if after < 0 else {"edit_date": sent + after}
        _ = await dispatcher.feed_update(
            Bot("123456:offline-test-token", session=AsyncMock(spec=BaseSession)),
            Update.model_validate({"update_id": number, "edited_message" if edit else "message": {**message, **edit}}),
        )
        row = self.repo.query_one("SELECT id, review_message_id FROM moderation_events WHERE message_id=%s", (MESSAGE,))
        if row is not None:
            self.event = int(str(row["id"]))
            if row["review_message_id"] is not None:
                self.edited = int(str(row["review_message_id"])) - 50  # the card that ``_card`` presses

    async def _started(self, step: Step) -> asyncio.Task[None]:
        """Its review is under way, or it was ignored."""
        task = asyncio.create_task(self._deliver(step))
        asked = asyncio.create_task(self.asked[step[0]].wait())
        _ = await asyncio.wait({task, asked}, timeout=10, return_when=asyncio.FIRST_COMPLETED)
        _ = asked.cancel()
        return task

    def _context(self) -> str | None:
        row = self.repo.query_one("SELECT text, status FROM group_messages WHERE message_id=%s", (MESSAGE,))
        return str(row["text"]) if row is not None and row["status"] == "active" else None

    def _hold(self, *steps: Step) -> None:
        self.gates = {step[0]: asyncio.Event() for step in steps}

    def _assert_latest(self, text: str) -> None:
        self.assertEqual(self._row()["raw_text"], text)
        ad = "广告" in text
        self.assertEqual(self._state(), ("needs_review", "pending") if ad else ("allow", "not_required"))
        self.assertEqual(self._context(), None if ad else text)
        self.assertEqual(list(self.cards.values()), [text] if ad else [])
        self.assertEqual(self._row()["review_message_id"], 50 if ad else None)
        self.assertEqual((self.calls, self.removed), ([], []))

    async def test_latest_text_wins_whatever_arrives_or_finishes_first(self) -> None:
        orders = list(permutations(range(3)))
        cases = product(orders, orders, product((AD, CLEAN), repeat=3), ((-1, 5, 9), (-1, 0, 0)))
        for number, (arrival, finish, kinds, seconds) in enumerate(cases):
            if number % self.EVERY:
                continue
            with self.subTest(arrival=arrival, finish=finish, kinds=kinds, seconds=seconds):
                self._begin()
                steps = [(f"{kind} {index}", seconds[index], 100 + index) for index, kind in enumerate(kinds)]
                self._hold(*steps)
                tasks = {index: await self._started(steps[index]) for index in arrival}
                for index in finish:
                    self.gates[steps[index][0]].set()
                    await tasks[index]
                self._assert_latest(steps[2][0])
                self.assertEqual(self.answered, [])  # only the original is answered, and it is outdated

    async def test_repeated_old_updates_change_nothing(self) -> None:
        for kinds in product((AD, CLEAN), repeat=3):
            for seconds in ((-1, 5, 9), (-1, 0, 0)):
                with self.subTest(kinds=kinds, seconds=seconds):
                    self._begin()
                    steps = [(f"{kind} {index}", seconds[index], 100 + index) for index, kind in enumerate(kinds)]
                    for step in steps:
                        await self._deliver(step)
                    self.cards = {number: text for number, text in self.cards.items() if text == steps[2][0]}
                    before, cards, context = self._row(), dict(self.cards), self._context()
                    for step in (steps[0], steps[1], steps[0]):
                        await self._deliver(step)
                    self.assertEqual((self._row(), self.cards, self._context()), (before, cards, context))

    async def test_update_that_is_tried_again_keeps_its_place(self) -> None:
        for kind in (AD, CLEAN):
            with self.subTest(kind=kind):
                self._begin()
                original, edit = (f"{AD} 0", -1, 100), (f"{kind} 1", 5, 101)
                self._hold(original, edit)
                late = await self._started(original)
                cut_off = await self._started(edit)
                _ = cut_off.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await cut_off
                self.gates[original[0]].set()
                await late
                self.assertIsNone(self.repo.query_one("SELECT 1 AS x FROM moderation_events", ()))
                self.gates[edit[0]].set()
                await self._deliver(edit)
                self._assert_latest(edit[0])

    async def test_text_that_comes_back_is_a_new_one(self) -> None:
        first, second, third = (AD, -1, 100), (CLEAN, 5, 101), (AD, 9, 102)
        self._hold(second)
        await self._deliver(first)
        late = await self._started(second)
        await self._deliver(third)
        self.gates[CLEAN].set()
        await late
        self.assertEqual((self._row()["raw_text"], self._state(), self._context()), (AD, ("needs_review", "pending"), None))
        self.assertEqual(self._row()["content_version"], 3)

    async def test_administrators_own_messages_keep_their_latest_text(self) -> None:
        self.is_admin = True
        await self._deliver((f"{CLEAN} 1", 5, 101))
        await self._deliver((f"{CLEAN} 0", -1, 100))
        self.assertEqual((self._row()["raw_text"], self._context(), self.answered), (f"{CLEAN} 1", f"{CLEAN} 1", []))

    async def test_nobody_decides_about_the_old_text_while_the_new_one_is_reviewed(self) -> None:
        original, edit = (f"{AD} 0", -1, 100), (f"{CLEAN} 1", 5, 101)
        self._hold(edit)
        await self._deliver(original)
        old = await self._shown()
        late = await self._started(edit)
        for action in ("confirm-ban", "restore"):
            self.assertEqual((await self._page(action, old))[0], 409)
        self.assertIn("已处理", (await self._card("ban", 50))[0])
        self.assertEqual(self.calls, [])
        shown = await self._shown("review")
        assert shown is not None
        self.assertEqual((shown["raw_text"], shown["verdict"]), (edit[0], None))
        self.assertIn("尚未完成自动审核", str(shown["signals"]))
        self.gates[edit[0]].set()
        await late
        self.assertEqual((self._state(), self._context()), (("needs_review", "pending"), None))
        self.assertEqual((await self._page("restore"))[0], 200)

    async def test_changing_an_advertisement_is_no_way_out(self) -> None:
        for later in (CLEAN, "大家好", ""):
            with self.subTest(later=later):
                self._begin()
                self._seen_before()
                await self._deliver((AD, -1, 100))
                for number in range(2):
                    await self._deliver((f"{later}{number}", 5 + number, 101 + number))
                    self.assertEqual((self._state(), self._context()), (("needs_review", "pending"), None))
                row = self._row()
                self.assertEqual((row["raw_text"], row["flagged_text"]), (f"{later}1", AD))
                self.assertEqual(self.cards[int(row["review_message_id"])], f"{later}1")
                shown = await self._shown("review")
                assert shown is not None
                self.assertEqual(shown["flagged_text"], AD)
                self.assertIn("编辑前的内容", str(shown["signals"]))
                self.assertEqual((await self._page("restore", shown))[0], 200)
                await self._deliver(("你好", 9, 109))  # decided about: an edit is like any other message
                self.assertEqual((self._state(), self._row()["flagged_text"]), (("allow", "not_required"), None))

    async def test_pictures_are_reviewed(self) -> None:
        def photo(name: str) -> list[dict[str, Any]]:
            return [{"file_id": f"{name} {side}", "file_unique_id": f"{name} {side}", "width": side, "height": 9}
                    for side in (90, 1280, 2560)]

        file = {"file_id": "x", "file_unique_id": "x", "mime_type": "video/mp4"}
        moving = {**file, "width": 1, "height": 1, "duration": 1, "thumbnail": photo("广告")[0]}
        origin = {"type": "hidden_user", "sender_user_name": "x", "date": int(self.sent.timestamp())}
        for name, extra, expected in (
            ("advertisement", {"photo": photo("广告")}, True),
            ("ordinary", {"photo": photo("cat")}, False),
            ("image file", {"document": {**file, "file_id": "广告", "mime_type": "image/png"}}, True),
            ("preview", {"document": {**file, "thumbnail": photo("广告")[0]}}, True),
            ("video", {"video": moving}, True),
            ("quoted", {"text": "?", "external_reply": {"origin": origin, "photo": photo("广告")}}, True),
            ("rich", {"rich_message": {"blocks": [
                {"type": "collage", "blocks": [{"type": "photo", "photo": photo("cat")}, {"type": "photo", "photo": photo("广告")}]},
            ]}}, True),
            ("unreadable", {"photo": [{**photo("x")[0], "file_id": "gone"}]}, False),
            ("too large", {"photo": [{**photo("x")[0], "file_id": "huge"}]}, False),
            ("refused, clean text", {"caption": CLEAN, "photo": photo("broken")}, False),
            ("refused, bad text", {"caption": AD, "photo": photo("broken")}, True),
        ):
            for first in (True, False):
                with self.subTest(name=name, first=first):
                    self._begin()
                    if not first:
                        self._seen_before()
                    await self._deliver(("", -1, 100), **{"text": None, **extra})
                    self.assertEqual(self._state(), ("needs_review", "pending") if expected else ("allow", "not_required"))
                    self.assertEqual("无法读取" in str((await self._shown() or {})["signals"]),
                                     name in {"unreadable", "too large"} or name.startswith("refused"))
        # Another picture with the same words is an edit; what is not looked at is said.
        self._begin()
        self._seen_before()
        await self._deliver(("", -1, 100), text=None, photo=photo("cat"))
        await self._deliver(("", 5, 101), text=None, photo=photo("广告"))
        self.assertEqual(self._state(), ("needs_review", "pending"))
        self._begin()
        blocks = [{"type": "photo", "photo": photo(f"cat{number}")} for number in range(12)]
        await self._deliver(("", -1, 100), text=None, rich_message={"blocks": blocks})
        self.assertIn("[另有 2 张图片未经审核]", self._row()["raw_text"])

    async def test_late_result_does_not_undo_a_decision_about_the_same_text(self) -> None:
        for kind, action in product((AD, CLEAN), ("confirm-ban", "restore")):
            with self.subTest(kind=kind, action=action):
                self._begin()
                original, edit = (f"{AD} 0", -1, 100), (f"{kind} 1", 5, 101)
                self._hold(edit)
                await self._deliver(original)
                late = await self._started(edit)
                self.assertEqual((await self._page(action))[0], 200)
                before = self._row()
                self.gates[edit[0]].set()
                await late
                self.assertEqual((self._row(), list(self.cards.values()), self._context()), (before, [original[0]], None))
                self.assertEqual(self.banned, action == "confirm-ban")

    async def test_administrators_are_told_what_became_of_an_edit_during_a_ban(self) -> None:
        for where, at, kind in product(("card", "page"), (BAN, DELETE), ("allowed", "review", "judging")):
            with self.subTest(where=where, at=at, kind=kind):
                self._begin()
                await self._deliver((f"{AD} 0", -1, 100))
                edit = (f"{CLEAN if kind == 'allowed' else AD} 1", 5, 101)
                if kind == "judging":
                    self._hold(edit)
                running: list[asyncio.Task[None]] = []

                async def edited(step: Step = edit, held: bool = kind == "judging") -> None:
                    if held:
                        running.append(await self._started(step))
                    else:
                        await self._deliver(step)

                self.during = {at: edited}
                if where == "card":
                    answer = (await self._card("ban"))[0]
                    self.assertLessEqual(len(answer), 200)  # Telegram refuses a longer one
                else:
                    code, answer = await self._page("confirm-ban")
                    self.assertEqual(code, 409)
                self.assertIn("已封禁该用户", answer)
                self.assertEqual(self.calls, [BAN] if at == BAN else [BAN, DELETE])
                self.assertTrue(self.banned and self.repo.is_user_blocked(MEMBER))
                in_review = await self._shown("review")
                self.assertEqual("仍需单独审核" in answer, kind != "judging")
                self.assertEqual("正在自动审核" in answer, kind == "judging")
                self.assertIsNotNone(in_review)  # also a harmless edit: it was an advertisement
                if kind == "judging":
                    self.gates[edit[0]].set()
                    await running[0]
                self.assertEqual(self.cards[int(self._row()["review_message_id"])], edit[0])
                # The ban for the old text stays visible and can be lifted, also where the new one is harmless.
                shown = await self._shown()
                assert shown is not None
                self.assertEqual((shown["ban_carried_out"], shown["raw_text"]), (1, edit[0]))
                self.calls.clear()
                self.assertEqual((await self._page("restore", shown))[0], 200)
                self.assertEqual((self.calls, self.banned), ([UNBAN, PERMIT], False))
                self.assertFalse(self.repo.is_user_blocked(MEMBER))
                self.assertEqual(self._row()["ban_carried_out"], 0)

    async def test_harmless_edit_after_a_partial_ban_still_shows_the_ban(self) -> None:
        await self._deliver((f"{AD} 0", -1, 100))
        old = await self._shown()
        self.fails = {DELETE: REFUSED}
        self.assertEqual((await self._page("confirm-ban"))[0], 502)
        self.fails = {}
        await self._deliver((f"{CLEAN} 1", 5, 101))
        self.assertEqual((await self._page("restore", old))[0], 409)
        self.assertTrue(self.banned)
        shown = await self._shown()
        assert shown is not None
        self.assertEqual((shown["action"], shown["ban_carried_out"], shown["member_blocked"]), ("needs_review", 1, 1))
        self.assertEqual((await self._page("restore", shown))[0], 200)
        self.assertFalse(self.banned)

    async def test_editing_the_first_message_is_no_way_around_its_review(self) -> None:
        original, edit = ("今晚一起做菜，广告", -1, 100), ("今晚一起做菜，广告。", 1, 101)  # no rule matches these
        for order in ("edit while reviewed", "edit afterwards", "edit first", "edit during a crash"):
            with self.subTest(order=order):
                self._begin()
                if order in {"edit while reviewed", "edit during a crash"}:
                    self._hold(original)
                    late = await self._started(original)
                    if order == "edit during a crash":
                        _ = late.cancel()
                    await self._deliver(edit)
                    self.gates[original[0]].set()
                    _ = await asyncio.gather(late, return_exceptions=True)
                    if order == "edit during a crash":
                        await self._deliver(original)
                else:
                    for step in (edit, original) if order == "edit first" else (original, edit):
                        await self._deliver(step)
                self.assertTrue(self.asked[edit[0]].is_set())
                self.assertEqual((self._row()["raw_text"], self._state()), (edit[0], ("needs_review", "pending")))
                self.assertIsNone(self._context())
                self.assertEqual(self.cards[int(self._row()["review_message_id"])], edit[0])

    async def test_first_message_that_is_handled_again_is_still_reviewed(self) -> None:
        first = ("今晚一起做菜，广告", -1, 100)
        self._hold(first)
        cut_off = await self._started(first)
        _ = cut_off.cancel()
        _ = await asyncio.gather(cut_off, return_exceptions=True)
        self.gates = {}
        await self._deliver(first)
        self.assertEqual(self._state(), ("needs_review", "pending"))

    async def test_first_message_that_could_not_be_reviewed_does_not_count(self) -> None:
        self.lookup_error = RuntimeError("Telegram is away")
        await self._deliver(("今晚一起做菜，广告 0", -1, 100))
        self.assertIsNone(self.repo.query_one("SELECT 1 AS x FROM moderation_events", ()))
        self.lookup_error = None
        await self._deliver(("今晚一起做菜，广告 1", -1, 101))
        self.assertEqual(self._state(), ("needs_review", "pending"))

    async def test_model_failure_does_not_allow_an_edit_that_waits_for_a_decision(self) -> None:
        soft = "今晚一起做菜，广告"  # only reviewed as the first message of a member
        for first, second in ((f"{AD} 0", f"{AD} 1"), (soft, f"{soft} 1"), (soft, f"{AD} 1")):
            with self.subTest(first=first, second=second):
                self._begin()
                await self._deliver((first, -1, 100))
                self.model_error = RuntimeError("the model is away")
                await self._deliver((second, 5, 101))
                self.assertEqual((self._row()["raw_text"], self._state()), (second, ("needs_review", "pending")))
                self.assertIsNone(self._context())
                self.assertEqual(self.cards[int(self._row()["review_message_id"])], second)
                shown = await self._shown()
                assert shown is not None
                self.assertIn("自动审核暂不可用", shown["signals"]["reasons"][0])
                self.assertIn("已封禁", (await self._card("ban"))[0])

    async def test_model_failure_still_allows_other_messages(self) -> None:
        self.model_error = RuntimeError("the model is away")
        await self._deliver((f"{AD} 0", -1, 100))
        self.assertEqual(self._state(), ("allow", "not_required"))
        await self._deliver((f"{AD} 1", 5, 101))
        self.assertEqual((self._state(), self.cards), (("allow", "not_required"), {}))

    async def test_addresses_that_are_not_shown_are_reviewed(self) -> None:
        url, words = "https://t.me/somewhere", "广告看这里"
        link = [{"type": "text_link", "offset": 2, "length": 3, "url": url}]
        photo = [{"file_id": "x", "file_unique_id": "x", "width": 1, "height": 1}]
        for name, extra in (
            ("words", {"entities": link}),
            ("caption", {"text": None, "caption": words, "caption_entities": link, "photo": photo}),
            ("button", {"reply_markup": {"inline_keyboard": [[{"text": "x", "url": url}]]}}),
        ):
            with self.subTest(name=name):
                self._begin()
                self._seen_before()
                await self._deliver((words, -1, 100), **extra)
                self.assertEqual(self._state(), ("needs_review", "pending"))
                self.assertEqual(self._row()["raw_text"],
                    f"{words}\n[隐藏链接] {url}" + ("\n[图片 #nbgchgae]" if name == "caption" else ""))
                self.assertIsNone(self._context())
        self._begin()
        self._seen_before()
        await self._deliver((words, -1, 100))
        self.assertEqual((self._state(), self._context()), (("allow", "not_required"), words))
        await self._deliver((words, 5, 101), entities=link)  # the same words, but now they lead somewhere
        self.assertEqual((self._state(), self._context()), (("needs_review", "pending"), None))

    async def test_what_is_shown_beside_the_text_is_reviewed(self) -> None:
        origin = {"type": "hidden_user", "sender_user_name": "x", "date": int(self.sent.timestamp())}
        file = {"file_id": "x", "file_unique_id": "x"}
        for kind, extra in (
            ("投票", {"poll": {
                "id": "1", "question": AD, "options": [{"text": "a", "voter_count": 0, "persistent_id": "1"}],
                "total_voter_count": 0, "is_closed": False, "is_anonymous": True, "type": "regular",
                "allows_multiple_answers": False, "allows_revoting": False, "members_only": False}}),
            ("投票", {"poll": {
                "id": "1", "question": "?", "options": [{"text": AD, "voter_count": 0, "persistent_id": "1"}],
                "total_voter_count": 0, "is_closed": False, "is_anonymous": True, "type": "regular",
                "allows_multiple_answers": False, "allows_revoting": False, "members_only": False}}),
            ("联系人", {"contact": {"phone_number": "1", "first_name": AD}}),
            ("地点", {"venue": {"location": {"latitude": 1, "longitude": 1}, "title": AD, "address": "x"}}),
            ("文件", {"document": {**file, "file_name": f"{AD}.pdf"}}),
            ("音频", {"audio": {**file, "duration": 1, "title": AD}}),
            ("清单", {"checklist": {"title": "?", "tasks": [{"id": 1, "text": AD}]}}),
            ("富文本", {"rich_message": {"blocks": [
                {"type": "paragraph", "text": "x" * 9000},
                {"type": "list", "items": [{"label": "-", "blocks": [
                    {"type": "paragraph", "text": [{"type": "bold", "text": AD[:6]}, AD[6:]]}]}]},
            ]}}),
            ("引用其他聊天", {"text": "?", "external_reply": {"origin": origin}, "quote": {"text": AD, "position": 0}}),
        ):
            with self.subTest(kind=kind):
                self._begin()
                self._seen_before()
                await self._deliver((AD, -1, 100), **{"text": None, **extra})
                self.assertEqual(self._state(), ("needs_review", "pending"))
                self.assertIn(f"[{kind}] ", self._row()["raw_text"])
                self.assertIn(AD, self._row()["raw_text"])

    async def test_personal_memory_command_is_reviewed_first(self) -> None:
        photo = [{"file_id": "x", "file_unique_id": "x", "width": 1, "height": 1}]
        for command in ("/my_memory", "/my_memory@TestBot", "/MY_MEMORY remember"):
            for extra in ({}, {"text": None, "caption": f"{command} {AD}", "photo": photo}):
                with self.subTest(command=command, extra=extra):
                    self._begin()
                    self._seen_before()
                    await self._deliver((f"{command} {AD}", -1, 100), **extra)
                    self.assertEqual((self._state(), self.remembered), (("needs_review", "pending"), []))
        for text, expected in (("/my_memory", ""), ("/my_memory remember 我喜欢猫", "remember 我喜欢猫")):
            self._begin()
            await self._deliver((text, -1, 100))
            self.assertEqual((self._state()[0], self.remembered, self.answered), ("allow", [expected], []))
        self._begin()
        await self._deliver(("/my_memory@OtherBot list", -1, 100))
        self.assertEqual(self.remembered, [])

    async def test_personal_memory_command_works_with_the_whole_dispatcher(self) -> None:
        gateway = Mock(is_group_administrator=AsyncMock(return_value=False), send_moderation_review=AsyncMock(return_value=50))
        repo = self._another_repository()
        service = ModerationService(repo, gateway, cast(Any, SimpleNamespace(judge=self._judge)))
        session = AsyncMock(spec=BaseSession)
        bot = Bot("123456:offline-test-token", session=session)
        dispatcher = build_dispatcher(
            bot, service, OnboardingService(repo, gateway), frozenset({CHAT}), frozenset(), bot_username="TestBot")
        for number, words in enumerate(("我喜欢猫", AD)):
            _ = await dispatcher.feed_update(bot, Update.model_validate({"update_id": number, "message": {
                "message_id": 200 + number, "date": int(self.sent.timestamp()), "text": f"/my_memory remember {words}",
                "chat": {"id": CHAT, "type": "supergroup"}, "from": {"id": MEMBER, "is_bot": False, "first_name": "M"}}}))
        saved = repo.list_memories(CHAT, scope="user", user_id=MEMBER, status="confirmed",
                                   now_iso=datetime.now(timezone.utc).isoformat(), limit=20)
        self.assertEqual([memory.content for memory in saved], ["我喜欢猫"])
        gateway.send_moderation_review.assert_awaited_once()

    async def test_address_that_is_shown_is_nothing_special(self) -> None:
        self._seen_before()
        await self._deliver(("t.me/somewhere", -1, 100), entities=[
            {"type": "text_link", "offset": 0, "length": 14, "url": "https://t.me/somewhere/"}])
        self.assertEqual((self._row()["raw_text"], self._state()), ("t.me/somewhere", ("allow", "not_required")))
        self.assertFalse(self.asked["t.me/somewhere"].is_set())

    async def test_what_is_posted_as_a_channel_is_reviewed_and_the_channel_banned(self) -> None:
        soft = "今晚一起做菜，广告"
        for where, text, edited in product(("card", "page"), (AD, soft), (False, True)):
            with self.subTest(where=where, text=text, edited=edited):
                self._begin()
                if edited:
                    await self._deliver(("今晚一起做菜", -1, 100), **AS_CHANNEL)
                    self.assertEqual((self._state(), self.cards), (("allow", "not_required"), {}))
                await self._deliver((text, 5 if edited else -1, 101), **AS_CHANNEL)
                self.assertEqual((self._state(), self._row()["user_id"]), (("needs_review", "pending"), CHANNEL))
                self.assertEqual(self._row()["username"], "spam_channel")
                self.assertEqual((self.answered, self._context()), ([], None))
                self.assertEqual(self.cards[int(self._row()["review_message_id"])], text)
                if where == "card":
                    self.assertIn("已封禁", (await self._card("ban"))[0])
                    self.assertEqual(self.calls, [BAN, DELETE])  # AiogramGateway tells them apart
                else:
                    self.assertEqual((await self._page("confirm-ban"))[0], 200)
                    self.assertEqual(self.calls, ["banChatSenderChat", DELETE])
                self.assertTrue(self.repo.is_user_blocked(CHANNEL))
                self.calls.clear()
                self.assertEqual((await self._page("restore"))[0], 200)
                self.assertEqual(self.calls, ["unbanChatSenderChat"])
                self.assertFalse(self.repo.is_user_blocked(CHANNEL))

    async def test_group_and_its_own_channel_are_not_reviewed(self) -> None:
        for extra in (
            {**AS_CHANNEL, "sender_chat": {"id": CHAT, "type": "supergroup", "title": "us"}},  # anonymous administrator
            {**AS_CHANNEL, "is_automatic_forward": True},
        ):
            await self._deliver((AD, -1, 100), **extra)
            self.assertEqual((self.repo.query_all("SELECT id FROM moderation_events", ()), self.cards), ([], {}))

    async def test_channel_cannot_hide_in_a_command(self) -> None:
        gateway = Mock(is_group_administrator=AsyncMock(return_value=False), send_moderation_review=AsyncMock(return_value=50))
        repo = self._another_repository()
        service = ModerationService(repo, gateway, cast(Any, SimpleNamespace(judge=self._judge)))
        bot = Bot("123456:offline-test-token", session=AsyncMock(spec=BaseSession))
        dispatcher = build_dispatcher(bot, service, OnboardingService(repo, gateway), frozenset({CHAT}), frozenset())
        for number, command in enumerate(("/unban", "/my_memory", "/audit", "")):
            _ = await dispatcher.feed_update(bot, Update.model_validate({"update_id": number, "message": {
                "message_id": 200 + number, "date": int(self.sent.timestamp()), "text": f"{command} {AD}",
                "chat": {"id": CHAT, "type": "supergroup"}, **AS_CHANNEL}}))
        self.assertEqual(gateway.send_moderation_review.await_count, 4)

    async def test_gateway_bans_a_channel_as_a_channel(self) -> None:
        bot = AsyncMock()
        gateway = AiogramGateway(bot, self.repo)
        await gateway.ban_member(CHAT, CHANNEL)
        await gateway.unban_member(CHAT, CHANNEL)
        await gateway.replace_moderation_review(CHAT, 50, "x", CHANNEL)
        bot.ban_chat_sender_chat.assert_awaited_once_with(CHAT, CHANNEL)
        bot.unban_chat_sender_chat.assert_awaited_once_with(CHAT, CHANNEL)
        bot.ban_chat_member.assert_not_awaited()
        bot.unban_chat_member.assert_not_awaited()
        self.assertIsNone(bot.edit_message_text.await_args.kwargs["reply_markup"])

    def _seen_before(self) -> None:
        _ = self.repo.mark_first_observed_message(CHAT, MEMBER, self.sent.isoformat(), 1)

    async def test_old_revisions_are_forgotten(self) -> None:
        await self._deliver((AD, -1, 100))
        now = datetime.now(timezone.utc)
        self.assertEqual(self.repo.prune_message_revisions((now - timedelta(days=30)).isoformat()), 0)
        self.assertEqual(self.repo.prune_message_revisions((now + timedelta(minutes=1)).isoformat()), 1)
        await self._deliver((CLEAN, 5, 101))
        self.assertEqual((self._row()["raw_text"], self._state()), (CLEAN, ("needs_review", "pending")))


@requires_postgres
class PostgresMessageRevisionTests(MessageRevisionTests):
    EVERY: int = 11

    def make_repository(self) -> AuditRepository:
        return isolated_repository(self)

    def _another_repository(self) -> AuditRepository:
        return self.repo  # its connections are new ones anyway


if __name__ == "__main__":
    unittest.main()
