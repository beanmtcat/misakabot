"""Stores where the entry verification of each member stands.

Every change goes through ``_change``: one transaction per group at a time reads the record and what
is known about the member, lets a transition of ``verification`` decide, and writes the result. The
SQL here only finds records; whether something may happen is never decided by a condition in it.
"""

from __future__ import annotations

import secrets
from abc import ABC
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, fields
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import LiteralString, cast

from . import verification as flow
from .database import DatabaseConnection, database_integer, optional_text, optional_timestamp
from .domain import MAX_GROUP_CHALLENGE_ATTEMPTS, DirectJoinInput, JoinRequestInput, OnboardingState
from .membership_events import MembershipEvents, application_key, in_chats
from .verification import Facts, Lookup, Question, Verification


@dataclass(frozen=True)
class GroupChallengeResolution:
    chat_id: int | None
    user_id: int | None
    message_id: int | None
    accepted: bool
    terminal: bool
    attempts_left: int
    expires_at: str | None = None
    decided_at: str | None = None  # when this challenge was first settled


@dataclass(frozen=True)
class GroupChallengeDecision:
    """A settled challenge whose Telegram action was never confirmed."""

    chat_id: int
    user_id: int
    message_id: int | None
    approved: bool
    token_hash: str | None
    decided_at: str


@dataclass(frozen=True)
class GroupChallengeSnapshot:
    """What the service has to know of a ``Verification`` while it talks to Telegram."""

    state: OnboardingState
    token_hash: str | None
    expires_at: str | None
    attempts: int
    message_id: int | None
    remaining_seconds: int | None
    held_until: str | None = None
    # Without that, an unrestricted member is not one whom an administrator let in.
    was_held: bool = False
    # Whether somebody else was seen changing that restriction. An administrator's own permanent
    # mute looks exactly like it, so the expiry alone cannot tell.
    hold_replaced: bool = False
    prior_mute: str | None = None
    left_hold: str | None = None
    changes: int = 0  # tells an outdated lookup
    blocked_state: str | None = None


@dataclass(frozen=True)
class OwedChallenge:
    chat_id: int
    user_id: int
    username: str | None
    verification_flow: str
    admission: str
    member_since: datetime | None
    updated_at: str

    @property
    def is_approving(self) -> bool:
        return flow.is_approving(self.admission)


@dataclass(frozen=True)
class _Change:
    before: Verification | None
    after: Verification


_NOT_RESOLVED = GroupChallengeResolution(None, None, None, False, False, 0)

_COLUMNS: dict[str, LiteralString] = {
    "chat_id": "chat_id", "user_id": "user_id", "user_chat_id": "user_chat_id", "state": "state",
    "created_at": "created_at", "updated_at": "updated_at", "username": "username", "invite_link": "invite_link",
    "flow": "verification_flow", "token": "verification_token_hash", "expires_at": "verification_expires_at",
    "attempts": "verification_attempts", "answer_index": "verification_answer_index",
    "message_id": "verification_message_id", "remaining_seconds": "verification_remaining_seconds",
    "ban_until": "verification_ban_until", "decided_at": "verification_decided_at",
    "retry_at": "verification_retry_at", "requested_at": "verification_requested_at",
    "session_at": "verification_session_at", "admission": "verification_admission",
    "blocked_state": "verification_blocked_state", "held_until": "verification_held_until",
    "held_at": "verification_held_at", "hold_confirmed": "verification_hold_confirmed",
    "changes": "verification_hold_replaced", "prior_mute": "verification_prior_mute",
    "left_hold": "verification_left_hold", "review_at": "verification_review_at",
    "review_attempts": "verification_review_attempts", "joined_at": "joined_at",
    "first_message_at": "first_message_at",
}
_FIELDS = tuple(field.name for field in fields(Verification))
_SELECT: LiteralString = "SELECT " + ", ".join([_COLUMNS[name] for name in _FIELDS]) + " FROM member_onboarding"

# Members of a group whose last recorded departure was not followed by a join.
GONE_MEMBERS: LiteralString = """
    SELECT d.user_id FROM member_departures d
    WHERE d.chat_id=%s
      AND NOT EXISTS (
          SELECT 1 FROM member_joins j WHERE j.chat_id=d.chat_id AND j.user_id=d.user_id
            AND (j.joined_at>d.left_at OR (j.joined_at=d.left_at AND d.rejoined=1)))
      -- The report of the join can be lost; whoever has passed the second stage since is a member.
      AND NOT EXISTS (
          SELECT 1 FROM member_onboarding o WHERE o.chat_id=d.chat_id AND o.user_id=d.user_id
            AND o.joined_at>d.left_at AND o.state IN ('pending_first_message', 'observing')
            AND o.verification_admission IS NULL)
"""


def _moment(value: object) -> datetime | None:
    text = optional_timestamp(value)
    return None if text is None else datetime.fromisoformat(text)


