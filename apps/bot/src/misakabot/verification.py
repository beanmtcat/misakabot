"""Entry verification of one member: where it stands, and every way it can change.

Nothing here talks to Telegram or to a database. ``Verification`` is what is stored about a member,
``Facts`` what Telegram has reported about them. Each function below is one transition: it gets the
present record and returns the next one, or None if the event does not apply (any more), in which
case nothing changes. ``VerificationStore`` runs them one at a time per group, on fresh data, so a
transition never has to think about what happens in between.

    apply -> APPLIED -> (button) APPROVING -> (question sent) ASKED -> PASSED -> MEMBER
                    \\-> (let in by an administrator) OWED -^     \\-> REJECTED -> CLOSED
                    \\-> TIMING_OUT -> removed                    \\-> LEAVING -> BANNED_FOR_LEAVING
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from math import ceil

from .domain import FOREVER, JoinRequestInput, OnboardingState

# Telegram could not say whether the member was muted already when the restriction was set.
PRIOR_MUTE_UNKNOWN = "unknown"

# Why a member still has to get the second-stage question: the approval was sent and its result is
# not known, or the member is known to have joined. Stored with an identity of its own, so that a
# late answer about an earlier admission never touches a newer one. Asking the question clears it.
_APPROVING = "approving:"
_JOINED = "joined:"

# The two messages about one join carry its time, at most rounded differently.
SAME_JOIN = timedelta(seconds=10)

APPLICATION = "join_request"
LONG_AGO = datetime(1970, 1, 1, tzinfo=timezone.utc)
_VERIFIED = frozenset({OnboardingState.PENDING_FIRST_MESSAGE, OnboardingState.OBSERVING})
_PAST_FIRST_STAGE = _VERIFIED | {OnboardingState.SECONDARY_VERIFICATION_PENDING}
_DECIDED = _VERIFIED | {OnboardingState.DECLINED}


def approving_admission(token_hash: str) -> str:
    """The admission that consuming this first-stage token began."""
    return _APPROVING + token_hash


def joined_admission(identity: str) -> str:
    return _JOINED + identity


def is_approving(admission: str | None) -> bool:
    return admission is not None and admission.startswith(_APPROVING)


class Phase(StrEnum):
    """What happens next. Several of these share one stored ``state``."""

    APPLIED = "applied"  # has a link to the first stage
    TIMING_OUT = "timing_out"  # too late; the decline is on its way
    APPROVING = "approving"  # passed the first stage; the approval is on its way
    OWED = "owed"  # in the group, and still has to be asked
    ASKED = "asked"  # second stage
    PASSED = "passed"  # the restriction still has to be lifted
    REJECTED = "rejected"  # still has to be removed
    LEAVING = "leaving"  # left without an answer; the ban is on its way
    BANNED_FOR_LEAVING = "banned_for_leaving"
    MEMBER = "member"
    CLOSED = "closed"


@dataclass(frozen=True)
class Verification:
    chat_id: int
    user_id: int
    user_chat_id: int
    state: OnboardingState
    created_at: datetime
    updated_at: datetime
    username: str | None = None
    invite_link: str | None = None
    flow: str = APPLICATION
    token: str | None = None  # hashed; of the link, then of the question, until that is settled
    expires_at: datetime | None = None
    attempts: int = 0
    answer_index: int | None = None
    message_id: int | None = None
    remaining_seconds: int | None = None  # to answer, while the question cannot be shown
    ban_until: datetime | None = None
    decided_at: datetime | None = None  # when the question was first settled
    retry_at: datetime | None = None
    requested_at: datetime | None = None  # the application that this is about
    session_at: datetime | None = None  # when this membership began
    admission: str | None = None
    blocked_state: str | None = None  # what a block of the account, and nothing else, turned into a rejection
    # The restriction that keeps the member from speaking.
    held_until: datetime | None = None
    held_at: datetime | None = None
    hold_confirmed: bool = False
    changes: int = 0  # how often somebody else was reported changing it
    prior_mute: str | None = None  # the end of the mute it took the place of, or PRIOR_MUTE_UNKNOWN
    left_hold: datetime | None = None  # one from an earlier membership, left before its release
    review_at: datetime | None = None
    review_attempts: int = 0
    joined_at: datetime | None = None
    first_message_at: datetime | None = None

    @property
    def phase(self) -> Phase:
        if self.admission is not None:
            return Phase.APPROVING if is_approving(self.admission) else Phase.OWED
        match self.state:
            case OnboardingState.VERIFICATION_PENDING:
                return Phase.APPLIED
            case OnboardingState.SECONDARY_VERIFICATION_PENDING:
                return Phase.ASKED
            case OnboardingState.VERIFICATION_DEPARTURE_PENDING:
                return Phase.LEAVING
            case OnboardingState.VERIFICATION_DEPARTURE_BANNED:
                return Phase.BANNED_FOR_LEAVING
            case OnboardingState.PENDING_FIRST_MESSAGE | OnboardingState.OBSERVING:
                return Phase.MEMBER if self.token is None else Phase.PASSED
            case OnboardingState.DECLINED if self.decided_at is not None:
                return Phase.REJECTED
            case OnboardingState.DECLINED if (
                self.flow == APPLICATION and self.token is not None and self.expires_at is not None
            ):
                return Phase.TIMING_OUT
            case _:
                return Phase.CLOSED

    @property
    def was_held(self) -> bool:
        """Whether the restriction ever took effect: a question is only sent, and answered, under it."""
        return self.hold_confirmed or self.message_id is not None or self.attempts > 0

    @property
    def undecided(self) -> bool:
        """Whether the verification still governs what the member may do."""
        return self.phase in {Phase.APPROVING, Phase.OWED, Phase.ASKED, Phase.PASSED, Phase.REJECTED}


@dataclass(frozen=True)
class Facts:
    """The latest of each that Telegram reported about this member of this group."""

    applied_at: datetime | None = None
    joined_at: datetime | None = None
    left_at: datetime | None = None
    rejoined: bool = False  # came back in the very second of that departure
    blocked: bool = False
    # Whether Telegram reported that join. False: only a lookup found the member inside, so it was
    # no earlier than that. None: stored before the difference was.
    join_reported: bool | None = None
    refused: bool = False  # the latest application, by the join guard


# --- questions about a record ---------------------------------------------------------------------


def _after(moment: datetime | None, other: datetime | None) -> bool:
    return moment is not None and other is not None and moment > other


def _is(record: Verification, token: str | None) -> bool:
    """Whether it is still about this token; None stands for whichever it has."""
    return token is None or (record.token or "") == token


def whole_second(moment: datetime) -> datetime:
    """Telegram sends whole seconds, so a time of our own must not look later than what follows it."""
    return moment.replace(microsecond=0)


def is_superseded(record: Verification | None, facts: Facts, requested_at: datetime) -> bool:
    """Whether an application is from before something that has already settled it.

    That is a newer application, a join, a departure or a first stage that was passed. An approval
    whose result is not known proves no join, so there only the time of its own application counts.
    A repeated report of an application that has already got further is settled as well.
    """
    if any(_after(known, requested_at) for known in (facts.applied_at, facts.joined_at, facts.left_at)):
        return True
    if record is None:
        return False
    since = record.session_at
    if is_approving(record.admission):
        since = record.requested_at or record.session_at
    return _after(since, requested_at) or (
        record.requested_at == requested_at and record.state in _PAST_FIRST_STAGE
    )


def _can_speak(record: Verification) -> bool:
    """Whether nothing of ours holds the member: verified, or an administrator has seen to it."""
    return record.state in _VERIFIED or (
        record.state is OnboardingState.SECONDARY_VERIFICATION_PENDING and record.changes > 0
    )


def _is_known_from_before(record: Verification, applied_at: datetime) -> bool:
    """Whether the member may still speak because of a membership from before this application.

    Only somebody outside can apply, so that membership had ended, whoever failed to report it.
    """
    return (
        _can_speak(record) and record.admission is None
        and (record.requested_at is None or record.requested_at < applied_at)
        and (record.session_at or record.joined_at or record.created_at) < applied_at
    )


def returned_after(record: Verification | None, facts: Facts, requested_at: datetime) -> datetime | None:
    """When a member came back after this application, if only its report shows that they had left.

    The join was reported first and taken for a repeated one. Such an application is not settled by
    it, unlike one that is older than the verification, or than the last application or departure.
    """
    if (
        record is None or facts.joined_at is None or facts.joined_at < requested_at
        or _after(facts.applied_at, requested_at) or _after(facts.left_at, requested_at)
        or not _is_known_from_before(record, requested_at)
    ):
        return None
    return facts.joined_at


def application_is_current(record: Verification, facts: Facts) -> bool:
    """Whether the first stage (or its approval on the way) is still about the latest thing known.

    Telegram identifies requests by group and member only, so acting on an older one hits the newer.
    Records from before the time of the application was stored have the next best one.
    """
    if record.flow != APPLICATION:
        return True
    since = record.requested_at or (record.updated_at if record.admission is None else record.session_at)
    return not _after(facts.applied_at, since) and not _after(facts.left_at, since)


def _departure_is_current(record: Verification, facts: Facts, left_at: datetime) -> bool:
    """A departure from before the membership that this is about has nothing to do with it.

    Records from before its start was stored are recognised by having been held after the last join.
    """
    since = record.session_at
    if since is None and record.held_at is not None and facts.joined_at is not None and (
        record.held_at >= facts.joined_at
    ):
        since = facts.joined_at
    return since is None or left_at >= since


def membership_is_over(record: Verification, facts: Facts) -> bool:
    """Whether the member is known to have left since: even if they are inside again, nothing of it goes on."""
    return _after(facts.left_at, record.session_at)


def _came_back(record: Verification, facts: Facts, left_at: datetime) -> bool:
    """Whether the member joined after that departure while still taken for known.

    A join that began the retired membership itself is not one.
    """
    return facts.joined_at is not None and facts.joined_at >= left_at and (
        record.session_at is None or facts.joined_at > record.session_at
    )


def _ban_is_over(record: Verification, now: datetime) -> bool:
    return record.state is not OnboardingState.VERIFICATION_DEPARTURE_BANNED or (
        record.ban_until is not None and record.ban_until <= now
    )


def departure_blocks_join(record: Verification | None, now: datetime) -> bool:
    return record is not None and (
        record.state is OnboardingState.VERIFICATION_DEPARTURE_PENDING or not _ban_is_over(record, now)
    )


def _seconds_left(record: Verification, paused_at: datetime) -> int:
    if record.expires_at is None:
        raise RuntimeError("answered challenge is missing its deadline or pause timestamp")
    return max(0, ceil((record.expires_at - paused_at).total_seconds()))


def _close(record: Verification, now: datetime) -> Verification:
    return replace(record, state=OnboardingState.DECLINED, token=None, expires_at=None, updated_at=now)


def _forget_membership(record: Verification, now: datetime) -> Verification:
    """Nothing of a membership that is over may be asked, lifted or shown any more."""
    return replace(
        _close(record, now), attempts=0, answer_index=None, remaining_seconds=None, message_id=None,
        decided_at=None, retry_at=None, review_at=None, held_until=None,
        left_hold=_hold_left_behind(record),
    )


def _hold_left_behind(record: Verification) -> datetime | None:
    """Our restriction outlives leaving the group. It must not be taken for an administrator's later."""
    if record.changes > 0:
        return None
    if record.token is not None:
        return record.held_until
    return FOREVER if record.prior_mute == PRIOR_MUTE_UNKNOWN else None


