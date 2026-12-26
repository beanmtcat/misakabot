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

from misakabot.domain import ModerationVerdict
from misakabot.handlers.messages import build_message_router
from misakabot.repository import AuditRepository
from misakabot.service import ModerationService
from tests.isolated_postgres import isolated_repository, requires_postgres
from tests.test_audit_decisions import (
    BAN, CHAT, DELETE, MEMBER, MESSAGE, PERMIT, REFUSED, UNBAN, AuditDecisionCase,
)

AD, CLEAN = "出 微信号 抖音号 QQ号 广告", "出 微信号 抖音号 QQ号 正常"  # both are suspicious, so the model is asked
Step = tuple[str, int, int]  # text, seconds after the message (0 with no edit), update number


class MessageRevisionTests(AuditDecisionCase):
    EVERY: int = 1

    def _begin(self) -> None:
        for table in ("moderation_events", "blocked_indicators", "group_messages", "member_action_leases", "message_revisions"):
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
        self.is_admin = False
        self.event = 0

    async def _judge(self, normalized: Any, *_: Any) -> ModerationVerdict:
        text = normalized.raw_text
        self.asked[text].set()
        if text in self.gates:
            await self.gates[text].wait()
        return ModerationVerdict("广告" in text, "ad", 0.98, (), "fixture")

    async def _deliver(self, step: Step, *, by: AuditRepository | None = None) -> None:
        text, after, number = step

        async def send_card(chat: int, message: int, event: int, reason: str) -> int:
            self.cards[len(self.cards) + 50] = text
            return len(self.cards) + 49

        async def delete(chat: int, message: int) -> None:
            self.removed.append(message)

        async def answer(message: Any) -> None:
            self.answered.append(message.text)

        gateway = SimpleNamespace(
            is_group_administrator=AsyncMock(return_value=self.is_admin),
            send_moderation_review=send_card, delete_message=delete,
        )
        service = ModerationService(
            by or self._another_repository(), cast(Any, gateway), cast(Any, SimpleNamespace(judge=self._judge)))
        dispatcher = Dispatcher()
        _ = dispatcher.include_router(build_message_router(
            service, Mock(mark_first_observed_message=Mock(return_value=False)), frozenset({CHAT}),
            cast(Any, SimpleNamespace(
                handle=answer, bot_username="TestBot", addressed_memory_action=Mock(return_value=None))),
        ))
        sent = int(self.sent.timestamp())
        message = {
            "message_id": MESSAGE, "date": sent, "chat": {"id": CHAT, "type": "supergroup"}, "text": text,
            "from": {"id": MEMBER, "is_bot": False, "first_name": "M", "username": "m"},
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
        self.assertEqual((self._state(), self._context()), (("allow", "not_required"), edit[0]))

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
                self.assertEqual("仍需单独审核" in answer, kind == "review")
                self.assertEqual("正在自动审核" in answer, kind == "judging")
                self.assertEqual("已自动放行；该用户仍被封禁" in answer and "/unban" in answer, kind == "allowed")
                self.assertEqual(in_review is not None, kind != "allowed")
                if kind == "judging":
                    self.gates[edit[0]].set()
                    await running[0]
                if kind != "allowed":
                    self.assertEqual(self.cards[int(self._row()["review_message_id"])], edit[0])
                # The ban for the old text stays visible and can be lifted, also where the new one was allowed.
                shown = await self._shown()
                assert shown is not None
                self.assertEqual((shown["ban_carried_out"], shown["raw_text"]), (1, edit[0]))
                self.calls.clear()
                self.assertEqual((await self._page("restore", shown))[0], 200)
                self.assertEqual((self.calls, self.banned), ([UNBAN, PERMIT], False))
                self.assertFalse(self.repo.is_user_blocked(MEMBER))
                self.assertEqual(self._row()["ban_carried_out"], 0)

    async def test_allowed_edit_after_a_partial_ban_still_shows_the_ban(self) -> None:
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
        self.assertEqual((shown["action"], shown["ban_carried_out"], shown["member_blocked"]), ("allow", 1, 1))
        self.assertEqual((await self._page("restore", shown))[0], 200)
        self.assertFalse(self.banned)

    async def test_old_revisions_are_forgotten(self) -> None:
        await self._deliver((AD, -1, 100))
        now = datetime.now(timezone.utc)
        self.assertEqual(self.repo.prune_message_revisions((now - timedelta(days=30)).isoformat()), 0)
        self.assertEqual(self.repo.prune_message_revisions((now + timedelta(minutes=1)).isoformat()), 1)
        await self._deliver((CLEAN, 5, 101))
        self.assertEqual((self._row()["raw_text"], self._context()), (CLEAN, CLEAN))


@requires_postgres
class PostgresMessageRevisionTests(MessageRevisionTests):
    EVERY: int = 11

    def make_repository(self) -> AuditRepository:
        return isolated_repository(self)

    def _another_repository(self) -> AuditRepository:
        return self.repo  # its connections are new ones anyway


if __name__ == "__main__":
    unittest.main()
