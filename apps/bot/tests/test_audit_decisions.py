"""One suspicious message, decided about on the audit page, on the card in the group and with /unban.

Telegram is simulated by ``AuditDecisionCase._call``. Every action uses a new repository, API, router
and gateway on the same database, as after a restart.
"""

from __future__ import annotations

import asyncio
import random
import tempfile
import unittest
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import httpx
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.methods import SendMessage

from misakabot.audit_api import TelegramAuditModerationGateway, TelegramCallError, create_app
from misakabot.config import Settings
from misakabot.domain import Action, MessageInput, ReviewStatus
from misakabot.handlers.admin import AdminActions
from misakabot.handlers.moderation import build_moderation_router
from misakabot.handlers.onboarding import build_onboarding_router
from misakabot.normalizer import normalize_message
from misakabot.repository import AuditRepository, OutstandingBan
from misakabot.signals import detect_suspicion
from tests.isolated_postgres import isolated_repository, requires_postgres
from tests.test_telegram_init_data import signed_init_data

CHAT, MEMBER, ADMIN, MESSAGE = -100, 77, 1, 17
BAN, UNBAN, DELETE, PERMIT = "banChatMember", "unbanChatMember", "deleteMessage", "restrictChatMember"
REFUSED, TIMEOUT, CUT_OFF = "refused", "timeout", "cut off"