# --- first stage ----------------------------------------------------------------------------------


def apply(
    record: Verification | None, facts: Facts, request: JoinRequestInput, token: str, expires_at: datetime,
    flow: str, *, restart: bool,
) -> Verification | None:
    """A link for this application. A verified member only gets one with ``restart``, and one who is
    asked never: a delayed repetition must not move anybody back to the first stage."""
    now = request.requested_at
    if is_superseded(record, facts, now):
        return None
    if record is None:
        return Verification(
            request.chat_id, request.user_id, request.user_chat_id, OnboardingState.VERIFICATION_PENDING,
            created_at=now, updated_at=now, username=request.username, invite_link=request.invite_link,
            flow=flow, token=token, expires_at=expires_at, requested_at=now.astimezone(timezone.utc),
        )
    if (
        record.state in {
            OnboardingState.SECONDARY_VERIFICATION_PENDING, OnboardingState.VERIFICATION_DEPARTURE_PENDING
        }
        or (record.state in _VERIFIED and not restart)
        or not _ban_is_over(record, now)
    ):
        return None
    return replace(
        record, state=OnboardingState.VERIFICATION_PENDING, user_chat_id=request.user_chat_id,
        username=request.username, invite_link=request.invite_link, flow=flow, token=token, expires_at=expires_at,
        attempts=0, remaining_seconds=None, ban_until=None, admission=None, blocked_state=None, updated_at=now,
        session_at=None if is_approving(record.admission) else record.session_at,
        requested_at=now.astimezone(timezone.utc),
    )