def _text(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _number(value: object) -> int | None:
    return None if value is None else database_integer(value)


def _from_row(row: tuple[object, ...]) -> Verification:
    stored = dict(zip(_FIELDS, row, strict=True))

    def moment(name: str) -> datetime:
        value = _moment(stored[name])
        assert value is not None, name
        return value

    return Verification(
        chat_id=database_integer(stored["chat_id"]), user_id=database_integer(stored["user_id"]),
        user_chat_id=database_integer(stored["user_chat_id"]), state=OnboardingState(str(stored["state"])),
        created_at=moment("created_at"), updated_at=moment("updated_at"),
        username=optional_text(stored["username"]), invite_link=optional_text(stored["invite_link"]),
        flow=str(stored["flow"]), token=optional_text(stored["token"]), expires_at=_moment(stored["expires_at"]),
        attempts=database_integer(stored["attempts"]), answer_index=_number(stored["answer_index"]),
        message_id=_number(stored["message_id"]), remaining_seconds=_number(stored["remaining_seconds"]),
        ban_until=_moment(stored["ban_until"]), decided_at=_moment(stored["decided_at"]),
        retry_at=_moment(stored["retry_at"]), requested_at=_moment(stored["requested_at"]),
        session_at=_moment(stored["session_at"]), admission=optional_text(stored["admission"]),
        blocked_state=optional_text(stored["blocked_state"]), held_until=_moment(stored["held_until"]),
        held_at=_moment(stored["held_at"]), hold_confirmed=bool(stored["hold_confirmed"]),
        changes=database_integer(stored["changes"]), prior_mute=optional_text(stored["prior_mute"]),
        left_hold=_moment(stored["left_hold"]), review_at=_moment(stored["review_at"]),
        review_attempts=database_integer(stored["review_attempts"]), joined_at=_moment(stored["joined_at"]),
        first_message_at=_moment(stored["first_message_at"]),
    )


def _to_column(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, bool):
        return int(value)
    return value.value if isinstance(value, OnboardingState) else value


class VerificationStore(MembershipEvents, ABC):
    # --- the one way in and out -------------------------------------------------------------------

    def _load(self, connection: DatabaseConnection, chat_id: int, user_id: int) -> Verification | None:
        row = connection.execute(
            _SELECT + " WHERE chat_id=%s AND user_id=%s", (chat_id, user_id)
        ).fetchone()
        return None if row is None else _from_row(row)

    def _facts(self, connection: DatabaseConnection, chat_id: int, user_id: int) -> Facts:
        member = (chat_id, user_id)
        row = connection.execute(
            """
            SELECT (SELECT max(requested_at) FROM join_request_events WHERE chat_id=%s AND user_id=%s),
                   (SELECT joined_at FROM member_joins WHERE chat_id=%s AND user_id=%s),
                   (SELECT left_at FROM member_departures WHERE chat_id=%s AND user_id=%s),
                   (SELECT rejoined FROM member_departures WHERE chat_id=%s AND user_id=%s),
                   (SELECT 1 FROM blocked_indicators WHERE indicator_type='telegram_user_id' AND indicator_value=%s),
                   (SELECT reported FROM member_joins WHERE chat_id=%s AND user_id=%s),
                   (SELECT decision FROM join_request_events WHERE chat_id=%s AND user_id=%s
                    ORDER BY requested_at DESC LIMIT 1)
            """,
            (*member, *member, *member, *member, str(user_id), *member, *member),
        ).fetchone()
        assert row is not None
        return Facts(
            _moment(row[0]), _moment(row[1]), _moment(row[2]), bool(row[3]), row[4] is not None,
            None if row[5] is None else bool(row[5]), row[6] == "rejected",
        )

    def _save(self, connection: DatabaseConnection, before: Verification | None, after: Verification) -> None:
        names = [name for name in _FIELDS if before is None or getattr(before, name) != getattr(after, name)]
        values = [_to_column(cast(object, getattr(after, name))) for name in names]
        if before is None:
            marks: list[LiteralString] = ["%s"] * len(names)
            _ = connection.execute(
                "INSERT INTO member_onboarding(" + ", ".join([_COLUMNS[name] for name in names])
                + ") VALUES (" + ", ".join(marks) + ")", values,
            )
        elif names:
            _ = connection.execute(
                "UPDATE member_onboarding SET " + ", ".join([_COLUMNS[name] + "=%s" for name in names])
                + " WHERE chat_id=%s AND user_id=%s", [*values, after.chat_id, after.user_id],
            )

    def _change_or_begin(
        self, chat_id: int, user_id: int, transition: Callable[[Verification | None, Facts], Verification | None],
        *, also: Callable[[DatabaseConnection, _Change], None] | None = None,
        only_if: Callable[[DatabaseConnection], bool] | None = None,
    ) -> _Change | None:
        """Run one transition on what is stored right now. ``also`` belongs to the same transaction."""
        with self.write_transaction(chat_id) as connection:
            if only_if is not None and not only_if(connection):
                return None
            before = self._load(connection, chat_id, user_id)
            after = transition(before, self._facts(connection, chat_id, user_id))
            if after is None:
                return None
            self._save(connection, before, after)
            change = _Change(before, after)
            if also is not None:
                also(connection, change)
            return change

    def _change(
        self, chat_id: int, user_id: int, transition: Callable[[Verification, Facts], Verification | None],
        *, also: Callable[[DatabaseConnection, _Change], None] | None = None,
    ) -> _Change | None:
        return self._change_or_begin(
            chat_id, user_id, lambda record, facts: None if record is None else transition(record, facts), also=also,
        )

    def _change_by_token(
        self, token: str, transition: Callable[[Verification, Facts], Verification | None],
        *, user_id: int | None = None, chat_id: int | None = None,
        also: Callable[[DatabaseConnection, _Change], None] | None = None,
    ) -> _Change | None:
        for record in self._with_token(token, user_id=user_id, chat_id=chat_id):
            change = self._change(record.chat_id, record.user_id, transition, also=also)
            if change is not None:
                return change
        return None

    def verification(self, chat_id: int, user_id: int) -> Verification | None:
        with closing(self._connect()) as connection:
            return self._load(connection, chat_id, user_id)

    def _with_facts(self, chat_id: int, user_id: int) -> tuple[Verification | None, Facts]:
        with closing(self._connect()) as connection:
            return self._load(connection, chat_id, user_id), self._facts(connection, chat_id, user_id)

    def _find(self, condition: LiteralString, parameters: tuple[object, ...]) -> list[Verification]:
        with closing(self._connect()) as connection:
            return [_from_row(row) for row in connection.execute(_SELECT + " WHERE " + condition, parameters)]

    def _with_token(
        self, token: str, *, user_id: int | None = None, chat_id: int | None = None
    ) -> list[Verification]:
        return self._find(
            "verification_token_hash=%s AND user_id=COALESCE(%s, user_id) AND chat_id=COALESCE(%s, chat_id)",
            (token, user_id, chat_id),
        )

    # --- reading ----------------------------------------------------------------------------------

    def onboarding_state(self, chat_id: int, user_id: int) -> OnboardingState | None:
        record = self.verification(chat_id, user_id)
        return None if record is None else record.state

    def onboarding_username(self, chat_id: int, user_id: int) -> str | None:
        """Return the most recently observed public username for a member, if any."""
        record = self.verification(chat_id, user_id)
        return None if record is None else record.username or None

    def group_challenge_snapshot(self, chat_id: int, user_id: int) -> GroupChallengeSnapshot | None:
        record = self.verification(chat_id, user_id)
        if record is None:
            return None
        return GroupChallengeSnapshot(
            record.state, record.token, _text(record.expires_at), record.attempts, record.message_id,
            record.remaining_seconds, _text(record.held_until), record.was_held, record.changes > 0,
            record.prior_mute, _text(record.left_hold), record.changes, record.blocked_state,
        )

    def verification_in_progress(self, chat_id: int, user_id: int) -> bool:
        """Whether entry verification still decides about the restriction of this member."""
        record = self.verification(chat_id, user_id)
        return record is not None and record.undecided

    def join_request_superseded(self, request: JoinRequestInput) -> bool:
        """Whether this request is older than what is already known about the member."""
        return flow.is_superseded(*self._with_facts(request.chat_id, request.user_id), request.requested_at)

    def returned_after(self, request: JoinRequestInput) -> datetime | None:
        """The reported join that this late application shows to be a new membership, if it is one."""
        return flow.returned_after(*self._with_facts(request.chat_id, request.user_id), request.requested_at)

    def application_is_current(self, chat_id: int, user_id: int) -> bool:
        """Whether nothing newer is known than the application that this member's first stage is about."""
        record, facts = self._with_facts(chat_id, user_id)
        return record is not None and flow.application_is_current(record, facts)

    def membership_is_over(self, chat_id: int, user_id: int) -> bool:
        record, facts = self._with_facts(chat_id, user_id)
        return record is not None and flow.membership_is_over(record, facts)

    def departure_blocks_join(self, chat_id: int, user_id: int, now: str) -> bool:
        return flow.departure_blocks_join(self.verification(chat_id, user_id), datetime.fromisoformat(now))

    def owed_admission(self, chat_id: int, user_id: int) -> str | None:
        """The admission of this member whose second-stage question was never started, if any."""
        record = self.verification(chat_id, user_id)
        return None if record is None else record.admission

    def challenge_owed(self, chat_id: int, user_id: int) -> bool:
        """Whether the member was admitted but the second-stage question was never started."""
        return self.owed_admission(chat_id, user_id) is not None

    # --- first stage ------------------------------------------------------------------------------

    def create_pending_verification(
        self, request: JoinRequestInput, token_hash: str, expires_at: str,
        verification_flow: str = flow.APPLICATION, *, restart_existing: bool = False, revision: int | None = None,
    ) -> bool:
        """Create or refresh a first-stage verification without regressing a member.

        With ``revision`` only whoever still owns the decision about this application (see
        ``application_revision``) may install its link.
        """
        def is_ours(connection: DatabaseConnection) -> bool:
            return revision is None or connection.execute(
                "SELECT 1 FROM join_request_events WHERE chat_id=%s AND user_id=%s AND requested_at=%s AND revision=%s",
                (*application_key(request), revision),
            ).fetchone() is not None

        return self._change_or_begin(
            request.chat_id, request.user_id,
            lambda record, facts: flow.apply(
                record, facts, request, token_hash, datetime.fromisoformat(expires_at), verification_flow,
                restart=restart_existing,
            ),
            only_if=is_ours,
        ) is not None

    def refuse_join_request(self, request: JoinRequestInput, reason: str, now: str) -> int | None:
        """Store that the join guard refuses this application, and end its first stage in the same step.

        So the link of an earlier attempt stops working before anybody is told. None, changing
        nothing, if the application has been settled meanwhile: then the refusal comes too late.
        """
        chat_id, user_id = request.chat_id, request.user_id
        with self.write_transaction(chat_id) as connection:
            record = self._load(connection, chat_id, user_id)
            facts = self._facts(connection, chat_id, user_id)
            if flow.is_superseded(record, facts, request.requested_at):
                return None
            closed = None if record is None else flow.refuse_application(
                record, facts, request.requested_at, datetime.fromisoformat(now)
            )
            if closed is not None:
                self._save(connection, record, closed)
            return self._store_decision(connection, *application_key(request), "rejected", reason, now)

    def close_refused_application(self, request: JoinRequestInput, now: str) -> bool:
        """End the first stage of exactly this application: an earlier attempt may have sent a link."""
        return self._change(request.chat_id, request.user_id, lambda record, facts: flow.refuse_application(
            record, facts, request.requested_at, datetime.fromisoformat(now)
        )) is not None

    def consume_verification(self, token_hash: str, telegram_user_id: int, now: str) -> tuple[int, int, str] | None:
        """Atomically consume a one-time button token and return its verified join flow."""
        change = self._change_by_token(token_hash, lambda record, facts: flow.pass_first_stage(
            record, facts, token_hash, datetime.fromisoformat(now)
        ), user_id=telegram_user_id)
        return None if change is None else (change.after.chat_id, change.after.user_id, change.after.flow)

    def _open_link(self, token_hash: str, user_id: int) -> Verification | None:
        for found in self._with_token(token_hash, user_id=user_id):
            record, facts = self._with_facts(found.chat_id, found.user_id)
            if record is not None and record.flow == flow.APPLICATION and flow.link_is_open(record, facts, token_hash):
                return record
        return None

    def has_current_initial_verification(self, token_hash: str, telegram_user_id: int, now: str) -> bool:
        """Check a first-stage session without consuming its one-time token."""
        record = self._open_link(token_hash, telegram_user_id)
        return record is not None and record.expires_at is not None and (
            record.expires_at > datetime.fromisoformat(now)
        )

    def pending_initial_verification(self, token_hash: str, telegram_user_id: int) -> tuple[int, int] | None:
        """Find a still-pending first-stage request owned by the Telegram account.

        Not one from before the member applied again or left: nothing may be decided about it any more.
        """
        record = self._open_link(token_hash, telegram_user_id)
        return None if record is None else (record.chat_id, record.user_id)

    def mark_initial_verification_failed(self, chat_id: int, user_id: int, token_hash: str, now: str) -> bool:
        """Close exactly this first-stage request after Telegram has rejected it."""
        return self._change(chat_id, user_id, lambda record, _: flow.fail_application(
            record, token_hash, datetime.fromisoformat(now)
        )) is not None

    def reset_verification_after_approval_failure(
        self, chat_id: int, user_id: int, token_hash: str, expires_at: str, now: str
    ) -> bool:
        """Restore the one-time token only when Telegram could not approve the request.

        False if the member was seen joining meanwhile, so that the second stage has taken over,
        or if a newer application has: its own token and admission stay.
        """
        return self._change(chat_id, user_id, lambda record, _: flow.take_back_approval(
            record, token_hash, datetime.fromisoformat(expires_at), datetime.fromisoformat(now)
        )) is not None

    def retire_superseded_application(self, chat_id: int, user_id: int, token_hash: str | None, now: str) -> bool:
        """Close a first stage that a newer application or a departure has settled, without telling Telegram."""
        return self._change(chat_id, user_id, lambda record, facts: flow.retire_application(
            record, facts, token_hash, datetime.fromisoformat(now)
        )) is not None

    def delete_expired_application(self, chat_id: int, user_id: int, token_hash: str | None) -> bool:
        """Remove a claimed application after its decline, unless a newer one has replaced it."""
        with self.write_transaction(chat_id) as connection:
            record = self._load(connection, chat_id, user_id)
            if record is None or record.state is not OnboardingState.DECLINED or (
                (record.token or "") != (token_hash or "")
            ):
                return False
            _ = connection.execute(
                "DELETE FROM member_onboarding WHERE chat_id=%s AND user_id=%s", (chat_id, user_id)
            )
            return True

    # --- deadlines of both stages -----------------------------------------------------------------

    def expired_pending_verifications(
        self, now: str, delivery_deadline: str, chat_ids: frozenset[int] | None = None
    ) -> list[tuple[int, int, str, OnboardingState, str | None]]:
        """List unverified members whose deadline passed; callers perform Telegram actions.

        The last value, the token hash, identifies the application or challenge that expired.
        With ``chat_ids`` only those groups are listed, so an empty set lists nothing.
        """
        if chat_ids is not None and not chat_ids:
            return []
        condition, chats = in_chats(chat_ids)
        return [
            (record.chat_id, record.user_id, record.flow, record.state, record.token)
            for record in self._find(
                "state IN (%s, %s) AND verification_expires_at <= %s" + condition,
                (
                    OnboardingState.VERIFICATION_PENDING.value,
                    OnboardingState.SECONDARY_VERIFICATION_PENDING.value, now, *chats,
                ),
            )
            if flow.has_expired(record, datetime.fromisoformat(now), datetime.fromisoformat(delivery_deadline))
        ]

    def claim_expired_verification(
        self, chat_id: int, user_id: int, state: OnboardingState, now: str, delivery_deadline: str,
        token_hash: str | None = None,
    ) -> bool:
        """Atomically reserve an expired verification before a Telegram-side action.

        So the administrator's action and the timeout are mutually exclusive.
        """
        return self._change(chat_id, user_id, lambda record, facts: flow.time_out(
            record, facts, state, token_hash, datetime.fromisoformat(now), datetime.fromisoformat(delivery_deadline)
        )) is not None

    def reopen_expired_verification(
        self, chat_id: int, user_id: int, state: OnboardingState, now: str, token_hash: str | None = None
    ) -> None:
        """Restore the timeout claimed at ``now`` when Telegram could not complete its action."""
        _ = self._change(chat_id, user_id, lambda record, _: flow.undo_time_out(
            record, state, token_hash, datetime.fromisoformat(now)
        ))

    def reopen_abandoned_expiries(self, before: str, chat_ids: frozenset[int] | None = None) -> int:
        """Put first-stage timeouts back whose decline was cut off; the worker checks everything again."""
        if chat_ids is not None and not chat_ids:
            return 0
        condition, chats = in_chats(chat_ids)
        return sum(
            self._change(record.chat_id, record.user_id, lambda current, _: flow.resume_time_out(
                current, datetime.fromisoformat(before)
            )) is not None
            for record in self._find(
                "state=%s AND verification_token_hash IS NOT NULL AND updated_at<=%s" + condition,
                (OnboardingState.DECLINED.value, before, *chats),
            )
        )

    def finalize_expired_verification(self, chat_id: int, user_id: int, now: str) -> bool:
        """Clear sensitive verification fields after its Telegram-side timeout completed."""
        return self._change(
            chat_id, user_id, lambda record, _: flow.finish_time_out(record, datetime.fromisoformat(now))
        ) is not None

    # --- membership -------------------------------------------------------------------------------

    @staticmethod
    def _new_admission() -> str:
        return flow.joined_admission(secrets.token_hex(8))

    def mark_join_request_manually_approved(
        self, chat_id: int, user_id: int, now: str, *,
        token_hash: str | None = None, last_left_at: datetime | None = None,
        last_applied_at: datetime | None = None,
    ) -> str | None:
        """Close the first stage because the member is in the group; returns the admission it began.

        Telegram sends no "approved by another admin" update. The join was reported at ``now``; with
        ``token_hash`` the membership was looked up instead, and the last application and departure
        known before that must still be the last ones.
        """
        lookup = None if token_hash is None else Lookup(token_hash, last_applied_at, last_left_at)
        change = self._change(chat_id, user_id, lambda record, facts: flow.let_in(
            record, facts, datetime.fromisoformat(now), self._new_admission(), lookup
        ))
        return None if change is None else change.after.admission

    def record_reported_join(self, joined: DirectJoinInput) -> str | None:
        """Remember a join. If it shows that a verified member had left, their question is owed again.

        Both at once: afterwards this report could not be told from a repeated one.
        """
        joined_at = joined.joined_at.astimezone(timezone.utc)
        with self.write_transaction(joined.chat_id) as connection:
            before = self._load(connection, joined.chat_id, joined.user_id)
            after = flow.join_again(
                before, self._facts(connection, joined.chat_id, joined.user_id), joined_at,
                datetime.now(timezone.utc), self._new_admission(),
            )
            self._store_join(connection, joined.chat_id, joined.user_id, joined_at, reported=True)
            if after is None:
                return None
            self._save(connection, before, after)
            return after.admission

    def begin_rejoined_membership(self, evidence: JoinRequestInput | DirectJoinInput) -> str | None:
        """Begin a new membership of a verified member whose departure was never reported.

        The evidence is a later application, if a lookup made after it came in found the member
        inside, or the report of the join after it. Returns the admission whose question is owed.
        """
        joined = isinstance(evidence, DirectJoinInput)
        since = evidence.joined_at if isinstance(evidence, DirectJoinInput) else evidence.requested_at
        change = self._change(evidence.chat_id, evidence.user_id, lambda record, facts: flow.rejoin(
            record, facts, since.astimezone(timezone.utc), datetime.now(timezone.utc), self._new_admission(),
            looked_up=not joined,
        ))
        return None if change is None else change.after.admission

    def mark_member_departed(self, chat_id: int, user_id: int, now: str, *, kicked: bool = False) -> bool:
        """Retire completed verification state after a member left at ``now`` or was removed.

        Banned users are deliberately untouched so leaving cannot clear a moderation ban.
        """
        return self._change(chat_id, user_id, lambda record, facts: flow.leave(
            record, facts, datetime.fromisoformat(now), self._new_admission(), kicked=kicked
        )) is not None

    def claim_verification_departure(
        self, chat_id: int, user_id: int, now: str, *, retry_before: str | None = None,
        kicked: bool = False, departed_at: str | None = None,
    ) -> bool:
        """Own departure handling before external actions; preserve attempts and budget.

        A pending departure is a durable retry job; updated_at is its lease timestamp.
        Kicks only retire a still-pending card, never take over another ban action.
        """
        claimed_at = datetime.fromisoformat(now)

        def transition(record: Verification, facts: Facts) -> Verification | None:
            if retry_before is not None:
                return flow.retry_leaving(record, facts, datetime.fromisoformat(retry_before), claimed_at)
            return flow.leave_unanswered(
                record, facts, datetime.fromisoformat(departed_at or now), claimed_at, self._new_admission(),
                kicked=kicked,
            )

        def retire_cards(connection: DatabaseConnection, change: _Change) -> None:
            # Include the active card and any abandoned rotations/placeholders,
            # scoped to this member rather than guessing from a group's queue.
            due_at = (claimed_at + timedelta(seconds=60)).isoformat()
            if change.after.message_id is not None:
                self._guard_card(connection, change.after, change.after.message_id, due_at)
            _ = connection.execute(
                "UPDATE scheduled_message_deletions SET due_at=%s WHERE chat_id=%s AND verification_user_id=%s",
                (due_at, chat_id, user_id),
            )

        return self._change(chat_id, user_id, transition, also=retire_cards) is not None

    def pending_verification_departures(
        self, retry_before: str, chat_ids: frozenset[int] | None = None
    ) -> list[tuple[int, int]]:
        if chat_ids is not None and not chat_ids:
            return []
        condition, chats = in_chats(chat_ids)
        return [(record.chat_id, record.user_id) for record in self._find(
            "state=%s AND updated_at<=%s" + condition + " ORDER BY updated_at LIMIT 100",
            (OnboardingState.VERIFICATION_DEPARTURE_PENDING.value, retry_before, *chats),
        )]

    def finish_verification_departure(
        self, chat_id: int, user_id: int, claimed_at: str, now: str, ban_until: str | None,
    ) -> bool:
        return self._change(chat_id, user_id, lambda record, _: flow.finish_leaving(
            record, datetime.fromisoformat(claimed_at), _moment(ban_until), datetime.fromisoformat(now)
        )) is not None

    def unblock_user(self, user_id: int, chat_id: int | None = None) -> bool:
        """Remove local ban and join-guard cooldown blocks after Telegram has unbanned the account."""
        block: LiteralString = (
            "DELETE FROM blocked_indicators WHERE indicator_type='telegram_user_id' AND indicator_value=%s"
        )
        if chat_id is None:
            return self.execute_write(block, (str(user_id),)) == 1
        # All or nothing: whatever stayed behind would still keep the member out.
        with self.write_transaction(chat_id) as connection:
            removed = connection.execute(block, (str(user_id),)).rowcount == 1
            record = self._load(connection, chat_id, user_id)
            lifted = None if record is None else flow.lift_ban(record)
            if lifted is not None:
                self._save(connection, record, lifted)
            cooldown = self._clear_join_cooldown(connection, chat_id, user_id)
            _ = connection.execute(
                """
                UPDATE moderation_events SET ban_carried_out=0, decision_version=decision_version+1
                WHERE chat_id=%s AND user_id=%s
                """,
                (chat_id, user_id),
            )
            return removed or lifted is not None or cooldown

    # --- owed questions ---------------------------------------------------------------------------

    def owed_challenges(self, before: str, chat_ids: frozenset[int]) -> list[OwedChallenge]:
        """Admissions cut off before the second stage began, for example by a restart."""
        if not chat_ids:
            return []
        condition, chats = in_chats(chat_ids)
        owed: list[OwedChallenge] = []
        for record in self._find(
            "verification_admission IS NOT NULL AND updated_at <= %s" + condition + " ORDER BY updated_at LIMIT 50",
            (before, *chats),
        ):
            assert record.admission is not None
            starts = [
                start for start in (record.session_at, self.member_joined_at(record.chat_id, record.user_id))
                if start is not None
            ]
            owed.append(OwedChallenge(
                record.chat_id, record.user_id, record.username, record.flow, record.admission,
                max(starts, default=None), record.updated_at.isoformat(),
            ))
        return owed

    def claim_owed_challenge(self, owed: OwedChallenge, now: str) -> bool:
        """Take on one attempt; the next one waits as long as before this one."""
        return self._change(owed.chat_id, owed.user_id, lambda record, _: flow.claim(
            record, owed.admission, datetime.fromisoformat(owed.updated_at), datetime.fromisoformat(now)
        )) is not None

    def drop_admission(self, chat_id: int, user_id: int, admission: str) -> bool:
        """End exactly this admission without a second stage."""
        return self._change(chat_id, user_id, lambda record, _: flow.drop_admission(record, admission)) is not None

    def drop_owed_challenge(self, owed: OwedChallenge) -> bool:
        """End an admission whose member is not in the group, so that they can apply again."""
        return self.drop_admission(owed.chat_id, owed.user_id, owed.admission)

    # --- second stage -----------------------------------------------------------------------------

    def create_group_challenge(
        self, *, chat_id: int, user_id: int, username: str | None, token_hash: str, answer_index: int,
        expires_at: str, now: str, verification_flow: str, only_if_undelivered: bool = False,
        retry_before: str | None = None, joined_at: datetime | None = None, admission: str | None = None,
        reported_join: bool = False,
    ) -> bool:
        """Persist a one-time post-join challenge; correct option is never exposed in callback data.

        ``joined_at`` is when the membership it is about began, by default just now.
        """
        asked_at = datetime.fromisoformat(now)
        question = Question(token_hash, answer_index)
        if only_if_undelivered:
            return retry_before is not None and self._change(chat_id, user_id, lambda record, _: flow.ask_again(
                record, question, datetime.fromisoformat(retry_before), asked_at
            )) is not None
        # Telegram sends whole seconds, so leaving right after our own clock's time must not look earlier.
        session_at = (joined_at or flow.whole_second(asked_at)).astimezone(timezone.utc)
        return self._change_or_begin(chat_id, user_id, lambda record, facts: flow.ask(
            record, facts, (chat_id, user_id), username, verification_flow, question,
            datetime.fromisoformat(expires_at), session_at, asked_at,
            admission=admission, reported_join=reported_join,
        )) is not None

    def pending_direct_join_verifications(self) -> list[tuple[int, int, str | None]]:
        """Return legacy click-to-pass direct joins so startup can replace their challenge."""
        return [(record.chat_id, record.user_id, record.username) for record in self._find(
            "verification_flow=%s AND state=%s", ("direct_join", OnboardingState.VERIFICATION_PENDING.value)
        )]

    def undelivered_group_challenges(
        self, retry_before: str, delivery_deadline: str
    ) -> list[tuple[int, int, str | None, str]]:
        """Return second-stage challenges whose delivery attempt was abandoned.

        The cutoff prevents recovery from racing an in-flight Telegram send. Rows whose original
        deadline is at or before ``delivery_deadline`` are left to the expiry worker instead of
        being retried forever.
        """
        return [(record.chat_id, record.user_id, record.username, record.flow) for record in self._find(
            "state=%s AND verification_message_id IS NULL AND updated_at <= %s AND verification_expires_at > %s",
            (OnboardingState.SECONDARY_VERIFICATION_PENDING.value, retry_before, delivery_deadline),
        )]

    def challenge_owner(self, token_hash: str) -> tuple[int, int] | None:
        """Group and member of a second-stage challenge that is open or waits to be carried out."""
        for record in self._with_token(token_hash):
            if record.state is not OnboardingState.VERIFICATION_PENDING:
                return record.chat_id, record.user_id
        return None

    def _guard_card(
        self, connection: DatabaseConnection, record: Verification, message_id: int, due_at: str
    ) -> None:
        """Have this card removed later if nothing else takes care of it."""
        _ = connection.execute(
            """INSERT INTO scheduled_message_deletions(chat_id, message_id, due_at, verification_user_id)
            VALUES (%s, %s, %s, %s) ON CONFLICT(chat_id, message_id)
            DO UPDATE SET due_at=excluded.due_at, verification_user_id=excluded.verification_user_id""",
            (record.chat_id, message_id, due_at, record.user_id),
        )

    def set_group_challenge_message_id(
        self, chat_id: int, user_id: int, message_id: int, now: str, expires_at: str,
        token_hash: str | None = None,
    ) -> bool:
        """Store the delivered message and start the answer timer from delivery time."""
        return self._change(
            chat_id, user_id, lambda record, _: flow.deliver(
                record, token_hash, message_id, datetime.fromisoformat(expires_at), datetime.fromisoformat(now)
            ),
            also=lambda connection, _: _ignore(connection.execute(
                "DELETE FROM scheduled_message_deletions WHERE chat_id=%s AND message_id=%s", (chat_id, message_id)
            )),
        ) is not None

    def retry_failed_group_challenge_edit(
        self, chat_id: int, user_id: int, token_hash: str, message_id: int, now: str
    ) -> bool:
        """Retire an undeliverable rotation without resetting attempts or banning its user.

        The old card cleanup and the recovery state are one transaction. A stale
        failure must never overwrite an administrator's completed decision.
        """
        failed_at = datetime.fromisoformat(now)
        return self._change(
            chat_id, user_id, lambda record, _: flow.lose_delivery(record, token_hash, message_id, failed_at),
            also=lambda connection, change: self._guard_card(
                connection, change.after, message_id, (failed_at + timedelta(seconds=60)).isoformat()
            ),
        ) is not None

    def resolve_group_challenge(
        self, token_hash: str, telegram_user_id: int, selected_index: int, now: str,
        max_attempts: int = MAX_GROUP_CHALLENGE_ATTEMPTS, next_token_hash: str | None = None,
        next_answer_index: int | None = None,
    ) -> GroupChallengeResolution:
        """Atomically resolve a bound multiple-choice challenge and count wrong answers."""
        answered_at = datetime.fromisoformat(now)
        following = None if next_token_hash is None else Question(next_token_hash, next_answer_index or 0)

        def guard_old_card(connection: DatabaseConnection, change: _Change) -> None:
            # Protect the old card if a crash interrupts its edit/registration.
            old = change.before.message_id if change.before else None
            if old is not None and next_token_hash is not None and change.after.token == next_token_hash:
                self._guard_card(connection, change.after, old, (answered_at + timedelta(minutes=30)).isoformat())

        change = self._change_by_token(token_hash, lambda record, _: flow.answer(
            record, token_hash, selected_index, max_attempts, following, answered_at
        ), user_id=telegram_user_id, also=guard_old_card)
        if change is None or change.before is None:
            return _NOT_RESOLVED
        before, after = change.before, change.after
        accepted = after.state is OnboardingState.PENDING_FIRST_MESSAGE
        return GroupChallengeResolution(
            after.chat_id, after.user_id, before.message_id, accepted, after.state is OnboardingState.DECLINED,
            max_attempts - after.attempts, None if accepted else _text(before.expires_at),
            _text(after.decided_at) if accepted else None,
        )

    def resolve_group_challenge_by_admin(
        self, token_hash: str, now: str, approved: bool, chat_id: int | None = None,
        callback_message_id: int | None = None,
    ) -> GroupChallengeResolution:
        """Let a group administrator settle one active post-join challenge."""
        change = self._change_by_token(token_hash, lambda record, _: flow.decide(
            record, token_hash, approved=approved, message_id=callback_message_id, now=datetime.fromisoformat(now)
        ), chat_id=chat_id)
        if change is None:
            return _NOT_RESOLVED
        record = change.after
        return GroupChallengeResolution(
            record.chat_id, record.user_id, record.message_id, approved, not approved,
            MAX_GROUP_CHALLENGE_ATTEMPTS - record.attempts, decided_at=_text(record.decided_at),
        )

    def reject_blocked_challenge(self, token_hash: str, user_id: int, now: str) -> GroupChallengeDecision | None:
        """Turn the open or passed challenge of an account that is blocked by now into a rejection."""
        _ = self._change_by_token(token_hash, lambda record, facts: flow.reject_blocked(
            record, facts, token_hash, datetime.fromisoformat(now)
        ), user_id=user_id)
        return self.unfinished_rejection(token_hash=token_hash, user_id=user_id)

    def resume_unblocked_challenge(
        self, chat_id: int, user_id: int, token_hash: str | None, now: str, answer_until: str
    ) -> bool:
        """Undo such a rejection because the account was unblocked before its removal was sent."""
        return self._change(chat_id, user_id, lambda record, facts: flow.resume_unblocked(
            record, facts, token_hash, datetime.fromisoformat(answer_until), datetime.fromisoformat(now)
        )) is not None

    # --- decisions that Telegram still has to carry out -------------------------------------------

    def passed_group_challenge(
        self, token_hash: str, user_id: int | None = None, chat_id: int | None = None
    ) -> GroupChallengeResolution:
        """A challenge already passed whose member is still waiting to be released."""
        for record in self._with_token(token_hash, user_id=user_id, chat_id=chat_id):
            if record.phase is flow.Phase.PASSED:
                return GroupChallengeResolution(
                    record.chat_id, record.user_id, record.message_id, True, False, 0,
                    decided_at=_text(record.decided_at or record.updated_at),
                )
        return _NOT_RESOLVED

    @staticmethod
    def _decision(record: Verification) -> GroupChallengeDecision:
        return GroupChallengeDecision(
            record.chat_id, record.user_id, record.message_id, record.state is not OnboardingState.DECLINED,
            record.token, (record.decided_at or record.updated_at).isoformat(),
        )

    def unfinished_rejection(
        self, *, token_hash: str | None = None, chat_id: int | None = None, user_id: int | None = None
    ) -> GroupChallengeDecision | None:
        """A stored rejection whose member was not yet confirmed as removed."""
        for record in self._find(
            """state=%s AND verification_decided_at IS NOT NULL
               AND COALESCE(verification_token_hash, '')=COALESCE(%s, verification_token_hash, '')
               AND chat_id=COALESCE(%s, chat_id) AND user_id=COALESCE(%s, user_id)""",
            (OnboardingState.DECLINED.value, token_hash, chat_id, user_id),
        ):
            return self._decision(record)
        return None

    def unfinished_group_decisions(
        self, before: str, now: str, chat_ids: frozenset[int]
    ) -> list[GroupChallengeDecision]:
        """Settled challenges whose member was never confirmed as released or removed.

        A settled row keeps its token (or decision time) until Telegram confirmed the action, so
        whatever still has one after ``before`` was interrupted, for example by a restart.
        Only served groups count towards the batch, and rows that failed wait for their next turn.
        """
        if not chat_ids:
            return []
        condition, chats = in_chats(chat_ids)
        return [self._decision(record) for record in self._find(
            """updated_at <= %s
               AND ((state IN (%s, %s) AND verification_token_hash IS NOT NULL)
                    OR (state=%s AND verification_decided_at IS NOT NULL))
               AND (verification_retry_at IS NULL OR verification_retry_at <= %s)
            """ + condition + " ORDER BY COALESCE(verification_retry_at, updated_at) LIMIT 100",
            (
                before, OnboardingState.PENDING_FIRST_MESSAGE.value, OnboardingState.OBSERVING.value,
                OnboardingState.DECLINED.value, now, *chats,
            ),
        )]

    def defer_group_decision(self, decision: GroupChallengeDecision, now: str, retry_at: str | None) -> None:
        """Send an unfinished decision to the back of the queue, or let it rest until ``retry_at``."""
        _ = self._change(decision.chat_id, decision.user_id, lambda record, _: flow.defer(
            record, decision.token_hash, _moment(retry_at), datetime.fromisoformat(now)
        ))

    def finalize_group_challenge(
        self, chat_id: int, user_id: int, now: str, token_hash: str | None = None, *, review_at: str | None = None,
        passed: bool = False,
    ) -> bool:
        """Clear replay material only after Telegram completed the member action.

        False if it was already done, or the decision is no longer the current one: then its
        message belongs to whoever did that.
        """
        return self._change(chat_id, user_id, lambda record, facts: flow.settle(
            record, facts, token_hash, _moment(review_at), datetime.fromisoformat(now), passed=passed
        )) is not None

    def mark_first_message(self, chat_id: int, user_id: int, timestamp: str) -> bool:
        """Returns true only for a member's first message after automatic verification."""
        spoken = partial(flow.speak, now=datetime.fromisoformat(timestamp))
        # Asked for every message, so a group only waits for its turn when there is something to do.
        record = self.verification(chat_id, user_id)
        if record is None or spoken(record) is None:
            return False
        return self._change(chat_id, user_id, lambda current, _: spoken(current)) is not None

    # --- the restriction, and asking an administrator about it --------------------------------------

    def record_verification_hold(
        self, chat_id: int, user_id: int, token_hash: str, held_until: str | None, held_at: str | None = None,
        *, prior_mute: str | None = None, changes: int | None = None,
    ) -> bool:
        """Remember the end of the restriction this challenge is about to set, to recognise it later."""
        return self._change(chat_id, user_id, lambda record, _: flow.hold(
            record, token_hash, _moment(held_until), _moment(held_at), prior_mute, changes
        )) is not None

    def forget_refused_hold(self, chat_id: int, user_id: int, token_hash: str) -> None:
        _ = self._change(chat_id, user_id, lambda record, _: flow.forget_hold(record, token_hash))

    def forget_banned_hold(self, chat_id: int, user_id: int, token_hash: str) -> None:
        """It was in force until the Bot banned the member."""
        _ = self._change(chat_id, user_id, lambda record, _: flow.end_hold(record, token_hash))

    def confirm_verification_hold(self, chat_id: int, user_id: int, token_hash: str) -> None:
        """Telegram accepted the restriction recorded last."""
        _ = self._change(chat_id, user_id, lambda record, _: flow.confirm_hold(record, token_hash))

    def remember_left_hold(self, chat_id: int, user_id: int) -> None:
        _ = self._change(chat_id, user_id, lambda record, _: flow.keep_left_hold(record))

    def forget_left_hold(self, chat_id: int, user_id: int) -> None:
        """It was lifted after all: the member left while that request was on its way."""
        _ = self._change(chat_id, user_id, lambda record, _: flow.forget_left_hold(record))

    def mark_verification_hold_replaced(self, chat_id: int, user_id: int, changed_at: datetime) -> bool:
        """Somebody other than the Bot changed the restriction of this member."""
        return self._change(chat_id, user_id, lambda record, _: flow.note_change(
            record, changed_at.astimezone(timezone.utc)
        )) is not None

    def review_is_claimed(self, chat_id: int, user_id: int, due_at: str) -> bool:
        """Whether the review taken on with this time is still needed."""
        record = self.verification(chat_id, user_id)
        return record is not None and record.review_at == datetime.fromisoformat(due_at)

    def due_verification_reviews(self, now: str, chat_ids: frozenset[int]) -> list[tuple[int, int, str, int]]:
        """Kept restrictions no administrator was told about yet: group, member, due time, attempts."""
        if not chat_ids:
            return []
        condition, chats = in_chats(chat_ids)
        return [
            (record.chat_id, record.user_id, str(_text(record.review_at)), record.review_attempts)
            for record in self._find(
                "verification_review_at <= %s AND state IN (%s, %s)" + condition
                + " ORDER BY verification_review_at LIMIT 50",
                (now, OnboardingState.PENDING_FIRST_MESSAGE.value, OnboardingState.OBSERVING.value, *chats),
            )
        ]

    def move_verification_review(
        self, chat_id: int, user_id: int, due_at: str, next_at: str | None, message_id: int | None = None
    ) -> bool:
        """Take on a due review (``next_at`` is its next try), or finish it with None.

        False if somebody else has it, or if it is no longer needed.
        """
        return self._change(chat_id, user_id, lambda record, _: flow.move_review(
            record, datetime.fromisoformat(due_at), _moment(next_at), message_id
        )) is not None

    def request_verification_review(self, chat_id: int, user_id: int, due_at: str) -> None:
        """Its message was overwritten, so it has to be shown again."""
        _ = self._change(
            chat_id, user_id, lambda record, _: flow.request_review(record, datetime.fromisoformat(due_at))
        )


def _ignore(_: object) -> None:
    """For the result of a statement that is only there for its effect."""
