"""Entry verification against a simulated Telegram, in random order.

Members apply, join, answer, leave and come back; administrators approve, remove, mute and block;
reports arrive late, twice and in the wrong order, and some of a departure never; requests fail, get lost after they worked, or
the Bot dies during one; and at every request something else may happen first. Whatever the order:

- only the application whose link was used is ever approved,
- nobody who passed is removed, muted again or asked again in the same membership,
- nobody who has not passed is released, nor anybody whom an administrator has muted,
- once things have calmed down nobody unverified can speak or stays, nobody blocked stays, whoever
  passed can speak, and nothing is left unfinished.

VERIFICATION_RANDOM_RUNS and VERIFICATION_RANDOM_SEED run more, or repeat a failure.
"""

from __future__ import annotations

import logging
import os
import random
import tempfile
import unittest
from collections.abc import Awaitable, Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import cast, override
from unittest.mock import patch

from misakabot.domain import FOREVER, DirectJoinInput, JoinRequestInput, OnboardingState
from misakabot.join_guard import JoinGuardMode, JoinGuardPolicy
from misakabot.onboarding import OnboardingService
from misakabot.repository import AuditRepository
from misakabot.telegram_gateway import TelegramGateway

GROUP = -1001
MEMBERS = (1, 2)
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
STEPS = 45


class AnyDatetime(type):
    """What replaces ``datetime`` in a module must recognise every datetime there, as that does."""

    @override
    def __instancecheck__(cls, instance: object) -> bool:
        return isinstance(instance, datetime)


class Clock(datetime, metaclass=AnyDatetime):
    """The time of the simulation, for every module that asks for it."""

    current: datetime = START

    @override
    @classmethod
    def now(cls, tz: object = None) -> datetime:  # type: ignore[override]
        return cls.current


class BotDied(BaseException):
    """The process ends in the middle of a request."""


class Broken(BaseException):
    """A rule was broken. Not an ordinary exception, which the Bot would take for a failed request."""


@dataclass
class Account:
    """What Telegram knows about somebody, and what the rules need to know."""

    inside: bool = False
    muted: datetime | None = None  # its end
    banned: datetime | None = None
    applied_at: datetime | None = None  # an open application
    membership: int = 0
    joined_at: datetime | None = None
    known_membership: int = 0  # the last one that the Bot has been told of
    links: dict[str, datetime] = field(default_factory=dict)
    passed_links: set[datetime] = field(default_factory=set)
    seen_application: datetime | None = None
    last_application: datetime | None = None
    passed: int = 0  # the membership that passed the second stage
    unproven: bool = False  # left, which was never reported, and has not applied since
    carried: bool = False  # left like that with the question open, after an administrator's change
    unnoticed: bool = False  # came back after such a departure, and the Bot has not been told of that either
    touched: bool = False  # an administrator changed the restriction in this membership
    restriction: int = 0  # counts everything that set or lifted one
    kept_mute: bool = False  # the present one is an administrator's mute, and the Bot has been told
    card: int = 0  # the message with the present question


@dataclass
class Report:
    user_id: int
    what: str
    deliver: Callable[[], Awaitable[object]]