def refuse_application(
    record: Verification, facts: Facts, requested_at: datetime, now: datetime
) -> Verification | None:
    """End the first stage of exactly this application.

    A record from before that time was stored is about this application or an older one, unless a
    newer one is known; its link is over in either case.
    """
    if record.state is not OnboardingState.VERIFICATION_PENDING:
        return None
    if record.requested_at != requested_at and (
        record.requested_at is not None or record.flow != APPLICATION or _after(facts.applied_at, requested_at)
    ):
        return None
    return _close(record, now)


def fail_application(record: Verification, token: str, now: datetime) -> Verification | None:
    if (
        record.state is not OnboardingState.VERIFICATION_PENDING or record.flow != APPLICATION
        or record.token != token
    ):
        return None
    return _close(record, now)


def link_is_open(record: Verification, facts: Facts, token: str) -> bool:
    return (
        record.state is OnboardingState.VERIFICATION_PENDING and record.token == token
        and application_is_current(record, facts)
        # Refused, but cut off before the link was closed as well (older versions did that later).
        and not (facts.refused and record.flow == APPLICATION)
    )


def pass_first_stage(record: Verification, facts: Facts, token: str, now: datetime) -> Verification | None:
    """The question stays owed from here on, whatever interrupts the approval.

    Refused, leaving the token alone, if the account has been blocked since it applied, or if the
    member has applied again or left since.
    """
    if not link_is_open(record, facts, token) or not _after(record.expires_at, now) or facts.blocked:
        return None
    return replace(
        record, state=OnboardingState.PENDING_FIRST_MESSAGE, token=None, expires_at=None,
        # Any other kind is from before direct joins got their question in the group.
        admission=approving_admission(token) if record.flow == APPLICATION else joined_admission(token),
        session_at=whole_second(now), requested_at=record.requested_at or record.updated_at,
        joined_at=now, updated_at=now,
    )