class AuditDecisionCase(unittest.IsolatedAsyncioTestCase):
    """One group, one member, and the simulated Telegram."""

    def make_repository(self) -> AuditRepository:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return AuditRepository(Path(directory.name) / "audit.sqlite3")

    def setUp(self) -> None:
        self.repo = self.make_repository()
        self.repo.initialize()
        self._begin()

    def _begin(self) -> None:
        """A new message of a member about whom nothing has been decided."""
        for table in ("moderation_events", "blocked_indicators", "group_messages", "member_action_leases"):
            _ = self.repo.execute_write(cast(Any, f"DELETE FROM {table}"), ())
        self.calls: list[str] = []
        self.banned = False  # in "Telegram"
        self.fails: dict[str, str] = {}
        self.lands = False  # whether a request that timed out or was cut off still had its effect
        self.during: dict[str, Callable[[], Awaitable[None]]] = {}
        self.deleted: list[int] = []  # which version the message had when it was to be deleted
        self.edited = 0
        self.event = self._record(MESSAGE, "text 1")
        self._send_card()

    def _record(self, message_id: int, text: str) -> int:
        now = datetime.now(timezone.utc).isoformat()
        self.repo.upsert_group_message(
            chat_id=CHAT, message_id=message_id, user_id=MEMBER, display_name="M", username="m", is_bot=False,
            text=text, reply_to_message_id=None, sent_at=now, edited_at=now, now=now,
        )
        normal = normalize_message(text)
        return self.repo.record(
            MessageInput(chat_id=CHAT, message_id=message_id, user_id=MEMBER, text=text), normal,
            detect_suspicion(normal), None, Action.NEEDS_REVIEW, ReviewStatus.PENDING,
        )

    def _send_card(self) -> None:
        self.assertTrue(self.repo.set_moderation_review_message(self.event, CHAT, 50 + self.edited))

    async def _edit(self) -> None:
        if self._row()["review_status"] == "confirmed":
            return  # such an event is never opened again
        self.edited += 1
        self.assertEqual(self._record(MESSAGE, f"text {self.edited + 1}"), self.event)
        self._send_card()

    async def _call(self, method: str, payload: dict[str, Any]) -> None:
        self.calls.append(method)
        if method == DELETE:
            self.deleted.append(self._row()["content_version"])
        if method in self.during:
            await self.during.pop(method)()
        failure = self.fails.get(method)
        if failure is None or (failure != REFUSED and self.lands):
            if method in {BAN, UNBAN}:
                self.banned = method == BAN
        if failure == REFUSED:
            raise TelegramCallError(method, 400, "Bad Request: not enough rights")
        if failure == TIMEOUT:
            raise httpx.ReadTimeout("nobody knows")
        if failure == CUT_OFF:
            raise asyncio.CancelledError

    def _row(self) -> dict[str, Any]:
        row = self.repo.query_one("SELECT * FROM moderation_events WHERE id=%s", (self.event,))
        assert row is not None
        return dict(row)

    def _state(self) -> tuple[object, object]:
        row = self._row()
        return row["action"], row["review_status"]

    def _in_context(self) -> bool:
        row = self.repo.query_one("SELECT status FROM group_messages WHERE message_id=%s", (MESSAGE,))
        return row is not None and row["status"] == "active"

    def _reopened(self) -> AuditRepository:
        _ = self.repo.execute_write("DELETE FROM member_action_leases", ())
        return self._another_repository()

    def _another_repository(self) -> AuditRepository:
        repo = type(self.repo)(self.repo.database_path)
        repo.initialize()
        return repo

    async def _request(self, method: str, path: str, repo: AuditRepository, **options: Any) -> httpx.Response:
        gateway = TelegramAuditModerationGateway("123:test")
        setattr(gateway, "_call", self._call)
        app = create_app(
            Settings(telegram_bot_token="123:test", admin_user_ids=frozenset({ADMIN}), allowed_group_ids=frozenset({CHAT})),
            repo, moderation_gateway=gateway,
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.request(
                method, f"/v1/audit/events{path}", headers={"X-Telegram-Init-Data": signed_init_data("123:test", ADMIN)},
                **options,
            )

    async def _shown(self, only: str | None = None) -> dict[str, Any] | None:
        response = await self._request(
            "GET", "", self.repo, params={"chat_id": CHAT, **({"filter": only} if only else {})})
        return next((item for item in response.json()["items"] if item["id"] == self.event), None)

    async def _page(self, action: str, shown: dict[str, Any] | None = None) -> tuple[int, str]:
        """Press a button on the audit page, which shows the present state unless ``shown`` is older."""
        shown = shown or await self._shown()
        assert shown is not None
        response = await self._request(
            "POST", f"/{self.event}/{action}", self._another_repository(), params={"chat_id": CHAT},
            json={name: shown[name] for name in ("content_version", "review_status", "decision_version")},
        )
        return response.status_code, str(response.json().get("detail", ""))

    def _bot_gateway(self) -> Any:
        def method(name: str) -> AsyncMock:
            async def send(chat_id: int, target: int) -> None:
                try:
                    await self._call(name, {"chat_id": chat_id, "target": target})
                except TelegramCallError as error:
                    raise TelegramBadRequest(SendMessage(chat_id=1, text=""), error.description) from error
                except httpx.HTTPError as error:
                    raise TelegramNetworkError(SendMessage(chat_id=1, text=""), "timeout") from error
            return AsyncMock(side_effect=send)

        return SimpleNamespace(
            ban_member=method(BAN), unban_member=method(UNBAN), delete_message=method(DELETE),
            replace_moderation_review=AsyncMock(), schedule_message_deletion=AsyncMock(),
        )

    async def _card(self, decision: str, card: int | None = None) -> tuple[str, str | None]:
        """Press a button of the (latest) card: the answer to it, and what the card says afterwards."""
        gateway = self._bot_gateway()
        router = build_moderation_router(
            cast(Any, SimpleNamespace(repository=self._another_repository(), gateway=gateway)), frozenset({CHAT}),
            cast(Any, SimpleNamespace(is_authorized_admin=AsyncMock(return_value=True))),
        )
        callback = Mock(
            data=f"moderation_review:{decision}:{self.event}", from_user=SimpleNamespace(id=2), answer=AsyncMock(),
            message=SimpleNamespace(
                chat=SimpleNamespace(id=CHAT), message_id=50 + self.edited if card is None else card),
        )
        await router.callback_query.handlers[0].callback(callback)
        told = gateway.replace_moderation_review.await_args
        self.assertEqual(gateway.schedule_message_deletion.await_count, int(decision == "allow" and told is not None))
        return callback.answer.await_args.args[0], None if told is None else told.args[2]

    async def _unban(self) -> None:
        await AdminActions(self._bot_gateway(), self._another_repository(), frozenset()).perform_admin_unban(
            Mock(chat=SimpleNamespace(id=CHAT), answer=AsyncMock()), MEMBER, ADMIN)

    async def _unbanned_by_hand(self) -> None:
        """In Telegram itself, which reports it."""
        self.banned = False
        onboarding = Mock(repository=self._another_repository())
        router = build_onboarding_router(Mock(), onboarding, frozenset({CHAT}), Mock(), bot_user_id=999)
        user = SimpleNamespace(id=MEMBER, is_bot=False, username="m", full_name="M")
        await router.chat_member.handlers[0].callback(SimpleNamespace(
            chat=SimpleNamespace(id=CHAT, type="supergroup"), from_user=SimpleNamespace(id=ADMIN),
            date=datetime.now(timezone.utc), via_join_request=False,
            old_chat_member=SimpleNamespace(user=user, status="kicked"),
            new_chat_member=SimpleNamespace(user=user, status="left"),
        ))

    async def _only_the_message_is_left(self) -> None:
        self._begin()
        self.fails = {DELETE: REFUSED}
        code, detail = await self._page("confirm-ban")
        self.assertEqual((code, self.banned, self.repo.is_user_blocked(MEMBER)), (502, True, True))
        self.assertIn("已封禁该用户", detail)
        self.assertEqual(self._state(), ("needs_review", "pending"))
        self.assertIs(self.repo.outstanding_ban(self.event, CHAT), OutstandingBan.STANDS)
        self.fails = {}
        self.calls.clear()

    async def _interrupted_restore(self, how: str) -> None:
        if how == "permissions refused":
            self.fails = {PERMIT: REFUSED}
            code, detail = await self._page("restore")
            self.assertEqual(code, 502)
            self.assertIn("已解除 Telegram 封禁，但", detail)
        elif how == "cut off after the unban":
            self.fails = {PERMIT: CUT_OFF}
            with self.assertRaises(asyncio.CancelledError):
                _ = await self._page("restore")
        elif how.startswith("page: unban"):
            self.fails, self.lands = {UNBAN: TIMEOUT}, how.endswith("landed")
            code, detail = await self._page("restore")
            self.assertEqual(code, 502)
            self.assertIn("未能确认", detail)
        elif how.startswith("command: unban"):
            self.fails, self.lands = {UNBAN: CUT_OFF if "cut off" in how else TIMEOUT}, True
            with self.assertRaises((TelegramNetworkError, asyncio.CancelledError)):
                await self._unban()
        else:
            await self._unbanned_by_hand()
        self.fails, self.lands = {}, False

    INTERRUPTED: tuple[str, ...] = (
        "permissions refused", "cut off after the unban", "page: unban timed out, landed", "page: unban timed out",
        "command: unban timed out", "command: unban cut off", "by hand",
    )


class AuditDecisionTests(AuditDecisionCase):
    async def test_confirmed_advertisement_leaves_the_group_context(self) -> None:
        for where in ("page", "card"):
            with self.subTest(where=where):
                self._begin()
                self.assertTrue(self._in_context())
                _ = await self._page("confirm-ban") if where == "page" else await self._card("ban")
                self.assertEqual((self._state(), self._in_context()), (("permanent_ban", "confirmed"), False))

    async def test_ban_is_sent_again_after_an_unban_that_may_have_landed(self) -> None:
        for how in self.INTERRUPTED:
            for then in ("page", "card"):
                with self.subTest(how=how, then=then):
                    await self._only_the_message_is_left()
                    await self._interrupted_restore(how)
                    self.assertEqual(self.banned, how == "page: unban timed out")
                    self.assertIs(self.repo.outstanding_ban(self.event, CHAT), OutstandingBan.IN_DOUBT)
                    shown = await self._shown()
                    assert shown is not None
                    self.assertEqual((shown["review_status"], shown["ban_carried_out"]), ("pending", 2))
                    self.calls.clear()
                    if then == "page":
                        self.assertEqual(await self._page("confirm-ban"), (200, ""))
                    else:
                        self.assertEqual(
                            await self._card("ban"), ("已封禁并移除原消息。", "🚫 管理员已确认广告，账号已封禁。"))
                    self.assertEqual(self.calls, [BAN, DELETE])
                    self.assertTrue(self.banned and self.repo.is_user_blocked(MEMBER))
                    self.assertEqual(self._state(), ("permanent_ban", "confirmed"))
                    self.assertIs(self.repo.outstanding_ban(self.event, CHAT), OutstandingBan.STANDS)

    async def test_interrupted_restore_can_be_finished(self) -> None:
        for how in self.INTERRUPTED:
            for then in ("page", "command"):
                with self.subTest(how=how, then=then):
                    await self._only_the_message_is_left()
                    await self._interrupted_restore(how)
                    if then == "page":
                        self.assertEqual(await self._page("restore"), (200, ""))
                        self.assertEqual(self._state(), ("release", "false_positive"))
                    else:
                        await self._unban()
                    self.assertFalse(self.banned or self.repo.is_user_blocked(MEMBER))
                    self.assertEqual(self._row()["ban_carried_out"], 0)

    async def test_only_the_deletion_is_repeated_while_the_ban_certainly_stands(self) -> None:
        for how in ("nothing happened", "page: unban refused", "command: unban refused"):
            for then in ("page", "card"):
                with self.subTest(how=how, then=then):
                    await self._only_the_message_is_left()
                    self.fails = {UNBAN: REFUSED}
                    if how.startswith("page"):
                        code, detail = await self._page("restore")
                        self.assertEqual((code, detail), (502, "Telegram 解除封禁失败，审计记录未更新"))
                    elif how.startswith("command"):
                        with self.assertRaises(TelegramBadRequest):
                            await self._unban()
                    self.assertTrue(self.banned and self.repo.is_user_blocked(MEMBER))
                    self.calls.clear()
                    _ = await (self._page("confirm-ban") if then == "page" else self._card("ban"))
                    self.assertEqual(self.calls, [DELETE])
                    self.assertEqual(self._state(), ("permanent_ban", "confirmed"))

    async def test_ban_with_a_lost_result_is_not_forgotten(self) -> None:
        for where in ("page", "card"):
            for failure in (REFUSED, TIMEOUT, CUT_OFF):
                for then in ("allow", "restore", "ban", "command"):
                    with self.subTest(where=where, failure=failure, then=then):
                        self._begin()
                        self.fails, self.lands = {BAN: failure}, True
                        answer = ""
                        try:
                            answer = str(await (self._page("confirm-ban") if where == "page" else self._card("ban")))
                        except asyncio.CancelledError:
                            _ = self.repo.execute_write("DELETE FROM member_action_leases", ())
                        self.assertEqual("未能确认" in answer, failure == TIMEOUT)
                        self.assertEqual(self.banned, failure != REFUSED)
                        self.assertFalse(self.repo.is_user_blocked(MEMBER))
                        self.fails = {}
                        if then == "allow":
                            self.assertIn("已放行" if failure == REFUSED else "未放行", (await self._card("allow"))[0])
                            self.assertEqual(self._state()[1], "false_positive" if failure == REFUSED else "pending")
                        elif then == "ban":
                            self.assertEqual((await self._page("confirm-ban"))[0], 200)
                            self.assertTrue(self.banned and self.repo.is_user_blocked(MEMBER))
                        else:
                            _ = await (self._page("restore") if then == "restore" else self._unban())
                            self.assertFalse(self.banned)
                            self.assertIs(self.repo.outstanding_ban(self.event, CHAT), OutstandingBan.NONE)

    async def test_refusal_does_not_make_an_older_doubt_certain(self) -> None:
        await self._only_the_message_is_left()
        await self._interrupted_restore("page: unban timed out, landed")
        self.fails = {UNBAN: REFUSED}
        self.assertEqual((await self._page("restore"))[0], 502)
        self.assertIs(self.repo.outstanding_ban(self.event, CHAT), OutstandingBan.IN_DOUBT)

    async def test_deletes_only_the_version_that_was_decided_about(self) -> None:
        for where in ("page", "card"):
            for when in ("never", "before", "during the ban", "during the deletion"):
                with self.subTest(where=where, when=when):
                    self._begin()
                    shown = await self._shown()
                    if when == "before":
                        await self._edit()
                    elif when != "never":
                        self.during = {BAN if when == "during the ban" else DELETE: self._edit}
                    if where == "page":
                        code, answer = await self._page("confirm-ban", shown)
                        self.assertEqual(code, 200 if when == "never" else 409)
                        told = None
                    else:
                        answer, told = await self._card("ban", 50)
                    acted = when != "before"
                    self.assertEqual(self.calls, {
                        "before": [], "during the ban": [BAN]}.get(when, [BAN, DELETE]))
                    self.assertEqual(self.deleted, [1] * (when in ("never", "during the deletion")))
                    self.assertEqual((self.banned, self.repo.is_user_blocked(MEMBER)), (acted, acted))
                    if when == "never":
                        self.assertEqual(self._state(), ("permanent_ban", "confirmed"))
                        if where == "card":
                            self.assertFalse(self._in_context())
                        continue
                    self.assertIsNone(told)  # the card does not say that it is settled
                    self.assertEqual("已封禁该用户" in answer, acted)
                    self.assertEqual("仍需单独审核" in answer, acted)
                    self.assertEqual((self._state(), self._row()["content_version"]), (("needs_review", "pending"), 2))
                    self.assertTrue(self._in_context())
                    # The new version is decided about by itself, and a ban that stands is not repeated.
                    self.calls.clear()
                    _ = await (self._page("confirm-ban") if where == "page" else self._card("ban"))
                    self.assertEqual(self.calls, [DELETE] if acted else [BAN, DELETE])
                    self.assertEqual(self._state(), ("permanent_ban", "confirmed"))

    async def test_allow_says_nothing_about_a_member_who_was_banned_for_the_message(self) -> None:
        for how in ("deletion refused", "edited during the ban", *self.INTERRUPTED):
            with self.subTest(how=how):
                if how == "edited during the ban":
                    self._begin()
                    self.during = {BAN: self._edit}
                    _ = await self._card("ban")
                else:
                    await self._only_the_message_is_left()
                    if how != "deletion refused":
                        await self._interrupted_restore(how)
                before, calls = {**self._row(), "updated_at": None, "review_claim": None}, list(self.calls)
                answer, told = await self._card("allow")
                self.assertIn("未放行", answer)
                self.assertIsNone(told)
                self.assertEqual(({**self._row(), "updated_at": None}, self.calls), (before, calls))
                self.assertIsNone(await self._shown("restored"))
                self.assertIsNotNone(await self._shown("review"))
                # Either way out still works.
                self.assertEqual((await self._page("restore"))[0], 200)
                self.assertFalse(self.banned or self.repo.is_user_blocked(MEMBER))
                self.assertIsNotNone(await self._shown("restored"))
                self.assertIn("已处理", (await self._card("allow"))[0])

    async def test_allow_waits_for_the_audit_page(self) -> None:
        for action, fails, answer, state in (
            ("confirm-ban", None, "已处理", ("permanent_ban", "confirmed")),
            ("confirm-ban", DELETE, "未放行", ("needs_review", "pending")),
            ("restore", None, "已处理", ("release", "false_positive")),
            ("restore", PERMIT, "已放行", ("allow", "false_positive")),  # there was no ban for this message
        ):
            with self.subTest(action=action, fails=fails):
                self._begin()
                waiting: list[asyncio.Task[tuple[str, str | None]]] = []

                async def allow(waiting: list[asyncio.Task[tuple[str, str | None]]] = waiting) -> None:
                    waiting.append(asyncio.create_task(self._card("allow")))
                    await asyncio.sleep(0.1)
                    self.assertFalse(waiting[0].done())

                self.during = {DELETE if action == "confirm-ban" else PERMIT: allow}
                self.fails = {fails: REFUSED} if fails else {}
                self.assertEqual((await self._page(action))[0], 502 if fails else 200)
                self.assertIn(answer, (await waiting[0])[0])
                self.assertEqual(self._state(), state)

    async def test_page_from_before_another_decision_overturns_nothing(self) -> None:
        for decided in ("allow", "ban", "restored"):
            for action in ("confirm-ban", "restore"):
                with self.subTest(decided=decided, action=action):
                    self._begin()
                    old = await self._shown()
                    _ = await (self._page("restore") if decided == "restored" else self._card(decided))
                    before, calls = self._row(), list(self.calls)
                    code, detail = await self._page(action, old)
                    self.assertEqual(code, 409)
                    self.assertIn("未执行任何操作", detail)
                    self.assertEqual((self._row(), self.calls), (before, calls))
                    # Reloaded, the administrator sees that decision and may change it on purpose.
                    self.assertEqual((await self._page(action))[0], 200)
                    self.assertEqual(self.banned, action == "confirm-ban")
                    self.assertEqual(self.repo.is_user_blocked(MEMBER), self.banned)

    async def test_page_from_before_a_partly_completed_action_reverses_nothing(self) -> None:
        for what in ("deletion refused", "ban timed out", "ban refused", "ban on the card cut off", *self.INTERRUPTED):
            for action in ("restore", "confirm-ban"):
                with self.subTest(what=what, action=action):
                    self._begin()
                    old = await self._shown()
                    if what in self.INTERRUPTED:
                        await self._only_the_message_is_left()
                        old = await self._shown()
                        await self._interrupted_restore(what)
                    elif what == "ban on the card cut off":
                        self.fails, self.lands = {BAN: CUT_OFF}, True
                        with self.assertRaises(asyncio.CancelledError):
                            _ = await self._card("ban")
                    else:
                        self.fails = {DELETE if "deletion" in what else BAN: TIMEOUT if "timed out" in what else REFUSED}
                        self.lands = True
                        self.assertEqual((await self._page("confirm-ban", old))[0], 502)
                    self.fails, self.lands = {}, False
                    before, calls, banned = self._row(), list(self.calls), self.banned
                    code, detail = await self._page(action, old)
                    self.assertEqual(code, 409)
                    self.assertIn("未执行任何操作", detail)
                    self.assertEqual((self._row(), self.calls, self.banned), (before, calls, banned))
                    self.assertEqual((await self._page(action))[0], 200)  # from a page that shows all that
                    self.assertEqual(self.banned, action == "confirm-ban")
                    self.assertEqual(self.repo.is_user_blocked(MEMBER), self.banned)

    async def test_ban_for_another_message_outdates_the_page_as_well(self) -> None:
        self._begin()
        old = await self._shown()
        first, self.event = self.event, self._record(18, "another message")
        _ = await self._page("confirm-ban")
        self.event = first
        self.assertEqual((await self._page("restore", old))[0], 409)
        self.assertTrue(self.banned and self.repo.is_user_blocked(MEMBER))
        shown = await self._shown()
        assert shown is not None
        self.assertEqual((shown["ban_carried_out"], shown["member_blocked"]), (0, 1))
        self.assertEqual((await self._page("restore"))[0], 200)
        self.assertFalse(self.banned)

    async def test_card_that_was_cut_off_can_be_finished(self) -> None:
        for at, landed in ((BAN, False), (BAN, True), (DELETE, False), (DELETE, True)):
            for then in ("ban", "allow", "edited", "page"):
                for lease in ("released", "expired"):
                    with self.subTest(at=at, landed=landed, then=then, lease=lease):
                        self._begin()
                        self.fails, self.lands = {at: CUT_OFF}, landed
                        with self.assertRaises(asyncio.CancelledError):
                            _ = await self._card("ban")
                        self.fails = {}
                        if lease == "expired":  # the process was killed, so nobody has released it
                            _ = self.repo.execute_write(
                                "INSERT INTO member_action_leases(chat_id, user_id, token, lease_until) VALUES (%s,%s,'x',%s)",
                                (CHAT, MEMBER, (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()))
                        self.assertEqual(self._state(), ("needs_review", "resolving"))
                        stands = at == DELETE
                        self.calls.clear()
                        if then == "edited":
                            await self._edit()
                            self.assertIn("已处理", (await self._card("ban", 50))[0])  # the card of the old text
                            self.assertEqual((self.calls, self._state()), ([], ("needs_review", "pending")))
                            continue
                        if then == "allow":
                            self.assertIn("未放行", (await self._card("allow"))[0])
                            self.assertEqual((self.calls, self._state()), ([], ("needs_review", "pending")))
                            continue
                        if then == "page":
                            self.assertEqual((await self._page("confirm-ban"))[0], 200)
                        else:
                            self.assertIn("已封禁", (await self._card("ban"))[0])
                        self.assertEqual(self.calls, [DELETE] if stands else [BAN, DELETE])
                        self.assertEqual(self._state(), ("permanent_ban", "confirmed"))
                        self.assertTrue(self.banned and self.repo.is_user_blocked(MEMBER))
                        self.assertIsNone(self._row()["review_claim"])

    async def test_claim_that_is_still_worked_on_is_left_alone(self) -> None:
        self._begin()
        reached, go_on = asyncio.Event(), asyncio.Event()

        async def slow() -> None:
            reached.set()
            await go_on.wait()

        self.during = {BAN: slow}
        first = asyncio.create_task(self._card("ban"))
        await asyncio.wait_for(reached.wait(), 5)
        second = asyncio.create_task(self._card("ban"))
        await asyncio.sleep(0.3)
        self.assertEqual((second.done(), self.calls), (False, [BAN]))
        go_on.set()
        self.assertEqual((await first)[0], "已封禁并移除原消息。")
        self.assertIn("已处理", (await second)[0])
        self.assertEqual(self.calls, [BAN, DELETE])

    async def test_claim_that_was_taken_over_cannot_be_finished_or_reopened(self) -> None:
        for at in (BAN, DELETE):
            with self.subTest(at=at):
                self._begin()
                reached, go_on = [asyncio.Event(), asyncio.Event()], [asyncio.Event(), asyncio.Event()]

                async def slow(which: int) -> None:
                    reached[which].set()
                    await go_on[which].wait()

                self.during = {at: lambda: slow(0)}
                late = asyncio.create_task(self._card("ban"))
                await asyncio.wait_for(reached[0].wait(), 5)
                _ = self.repo.execute_write(  # it takes so long that it loses its turn
                    "UPDATE member_action_leases SET lease_until=%s",
                    ((datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),))
                self.during = {DELETE: lambda: slow(1)}
                present = asyncio.create_task(self._card("ban"))
                await asyncio.wait_for(reached[1].wait(), 5)
                claim = self._row()["review_claim"]
                go_on[0].set()
                self.assertIn("另一项操作", (await late)[0])
                self.assertEqual((self._state()[1], self._row()["review_claim"]), ("resolving", claim))
                go_on[1].set()
                self.assertEqual((await present)[0], "已封禁并移除原消息。")
                self.assertEqual(self._state(), ("permanent_ban", "confirmed"))

    async def test_allowing_a_message_is_not_restoring_the_member(self) -> None:
        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                self._begin()
                if blocked:  # for something else
                    self.repo.block_user(MEMBER, "another message", datetime.now(timezone.utc).isoformat())
                answer, told = await self._card("allow")
                self.assertEqual("仍在封禁名单" in answer and "仍在封禁名单" in str(told), blocked)
                self.assertEqual((self.calls, self.repo.is_user_blocked(MEMBER)), ([], blocked))
                self.assertIsNone(await self._shown("restored"))
                self.assertIsNotNone(await self._shown("allowed"))

    async def test_random_decisions_agree_with_telegram(self) -> None:
        """After every step: what is stored and what administrators are told is what Telegram did."""
        for seed in range(self.SEEDS):
            with self.subTest(seed=seed):
                self._begin()
                choice = random.Random(seed)
                pages = [await self._shown()]
                log: list[object] = []
                for _ in range(9):
                    self.fails = {
                        method: choice.choice([REFUSED, TIMEOUT, CUT_OFF])
                        for method in (BAN, UNBAN, DELETE, PERMIT) if choice.random() < 0.25
                    }
                    self.lands = choice.random() < 0.5
                    self.during = {
                        method: self._edit for method in (BAN, UNBAN, DELETE, PERMIT)
                        if self.edited < 4 and choice.random() < 0.1
                    }
                    self.deleted.clear()
                    step = choice.choice(["confirm-ban", "confirm-ban", "restore", "ban", "allow", "unban", "edit", "by hand"])
                    page = choice.choice([pages[-1], None])
                    decided = page["content_version"] if page and step == "confirm-ban" else self._row()["content_version"]
                    done: object = None
                    try:
                        if step in ("confirm-ban", "restore"):
                            done = await self._page(step, page)
                        elif step in ("ban", "allow"):
                            done = await self._card(step)
                        elif step == "edit":
                            await self._edit()
                        elif step == "unban":
                            await self._unban()
                            done = "unbanned"
                        elif step == "by hand" and self.banned:
                            await self._unbanned_by_hand()
                    except (asyncio.CancelledError, TelegramBadRequest, TelegramNetworkError) as error:
                        done = repr(error)
                        _ = self.repo.execute_write("DELETE FROM member_action_leases", ())
                    self.during = {}
                    pages.append(await self._shown())
                    row = self._row()
                    log.append((step, self.fails, self.lands, done, self.banned, row["ban_carried_out"], self._state()))
                    blocked = self.repo.is_user_blocked(MEMBER)
                    if self.repo.outstanding_ban(self.event, CHAT) is OutstandingBan.STANDS:
                        self.assertTrue(self.banned, log)
                    if (step == "confirm-ban" and done == (200, "")) or (
                        step == "ban" and isinstance(done, tuple) and str(done[0]).startswith("已封禁")
                    ):
                        self.assertTrue(self.banned and blocked, log)
                    if (step == "restore" and done == (200, "")) or done == "unbanned":
                        self.assertFalse(self.banned or blocked, log)
                    if step == "allow" and "已放行" in str(done):
                        self.assertIs(self.repo.outstanding_ban(self.event, CHAT), OutstandingBan.NONE, log)
                        self.assertFalse(self.banned, log)
                    self.assertTrue(set(self.deleted) <= {decided}, log)

    SEEDS: int = 60


@requires_postgres
class PostgresAuditDecisionTests(AuditDecisionTests):
    SEEDS: int = 12

    def make_repository(self) -> AuditRepository:
        return isolated_repository(self)

    def _another_repository(self) -> AuditRepository:
        return self.repo  # its connections are new ones anyway


if __name__ == "__main__":
    unittest.main()