class Simulation:
    def __init__(self, seed: int, directory: str) -> None:
        self.random: random.Random = random.Random(seed)
        self.repository: AuditRepository = AuditRepository(Path(directory, f"{seed}.db"))
        self.repository.initialize()
        self.accounts: dict[int, Account] = {user_id: Account() for user_id in MEMBERS}
        self.reports: list[Report] = []
        self.log: list[str] = []
        self.depth: int = 0
        self.calm: bool = False
        # Every fourth time reports are mostly out of order, and most departures are not reported.
        self.unreliable: bool = seed % 4 == 0
        # Every fifth time the join guard is switched on now and then, and tells administrators.
        self.guarded: bool = seed % 5 == 1
        self.messages: int = 0
        self.buttons: dict[int, tuple[tuple[str, str], ...]] = {}
        self.service: OnboardingService = self.start_bot()

    def start_bot(self) -> OnboardingService:
        service = OnboardingService(
            self.repository, cast(TelegramGateway, cast(object, SimulatedTelegram(self))),
            join_verify_url="https://example.test/verify", admin_user_ids=frozenset({99}) if self.guarded else frozenset(),
            join_guard_policy=replace(JoinGuardPolicy(), repeat_cooldown_hours=0, notice_interval_minutes=0),
        )
        service.MEMBER_LOCK_WAIT_SECONDS = 0
        return service

    def note(self, text: str) -> None:
        self.log.append(f"{'  ' * self.depth}{Clock.current:%H:%M:%S} {text}")

    def session_began(self, user_id: int) -> datetime | None:
        row = self.repository.query_one(
            "SELECT verification_session_at AS at FROM member_onboarding WHERE user_id=%s", (user_id,)
        )
        return None if row is None or row["at"] is None else datetime.fromisoformat(str(row["at"]))

    # --- Telegram -------------------------------------------------------------------------------

    def report(self, user_id: int, what: str, deliver: Callable[[], Awaitable[object]]) -> None:
        self.reports.append(Report(user_id, what, deliver))
        if not self.calm and self.random.random() < (0.6 if self.guarded and "applied" in what else 0.15):
            self.reports.append(Report(user_id, what + " (again)", deliver))

    def second(self) -> datetime:
        return Clock.current.replace(microsecond=0)

    def restrict(self, account: Account, until: datetime | None) -> int:
        """Set or lift the one restriction that Telegram has per member."""
        account.muted, account.kept_mute = until, False
        account.restriction += 1
        return account.restriction

    def enter(self, user_id: int) -> None:
        account = self.accounts[user_id]
        account.inside, account.banned, account.applied_at = True, None, None
        account.membership += 1
        # Unless this join is found to prove a departure that was not reported, see below.
        unproven, earlier = account.unproven or account.carried, account.joined_at
        account.touched, account.unnoticed = unproven, unproven
        account.unproven = account.carried = False
        at, membership = self.second(), account.membership
        account.joined_at = at

        async def deliver() -> None:
            account.known_membership = max(account.known_membership, membership)
            if account.membership == membership:
                account.unnoticed = False
            if unproven and account.restriction == restriction and self.proves_departure(user_id, earlier, at):
                account.touched = False
            _ = await self.service.start_direct_join(DirectJoinInput(GROUP, user_id, "name", "Name", at))

        restriction = account.restriction
        self.report(user_id, f"joined at {at:%H:%M:%S}", deliver)

    def proves_departure(self, user_id: int, earlier: datetime | None, at: datetime) -> bool:
        """Whether the Bot already had the report of the earlier join, so cannot take this for it."""
        known, began = self.repository.member_joined_at(GROUP, user_id), self.session_began(user_id)
        return (
            earlier is not None and known == earlier and began is not None and began <= earlier
            and at - earlier > timedelta(seconds=10)
            # What an administrator did before has to be known as well, or it looks like done now.
            and not any(report.user_id == user_id and "mute" in report.what for report in self.reports)
        )

    def exit(self, user_id: int, *, kicked: bool) -> None:
        account = self.accounts[user_id]
        account.inside = False
        if kicked:
            _ = self.restrict(account, None)
        at = self.second()
        if not kicked and not self.calm and self.random.random() < (0.8 if self.unreliable else 0.2):
            self.note(f"   nobody reports that {user_id} left")
            account.unproven = True
            account.carried = account.touched and (
                self.repository.onboarding_state(GROUP, user_id) is OnboardingState.SECONDARY_VERIFICATION_PENDING
            )
            return
        account.unproven = account.carried = False

        async def deliver() -> None:
            began = self.session_began(user_id)
            if account.inside and began and at >= began:
                # The question began before a departure that is only reported now, although it was
                # answered after coming back. The Bot cannot tell, and may ask once more.
                account.passed, account.touched = 0, True
            _ = await self.service.mark_member_departed(GROUP, user_id, at, kicked=kicked)

        self.report(user_id, f"{'removed' if kicked else 'left'} at {at:%H:%M:%S}", deliver)

    def ban(self, user_id: int, until: datetime) -> None:
        account = self.accounts[user_id]
        account.banned, account.applied_at = until, None
        _ = self.restrict(account, None)
        if account.inside:
            self.exit(user_id, kicked=True)

    def is_muted(self, account: Account) -> bool:
        return account.muted is not None and (account.muted == FOREVER or account.muted > Clock.current)

    def is_banned(self, account: Account) -> bool:
        return account.banned is not None and (account.banned == FOREVER or account.banned > Clock.current)

    # --- what people do -------------------------------------------------------------------------

    async def act(self, user_id: int) -> None:
        account = self.accounts[user_id]
        choices: list[tuple[float, str]] = []
        if not account.inside and not self.is_banned(account):
            choices += [(6, "apply")] if account.applied_at is None else []
            choices += [(1, "join")]
        if account.applied_at is not None:
            choices += [(2, "let in")]
        if account.links:
            choices += [(6 if account.applied_at else 0.3, "use link")]
        if account.inside:
            choices += [(4 if self.unreliable and account.passed else 1, "leave"), (0.5, "remove"), (0.4, "mute"), (0.3, "unmute")]
        if account.card in self.buttons:
            choices += [(6, "answer"), (1.5, "wrong"), (1, "approve"), (0.5, "reject")]
        if self.is_banned(account):
            choices += [(1, "unban")]
        if account.inside and not self.is_muted(account):
            choices += [(1, "speak")]
        if self.guarded:
            choices += [(0.7, "switch the guard")]
        choices += [(0.4, "unblock" if self.repository.is_user_blocked(user_id) else "block")]
        action = self.random.choices([name for _, name in choices], [weight for weight, _ in choices])[0]
        await self.perform(user_id, action)

    async def perform(self, user_id: int, action: str) -> None:
        account, chance = self.accounts[user_id], self.random.random
        self.note(f"{user_id}: {action}")
        match action:
            case "apply":
                at = self.second()
                account.applied_at = account.last_application = at
                account.unproven = False
                request = JoinRequestInput(GROUP, user_id, user_id, username="name", display_name="Name", requested_at=at)

                async def deliver() -> None:
                    account.seen_application = max(account.seen_application or at, at)
                    _ = await self.service.start(request)

                self.report(user_id, f"applied at {at:%H:%M:%S}", deliver)
            case "join" | "let in":
                self.enter(user_id)
            case "leave":
                self.exit(user_id, kicked=False)
            case "remove":
                self.ban(user_id, FOREVER)
                if chance() < 0.6:
                    account.banned = None
            case "mute" | "unmute":
                account.touched = True
                restriction = self.restrict(account, None if action == "unmute" else self.random.choice(
                    [FOREVER, self.second() + timedelta(minutes=self.random.choice([3, 60, 600]))]
                ))
                at = self.second()

                async def changed() -> None:
                    # Unless something else has taken its place before the Bot was told.
                    account.kept_mute = action == "mute" and account.restriction == restriction
                    self.service.note_restriction_changed(GROUP, user_id, at)

                self.report(user_id, action, changed)
            case "unban":
                account.banned = None
                _ = self.repository.unblock_user(user_id, GROUP)
            case "block":
                self.repository.block_user(user_id, "test", Clock.current.isoformat())
            case "unblock":
                _ = self.repository.unblock_user(user_id)
            case "speak":
                self.speak(user_id)
            case "switch the guard":
                locked = self.service.join_guard_status(GROUP)[0] is JoinGuardMode.PERMANENT_LOCKDOWN
                self.service.set_join_guard_mode(GROUP, JoinGuardMode.NORMAL if locked else JoinGuardMode.PERMANENT_LOCKDOWN)
            case "use link":
                token = list(account.links)[-1] if chance() < 0.8 else self.random.choice(list(account.links))
                if self.service.has_current_initial_verification(token, user_id):
                    account.passed_links.add(account.links[token])
                self.note(f"   {(await self.service.verify_token(token, user_id)).reason}")
            case _:
                await self.press(user_id, action)

    def speak(self, user_id: int) -> None:
        _ = self.service.mark_first_observed_message(GROUP, user_id, self.second())
        self.expect(
            self.repository.onboarding_state(GROUP, user_id) is not OnboardingState.PENDING_FIRST_MESSAGE
            or self.repository.challenge_owed(GROUP, user_id),  # not even asked yet
            user_id, "has spoken and still is to speak for the first time",
        )

    async def press(self, user_id: int, action: str) -> None:
        account = self.accounts[user_id]
        buttons = self.buttons[account.card]
        # An answer counts for the membership that the question was about.
        membership = account.membership if account.known_membership == account.membership else 0
        token = buttons[0][1].split(":")[1]
        try:
            if action in {"approve", "reject"}:
                outcome = await self.service.resolve_group_challenge_by_admin(
                    token, action == "approve", chat_id=GROUP, callback_message_id=account.card
                )
            else:
                row = self.repository.query_one(
                    "SELECT verification_answer_index AS i FROM member_onboarding WHERE user_id=%s", (user_id,)
                )
                right = cast(int, row["i"]) if row and row["i"] is not None else 0
                index = right if action == "answer" else (right + 1) % len(buttons)
                outcome = await self.service.verify_group_challenge(buttons[index][1], user_id, chat_id=GROUP)
            self.note(f"   {outcome.reason}")
        finally:  # a pass is stored before anything is sent, so it stands even if the Bot dies then
            snapshot = self.repository.group_challenge_snapshot(GROUP, user_id)
            if snapshot is not None and account.membership == membership and not (
                self.repository.challenge_owed(GROUP, user_id)
            ) and snapshot.state in {OnboardingState.PENDING_FIRST_MESSAGE, OnboardingState.OBSERVING}:
                account.passed = membership
                began = self.session_began(user_id)
                if began and (
                    (account.last_application is not None and began < account.last_application)
                    or (account.unnoticed and account.joined_at is not None and began < account.joined_at)
                ):
                    # They came back while the question from before was open, and answered that one.
                    # Once the Bot learns of it, it may ask again.
                    account.passed, account.touched = 0, True

    # --- the course of events ---------------------------------------------------------------------

    async def deliver(self, index: int) -> None:
        report = self.reports.pop(index)
        self.note(f"-> {report.user_id} {report.what}")
        try:
            await report.deliver()
        except (Exception, BotDied) as error:
            self.note(f"   not acknowledged: {error!r}")
            self.reports.append(report)
            self.after(error)

    def after(self, error: BaseException) -> None:
        if isinstance(error, BotDied):
            if self.depth:
                raise error
            self.service = self.start_bot()

    async def maintain(self) -> None:
        self.note("maintenance")
        served = frozenset({GROUP})
        for task in (
            lambda: self.service.resume_undelivered_group_challenges(served),
            lambda: self.service.resume_unfinished_group_decisions(served),
            lambda: self.service.expire_pending_verifications(allowed_group_ids=served),
        ):
            try:
                _ = await task()
            except (Exception, BotDied) as error:
                self.note(f"   maintenance failed: {error!r}")
                self.after(error)

    def pass_time(self) -> None:
        seconds = 1 if self.depth else self.random.choice([1, 1, 2, 5, 20, 70, 200])
        Clock.current += timedelta(seconds=seconds, milliseconds=self.random.choice([0, 300]))

    async def step(self) -> None:
        self.pass_time()
        chance = self.random.random()
        if self.reports and chance < 0.5:
            # Mostly in order, now and then not.
            await self.deliver(0 if self.random.random() < (0.3 if self.unreliable else 0.7) else self.random.randrange(len(self.reports)))
        elif chance < 0.62 and not self.depth:
            await self.maintain()
        else:
            try:
                await self.act(self.random.choice(MEMBERS))
            except (Exception, BotDied) as error:
                self.note(f"   failed: {error!r}")
                self.after(error)

    async def request(self, name: str, user_id: int, effect: Callable[[], None], *, dangerous: bool = False) -> None:
        """One request to Telegram: other things happen first, and it may fail with or without effect."""
        if not self.calm and self.depth < 2 and self.random.random() < 0.12:
            self.depth += 1
            try:
                await self.step()
            finally:
                self.depth -= 1
        chance = 1 if self.calm else self.random.random()
        self.note(f"   [{name} {user_id}{' fails' if chance < 0.04 else ' is lost' if chance < 0.08 else ''}]")
        if chance < 0.04:
            raise RuntimeError("Telegram refused")
        effect()
        if chance < 0.08:
            raise TimeoutError("no answer")
        if dangerous and chance < 0.1:
            self.note("   the Bot dies")
            raise BotDied

    async def begin_with_an_unreported_departure(self) -> None:
        """A member who may speak leaves and comes back, before the Bot hears of any of it."""
        user_id = self.random.choice(MEMBERS)
        account = self.accounts[user_id]
        if self.random.random() < 0.5:
            self.enter(user_id)
        else:  # let in at once, maybe in the very second of the application
            await self.perform(user_id, "apply")
            Clock.current += timedelta(seconds=self.random.choice([0, 0, 1]))
            await self.perform(user_id, "let in")
        while self.reports:
            self.pass_time()
            await self.deliver(0)
        if account.card not in self.buttons:
            return
        try:
            await self.perform(user_id, self.random.choice(["answer", "answer", "unmute"]))
        except (Exception, BotDied) as error:
            self.note(f"   failed: {error!r}")
            self.after(error)
        while self.reports:
            self.pass_time()
            await self.deliver(0)
        if account.inside and not self.is_muted(account) and self.random.random() < 0.5:
            self.speak(user_id)
        if account.inside:
            for action in self.random.choice([("leave", "apply", "let in"), ("leave", "join")]):
                Clock.current += timedelta(seconds=self.random.choice([1, 5, 200]))
                await self.perform(user_id, action)
            if self.random.random() < 0.3:  # and passes again
                while self.reports:
                    self.pass_time()
                    await self.deliver(0)
                if account.card in self.buttons:
                    try:
                        await self.perform(user_id, "answer")
                    except (Exception, BotDied) as error:
                        self.note(f"   failed: {error!r}")
                        self.after(error)

    async def begin_with_a_repeated_application(self) -> None:
        """An application that has its link is reported again while the join guard refuses everybody."""
        user_id = self.random.choice(MEMBERS)
        await self.perform(user_id, "apply")
        self.reports.append(self.reports[0])
        self.pass_time()
        await self.deliver(0)
        await self.perform(user_id, "switch the guard")

    async def run(self) -> None:
        if self.unreliable:
            await self.begin_with_an_unreported_departure()
        elif self.guarded:
            await self.begin_with_a_repeated_application()
        # Whatever goes on for long can hide what went wrong before.
        for _ in range(self.random.choice([2, 10, STEPS]) if self.unreliable else STEPS):
            await self.step()
        self.calm = True
        self.note("--- calm ---")
        while self.reports:
            Clock.current += timedelta(seconds=1)
            await self.deliver(0)
        for _ in range(3):
            Clock.current += timedelta(minutes=3)
            await self.maintain()
            while self.reports:
                await self.deliver(0)
        for user_id, account in self.accounts.items():
            if account.inside and account.passed != account.membership and not account.touched:
                self.expect(self.is_muted(account), user_id, "unverified and can speak")
        for _ in range(25):
            Clock.current += timedelta(minutes=5)
            await self.maintain()
            while self.reports:
                await self.deliver(0)
        for user_id, account in self.accounts.items():
            self.check_end(user_id, account)

    def check_end(self, user_id: int, account: Account) -> None:
        passed = account.passed == account.membership
        if account.inside and not self.is_muted(account):
            self.speak(user_id)
        if account.inside and not passed and not account.touched:
            self.expect(False, user_id, "stays without having passed")
        if account.inside and passed and not account.touched:
            row = self.repository.query_one(
                "SELECT verification_prior_mute AS prior FROM member_onboarding WHERE user_id=%s", (user_id,)
            )
            if row is not None and row["prior"] is None:
                self.expect(not self.is_muted(account), user_id, "passed and still cannot speak")
        with closing(self.repository._connect()) as connection:  # pyright: ignore[reportPrivateUsage]
            left = connection.execute(
                """
                SELECT state, verification_admission, verification_token_hash, verification_decided_at
                FROM member_onboarding WHERE user_id=%s AND (verification_admission IS NOT NULL
                   OR verification_token_hash IS NOT NULL OR verification_decided_at IS NOT NULL
                   OR state IN ('verification_pending', 'secondary_verification_pending', 'verification_departure_pending'))
                """, (user_id,),
            ).fetchall()
        self.expect(not left, user_id, f"left unfinished: {left}")

    def expect(self, holds: bool, user_id: int, problem: str) -> None:
        if not holds:
            raise Broken(f"member {user_id}: {problem}")