def take_back_approval(
    record: Verification, token: str, expires_at: datetime, now: datetime
) -> Verification | None:
    """Telegram did not approve, so the link works again; unless the second stage has taken over."""
    if record.state is not OnboardingState.PENDING_FIRST_MESSAGE or record.admission != approving_admission(token):
        return None
    return replace(
        record, state=OnboardingState.VERIFICATION_PENDING, token=token, expires_at=expires_at,
        admission=None, session_at=None, updated_at=now,
    )


def has_expired(record: Verification, now: datetime, delivery_deadline: datetime) -> bool:
    """A question that never arrived gets until ``delivery_deadline``: there was nothing to answer."""
    if record.expires_at is None or record.expires_at > now:
        return False
    if record.state is OnboardingState.VERIFICATION_PENDING:
        return True
    return record.state is OnboardingState.SECONDARY_VERIFICATION_PENDING and (
        record.message_id is not None or record.expires_at <= delivery_deadline
    )


def time_out(
    record: Verification, facts: Facts, state: OnboardingState, token: str | None, now: datetime,
    delivery_deadline: datetime,
) -> Verification | None:
    """Reserve an expired stage before Telegram is told, so that nobody can still pass it meanwhile."""
    if record.state is not state or not _is(record, token) or not has_expired(record, now, delivery_deadline):
        return None
    if state is OnboardingState.SECONDARY_VERIFICATION_PENDING:
        return replace(
            record, state=OnboardingState.DECLINED, decided_at=record.decided_at or now, updated_at=now
        )
    if not application_is_current(record, facts):
        return None
    return replace(
        record, state=OnboardingState.DECLINED, decided_at=None, updated_at=now,
        requested_at=record.requested_at or record.updated_at,
    )


def undo_time_out(
    record: Verification, state: OnboardingState, token: str | None, claimed_at: datetime
) -> Verification | None:
    if (
        record.state is not OnboardingState.DECLINED or record.expires_at is None
        or record.updated_at != claimed_at or not _is(record, token)
    ):
        return None
    return replace(record, state=state)


def resume_time_out(record: Verification, before: datetime) -> Verification | None:
    """The decline was cut off, for example by a restart. Nobody can use the link meanwhile."""
    if (
        record.phase is not Phase.TIMING_OUT or record.updated_at > before
        or record.expires_at is None or record.expires_at > before
    ):
        return None
    return replace(record, state=OnboardingState.VERIFICATION_PENDING)


