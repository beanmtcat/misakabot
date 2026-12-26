"""Durable ledger and per-member coordination behind every mute a chat message can cause.

*Once per message*: the row for a triggering message is written before Telegram is called, so
a webhook retry or a restart finds it and only delivers the missing notice.

*One at a time per member*: every mute and unmute first takes a short database lease on that
member, reads the current state while holding it, and confirms the lease right before calling
Telegram. No transaction stays open during network calls. Changes made by administrators in
Telegram itself cannot join this protocol, so an unexpected state always means "do nothing".
Entry verification takes the same lease, and nothing here ever touches a member it still holds.

*Nothing overtakes an open request*: a request is stored in ``member_pending_writes`` before it
is sent and removed once its outcome is known. Until then, or for the minute in which it may
still reach Telegram, other changes to this member are refused instead of overlapping it.

Statuses: ``executing``/``releasing`` (Telegram's answer is not known yet), and finally ``muted``,
``released``, ``failed`` or ``unknown`` (it can no longer be found out). What the group
was last told is stored separately in ``notice_status``.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import Literal, LiteralString

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)

from .domain import (
    MAX_MUTE_MINUTES,
    MIN_MUTE_MINUTES,
    MuteLimitError,
    MuteMinutes,
    OnboardingState,
    is_mute_length,
)
from .database import database_integer
from .repository import AuditRepository

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

# The stored and the sent expiry are the same whole second. The margin only covers restrictions set
# by versions that computed the two separately.
_EXPIRY_TOLERANCE = timedelta(seconds=5)

# Longer than any single Telegram request, so a lease only expires when its holder died.
_LEASE = timedelta(minutes=3)
_LOCK_WAIT_SECONDS = 5.0
_LOCK_POLL_SECONDS = 0.1
# An unmute has no expiry of its own; this is how long an unknown outcome is still looked up.
_UNMUTE_RECONCILE_WINDOW = timedelta(minutes=10)
# Early enough to look at a one-minute mute twice while it still runs.
_SETTLE_AFTER = timedelta(seconds=15)
# Until then an interrupted request may still reach Telegram, so "not muted" proves nothing.
_LANDING_WINDOW = timedelta(minutes=1)
# Telegram treats an expiry less than 30 seconds ahead as "forever", so a deadline that got too old
# before it could be sent is dropped.
_MAX_SEND_DELAY = timedelta(seconds=15)
_NOTICE_OVERDUE_AFTER = timedelta(minutes=5)  # the reply itself, model included, is long done
_RECOVERY_WINDOW = timedelta(days=1)
_RECOVERY_BATCH = 50
# A record that could not be finished waits this long, doubled each time up to the maximum, and
# the longest waiting one is always next, so no group or member can keep the others from their turn.
_FIRST_RETRY = timedelta(seconds=15)
_MAX_RETRY = timedelta(minutes=5)
_UNKNOWN_OUTCOME_ERRORS = (TelegramNetworkError, TelegramServerError, TimeoutError, OSError)
# Telegram answered and changed nothing, or was not even asked.
_REJECTED_ERRORS = (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter, MuteLimitError)

# Names of entry verification's own requests in ``member_pending_writes``.
VERIFICATION_HOLD = "verification:hold"
VERIFICATION_RELEASE = "verification:release"
VERIFICATION_BAN = "verification:ban"

MuteKind = Literal["self", "owner", "checkin", "unmute"]
MemberRestrictor = Callable[[int, int, int], Awaitable[None]]
MemberReleaser = Callable[[int, int], Awaitable[None]]
MuteLookup = Callable[[int, int], Awaitable[datetime | None]]


def is_unknown_outcome(error: Exception) -> bool:
    """Whether Telegram may have applied, or may yet apply, a request that ended like this."""
    return isinstance(error, _UNKNOWN_OUTCOME_ERRORS)


def same_expiry(until: datetime, expected: datetime) -> bool:
    return abs(_as_datetime(until) - expected) <= _EXPIRY_TOLERANCE


def mute_deadline(minutes: int, now: datetime) -> MuteMinutes:
    """The one expiry both to store and to send, in the whole seconds Telegram reports back."""
    return MuteMinutes(minutes, (now + timedelta(minutes=minutes)).replace(microsecond=0))


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _as_datetime(value: object) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class MuteRecord:
    id: int
    chat_id: int
    trigger_message_id: int
    kind: str
    target_id: int
    target_name: str
    minutes: int
    reason: str
    status: str
    muted_until: datetime
    notified: bool
    notice_message_id: int | None
    notice_status: str | None
    created_at: datetime
    settle_attempts: int = 0
    notice_attempts: int = 0


class VerificationPendingError(RuntimeError):
    """The member is in entry verification, whose restriction must not be replaced."""


class MemberBusyError(RuntimeError):
    """Another mute or unmute of the same member is in progress, or took over the lease."""


@dataclass(frozen=True)
class MemberLock:
    chat_id: int
    user_id: int
    token: str


class MuteLedger:
    """Durable, at-most-once record of the mute triggered by one Telegram message."""

    def __init__(
        self,
        repository: AuditRepository,
        *,
        active_mute_until: MuteLookup | None = None,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self._repository: AuditRepository = repository
        self._active_mute_until: MuteLookup | None = active_mute_until
        self._clock: Callable[[], datetime] = clock

    def now(self) -> datetime:
        return self._clock()

    @staticmethod
    def _to_record(row: dict[str, object]) -> MuteRecord:
        notice = row["notice_message_id"]
        return MuteRecord(
            id=database_integer(row["id"]),
            chat_id=database_integer(row["chat_id"]),
            trigger_message_id=database_integer(row["trigger_message_id"]),
            kind=str(row["kind"]),
            target_id=database_integer(row["target_user_id"]),
            target_name=str(row["target_name"]),
            minutes=database_integer(row["minutes"]),
            reason=str(row["reason"]),
            status=str(row["status"]),
            muted_until=_as_datetime(row["muted_until"]),
            notified=bool(row["notified"]),
            notice_message_id=None if notice is None else database_integer(notice),
            notice_status=None if row["notice_status"] is None else str(row["notice_status"]),
            created_at=_as_datetime(row["created_at"]),
            settle_attempts=database_integer(row["settle_attempts"]),
            notice_attempts=database_integer(row["notice_attempts"]),
        )

    # --- per-member coordination -------------------------------------------------------------

    @asynccontextmanager
    async def member_lock(
        self, chat_id: int, user_id: int, *, wait_seconds: float = _LOCK_WAIT_SECONDS,
        settled: bool = True, own: str = "",
    ) -> AsyncGenerator[MemberLock]:
        """Serialise mutes and unmutes of one member across every Bot instance.

        Unless ``settled`` is off, this is refused while an earlier request other than ``own``
        may still change the member.
        """
        lock = MemberLock(chat_id, user_id, secrets.token_hex(16))
        give_up_at = monotonic() + wait_seconds
        while not self._acquire(lock):
            if monotonic() >= give_up_at:
                raise MemberBusyError
            await asyncio.sleep(_LOCK_POLL_SECONDS)
        try:
            if settled and not await self._settle_pending(chat_id, user_id, own):
                raise MemberBusyError
            yield lock
        finally:
            try:
                _ = self._repository.execute_write(
                    "DELETE FROM member_action_leases WHERE chat_id=%s AND user_id=%s AND token=%s",
                    (chat_id, user_id, lock.token),
                )
            except Exception:
                logger.warning("chat_mute.lease_release_failed chat_id=%s user_id=%s", chat_id, user_id, exc_info=True)

    def _acquire(self, lock: MemberLock) -> bool:
        now = self._clock()
        return self._repository.execute_write(
            """
            INSERT INTO member_action_leases(chat_id, user_id, token, lease_until) VALUES (%s, %s, %s, %s)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET token=excluded.token, lease_until=excluded.lease_until
            WHERE member_action_leases.lease_until <= %s
            """,
            (lock.chat_id, lock.user_id, lock.token, (now + _LEASE).isoformat(), now.isoformat()),
        ) == 1

    def confirm(self, lock: MemberLock) -> None:
        """Prove the lease is still ours, for longer than the request that follows."""
        now = self._clock()
        if self._repository.execute_write(
            """
            UPDATE member_action_leases SET lease_until=%s
            WHERE chat_id=%s AND user_id=%s AND token=%s AND lease_until > %s
            """,
            ((now + _LEASE).isoformat(), lock.chat_id, lock.user_id, lock.token, now.isoformat()),
        ) != 1:
            raise MemberBusyError

    def begin_write(self, lock: MemberLock, token: str) -> None:
        """Store that a request is about to be sent, so a crash or timeout cannot hide it."""
        now = self._clock()
        with self._repository.write_transaction(lock.chat_id) as connection:
            _ = connection.execute(
                "DELETE FROM member_pending_writes WHERE chat_id=%s AND user_id=%s AND until <= %s",
                (lock.chat_id, lock.user_id, now.isoformat()),
            )
            _ = connection.execute(
                """
                INSERT INTO member_pending_writes(chat_id, user_id, token, until) VALUES (%s, %s, %s, %s)
                ON CONFLICT(chat_id, user_id, token) DO UPDATE SET until=excluded.until
                """,
                (lock.chat_id, lock.user_id, token, (now + _LANDING_WINDOW).isoformat()),
            )

    def end_write(self, chat_id: int, user_id: int, token: str) -> None:
        """The outcome is known. If this cannot be stored, the entry simply runs out."""
        try:
            _ = self._repository.execute_write(
                "DELETE FROM member_pending_writes WHERE chat_id=%s AND user_id=%s AND token=%s",
                (chat_id, user_id, token),
            )
        except Exception:
            logger.warning("chat_mute.pending_clear_failed chat_id=%s user_id=%s", chat_id, user_id, exc_info=True)

    def is_pending(self, chat_id: int, user_id: int, token: str) -> bool:
        return self._repository.query_one(
            "SELECT 1 AS found FROM member_pending_writes WHERE chat_id=%s AND user_id=%s AND token=%s AND until > %s",
            (chat_id, user_id, token, self._clock().isoformat()),
        ) is not None

    def was_sent(self, chat_id: int, user_id: int, token: str) -> bool:
        """Whether such a request was sent and its outcome never found out, however long ago."""
        return self._repository.query_one(
            "SELECT 1 AS found FROM member_pending_writes WHERE chat_id=%s AND user_id=%s AND token=%s",
            (chat_id, user_id, token),
        ) is not None

    async def _settle_pending(self, chat_id: int, user_id: int, own: str) -> bool:
        """Ask Telegram about open requests; False while one may still change this member."""
        for row in self._repository.query_all(
            """
            SELECT token FROM member_pending_writes
            WHERE chat_id=%s AND user_id=%s AND token<>%s AND until > %s ORDER BY token
            """,
            (chat_id, user_id, own, self._clock().isoformat()),
        ):
            token = str(row["token"])
            if token == VERIFICATION_RELEASE:
                try:
                    landed = self._active_mute_until is not None and (
                        await self._active_mute_until(chat_id, user_id) is None
                    )
                except Exception:
                    landed = False
            elif token.startswith("mute:"):
                stored = self._repository.query_one(
                    "SELECT * FROM mute_actions WHERE id=%s", (int(token.removeprefix("mute:")),)
                )
                landed = stored is None or (
                    await self.settle(self._to_record(stored))
                ).status in {"muted", "released", "failed"}
            else:
                landed = False
            if not landed:
                return False
            self.end_write(chat_id, user_id, token)
        return True

    # --- one record per triggering message ---------------------------------------------------

    def find(self, chat_id: int, trigger_message_id: int) -> MuteRecord | None:
        row = self._repository.query_one(
            "SELECT * FROM mute_actions WHERE chat_id=%s AND trigger_message_id=%s",
            (chat_id, trigger_message_id),
        )
        return self._to_record(row) if row else None

    def claim(
        self,
        *,
        kind: MuteKind,
        chat_id: int,
        trigger_message_id: int,
        actor_id: int,
        target_id: int,
        minutes: int,
        target_name: str = "",
        reason: str = "",
    ) -> MuteRecord | str:
        """Reserve the one mute this message may cause, or return why it is refused."""
        if kind != "unmute" and not is_mute_length(minutes):
            return f"未执行：时长必须在 {MIN_MUTE_MINUTES} 到 {MAX_MUTE_MINUTES} 分钟之间。"
        now = self._clock()
        with self._repository.write_transaction(chat_id) as connection:
            muted_until = now + (_UNMUTE_RECONCILE_WINDOW if kind == "unmute" else timedelta(minutes=minutes))
            inserted = connection.execute(
                """
                INSERT INTO mute_actions(
                    chat_id, trigger_message_id, kind, actor_user_id, target_user_id, target_name,
                    minutes, reason, status, created_at, muted_until
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'executing', %s, %s)
                ON CONFLICT(chat_id, trigger_message_id) DO NOTHING
                """,
                (
                    chat_id, trigger_message_id, kind, actor_id, target_id, target_name,
                    minutes, reason, now.isoformat(), muted_until.isoformat(),
                ),
            )
            if inserted.rowcount != 1:
                return "未执行：本次请求已经处理过禁言，不会重复执行，请以第一次的结果为准。"
        record = self.find(chat_id, trigger_message_id)
        assert record is not None
        return record

    async def execute(
        self, lock: MemberLock, record: MuteRecord, restrict_member: MemberRestrictor
    ) -> tuple[MuteRecord, Exception | None]:
        """Mute once for a freshly claimed record and store what happened."""
        minutes = mute_deadline(record.minutes, self._clock())

        def fix_deadline() -> MuteRecord:
            if not is_mute_length(record.minutes):  # stored before the limit was lowered
                raise MuteLimitError
            # Computed only now: waiting since the claim must neither shorten the mute nor make the
            # stored expiry differ from the one Telegram will report.
            nonlocal minutes
            minutes = mute_deadline(record.minutes, self._clock())
            if self._repository.execute_write(
                "UPDATE mute_actions SET muted_until=%s WHERE id=%s AND status='executing'",
                (minutes.until.isoformat(), record.id),
            ) != 1 or self._clock() + timedelta(minutes=record.minutes) - minutes.until > _MAX_SEND_DELAY:
                raise MemberBusyError
            return replace(record, muted_until=minutes.until)

        return await self._perform(
            lock, record, lambda: restrict_member(record.chat_id, record.target_id, minutes), "muted",
            prepare=fix_deadline,
        )

    async def execute_unmute(
        self, lock: MemberLock, record: MuteRecord, release_member: MemberReleaser
    ) -> tuple[MuteRecord, Exception | None]:
        return await self._perform(
            lock, record, lambda: release_member(record.chat_id, record.target_id), "released"
        )

    async def _perform(
        self, lock: MemberLock, record: MuteRecord, call: Callable[[], Awaitable[None]], done: str,
        *, prepare: Callable[[], MuteRecord] | None = None,
    ) -> tuple[MuteRecord, Exception | None]:
        try:
            self.confirm(lock)
            # Read last: verification may have started during the checks before this call.
            state = self._repository.onboarding_state(record.chat_id, record.target_id)
            if state is OnboardingState.SECONDARY_VERIFICATION_PENDING:
                raise VerificationPendingError
            self.begin_write(lock, self._token(record))
            if prepare is not None:
                record = prepare()
        except Exception as error:  # nothing was sent, so the previous state still holds
            return self._store_status(record, "muted" if record.status == "releasing" else "failed"), error
        try:
            await call()
        except _REJECTED_ERRORS as error:
            return self._store_status(record, "muted" if record.status == "releasing" else "failed"), error
        except Exception as error:
            # A timeout can hide a change that did land, so ask Telegram before calling it a failure.
            return await self.settle(
                record, may_still_land=isinstance(error, _UNKNOWN_OUTCOME_ERRORS), just_attempted=True
            ), error
        return self._store_status(record, done), None

    def mark_failed(self, record: MuteRecord) -> MuteRecord:
        """Close a claimed record that was refused before Telegram was asked."""
        return self._store_status(record, "failed")

    async def settle(
        self, record: MuteRecord, *, may_still_land: bool = False, just_attempted: bool = False
    ) -> MuteRecord:
        """Resolve an unknown outcome from the member's current state; the caller holds the lock."""
        if record.status not in {"executing", "releasing"}:
            return record
        if not just_attempted and self.may_still_land(record):
            may_still_land = True  # whoever asks: a retried message, a button or the background
        if self._clock() >= record.muted_until:
            return self._store_status(record, "unknown")  # it may have applied and already run out
        undone = "muted" if record.status == "releasing" else "failed"
        if self._active_mute_until is None:
            return self._store_status(record, undone)
        try:
            until = await self._active_mute_until(record.chat_id, record.target_id)
        except Exception:
            logger.warning("chat_mute.settle_lookup_failed record_id=%s", record.id, exc_info=True)
            return record
        if record.kind == "unmute" or record.status == "releasing":
            if until is None:
                return self._store_status(record, "released")
            if may_still_land:
                return record
            # Still muted, but perhaps by somebody who muted again after this release worked.
            certain = just_attempted or (record.status == "releasing" and self._matches(record, until))
            return self._store_status(record, undone if certain else "unknown")
        if until is not None:
            # Another expiry means somebody replaced the mute, so ours can no longer be judged.
            return self._store_status(record, "muted") if self._matches(record, until) else record
        if may_still_land:
            return record
        return self._store_status(record, "failed")

    async def reconcile(self, record: MuteRecord) -> MuteRecord:
        """Settle a stored unknown outcome, unless the member is being handled right now."""
        if record.status not in {"executing", "releasing"}:
            return record
        try:
            async with self.member_lock(record.chat_id, record.target_id, wait_seconds=0, settled=False):
                current = self.find(record.chat_id, record.trigger_message_id)
                return await self.settle(current if current is not None else record)
        except MemberBusyError:
            return record

    def _store_status(self, record: MuteRecord, status: str) -> MuteRecord:
        try:
            with self._repository.write_transaction(record.chat_id) as connection:
                _ = connection.execute(
                    "UPDATE mute_actions SET status=%s WHERE id=%s AND status IN ('executing', 'releasing')",
                    (status, record.id),
                )
                if status in {"muted", "released", "failed"}:
                    _ = connection.execute(
                        "DELETE FROM member_pending_writes WHERE chat_id=%s AND user_id=%s AND token=%s",
                        (record.chat_id, record.target_id, self._token(record)),
                    )
                if record.kind == "unmute" and status == "released":
                    # Whatever punished this member before is over, and so are its buttons.
                    _ = connection.execute(
                        """
                        UPDATE mute_actions SET status='released'
                        WHERE chat_id=%s AND target_user_id=%s AND id<%s AND kind<>'unmute'
                          AND status IN ('muted', 'executing', 'releasing') AND muted_until > %s
                        """,
                        (record.chat_id, record.target_id, record.id, self._clock().isoformat()),
                    )
        except Exception:
            # The outcome itself is known; recovery settles the stored row from Telegram later.
            logger.exception("chat_mute.status_store_failed record_id=%s status=%s", record.id, status)
        return replace(record, status=status)

    @staticmethod
    def _matches(record: MuteRecord, until: datetime) -> bool:
        return same_expiry(until, record.muted_until)

    @staticmethod
    def _token(record: MuteRecord) -> str:
        return f"mute:{record.id}"

    def later_mute(self, chat_id: int, user_id: int, since: datetime) -> MuteRecord | None:
        """The latest mute ordered after ``since`` that may still be in force."""
        now = self._clock().isoformat()
        row = self._repository.query_one(
            """
            SELECT * FROM mute_actions
            WHERE chat_id=%s AND target_user_id=%s AND created_at >= %s AND muted_until > %s
              AND kind<>'unmute' AND status IN ('muted', 'executing', 'releasing')
            ORDER BY id DESC LIMIT 1
            """,
            (chat_id, user_id, since.isoformat(), now),
        )
        return None if row is None else self._to_record(row)

    def may_still_land(self, record: MuteRecord) -> bool:
        """Whether the request behind this record, a mute or its release, is still that recent."""
        if record.status != "releasing" and self._clock() - record.created_at < _LANDING_WINDOW:
            return True
        return self.is_pending(record.chat_id, record.target_id, self._token(record))

    async def release(
        self, record_id: int, chat_id: int, notice_message_id: int, release_member: MemberReleaser
    ) -> str | None:
        """Lift exactly the mute this notice belongs to; return a refusal, or None when lifted."""
        row = self._repository.query_one(
            "SELECT target_user_id FROM mute_actions WHERE id=%s AND chat_id=%s", (record_id, chat_id)
        )
        if row is None:
            return "解除按钮与处罚记录不匹配，未执行。"
        try:
            async with self.member_lock(chat_id, database_integer(row["target_user_id"])) as lock:
                return await self._release_locked(lock, record_id, notice_message_id, release_member)
        except MemberBusyError:
            return "该成员正在被另一个操作处理，请稍后再试。"

    async def _release_locked(
        self, lock: MemberLock, record_id: int, notice_message_id: int, release_member: MemberReleaser
    ) -> str | None:
        # Everything is read again under the lock: no other mute can slip in from here on.
        row = self._repository.query_one("SELECT * FROM mute_actions WHERE id=%s", (record_id,))
        assert row is not None
        record = await self.settle(self._to_record(row))
        if record.notice_message_id != notice_message_id or record.kind not in {"owner", "report"}:
            return "解除按钮与处罚记录不匹配，未执行。"
        if record.status == "released":
            return "这次禁言已经解除过了。"
        if record.status != "muted":
            return "无法确认这次禁言是否生效，未执行。"
        if self._clock() >= record.muted_until:
            return "这次禁言已经到期，无需解除。"
        newer = self._repository.query_one(
            """
            SELECT kind FROM mute_actions
            WHERE chat_id=%s AND target_user_id=%s AND id>%s AND status<>'failed' ORDER BY id DESC LIMIT 1
            """,
            (record.chat_id, record.target_id, record.id),
        )
        if newer is not None and newer["kind"] == "unmute":
            # Even if its outcome is unclear: a mute seen now may be a different, newer one.
            return "这次禁言之后已有解除操作，这个按钮不再有效；如仍需解除，请在群成员管理里操作。"
        if newer is not None:
            return "该成员已有新的处罚，请使用最新通知里的按钮。"
        if self._active_mute_until is None:
            return "暂时无法确认对方当前状态，未执行。"
        try:
            until = await self._active_mute_until(record.chat_id, record.target_id)
        except Exception:
            logger.warning("chat_mute.release_lookup_failed record_id=%s", record.id, exc_info=True)
            return "暂时无法确认对方当前状态，未执行，请稍后再试。"
        if until is None:
            return "对方当前没有被禁言，无需解除。"
        if not self._matches(record, until):
            return "对方当前的禁言不是这次处罚，未执行。"
        # Not "released" yet: a crash from here on is settled from Telegram, and the button still works.
        if self._repository.execute_write(
            "UPDATE mute_actions SET status='releasing' WHERE id=%s AND status IN ('muted', 'executing')",
            (record.id,),
        ) != 1:
            return "无法确认这次禁言的状态，未执行，请稍后再试。"
        record, error = await self._perform(
            lock, replace(record, status="releasing"),
            lambda: release_member(record.chat_id, record.target_id), "released",
        )
        if record.status == "released":
            return None
        if error is not None:
            raise error
        return "暂时无法确认是否已经解除，请稍后再试。"

    # --- telling the group -------------------------------------------------------------------

    def claim_notice(self, record: MuteRecord) -> str | None:
        """Take the right to send or correct this notice; None while somebody else has it."""
        token, now = secrets.token_hex(16), self._clock()
        claimed = self._repository.execute_write(
            """
            UPDATE mute_actions SET notice_token=%s, notice_lease_until=%s
            WHERE id=%s AND (notified=0 OR notice_status='executing')
              AND (notice_lease_until IS NULL OR notice_lease_until <= %s)
            """,
            (token, (now + _LEASE).isoformat(), record.id, now.isoformat()),
        )
        return token if claimed == 1 else None

    def finish_notice(self, record: MuteRecord, token: str, notice_message_id: int | None) -> None:
        """Store what the group was actually told, which may be ahead of the stored outcome."""
        _ = self._repository.execute_write(
            """
            UPDATE mute_actions SET notified=1, notice_message_id=%s, notice_status=%s, notice_lease_until=NULL
            WHERE id=%s AND notice_token=%s
            """,
            (notice_message_id, record.status, record.id, token),
        )

    def abandon_notice(self, record: MuteRecord, token: str) -> None:
        _ = self._repository.execute_write(
            "UPDATE mute_actions SET notice_lease_until=NULL WHERE id=%s AND notice_token=%s", (record.id, token)
        )

    @staticmethod
    def _in_chats(chat_ids: frozenset[int]) -> tuple[LiteralString, tuple[int, ...]]:
        placeholders: list[LiteralString] = ["%s"] * len(chat_ids)
        return ", ".join(placeholders), tuple(chat_ids)

    def _retry_at(self, attempts: int, wait: timedelta | None = None) -> str:
        delay = min(_FIRST_RETRY * (1 << min(attempts, 10)), _MAX_RETRY)
        return (self._clock() + (delay if wait is None else max(delay, wait))).isoformat()

    def begin_settling(self, record: MuteRecord) -> bool:
        """Take this record's turn before asking Telegram; False if another instance just did.

        Stored first, so that a lookup that fails, hangs or dies cannot be next again right away.
        """
        return self._repository.execute_write(
            """
            UPDATE mute_actions SET settle_attempts=settle_attempts+1, settle_retry_at=%s
            WHERE id=%s AND settle_attempts=%s
            """,
            (self._retry_at(record.settle_attempts), record.id, record.settle_attempts),
        ) == 1

    def begin_notifying(self, record: MuteRecord) -> bool:
        """The same for one background notice."""
        return self._repository.execute_write(
            """
            UPDATE mute_actions SET notice_attempts=notice_attempts+1, notice_retry_at=%s
            WHERE id=%s AND notice_attempts=%s
            """,
            (self._retry_at(record.notice_attempts), record.id, record.notice_attempts),
        ) == 1

    def postpone_notice(self, record: MuteRecord, wait: timedelta) -> None:
        """Respect a pause Telegram asked for when it is longer than our own."""
        _ = self._repository.execute_write(
            "UPDATE mute_actions SET notice_retry_at=%s WHERE id=%s",
            (self._retry_at(record.notice_attempts, wait), record.id),
        )

    def unresolved(self, chat_ids: frozenset[int]) -> list[MuteRecord]:
        if not chat_ids:
            return []
        marks, chats = self._in_chats(chat_ids)
        now = self._clock()
        return [self._to_record(row) for row in self._repository.query_all(
            """
            SELECT * FROM mute_actions
            WHERE status IN ('executing', 'releasing') AND created_at <= %s AND chat_id IN (""" + marks + """)
              AND (settle_retry_at IS NULL OR settle_retry_at <= %s)
            ORDER BY COALESCE(settle_retry_at, created_at), id LIMIT %s
            """,
            ((now - _SETTLE_AFTER).isoformat(), *chats, now.isoformat(), _RECOVERY_BATCH),
        )]

    def owed_notices(self, chat_ids: frozenset[int]) -> list[MuteRecord]:
        """Notices never confirmed as sent, and ones that reported an outcome known only later."""
        if not chat_ids:
            return []
        marks, chats = self._in_chats(chat_ids)
        now = self._clock()
        return [self._to_record(row) for row in self._repository.query_all(
            """
            SELECT * FROM mute_actions
            WHERE created_at > %s AND kind<>'checkin' AND chat_id IN (""" + marks + """)
              AND (notice_lease_until IS NULL OR notice_lease_until <= %s)
              AND (notice_retry_at IS NULL OR notice_retry_at <= %s)
              AND ((notified=0 AND created_at <= %s)
                   OR (notified=1 AND notice_status='executing' AND status IN ('muted', 'failed', 'released', 'unknown')))
            ORDER BY COALESCE(notice_retry_at, created_at), id LIMIT %s
            """,
            (
                (now - _RECOVERY_WINDOW).isoformat(), *chats, now.isoformat(), now.isoformat(),
                (now - _NOTICE_OVERDUE_AFTER).isoformat(), _RECOVERY_BATCH,
            ),
        )]