class SimulatedTelegram:
    def __init__(self, simulation: Simulation) -> None:
        self.world: Simulation = simulation

    async def is_group_member(self, chat_id: int, user_id: int) -> bool:
        account = self.world.accounts[user_id]
        await self.world.request("is member?", user_id, lambda: None)
        if account.inside:
            account.known_membership = account.membership
        return account.inside

    async def active_mute_until(self, chat_id: int, user_id: int) -> datetime | None:
        await self.world.request("is muted?", user_id, lambda: None)
        account = self.world.accounts[user_id]
        if self.world.is_banned(account):
            raise LookupError("banned")
        return account.muted if self.world.is_muted(account) else None

    async def approve_join_request(self, chat_id: int, user_id: int) -> None:
        account = self.world.accounts[user_id]
        seen = account.seen_application  # one that comes in while the request is on its way is too late
        refused = seen is not None and self.world.repository.query_one(
            "SELECT 1 AS found FROM join_request_events WHERE user_id=%s AND requested_at=%s AND decision='rejected'",
            (user_id, seen.isoformat()),
        ) is not None

        def approve() -> None:
            if account.inside:
                account.known_membership = account.membership
                raise RuntimeError("USER_ALREADY_PARTICIPANT")
            if account.applied_at is None:
                raise RuntimeError("HIDE_REQUESTER_MISSING")
            if account.applied_at == seen:  # else the Bot could not know of it
                self.world.expect(
                    account.applied_at in account.passed_links, user_id, "approved without the first stage"
                )
                self.world.expect(not refused, user_id, "refused by the join guard and approved")
            self.world.enter(user_id)
            account.known_membership = account.membership

        await self.world.request("approve", user_id, approve, dangerous=True)

    async def decline_join_request(self, chat_id: int, user_id: int) -> None:
        account = self.world.accounts[user_id]

        def decline() -> None:
            if account.applied_at is None:
                raise RuntimeError("HIDE_REQUESTER_MISSING")
            account.applied_at = None

        await self.world.request("decline", user_id, decline, dangerous=True)

    def _known_as_passed(self, user_id: int) -> bool:
        account = self.world.accounts[user_id]
        return account.inside and account.passed == account.membership and (
            not self.world.repository.is_user_blocked(user_id)
        )

    async def restrict_until_verified(self, chat_id: int, user_id: int) -> None:
        def restrict() -> None:
            self.world.expect(not self._known_as_passed(user_id), user_id, "passed and is muted again")
            _ = self.world.restrict(self.world.accounts[user_id], FOREVER)

        await self.world.request("hold", user_id, restrict, dangerous=True)

    def _may_release(self, user_id: int) -> bool:
        """Judged when the request is sent: what is reported while it is on its way comes too late."""
        account = self.world.accounts[user_id]
        return not account.inside or account.known_membership != account.membership or (
            self.world.repository.onboarding_state(GROUP, user_id)
            in {OnboardingState.PENDING_FIRST_MESSAGE, OnboardingState.OBSERVING}
        )

    async def release_member(self, chat_id: int, user_id: int) -> None:
        account = self.world.accounts[user_id]
        kept_mute = account.kept_mute and self.world.is_muted(account)
        passed = self._may_release(user_id)

        def release() -> None:
            self.world.expect(passed, user_id, "released without having passed")
            self.world.expect(not kept_mute, user_id, "muted by an administrator and is released")
            _ = self.world.restrict(account, None)

        await self.world.request("release", user_id, release, dangerous=True)

    async def restore_mute(self, chat_id: int, user_id: int, until: datetime) -> None:
        passed = self._may_release(user_id)

        def restore() -> None:
            self.world.expect(passed, user_id, "released without having passed")
            _ = self.world.restrict(self.world.accounts[user_id], until)

        await self.world.request("restore mute", user_id, restore, dangerous=True)

    async def ban_member(self, chat_id: int, user_id: int, *, duration_hours: int = 0) -> None:
        def ban() -> None:
            self.world.expect(not self._known_as_passed(user_id), user_id, "passed and is removed")
            until = Clock.current + timedelta(hours=duration_hours) if duration_hours else FOREVER
            self.world.ban(user_id, until)

        await self.world.request("ban", user_id, ban, dangerous=True)

    async def send_join_verification(self, user_chat_id: int, verification_url: str, group_title: str | None) -> None:
        account = self.world.accounts[user_chat_id]
        token = verification_url.rsplit("=", 1)[1]
        record = self.world.repository.query_one(
            "SELECT verification_requested_at AS at FROM member_onboarding WHERE user_id=%s", (user_chat_id,)
        )
        assert record is not None
        applied_at = datetime.fromisoformat(str(record["at"]))
        await self.world.request("send link", user_chat_id, lambda: account.links.update({token: applied_at}))

    def _new_message(self) -> int:
        self.world.messages += 1
        return self.world.messages

    async def send_group_vps_challenge(
        self, chat_id: int, user_id: int, username: str | None, prompt: str, choices: tuple[tuple[str, str], ...],
        ttl_minutes: int, *, display_name: str | None = None, expires_at: str | None = None, preparing: bool = False,
    ) -> int:
        message_id = self._new_message()

        def send() -> None:
            self.world.expect(not self._known_as_passed(user_id), user_id, "passed and is asked again")
            self.world.buttons[message_id] = choices
            self.world.accounts[user_id].card = message_id

        await self.world.request("ask", user_id, send, dangerous=True)
        return message_id

    async def update_group_vps_challenge(
        self, chat_id: int, message_id: int, user_id: int, username: str | None, prompt: str,
        choices: tuple[tuple[str, str], ...], ttl_minutes: int, attempts_left: int, *,
        display_name: str | None = None, expires_at: str | None = None,
    ) -> None:
        await self.world.request(
            "show next question", user_id, lambda: self.world.buttons.update({message_id: choices}), dangerous=True
        )

    async def replace_group_verification_message(
        self, chat_id: int, message_id: int, user_id: int, username: str | None, text: str,
        delete_after_seconds: int | None = None, welcome_channel_url: str | None = None,
    ) -> None:
        await self.world.request("close card", user_id, lambda: _drop(self.world.buttons, message_id))

    async def delete_message(self, chat_id: int, message_id: int) -> None:
        await self.world.request("delete card", 0, lambda: _drop(self.world.buttons, message_id))

    async def send_verification_review(self, chat_id: int, user_id: int, username: str | None, text: str) -> int:
        await self.world.request("ask administrators", user_id, lambda: None)
        return self._new_message()

    async def send_initial_verification_result(self, *_: object) -> None: ...

    async def send_manual_join_welcome(self, chat_id: int, user_id: int) -> None:
        await self.world.request("welcome", user_id, lambda: None)

    async def send_private_join_guard_alert(self, *_: object) -> None:
        # Somebody does something meanwhile, more often than during any other request.
        if not self.world.calm and self.world.depth < 2 and self.world.random.random() < 0.6:
            self.world.depth += 1
            try:
                user_id = next((user for user, account in self.world.accounts.items() if account.links), None)
                if user_id is not None:
                    await self.world.perform(user_id, "use link")
            finally:
                self.world.depth -= 1
        await self.world.request("tell administrators", 0, lambda: None, dangerous=True)


def _drop(buttons: dict[int, tuple[tuple[str, str], ...]], message_id: int) -> None:
    _ = buttons.pop(message_id, None)


class RandomOrderTests(unittest.IsolatedAsyncioTestCase):
    async def test_rules_hold_in_any_order(self) -> None:
        first = int(os.environ.get("VERIFICATION_RANDOM_SEED", "0"))
        runs = int(os.environ.get("VERIFICATION_RANDOM_RUNS", "40"))
        logging.disable(logging.CRITICAL)
        self.addCleanup(logging.disable, logging.NOTSET)
        modules = ("onboarding", "verification_store", "mute_ledger", "join_guard")
        for module in modules:
            replaced = patch(f"misakabot.{module}.datetime", Clock)
            _ = replaced.start()
            self.addCleanup(replaced.stop)
        with tempfile.TemporaryDirectory() as directory:
            for seed in range(first, first + runs):
                Clock.current = START
                simulation = Simulation(seed, directory)
                with self.subTest(seed=seed):
                    try:
                        await simulation.run()
                    except Broken as problem:
                        self.fail("\n".join([f"seed {seed}: {problem}", *simulation.log]))


if __name__ == "__main__":
    _ = unittest.main()