def finish_time_out(record: Verification, now: datetime) -> Verification | None:
    if record.state is not OnboardingState.DECLINED:
        return None
    return replace(record, token=None, expires_at=None, decided_at=None, blocked_state=None, updated_at=now)


def retire_application(
    record: Verification, facts: Facts, token: str | None, now: datetime
) -> Verification | None:
    """Something newer has settled this first stage, so Telegram is not told."""
    if (
        record.state is not OnboardingState.VERIFICATION_PENDING or (record.token or "") != (token or "")
        or application_is_current(record, facts)
    ):
        return None
    return _close(record, now)


# --- membership -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Lookup:
    """An answer of Telegram, and the last application and departure that were known before it."""

    token: str
    applied_at: datetime | None
    left_at: datetime | None


def let_in(
    record: Verification, facts: Facts, now: datetime, admission: str, lookup: Lookup | None = None
) -> Verification | None:
    """An administrator approved the application: the member is in the group while it is still open.

    Known from the report of a join at ``now``, or from a lookup if nothing has happened since that.
    """
    applied_until, left_until = (
        (now, now) if lookup is None else (lookup.applied_at or LONG_AGO, lookup.left_at or LONG_AGO)
    )
    if _after(facts.applied_at, applied_until) or _after(facts.left_at, left_until):
        return None
    if (
        record.state is not OnboardingState.VERIFICATION_PENDING or record.flow != APPLICATION
        or not _is(record, None if lookup is None else lookup.token)
    ):
        return None
    return replace(
        record, state=OnboardingState.PENDING_FIRST_MESSAGE, token=None, expires_at=None, admission=admission,
        session_at=whole_second(now), joined_at=now, updated_at=now,
    )


def rejoin(
    record: Verification | None, facts: Facts, since: datetime, now: datetime, admission: str, *, looked_up: bool
) -> Verification | None:
    """End a verified membership from before a later application, although no departure was reported.

    Only somebody outside can apply, so a member who is in the group after that has come back and
    has to be asked again. ``since`` is the time of the reported join; or of that application, if a
    lookup made after it came in found the member inside.
    """
    if looked_up and is_superseded(record, facts, since):
        return None
    applied_at = facts.applied_at
    if record is None or applied_at is None or applied_at > since or _after(facts.left_at, since):
        return None
    if _is_known_from_before(record, applied_at):
        closed = _forget_membership(record, now)
    elif looked_up and record.state is OnboardingState.DECLINED and record.admission is None and (
        record.decided_at is None and record.token is None
        and (record.requested_at is None or record.requested_at < applied_at)
    ):  # the departure was only reported after the application had come in
        closed = replace(_forget_membership(record, now), left_hold=record.left_hold)
    else:
        return None
    return replace(
        closed, admission=admission, session_at=since, requested_at=applied_at, blocked_state=None,
    )


def join_again(
    record: Verification | None, facts: Facts, joined_at: datetime, now: datetime, admission: str
) -> Verification | None:
    """End a membership whose own join was reported already, because of a later one.

    Telegram reports a join only of somebody who was outside, so the member had left, although
    nobody said so. ``facts`` are from before this report. If they do not have a report of the join
    of the present membership this may be its first one, so it proves nothing.
    """
    known = facts.joined_at
    if (
        record is None or known is None or joined_at - known <= SAME_JOIN
        or record.admission is not None or not _can_speak(record)
        or record.session_at is None or known < record.session_at
        or facts.join_reported is False
        # Not known where that time is from: it may stand for a lookup after that application.
        or (facts.join_reported is None and record.requested_at == known)
        or _after(facts.applied_at, joined_at) or (facts.left_at is not None and facts.left_at >= joined_at)
    ):
        return None
    return replace(
        _forget_membership(record, now), admission=admission, session_at=joined_at, blocked_state=None,
    )


def leave(
    record: Verification, facts: Facts, left_at: datetime, admission: str, *, kicked: bool
) -> Verification | None:
    """A verified member left: the next membership starts from the first stage.

    A pass that was not carried out yet is over as well. A removal also ended every restriction.
    """
    if record.state not in _VERIFIED or not _departure_is_current(record, facts, left_at):
        return None
    closed = _forget_membership(record, left_at)
    return replace(
        closed, left_hold=None if kicked else closed.left_hold,
        admission=admission if _came_back(record, facts, left_at) else None,
    )


def leave_unanswered(
    record: Verification, facts: Facts, left_at: datetime, now: datetime, admission: str, *, kicked: bool
) -> Verification | None:
    """Leaving during the question means a ban, unless an administrator removed the member."""
    if (
        record.state is not OnboardingState.SECONDARY_VERIFICATION_PENDING or record.updated_at > now
        or not _departure_is_current(record, facts, left_at)
    ):
        return None
    return replace(
        record, token=None, decided_at=None, updated_at=now,
        state=OnboardingState.DECLINED if kicked else OnboardingState.VERIFICATION_DEPARTURE_PENDING,
        admission=admission if kicked and _came_back(record, facts, left_at) else None,
    )


def retry_leaving(record: Verification, facts: Facts, before: datetime, now: datetime) -> Verification | None:
    if (
        record.state is not OnboardingState.VERIFICATION_DEPARTURE_PENDING or record.updated_at > before
        or not _departure_is_current(record, facts, now)
    ):
        return None
    return replace(record, token=None, decided_at=None, admission=None, updated_at=now)


def finish_leaving(
    record: Verification, claimed_at: datetime, ban_until: datetime | None, now: datetime
) -> Verification | None:
    if record.state is not OnboardingState.VERIFICATION_DEPARTURE_PENDING or record.updated_at != claimed_at:
        return None
    return replace(
        record, state=OnboardingState.VERIFICATION_DEPARTURE_BANNED, ban_until=ban_until,
        expires_at=None, remaining_seconds=None, updated_at=now,
    )


def lift_ban(record: Verification) -> Verification | None:
    """An administrator unbanned the member; a ban that is still on its way must not follow either."""
    if record.state not in {
        OnboardingState.VERIFICATION_DEPARTURE_PENDING, OnboardingState.VERIFICATION_DEPARTURE_BANNED
    }:
        return None
    return replace(record, state=OnboardingState.DECLINED, ban_until=None)


def drop_admission(record: Verification, admission: str) -> Verification | None:
    """End exactly this admission without a question.

    An approval that nobody saw take effect settles no other application by its time.
    """
    if record.admission != admission:
        return None
    return replace(
        record, state=OnboardingState.DECLINED, admission=None,
        session_at=None if is_approving(admission) else record.session_at,
    )


def claim(record: Verification, admission: str, seen_at: datetime, now: datetime) -> Verification | None:
    """Take on one attempt; the next one waits as long as before this one."""
    if record.admission != admission or record.updated_at != seen_at:
        return None
    return replace(record, updated_at=now)


# --- second stage ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Question:
    token: str
    answer_index: int


def ask(
    record: Verification | None, facts: Facts, member: tuple[int, int], username: str | None, flow: str,
    question: Question, expires_at: datetime, session_at: datetime, now: datetime, *,
    admission: str | None, reported_join: bool,
) -> Verification | None:
    """Begin the second stage of the membership that started at ``session_at``.

    ``admission`` finishes exactly that one: not if another handler already did, the member left, or
    applied again. After a ``reported_join`` nobody is asked who left or applied since then.
    """
    if admission is not None and (record is None or record.admission != admission):
        return None
    if reported_join and (
        _after(facts.applied_at, session_at) or _after(facts.left_at, session_at)
        or (facts.left_at == session_at and not facts.rejoined)
    ):
        return None
    if record is None:
        record = Verification(
            *member, user_chat_id=member[0], state=OnboardingState.SECONDARY_VERIFICATION_PENDING,
            created_at=now, updated_at=now,
        )
    elif record.state in {
        OnboardingState.SECONDARY_VERIFICATION_PENDING, OnboardingState.VERIFICATION_DEPARTURE_PENDING
    } or not _ban_is_over(record, now):
        return None
    return replace(
        record, state=OnboardingState.SECONDARY_VERIFICATION_PENDING, username=username, flow=flow,
        token=question.token, answer_index=question.answer_index, expires_at=expires_at, session_at=session_at,
        attempts=0, message_id=None, remaining_seconds=None, ban_until=None, decided_at=None, retry_at=None,
        admission=None, blocked_state=None, review_at=None, review_attempts=0, first_message_at=None,
        held_until=None, held_at=None, hold_confirmed=False, changes=0, updated_at=now,
    )


def ask_again(
    record: Verification, question: Question, retry_before: datetime, now: datetime
) -> Verification | None:
    """The question never arrived. Its first deadline is kept, so failures eventually expire."""
    if (
        record.state is not OnboardingState.SECONDARY_VERIFICATION_PENDING or record.message_id is not None
        or record.updated_at > retry_before
    ):
        return None
    remaining = record.remaining_seconds
    if remaining is None and record.attempts > 0:
        # Cut off before the pause was stored: freeze it at the last stored delivery or edit.
        remaining = _seconds_left(record, record.updated_at)
    return replace(
        record, token=question.token, answer_index=question.answer_index, remaining_seconds=remaining, updated_at=now
    )


def deliver(
    record: Verification, token: str | None, message_id: int, expires_at: datetime, now: datetime
) -> Verification | None:
    """The member can see the question, so the time to answer starts."""
    if (
        record.state is not OnboardingState.SECONDARY_VERIFICATION_PENDING or record.token is None
        or not _is(record, token)
    ):
        return None
    return replace(record, message_id=message_id, expires_at=expires_at, remaining_seconds=None, updated_at=now)


def lose_delivery(record: Verification, token: str, message_id: int, now: datetime) -> Verification | None:
    """The next question could not be shown. Attempts and the time left stay as they are."""
    if (
        record.state is not OnboardingState.SECONDARY_VERIFICATION_PENDING or record.token != token
        or record.message_id not in {None, message_id}
    ):
        return None
    remaining = record.remaining_seconds
    return replace(
        record, message_id=None, token=None, updated_at=now,
        remaining_seconds=_seconds_left(record, now) if remaining is None else remaining,
    )


def answer(
    record: Verification, token: str, selected: int, max_attempts: int, following: Question | None, now: datetime
) -> Verification | None:
    """A wrong answer switches to the ``following`` question, so the old buttons stop working at once."""
    if (
        record.state is not OnboardingState.SECONDARY_VERIFICATION_PENDING or record.token != token
        or record.message_id is None or not _after(record.expires_at, now)
    ):
        return None
    if selected == record.answer_index:
        return replace(
            record, state=OnboardingState.PENDING_FIRST_MESSAGE, decided_at=record.decided_at or now, updated_at=now
        )
    wrong = replace(record, attempts=record.attempts + 1, updated_at=now)
    if wrong.attempts >= max_attempts:
        return replace(wrong, state=OnboardingState.DECLINED, decided_at=record.decided_at or now)
    if following is None:
        return wrong
    return replace(wrong, token=following.token, answer_index=following.answer_index, message_id=None)


def decide(
    record: Verification, token: str, *, approved: bool, message_id: int | None, now: datetime
) -> Verification | None:
    """An administrator settles the question. ``message_id`` is the card they used."""
    if (
        record.state is not OnboardingState.SECONDARY_VERIFICATION_PENDING or record.token != token
        or not _after(record.expires_at, now)
    ):
        return None
    return replace(
        record, state=OnboardingState.PENDING_FIRST_MESSAGE if approved else OnboardingState.DECLINED,
        message_id=record.message_id if record.message_id is not None else message_id,
        decided_at=record.decided_at or now, updated_at=now,
    )


def reject_blocked(record: Verification, facts: Facts, token: str, now: datetime) -> Verification | None:
    """The account was put on the block list, which neither the question nor passing it overrides."""
    if record.token != token or record.state not in _PAST_FIRST_STAGE or not facts.blocked:
        return None
    return replace(
        record, state=OnboardingState.DECLINED, blocked_state=record.state.value,
        decided_at=record.decided_at or now, retry_at=None, updated_at=now,
    )


def resume_unblocked(
    record: Verification, facts: Facts, token: str | None, answer_until: datetime, now: datetime
) -> Verification | None:
    """Undo that because the account was unblocked before its removal was sent.

    An open question gets time until ``answer_until`` at least; a pass is carried out after all.
    """
    if (
        record.state is not OnboardingState.DECLINED or record.blocked_state is None or facts.blocked
        or (record.token or "") != (token or "")
    ):
        return None
    state = OnboardingState(record.blocked_state)
    asked = state is OnboardingState.SECONDARY_VERIFICATION_PENDING
    return replace(
        record, state=state, blocked_state=None, retry_at=None, updated_at=now,
        decided_at=None if asked else record.decided_at,
        expires_at=max(record.expires_at, answer_until) if asked and record.expires_at else record.expires_at,
    )


def defer(record: Verification, token: str | None, retry_at: datetime | None, now: datetime) -> Verification | None:
    """Send an unfinished decision to the back of the queue, or let it rest until ``retry_at``."""
    if record.state not in _DECIDED or (record.token or "") != (token or ""):
        return None
    return replace(record, updated_at=now, retry_at=retry_at)


def settle(
    record: Verification, facts: Facts, token: str | None, review_at: datetime | None, now: datetime, *, passed: bool
) -> Verification | None:
    """Telegram carried the decision out. ``passed`` refuses an account that is blocked by now.

    ``review_at`` in the same step makes an administrator's review due, so it cannot be lost.
    """
    if record.state not in _DECIDED or not _is(record, token) or (passed and facts.blocked):
        return None
    return replace(
        record, token=None, expires_at=None, answer_index=None, remaining_seconds=None, decided_at=None,
        held_until=None, retry_at=None, review_at=review_at, review_attempts=0, blocked_state=None, updated_at=now,
    )


def speak(record: Verification, now: datetime) -> Verification | None:
    """The first message of a newly verified member, in every membership once.

    The first one ever, which the review of messages and the lotteries go by, is stored elsewhere.
    """
    if record.state is not OnboardingState.PENDING_FIRST_MESSAGE or record.first_message_at is not None:
        return None
    return replace(record, state=OnboardingState.OBSERVING, first_message_at=now, updated_at=now)


# --- the restriction ------------------------------------------------------------------------------


def hold(
    record: Verification, token: str, until: datetime | None, held_at: datetime | None,
    prior_mute: str | None, changes: int | None,
) -> Verification | None:
    """Remember the restriction that is about to be set, to recognise it later.

    ``prior_mute`` is what it replaces, as looked up at ``held_at``: later changes were not seen, so
    it is refused if more than ``changes`` were reported since.
    """
    if (
        record.token != token or record.state is not OnboardingState.SECONDARY_VERIFICATION_PENDING
        or (changes is not None and record.changes != changes)
    ):
        return None
    return replace(
        record, held_until=until, held_at=held_at, prior_mute=prior_mute, hold_confirmed=False, changes=0
    )


def confirm_hold(record: Verification, token: str) -> Verification | None:
    return replace(record, hold_confirmed=True, left_hold=None) if record.token == token else None


def forget_hold(record: Verification, token: str) -> Verification | None:
    """Telegram did not set it, so a permanent restriction found later is somebody else's."""
    return replace(record, held_until=None) if record.token == token else None


def end_hold(record: Verification, token: str) -> Verification | None:
    """A ban took its place, so nothing holds the member if they are let in again."""
    if record.token != token:
        return None
    return replace(record, held_until=None, held_at=None, hold_confirmed=False, left_hold=None)


def keep_left_hold(record: Verification) -> Verification | None:
    """The member was removed while our restriction was on its way; it may outlive that."""
    if record.state is not OnboardingState.DECLINED or record.token is not None:
        return None
    return replace(record, left_hold=record.held_until)


def forget_left_hold(record: Verification) -> Verification:
    return replace(record, left_hold=None)


def note_change(record: Verification, changed_at: datetime) -> Verification | None:
    """Somebody else changed the restriction of an unfinished verification.

    Or the one that a member who left before the release still carries, or that waits for an
    administrator: then this is their answer. Counts from the start of the membership, because the
    restriction is only stored after a lookup that may not have seen the change yet.
    """
    since = record.held_at or record.session_at
    # Telegram sends whole seconds. A change older than the restriction is not about it.
    if since is None or since > changed_at + timedelta(seconds=1):
        return None
    if not (
        record.state is OnboardingState.SECONDARY_VERIFICATION_PENDING or record.token is not None
        or record.left_hold is not None or record.prior_mute == PRIOR_MUTE_UNKNOWN
    ):
        return None
    return replace(record, changes=record.changes + 1, left_hold=None, review_at=None)


def move_review(
    record: Verification, due_at: datetime, next_at: datetime | None, message_id: int | None
) -> Verification | None:
    """Take on a due review (``next_at`` is its next try), or finish it with None."""
    if record.review_at != due_at:
        return None
    return replace(
        record, review_at=next_at, review_attempts=record.review_attempts + 1,
        message_id=record.message_id if message_id is None else message_id,
    )


def request_review(record: Verification, due_at: datetime) -> Verification | None:
    """The message that asked for it was overwritten, so it has to be shown again."""
    if (
        record.state not in _VERIFIED or record.token is not None
        or record.prior_mute != PRIOR_MUTE_UNKNOWN or record.changes
    ):
        return None
    return replace(record, review_at=due_at, review_attempts=0)
