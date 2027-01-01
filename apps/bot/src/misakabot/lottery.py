"""Button-only group lotteries that favour established members over throwaway accounts.

Eligibility is evaluated strictly on history from *before* the announcement, so neither
joining nor chatting after seeing a lottery helps. Entrants are rechecked at draw time.

A lottery moves open -> sealed -> drawn, or open -> cancelled. Every transition is one
guarded database transaction, so several Bot instances can run the same steps: one wins and
the others change nothing. Telegram is only called outside transactions, and whatever it
still owes (card, result, claim notice) is stored so a restart can finish it.

Database work runs on a few dedicated threads: a burst of clicks queues there instead of
holding up the event loop that serves every other message.
"""

from __future__ import annotations

import asyncio
import html
import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from functools import partial
from time import monotonic
from typing import Literal, LiteralString, ParamSpec, Protocol, TypeVar
from zoneinfo import ZoneInfo

from aiogram import Bot
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .checkin import is_checkin_trigger, strip_bot_address
from .gateway import sanitize_display_name
from .database import DatabaseConnection
from .database import database_integer
from .repository import AuditRepository
from .verification_store import GONE_MEMBERS

P = ParamSpec("P")
T = TypeVar("T")

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

MIN_JOINED_DAYS = 7
MIN_ACTIVE_DAYS = 3
ACTIVITY_WINDOW_DAYS = 30
CLAIM_HOURS = 48
MAX_WINNERS = 50
MAX_PRIZE_CHARS = 100
MAX_DESCRIPTION_CHARS = 1000
MIN_DURATION = timedelta(minutes=10)
MAX_DURATION = timedelta(days=30)
CARD_REFRESH_SECONDS = 10.0
MAX_TARGET_ENTRIES = 200_000  # Telegram's own supergroup size limit
SEND_TIMEOUT_SECONDS = 30
# Longer than any send, so a second instance only takes over from a crashed one.
SEND_LEASE = timedelta(minutes=2)
MAX_NOTICE_BACKOFF_MINUTES = 60
RESULT_RETRY_SECONDS = 30
# For refusals that somebody has to fix first, such as missing rights.
RESULT_REJECTED_RETRY_SECONDS = 600
SELECTION_ATTEMPTS = 5
# Also the most database connections lottery clicks can hold at once.
DATABASE_THREADS = 4
NOTICES_PER_LIST = 10  # stays well below Telegram's message limit

JOIN_CALLBACK_PREFIX = "lottery_join:"
CLAIM_CALLBACK_PREFIX = "lottery_claim:"

USAGE = (
    "用法：/lottery <名额> <时长或人数> <奖品>\n"
    "满人开奖：/lottery 3 100人 VPS 一台（第 100 人报名后立即抽 3 人）\n"
    "定时开奖：/lottery 3 2h VPS 一台（2 小时后抽 3 人）\n"
    "奖品描述：第一行写奖品名（最多 100 字），换行后可附详细说明（最多 1000 字，保留换行）。\n"
    "时长支持 30m、2h、3d（10 分钟到 30 天），名额 1 到 50。\n"
    "取消报名中的抽奖：/lottery cancel\n"
    "查看并补发未送达的领奖通知：/lottery notify\n"
    "报名卡或开奖结果被删时重新发送：/lottery repost"
)

_RESULT_CHANGED = "UPDATE lotteries SET result_version=result_version+1 WHERE id=%s"
# Checked again inside the write that names a winner: other lookups may have taken a while.
_STILL_ELIGIBLE: LiteralString = """
    NOT EXISTS (SELECT 1 FROM blocked_indicators
                WHERE indicator_type='telegram_user_id' AND indicator_value=%s)
    AND NOT EXISTS (SELECT 1 FROM member_joins WHERE chat_id=%s AND user_id=%s AND joined_at > %s)
    AND NOT EXISTS (SELECT 1 FROM member_onboarding WHERE chat_id=%s AND user_id=%s AND joined_at > %s)
    AND NOT EXISTS (""" + GONE_MEMBERS + """ AND d.user_id=%s)
"""
_ALREADY_OPEN = "本群已有报名中的抽奖，请等它开奖，或先用 /lottery cancel 取消。"

_DURATION_RE = re.compile(r"([0-9]{1,5})(m|分钟|分|h|小时|d|天)", re.IGNORECASE)
_TARGET_RE = re.compile(r"([0-9]{1,7})人")
_CHATTER_RE = re.compile(r"(?:我要?)?(?:参加|参与)?(?:抽奖|参加|参与)[了啦呀啊吧\s!！。.~～]*")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


class LotteryGateway(Protocol):
    async def is_member_in_good_standing(self, chat_id: int, user_id: int) -> bool: ...


class LotteryError(ValueError):
    """A user-facing reason why a management command was rejected."""


@dataclass(frozen=True)
class LotteryPlan:
    winner_count: int
    duration: timedelta | None
    prize: str
    target_entries: int | None = None
    description: str = ""


@dataclass(frozen=True)
class Lottery:
    id: int
    chat_id: int
    message_id: int | None
    result_message_id: int | None
    prize: str
    winner_count: int
    created_by: int
    status: str
    created_at: datetime
    # Exactly one of these is set: a timed lottery has a deadline, a target lottery a size.
    ends_at: datetime | None
    target_entries: int | None
    round: int
    activity_frozen: bool
    announced: bool
    # Raised with every change the result message must show.
    result_version: int
    entry_count: int
    card_attempts: int
    # How often a late edit put the join button back after the lottery had ended.
    card_reopened: int
    description: str = ""


@dataclass(frozen=True)
class Entry:
    user_id: int
    display_name: str
    username: str | None
    status: str
    notice_status: str | None = None
    claim_expires_at: datetime | None = None


def parse_lottery_command(argument: str) -> LotteryPlan:
    normalized = argument.replace("\r\n", "\n").replace("\r", "\n").strip()
    first_line, _, raw_description = normalized.partition("\n")
    parts = first_line.split(maxsplit=2)
    if len(parts) != 3:
        raise LotteryError(USAGE)
    raw_count, raw_duration, raw_prize = parts
    match = _DURATION_RE.fullmatch(raw_duration)
    if not (raw_count.isascii() and raw_count.isdigit()) or len(raw_count) > 4:
        raise LotteryError(USAGE)
    winner_count = int(raw_count)
    if not 1 <= winner_count <= MAX_WINNERS:
        raise LotteryError(f"中奖名额必须在 1 到 {MAX_WINNERS} 之间。")
    prize = " ".join(raw_prize.split())
    if len(prize) > MAX_PRIZE_CHARS:
        raise LotteryError(f"奖品名称不能超过 {MAX_PRIZE_CHARS} 个字；详细描述请换行写在第二行起。")
    desc_lines = [line.rstrip() for line in raw_description.splitlines()]
    while desc_lines and not desc_lines[0]:
        _ = desc_lines.pop(0)
    while desc_lines and not desc_lines[-1]:
        _ = desc_lines.pop()
    description = _BLANK_LINES_RE.sub("\n\n", "\n".join(desc_lines))
    if len(description) > MAX_DESCRIPTION_CHARS:
        raise LotteryError(f"奖品描述不能超过 {MAX_DESCRIPTION_CHARS} 个字。")
    if raw_duration.endswith("人"):
        target_match = _TARGET_RE.fullmatch(raw_duration)
        target = int(target_match.group(1)) if target_match else 0
        if not 1 <= target <= MAX_TARGET_ENTRIES:
            raise LotteryError(f"满员人数必须是 1 到 {MAX_TARGET_ENTRIES} 之间的整数，例如 100人。")
        if target < winner_count:
            raise LotteryError(f"满员人数（{target} 人）不能小于中奖名额（{winner_count} 人）。")
        return LotteryPlan(winner_count, None, prize, target, description)
    if match is None:
        raise LotteryError(USAGE)
    amount, unit = int(match.group(1)), match.group(2).casefold()
    if unit in {"d", "天"}:
        duration = timedelta(days=amount)
    elif unit in {"h", "小时"}:
        duration = timedelta(hours=amount)
    else:
        duration = timedelta(minutes=amount)
    if not MIN_DURATION <= duration <= MAX_DURATION:
        raise LotteryError("抽奖时长必须在 10 分钟到 30 天之间。")
    return LotteryPlan(winner_count, duration, prize, description=description)


def is_lottery_chatter(text: str) -> bool:
    """Match only bare "抽奖/参加" posts, never sentences that merely mention them."""
    return bool(_CHATTER_RE.fullmatch(text.strip()))


def _is_real_message(text: str, bot_username: str | None) -> bool:
    """Stickers, commands, check-ins and lottery chatter are too cheap to prove activity."""
    cleaned = strip_bot_address(text, bot_username)
    return bool(cleaned) and not (
        cleaned.startswith("/")
        or is_checkin_trigger(text, bot_username=bot_username)
        or is_checkin_trigger(cleaned, bot_username=bot_username)
        or is_lottery_chatter(cleaned)
    )


def _as_datetime(value: object) -> datetime:
    parsed = value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _is_lost_message(error: TelegramBadRequest) -> bool:
    detail = str(error).casefold()
    return any(text in detail for text in (
        "message to edit not found", "message can't be edited", "message_id_invalid"
    ))


def _optional_int(value: object) -> int | None:
    return None if value is None else database_integer(value)


class LotteryService:
    def __init__(
        self,
        bot: Bot,
        repository: AuditRepository,
        gateway: LotteryGateway,
        *,
        timezone_name: str = "Asia/Shanghai",
        bot_username: str | None = None,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        refresh_seconds: float = CARD_REFRESH_SECONDS,
        allowed_group_ids: frozenset[int] | None = None,
    ) -> None:
        # Groups the Bot currently serves; None means every group.
        self._allowed_group_ids: frozenset[int] | None = allowed_group_ids
        self._pauses_synced: bool = False
        self._extended: set[int] = set()  # open lotteries whose card shows an outdated draw time
        self._bot: Bot = bot
        self._repository: AuditRepository = repository
        self._gateway: LotteryGateway = gateway
        self._tz: ZoneInfo = ZoneInfo(timezone_name)
        self._bot_username: str | None = bot_username
        self._clock: Callable[[], datetime] = clock
        self._refresh_seconds: float = refresh_seconds
        self._refresh_tasks: dict[int, asyncio.Task[None]] = {}
        self._last_refresh: dict[int, float] = {}
        # History before the announcement is frozen, so a rejection stays valid for that lottery.
        self._rejections: dict[int, dict[int, str]] = {}
        self._run_lock: asyncio.Lock = asyncio.Lock()
        self._work: asyncio.Event = asyncio.Event()
        self._threads: ThreadPoolExecutor = ThreadPoolExecutor(DATABASE_THREADS, thread_name_prefix="lottery")

    async def _db(self, work: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
        return await asyncio.get_running_loop().run_in_executor(self._threads, partial(work, *args, **kwargs))

    def close(self) -> None:
        """Cancel pending card refresh timers and release database worker threads."""
        for task in list(self._refresh_tasks.values()):
            _ = task.cancel()
        self._refresh_tasks.clear()
        self._threads.shutdown(wait=False)

    def wake(self) -> None:
        """Let the background worker run now instead of at its next poll."""
        self._work.set()

    async def wait_for_work(self, timeout_seconds: float) -> None:
        try:
            _ = await asyncio.wait_for(self._work.wait(), timeout_seconds)
        except TimeoutError:
            pass
        self._work.clear()

    # --- storage -----------------------------------------------------------------

    @staticmethod
    def _to_lottery(row: dict[str, object]) -> Lottery:
        return Lottery(
            id=database_integer(row["id"]),
            chat_id=database_integer(row["chat_id"]),
            message_id=_optional_int(row["message_id"]),
            result_message_id=_optional_int(row["result_message_id"]),
            prize=str(row["prize"]),
            winner_count=database_integer(row["winner_count"]),
            created_by=database_integer(row["created_by"]),
            status=str(row["status"]),
            created_at=_as_datetime(row["created_at"]),
            ends_at=None if row["ends_at"] is None else _as_datetime(row["ends_at"]),
            target_entries=_optional_int(row["target_entries"]),
            round=database_integer(row["round"]),
            activity_frozen=bool(row["activity_frozen"]),
            announced=bool(row["announced"]),
            result_version=database_integer(row["result_version"]),
            entry_count=database_integer(row["entry_count"]),
            card_attempts=database_integer(row["card_attempts"]),
            card_reopened=database_integer(row["card_reopened"]),
            description=str(row["prize_description"] or ""),
        )

    def _get(self, lottery_id: int) -> Lottery | None:
        row = self._repository.query_one("SELECT * FROM lotteries WHERE id=%s", (lottery_id,))
        return self._to_lottery(row) if row else None

    def open_lottery(self, chat_id: int) -> Lottery | None:
        row = self._repository.query_one(
            "SELECT * FROM lotteries WHERE chat_id=%s AND status='open'", (chat_id,)
        )
        return self._to_lottery(row) if row else None

    def is_accepting(self, chat_id: int) -> bool:
        lottery = self.open_lottery(chat_id)
        return lottery is not None and (lottery.ends_at is None or lottery.ends_at > self._clock())

    def _entries(self, lottery_id: int) -> list[Entry]:
        """Everyone the result has to mention: winners, past and present."""
        rows = self._repository.query_all(
            """
            SELECT user_id, display_name, username, status, notice_status, claim_expires_at FROM lottery_entries
            WHERE lottery_id=%s AND status IN ('won', 'claimed', 'expired') ORDER BY won_at, user_id
            """,
            (lottery_id,),
        )
        return [self._to_entry(row) for row in rows]

    def _entry(self, lottery_id: int, user_id: int) -> Entry | None:
        row = self._repository.query_one(
            """
            SELECT user_id, display_name, username, status, notice_status, claim_expires_at FROM lottery_entries
            WHERE lottery_id=%s AND user_id=%s
            """,
            (lottery_id, user_id),
        )
        return self._to_entry(row) if row else None

    @staticmethod
    def _to_entry(row: dict[str, object]) -> Entry:
        return Entry(
            database_integer(row["user_id"]), str(row["display_name"]),
            str(row["username"]) if row["username"] else None, str(row["status"]),
            str(row["notice_status"]) if row["notice_status"] else None,
            _as_datetime(row["claim_expires_at"]) if row["claim_expires_at"] is not None else None,
        )

    def _entry_count(self, lottery_id: int) -> int:
        row = self._repository.query_one(
            "SELECT entry_count AS total FROM lotteries WHERE id=%s", (lottery_id,)
        )
        return database_integer(row["total"]) if row else 0

    # --- eligibility -------------------------------------------------------------

    def _count_active_days(self, chat_id: int, announced: datetime) -> dict[int, int]:
        rows = self._repository.query_all(
            """
            SELECT user_id, created_at, raw_text FROM moderation_events
            WHERE chat_id=%s AND created_at >= %s AND created_at < %s AND action IN ('allow', 'release')
            """,
            (chat_id, (announced - timedelta(days=ACTIVITY_WINDOW_DAYS)).isoformat(), announced.isoformat()),
        )
        days: dict[int, set[date]] = {}
        for row in rows:
            if _is_real_message(str(row["raw_text"]), self._bot_username):
                days.setdefault(database_integer(row["user_id"]), set()).add(
                    _as_datetime(row["created_at"]).astimezone(self._tz).date()
                )
        return {user_id: len(active) for user_id, active in days.items()}

    @staticmethod
    def _store_activity(connection: DatabaseConnection, lottery_id: int, active_days: dict[int, int]) -> None:
        connection.execute_many(
            """
            INSERT INTO lottery_activity(lottery_id, user_id, active_days) VALUES (%s, %s, %s)
            ON CONFLICT(lottery_id, user_id) DO NOTHING
            """,
            [(lottery_id, user_id, days) for user_id, days in active_days.items()],
        )

    def _freeze_legacy_activity(self, lottery: Lottery) -> None:
        """Give a lottery opened by an older release the same fixed snapshot, once."""
        active_days = self._count_active_days(lottery.chat_id, lottery.created_at)
        with self._repository.write_transaction(lottery.chat_id) as connection:
            if connection.execute(
                "UPDATE lotteries SET activity_frozen=1 WHERE id=%s AND activity_frozen=0", (lottery.id,)
            ).rowcount == 1:
                self._store_activity(connection, lottery.id, active_days)

    def ineligible_reason(self, lottery: Lottery, user_id: int) -> str | None:
        if not lottery.activity_frozen:
            self._freeze_legacy_activity(lottery)
        # One round trip for everything a click needs; the slow history scan is only a fallback.
        row = self._repository.query_one(
            """
            SELECT
                (SELECT 1 FROM blocked_indicators
                 WHERE indicator_type='telegram_user_id' AND indicator_value=%s) AS blocked,
                (SELECT joined_at FROM member_joins WHERE chat_id=%s AND user_id=%s) AS joined,
                (SELECT joined_at FROM member_onboarding WHERE chat_id=%s AND user_id=%s) AS onboarded,
                (SELECT first_message_at FROM member_first_observations
                 WHERE chat_id=%s AND user_id=%s) AS first_message,
                (SELECT first_seen_at FROM group_members WHERE chat_id=%s AND user_id=%s) AS first_seen,
                (SELECT active_days FROM lottery_activity WHERE lottery_id=%s AND user_id=%s) AS active_days,
                (""" + GONE_MEMBERS + """ AND d.user_id=%s) AS gone
            """,
            (str(user_id), *(lottery.chat_id, user_id) * 4, lottery.id, user_id, lottery.chat_id, user_id),
        )
        assert row is not None
        if row["blocked"] is not None:
            return "你目前不符合参加条件。"
        if row["gone"] is not None:  # not remembered as final: the report of a join may be on its way
            return f"记录显示你已离开本群，不能参加；重新入群后需满 {MIN_JOINED_DAYS} 天才能参加之后的抽奖。"
        # The latest confirmed join counts; observations only for members who joined untracked.
        confirmed = [_as_datetime(row[key]) for key in ("joined", "onboarded") if row[key] is not None]
        observed = [_as_datetime(row[key]) for key in ("first_message", "first_seen") if row[key] is not None]
        since = max(confirmed) if confirmed else min(observed, default=None)
        cutoff = self._join_cutoff(lottery.created_at)
        if not confirmed and (since is None or since > cutoff):
            since = self._first_event(lottery.chat_id, user_id) or since
        reason: str | None = None
        active_days = 0 if row["active_days"] is None else database_integer(row["active_days"])
        if since is None or since > cutoff:
            reason = f"需要在抽奖发布前入群满 {MIN_JOINED_DAYS} 天，下次再来吧～"
        elif active_days < MIN_ACTIVE_DAYS:
            reason = (
                f"需要在抽奖发布前 {ACTIVITY_WINDOW_DAYS} 天内至少有 {MIN_ACTIVE_DAYS} 天发过言（签到、贴纸不算），"
                f"你目前是 {active_days} 天。现在补发言不计入本次哦～"
            )
        if reason is not None:
            if lottery.id not in self._rejections and len(self._rejections) >= 32:
                _ = self._rejections.pop(next(iter(self._rejections)), None)
            self._rejections.setdefault(lottery.id, {})[user_id] = reason
        return reason

    @staticmethod
    def _join_cutoff(created_at: datetime) -> datetime:
        return created_at - timedelta(days=MIN_JOINED_DAYS)

    def _first_event(self, chat_id: int, user_id: int) -> datetime | None:
        row = self._repository.query_one(
            "SELECT MIN(created_at) AS seen FROM moderation_events WHERE chat_id=%s AND user_id=%s",
            (chat_id, user_id),
        )
        return None if row is None or row["seen"] is None else _as_datetime(row["seen"])

    def _lost_eligibility(self, lottery: Lottery, user_id: int) -> bool:
        """Blocked, gone, or left and joined again since entering: seniority then starts over."""
        row = self._repository.query_one(
            "SELECT 1 AS eligible WHERE" + _STILL_ELIGIBLE, self._eligibility_parameters(lottery, user_id)
        )
        return row is None

    def _eligibility_parameters(self, lottery: Lottery, user_id: int) -> tuple[object, ...]:
        cutoff = self._join_cutoff(lottery.created_at).isoformat()
        member = lottery.chat_id, user_id
        return str(user_id), *member, cutoff, *member, cutoff, *member

    def _eligible_limit(self, chat_id: int, announced: datetime, active_days: dict[int, int]) -> int:
        """Most members who can ever enter; the snapshot is fixed, so this never grows later."""
        cutoff = self._join_cutoff(announced)
        blocked = {
            str(row["indicator_value"]) for row in self._repository.query_all(
                "SELECT indicator_value FROM blocked_indicators WHERE indicator_type='telegram_user_id'"
            )
        }
        # Whoever has left cannot enter, and starts over after coming back.
        gone = {
            database_integer(row["user_id"]) for row in self._repository.query_all(GONE_MEMBERS, (chat_id,))
        }
        confirmed: dict[int, datetime] = {}
        observed: dict[int, datetime] = {}
        sources: tuple[tuple[dict[int, datetime], Callable[[datetime, datetime], datetime], LiteralString], ...] = (
            (confirmed, max, "SELECT user_id, joined_at AS seen FROM member_joins WHERE chat_id=%s"),
            (confirmed, max, "SELECT user_id, joined_at AS seen FROM member_onboarding WHERE chat_id=%s"),
            (observed, min, "SELECT user_id, first_message_at AS seen FROM member_first_observations WHERE chat_id=%s"),
            (observed, min, "SELECT user_id, first_seen_at AS seen FROM group_members WHERE chat_id=%s"),
        )
        for known, choose, query in sources:
            for row in self._repository.query_all(query, (chat_id,)):
                if row["seen"] is not None:
                    user_id, seen = database_integer(row["user_id"]), _as_datetime(row["seen"])
                    known[user_id] = choose(known.get(user_id, seen), seen)
        candidates = [
            user_id for user_id, days in active_days.items()
            if days >= MIN_ACTIVE_DAYS and str(user_id) not in blocked and user_id not in gone
        ]
        if any(
            user_id not in confirmed and (user_id not in observed or observed[user_id] > cutoff)
            for user_id in candidates
        ):
            # One scan for everybody without an early observation, not one query each.
            for row in self._repository.query_all(
                "SELECT user_id, MIN(created_at) AS seen FROM moderation_events WHERE chat_id=%s GROUP BY user_id",
                (chat_id,),
            ):
                user_id, seen = database_integer(row["user_id"]), _as_datetime(row["seen"])
                observed[user_id] = min(observed.get(user_id, seen), seen)
        known_since = {**observed, **confirmed}
        return sum(user_id in known_since and known_since[user_id] <= cutoff for user_id in candidates)

    # --- commands and buttons ----------------------------------------------------

    def _recorded(
        self, connection: DatabaseConnection, chat_id: int, command_id: int | None
    ) -> tuple[int | None, str | None] | None:
        """What an administrator's command already did, if Telegram delivers it a second time."""
        if command_id is None:
            return None
        row = connection.execute(
            "SELECT lottery_id, refusal FROM lottery_commands WHERE chat_id=%s AND message_id=%s",
            (chat_id, command_id),
        ).fetchone()
        return None if row is None else (_optional_int(row[0]), None if row[1] is None else str(row[1]))

    def _record_command(
        self, connection: DatabaseConnection, chat_id: int, command_id: int | None, action: str,
        lottery_id: int | None, refusal: str | None = None,
    ) -> None:
        """Belongs into the transaction of the command's own effect; the first outcome stands."""
        if command_id is not None:
            _ = connection.execute(
                """
                INSERT INTO lottery_commands(chat_id, message_id, action, lottery_id, refusal, created_at)
                VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT(chat_id, message_id) DO NOTHING
                """,
                (chat_id, command_id, action, lottery_id, refusal, self._clock().isoformat()),
            )

    async def create(self, chat_id: int, created_by: int, plan: LotteryPlan, *, command_id: int | None = None) -> None:
        """Open a lottery once per command message; a repeated delivery changes nothing."""
        if await self._db(self._seal_due):
            self.wake()  # a finished timed lottery must not block the next one or wait 30s to draw
        now = self._clock()
        lottery_id = await self._db(self._insert, chat_id, created_by, plan, now, command_id)
        if lottery_id is None:
            return  # the worker finishes whatever the first delivery left open
        lottery = await self._db(self._get, lottery_id)
        assert lottery is not None
        try:
            await self._post_card(lottery)
        except Exception:
            # Never leave an invisible lottery blocking the group; the command may be tried again.
            await self._db(self._withdraw, lottery, command_id)
            raise
        logger.info(
            "lottery.created lottery_id=%s chat_id=%s actor_user_id=%s winners=%s ends_at=%s target=%s",
            lottery.id, chat_id, created_by, plan.winner_count, lottery.ends_at, lottery.target_entries,
        )

    def _withdraw(self, lottery: Lottery, command_id: int | None) -> None:
        with self._repository.write_transaction(lottery.chat_id) as connection:
            withdrawn = connection.execute(
                "UPDATE lotteries SET status='cancelled' WHERE id=%s AND status='open' AND message_id IS NULL",
                (lottery.id,),
            ).rowcount
            # Cancelled by an administrator or already visible: then the command has been carried out.
            if withdrawn == 1:
                _ = connection.execute(
                    "DELETE FROM lottery_commands WHERE chat_id=%s AND message_id=%s AND lottery_id=%s",
                    (lottery.chat_id, command_id, lottery.id),
                )

    def _insert(
        self, chat_id: int, created_by: int, plan: LotteryPlan, now: datetime, command_id: int | None
    ) -> int | None:
        """Store the lottery, its command and fixed activity snapshot; None if already done."""
        with self._repository.write_transaction(chat_id) as connection:
            done = self._recorded(connection, chat_id, command_id)
        if done is not None:
            if done[1] is not None:
                raise LotteryError(done[1])
            return None
        try:
            return self._insert_new(chat_id, created_by, plan, now, command_id)
        except LotteryError as error:
            # Refused for good: a late second delivery must not open one after all.
            with self._repository.write_transaction(chat_id) as connection:
                done = self._recorded(connection, chat_id, command_id)
                if done is None:
                    self._record_command(connection, chat_id, command_id, "create", None, str(error))
            if done is not None and done[1] is None:
                return None  # another delivery of this command opened it meanwhile
            raise

    def _insert_new(
        self, chat_id: int, created_by: int, plan: LotteryPlan, now: datetime, command_id: int | None
    ) -> int | None:
        if self.open_lottery(chat_id) is not None:
            raise LotteryError(_ALREADY_OPEN)
        active_days = self._count_active_days(chat_id, now)
        if plan.target_entries is not None:
            limit = self._eligible_limit(chat_id, now, active_days)
            if limit < plan.target_entries:
                raise LotteryError(
                    f"凑不满 {plan.target_entries} 人：按发布前的入群和发言记录，本群最多 {limit} 人符合参加条件，"
                    + "发布后也不会增加。请"
                    + (f"把满员人数调到 {limit} 或更少，或" if limit >= plan.winner_count else "")
                    + "改用定时开奖，例如 /lottery 1 2h 奖品。"
                )
        with self._repository.write_transaction(chat_id) as connection:
            # Again, together with the insert: another delivery may have finished since the first look.
            done = self._recorded(connection, chat_id, command_id)
            if done is not None:
                if done[1] is not None:
                    raise LotteryError(done[1])
                return None
            if connection.execute(
                """
                INSERT INTO lotteries(
                    chat_id, prize, prize_description, winner_count, created_by, status, created_at, ends_at,
                    target_entries, announced, activity_frozen
                ) VALUES (%s, %s, %s, %s, %s, 'open', %s, %s, %s, 0, 1)
                ON CONFLICT DO NOTHING
                """,
                (
                    chat_id, plan.prize, plan.description, plan.winner_count, created_by, now.isoformat(),
                    None if plan.duration is None else (now + plan.duration).isoformat(),
                    plan.target_entries,
                ),
            ).rowcount != 1:
                raise LotteryError(_ALREADY_OPEN)
            row = connection.execute(
                "SELECT id FROM lotteries WHERE chat_id=%s AND status='open'", (chat_id,)
            ).fetchone()
            assert row is not None
            lottery_id = database_integer(row[0])
            self._store_activity(connection, lottery_id, active_days)
            self._record_command(connection, chat_id, command_id, "create", lottery_id)
        return lottery_id

    async def _post_card(self, lottery: Lottery) -> None:
        sent = await self._bot.send_message(
            lottery.chat_id, self._card_text(lottery, await self._db(self._entry_count, lottery.id)),
            parse_mode=ParseMode.HTML, reply_markup=self._join_keyboard(lottery.id),
            request_timeout=SEND_TIMEOUT_SECONDS,
        )
        current = await self._db(self._bind_card, lottery, sent.message_id)
        if current is None:  # somebody else posted the card meanwhile
            try:
                _ = await self._bot.delete_message(lottery.chat_id, sent.message_id)
            except Exception:
                await self._strip_buttons(lottery.chat_id, sent.message_id)
            return
        if lottery.message_id is not None:
            await self._strip_buttons(lottery.chat_id, lottery.message_id)
        if current.status != "open":
            try:
                await self._close_card(current)
            except Exception as error:
                self.wake()  # still marked as not closed, so the worker repeats it
                logger.info("lottery.card_close_deferred lottery_id=%s reason=%s", lottery.id, error)

    def _bind_card(self, lottery: Lottery, message_id: int) -> Lottery | None:
        """Make this the lottery's one card, even if it closed while the card was being sent."""
        now = self._clock().isoformat()
        if self._repository.execute_write(
            # A first card confirmed only after the deadline never took an entry, so nothing is drawn.
            """
            UPDATE lotteries SET
                unopened_notice=CASE WHEN message_id IS NULL AND status='open' AND ends_at <= %s THEN 1
                                     ELSE unopened_notice END,
                status=CASE WHEN message_id IS NULL AND status='open' AND ends_at <= %s THEN 'cancelled'
                            ELSE status END,
                message_id=%s, card_closed=0
            WHERE id=%s AND COALESCE(message_id, 0)=%s
            """,
            (now, now, message_id, lottery.id, lottery.message_id or 0),
        ) != 1:
            return None
        return self._get(lottery.id)

    async def repost(self, chat_id: int, *, command_id: int | None = None) -> None:
        """Send the entry card and unclaimed results again after somebody deleted them."""
        _ = await self._db(self._seal_due)
        lottery_id, refusal = await self._db(self._owe_repost, chat_id, command_id)
        if refusal is not None:
            raise LotteryError(refusal)
        self.wake()  # whatever cannot be sent right now is still owed
        if lottery_id is not None:
            await self._replace_card(lottery_id)

    def _owe_repost(self, chat_id: int, command_id: int | None) -> tuple[int | None, str | None]:
        """Store everything one repost command owes, so a second delivery cannot extend claims again."""
        now = self._clock().isoformat()
        with self._repository.write_transaction(chat_id) as connection:
            done = self._recorded(connection, chat_id, command_id)
            if done is not None:
                return done
            results = connection.execute(
                """
                SELECT id FROM lotteries WHERE chat_id=%s AND status='drawn' AND announced=1 AND id IN (
                    SELECT lottery_id FROM lottery_entries WHERE status='won' AND claim_expires_at > %s
                )
                """,
                (chat_id, now),
            ).fetchall()
            for row in results:
                _ = self._reopen_result(connection, database_integer(row[0]), self._clock())
            card = connection.execute(
                "SELECT id, message_id FROM lotteries WHERE chat_id=%s AND status='open'", (chat_id,)
            ).fetchone()
            lottery_id, refusal = None, None
            if card is not None and card[1] is not None:
                lottery_id = database_integer(card[0])
                self._owe_card(connection, lottery_id, database_integer(card[1]), now)
            elif not results:
                refusal = (
                    "报名卡正在发送，请稍候。" if card is not None
                    else "没有可以重新发送的抽奖：既没有报名中的抽奖，也没有等待领奖的结果。"
                )
            self._record_command(connection, chat_id, command_id, "repost", lottery_id, refusal)
        return lottery_id, refusal

    @staticmethod
    def _owe_card(connection: DatabaseConnection, lottery_id: int, lost_id: int, now: str) -> None:
        """Owe a new entry card for exactly the lost one; binding any other card settles it."""
        _ = connection.execute(
            """
            UPDATE lotteries SET card_lost_id=%s, card_retry_at=%s, card_attempts=0
            WHERE id=%s AND status='open' AND message_id=%s
            """,
            (lost_id, now, lottery_id, lost_id),
        )

    @staticmethod
    def _reopen_result(connection: DatabaseConnection, lottery_id: int, now: datetime) -> bool:
        """Owe this round's announcement again: same winners, and nothing already claimed changes.

        Nobody can tell how long the result was missing, so open claims get their full time again.
        False if a claim has run out: the redraw it owes posts a new result anyway, and posting
        this round again would offer a prize that is already gone.
        """
        if connection.execute(
            "SELECT 1 FROM lottery_entries WHERE lottery_id=%s AND status='won' AND claim_expires_at <= %s",
            (lottery_id, now.isoformat()),
        ).fetchone() is not None:
            _ = connection.execute(
                """
                UPDATE lottery_entries SET claim_expires_at=%s
                WHERE lottery_id=%s AND status='won' AND claim_expires_at > %s
                """,
                ((now + timedelta(hours=CLAIM_HOURS)).isoformat(), lottery_id, now.isoformat()),
            )
            return False
        _ = connection.execute(
            """
            UPDATE lotteries SET announced=0, announce_token=NULL, announce_lease_until=NULL,
                result_token=NULL, result_lease_until=NULL
            WHERE id=%s
            """,
            (lottery_id,),
        )
        _ = connection.execute(
            """
            UPDATE lottery_entries SET claim_expires_at=NULL
            WHERE lottery_id=%s AND status='won' AND claim_expires_at > %s
            """,
            (lottery_id, now.isoformat()),
        )
        return True

    def _reopen_lost_result(self, lottery: Lottery, token: str) -> bool:
        with self._repository.write_transaction(lottery.chat_id) as connection:
            if connection.execute(
                """
                SELECT 1 FROM lotteries
                WHERE id=%s AND announced=1 AND result_token=%s AND result_message_id=%s
                """,
                (lottery.id, token, lottery.result_message_id),
            ).fetchone() is None:
                return False
            return self._reopen_result(connection, lottery.id, self._clock())

    async def cancel(self, chat_id: int, actor_user_id: int, *, command_id: int | None = None) -> None:
        if await self._db(self._seal_due):
            self.wake()
        lottery_id, refusal = await self._db(self._cancel_open, chat_id, command_id)
        if lottery_id is None:
            raise LotteryError(refusal or "没有执行。")
        logger.info("lottery.cancelled lottery_id=%s actor_user_id=%s", lottery_id, actor_user_id)
        cancelled = await self._db(self._get, lottery_id)
        assert cancelled is not None
        try:
            await self._close_card(cancelled)
        except Exception as error:
            logger.info("lottery.card_close_deferred lottery_id=%s reason=%s", lottery_id, error)

    def _cancel_open(self, chat_id: int, command_id: int | None) -> tuple[int | None, str | None]:
        """Cancel the lottery open now; a repeated command only ever means the one it cancelled."""
        with self._repository.write_transaction(chat_id) as connection:
            done = self._recorded(connection, chat_id, command_id)
            if done is not None:
                return done
            row = connection.execute(
                "SELECT id FROM lotteries WHERE chat_id=%s AND status='open'", (chat_id,)
            ).fetchone()
            lottery_id = None if row is None else database_integer(row[0])
            refusal: str | None = None
            if lottery_id is None or connection.execute(
                """
                UPDATE lotteries SET status='cancelled'
                WHERE id=%s AND status='open' AND (ends_at IS NULL OR ends_at > %s)
                """,
                (lottery_id, self._clock().isoformat()),  # read here, after any wait for the lock
            ).rowcount != 1:
                lottery_id = None
                refusal = "本群没有报名中的抽奖；已满员或到点的抽奖正在开奖，不能取消。"
            self._record_command(connection, chat_id, command_id, "cancel", lottery_id, refusal)
        return lottery_id, refusal

    async def join(
        self, lottery_id: int, chat_id: int, user_id: int, display_name: str, username: str | None,
        card_message_id: int,
    ) -> str:
        """Enter once and return the private popup text."""
        text, outcome = await self._db(
            self._try_join, lottery_id, chat_id, user_id, display_name, username, card_message_id
        )
        # Asyncio objects may only be touched here, never on the database threads.
        if outcome == "sealed":
            self.wake()
        elif outcome == "entered":
            self._schedule_refresh(lottery_id)
        return text

    def _try_join(
        self, lottery_id: int, chat_id: int, user_id: int, display_name: str, username: str | None,
        card_message_id: int,
    ) -> tuple[str, Literal["entered", "sealed"] | None]:
        lottery = self._get(lottery_id)
        now = self._clock()
        if lottery is None or lottery.chat_id != chat_id:
            return "抽奖不存在。", None
        if lottery.message_id is None and lottery.status == "open":
            return "报名卡片还在准备，请几秒后再点一次～", None
        if lottery.message_id is None and lottery.status == "cancelled":
            return "本期报名没有成功开放，已取消，没有开奖。", None
        if lottery.message_id != card_message_id:
            return "这不是本期抽奖的报名卡片，请到最新的抽奖卡片上参加。", None
        rejected = self._rejections.get(lottery_id, {}).get(user_id)
        if rejected is not None and lottery.status == "open" and (lottery.ends_at is None or lottery.ends_at > now):
            return rejected, None
        if lottery.status in {"open", "sealed"} and self._has_entered(lottery_id, user_id):
            if lottery.status == "sealed":
                return "你已报名成功，正在开奖～", None
            return "你已经参加过啦，每人一次机会，安心等开奖吧～", None
        if lottery.status != "open" or (lottery.ends_at is not None and lottery.ends_at <= now):
            return "本次抽奖已经结束啦。", None
        reason = self.ineligible_reason(lottery, user_id)
        if reason is not None:
            logger.info("lottery.join_rejected lottery_id=%s user_id=%s reason=%s", lottery_id, user_id, reason)
            return reason, None
        entered, total, sealed = self._enter(lottery, user_id, display_name, username)
        if not entered:
            if self._has_entered(lottery_id, user_id):
                return "你已经参加过啦，每人一次机会，安心等开奖吧～", None
            current = self._get(lottery_id)
            if current is not None and current.status == "open":
                if current.message_id != card_message_id:
                    return "这不是本期抽奖的报名卡片，请到最新的抽奖卡片上参加。", None
                reason = self.ineligible_reason(current, user_id)
                if reason is not None:
                    return reason, None
            return "来晚一步，本次抽奖已经结束啦。", None
        if sealed:
            logger.info("lottery.sealed lottery_id=%s entries=%s", lottery_id, total)
            return "报名成功，已满员，正在开奖", "sealed"
        if lottery.target_entries is not None:
            return f"参加成功！已参加 {total}/{lottery.target_entries} 人，满员立即开奖～", "entered"
        assert lottery.ends_at is not None
        return f"参加成功！{self._local(lottery.ends_at)} 开奖，记得回来看结果～", "entered"

    def _has_entered(self, lottery_id: int, user_id: int) -> bool:
        return self._repository.query_one(
            "SELECT user_id FROM lottery_entries WHERE lottery_id=%s AND user_id=%s", (lottery_id, user_id)
        ) is not None

    def _enter(
        self, lottery: Lottery, user_id: int, display_name: str, username: str | None
    ) -> tuple[bool, int, bool]:
        """Check, enter, count and seal in one transaction; returns (entered, total, sealed)."""
        with self._repository.write_transaction(lottery.chat_id) as connection:
            now = self._clock()
            # Also takes the row lock, so cancelling and sealing wait for this entry or beat it.
            # The member is checked again: whoever cannot win must not take the last place.
            if connection.execute(
                """
                UPDATE lotteries SET status='open'
                WHERE id=%s AND status='open' AND (ends_at IS NULL OR ends_at > %s) AND message_id=%s AND
                """ + _STILL_ELIGIBLE,
                (
                    lottery.id, now.isoformat(), lottery.message_id,
                    *self._eligibility_parameters(lottery, user_id),
                ),
            ).rowcount != 1:
                return False, 0, False
            entered = connection.execute(
                """
                INSERT INTO lottery_entries(lottery_id, user_id, display_name, username, status, entered_at)
                VALUES (%s, %s, %s, %s, 'entered', %s)
                ON CONFLICT(lottery_id, user_id) DO NOTHING
                """,
                (lottery.id, user_id, display_name, username, now.isoformat()),
            ).rowcount == 1
            if entered:
                _ = connection.execute(
                    "UPDATE lotteries SET entry_count=entry_count+1 WHERE id=%s", (lottery.id,)
                )
            row = connection.execute("SELECT entry_count FROM lotteries WHERE id=%s", (lottery.id,)).fetchone()
            assert row is not None
            total = database_integer(row[0])
            sealed = entered and lottery.target_entries is not None and total >= lottery.target_entries
            if sealed:
                _ = connection.execute("UPDATE lotteries SET status='sealed' WHERE id=%s", (lottery.id,))
        return entered, total, sealed

    async def claim(
        self, lottery_id: int, chat_id: int, user_id: int, result_message_id: int,
        profile: tuple[str, str | None] | None = None,
    ) -> tuple[str, bool]:
        """Return the private popup text and whether this click newly claimed the prize.

        ``profile`` is the winner's name and username now; the ones from entering may be outdated,
        and a username that was given up can belong to somebody else.
        """
        return await self._db(self._try_claim, lottery_id, chat_id, user_id, result_message_id, profile)

    def _try_claim(
        self, lottery_id: int, chat_id: int, user_id: int, result_message_id: int,
        profile: tuple[str, str | None] | None,
    ) -> tuple[str, bool]:
        lottery = self._get(lottery_id)
        if lottery is None or lottery.chat_id != chat_id:
            return "抽奖不存在。", False
        now = self._clock().isoformat()
        is_creator = user_id == lottery.created_by
        notice_status = "sent" if is_creator else "pending"
        notice_next_at = None if is_creator else now
        # The claim, its owed notice and its owed result edit are one write, so none can be lost.
        with self._repository.write_transaction(chat_id) as connection:
            claimed = connection.execute(
                """
                UPDATE lottery_entries SET status='claimed', claimed_at=%s, notice_status=%s, notice_next_at=%s
                WHERE lottery_id=%s AND user_id=%s AND status='won' AND claim_expires_at > %s
                  AND EXISTS (
                      SELECT 1 FROM lotteries
                      WHERE id=%s AND status='drawn' AND announced=1 AND result_message_id=%s
                  )
                """,
                (now, notice_status, notice_next_at, lottery_id, user_id, now, lottery_id, result_message_id),
            ).rowcount == 1
            if claimed:
                _ = connection.execute(_RESULT_CHANGED, (lottery_id,))
                if profile is not None:
                    _ = connection.execute(
                        "UPDATE lottery_entries SET display_name=%s, username=%s WHERE lottery_id=%s AND user_id=%s",
                        (*profile, lottery_id, user_id),
                    )
        if claimed:
            logger.info("lottery.claimed lottery_id=%s user_id=%s", lottery_id, user_id)
            if user_id == lottery.created_by:
                return "领奖成功！你是发起人，奖品归你自己，无需再私聊发奖。", True
            return "领奖成功！请等管理员私聊你发奖。先核对对方是不是本群管理员，别向任何人付款。", True
        entry = self._entry(lottery_id, user_id)
        if entry is None or entry.status not in {"won", "claimed", "expired"}:
            return "只有中奖者可以领奖哦。", False
        if entry.status == "claimed":
            return "你已经领过啦，不用重复领取。", False
        if entry.status == "won" and not lottery.announced:
            return "开奖结果正在发布，请稍后在最新的结果消息里领奖。", False
        if entry.status == "won" and lottery.result_message_id != result_message_id:
            return "请到本群最新的开奖结果消息里领奖。", False
        return "领奖时间已过，奖品已进入补抽。", False

    async def publish_claim(self, lottery_id: int) -> None:
        """Show the claim on the result; failures never undo it and the worker retries them."""
        self.wake()
        try:
            await self._refresh_result(lottery_id)
        except Exception:
            logger.exception("lottery.result_refresh_failed lottery_id=%s", lottery_id)

    async def _refresh_result(self, lottery_id: int) -> None:
        """Edit the result until it shows the stored state; one editor at a time across instances."""
        while (lease := await self._db(self._lease_result, lottery_id)) is not None:
            token, lottery, entries = lease
            assert lottery.result_message_id is not None
            retry_after = 0
            try:
                _ = await self._bot.edit_message_text(
                    self._result_text(lottery, entries), chat_id=lottery.chat_id,
                    message_id=lottery.result_message_id, parse_mode=ParseMode.HTML,
                    reply_markup=self._claim_keyboard(lottery.id, entries), request_timeout=SEND_TIMEOUT_SECONDS,
                )
            except TelegramBadRequest as error:
                if _is_lost_message(error) and any(
                    entry.status == "won" or entry.status == "claimed" and entry.notice_status == "failed"
                    for entry in entries
                ):
                    # The remaining winners have no button any more, or the creator cannot see that
                    # the Bot fails to reach them, so post the same round again. Until that worked
                    # it stays owed; nothing is drawn and nothing already claimed changes.
                    logger.warning("lottery.result_lost lottery_id=%s", lottery_id)
                    reopened = await self._db(self._reopen_lost_result, lottery, token)
                    self.wake()  # for the redraw if a claim has run out
                    if reopened:
                        await self._announce(lottery)
                    return
                if not _is_lost_message(error) and "message is not modified" not in str(error).casefold():
                    retry_after = RESULT_REJECTED_RETRY_SECONDS
                    logger.warning("lottery.result_edit_rejected lottery_id=%s reason=%s", lottery_id, error)
            except TelegramForbiddenError as error:
                retry_after = RESULT_REJECTED_RETRY_SECONDS
                logger.warning("lottery.result_edit_rejected lottery_id=%s reason=%s", lottery_id, error)
            except Exception as error:
                retry_after = max(
                    RESULT_RETRY_SECONDS, error.retry_after if isinstance(error, TelegramRetryAfter) else 0
                )
                logger.info("lottery.result_edit_failed lottery_id=%s reason=%s", lottery_id, error)
            if retry_after:
                # Keep the lease as the retry time; the version is still behind, so the worker returns.
                _ = await self._db(
                    self._repository.execute_write,
                    "UPDATE lotteries SET result_lease_until=%s WHERE id=%s AND result_token=%s",
                    ((self._clock() + timedelta(seconds=retry_after)).isoformat(), lottery_id, token),
                )
                return
            if not await self._db(self._finish_result, lottery, token):
                current = await self._db(self._get, lottery_id)
                if current is not None and current.result_message_id != lottery.result_message_id:
                    # A new round was posted meanwhile, and this edit may have restored the old button.
                    await self._strip_buttons(lottery.chat_id, lottery.result_message_id)
                return

    def _lease_result(self, lottery_id: int) -> tuple[str, Lottery, list[Entry]] | None:
        token, now = secrets.token_hex(16), self._clock()
        if self._repository.execute_write(
            """
            UPDATE lotteries SET result_token=%s, result_lease_until=%s
            WHERE id=%s AND status='drawn' AND announced=1 AND result_message_id IS NOT NULL
              AND result_version > result_rendered
              AND (result_lease_until IS NULL OR result_lease_until <= %s)
            """,
            (token, (now + SEND_LEASE).isoformat(), lottery_id, now.isoformat()),
        ) != 1:
            return None
        # Version before entries: a change in between is shown early and simply shown again.
        lottery = self._get(lottery_id)
        if lottery is None or not lottery.announced or lottery.result_message_id is None:
            return None
        # Until the redraw, a claim that has run out must not look open.
        return token, lottery, [
            replace(entry, status="expired")
            if entry.status == "won" and entry.claim_expires_at is not None and entry.claim_expires_at <= now
            else entry
            for entry in self._entries(lottery_id)
        ]

    def _finish_result(self, lottery: Lottery, token: str) -> bool:
        with self._repository.write_transaction(lottery.chat_id) as connection:
            if connection.execute(
                """
                UPDATE lotteries SET result_rendered=%s, result_token=NULL, result_lease_until=NULL
                WHERE id=%s AND result_token=%s AND result_message_id=%s
                """,
                (lottery.result_version, lottery.id, token, lottery.result_message_id),
            ).rowcount == 1:
                return True
            # Another editor took over, and this late edit may have landed on top of a newer one.
            _ = connection.execute(_RESULT_CHANGED, (lottery.id,))
        return False

    async def retry_failed_notices(self, chat_id: int, after: tuple[int, int] | None = None) -> str:
        """Requeue undeliverable claim notices and list them, so an administrator can act.

        ``after`` (lottery and winner) only lists the ones following that entry. Unlike a page
        number it cannot skip any when notices are delivered in between.
        """
        if after is not None:
            return await self._db(self._list_notices, chat_id, after)
        text = await self._db(self._requeue_notices, chat_id)
        self.wake()
        return text

    def _list_notices(self, chat_id: int, after: tuple[int, int] | None) -> str:
        condition: LiteralString = """
            FROM lottery_entries e JOIN lotteries l ON l.id = e.lottery_id
            WHERE l.chat_id=%s AND e.status='claimed' AND e.notice_status IN ('pending', 'failed')
        """
        parameters: tuple[object, ...] = (chat_id,)
        if after is not None:
            start = self._repository.query_one(
                """
                SELECT e.claimed_at FROM lottery_entries e JOIN lotteries l ON l.id = e.lottery_id
                WHERE l.chat_id=%s AND e.lottery_id=%s AND e.user_id=%s AND e.claimed_at IS NOT NULL
                """,
                (chat_id, *after),
            )
            if start is None:
                return "没有这条领奖记录，请重新发送 /lottery notify 查看。"
            condition += " AND (e.claimed_at < %s OR (e.claimed_at = %s AND (e.lottery_id, e.user_id) < (%s, %s)))"
            parameters += (start["claimed_at"], start["claimed_at"], *after)
        # Counted by the same query: notices are delivered meanwhile.
        rows = self._repository.query_all(
            "SELECT e.lottery_id, e.user_id, e.display_name, l.prize, COUNT(*) OVER () AS total " + condition
            + " ORDER BY e.claimed_at DESC, e.lottery_id DESC, e.user_id DESC LIMIT %s",
            (*parameters, NOTICES_PER_LIST),
        )
        if not rows:
            return "没有未送达的领奖通知。" if after is None else "后面没有未送达的领奖通知了。"
        count = database_integer(rows[0]["total"])
        lines = [
            f"共 {count} 条领奖通知尚未送达，正在重新私聊发起人（发起人需先私聊 Bot 发送 /start）："
            if after is None else f"接上条，还有 {count} 条领奖通知尚未送达："
        ]
        for row in rows:
            name = sanitize_display_name(str(row["display_name"])) or "群友"
            lines.append(f"• 抽奖 #{row['lottery_id']} {row['prize']} — {name}（ID：{row['user_id']}）")
        if count > len(rows):
            last = rows[-1]
            lines.append(
                f"还有 {count - len(rows)} 条没有列出，查看请发送：/lottery notify {last['lottery_id']}-{last['user_id']}"
            )
        return "\n".join(lines)

    def _requeue_notices(self, chat_id: int) -> str:
        text = self._list_notices(chat_id, None)
        _ = self._repository.execute_write(
            """
            UPDATE lottery_entries SET notice_status='pending', notice_next_at=%s
            WHERE notice_status='failed' AND lottery_id IN (SELECT id FROM lotteries WHERE chat_id=%s)
            """,
            (self._clock().isoformat(), chat_id),
        )
        return text

    # --- background steps (every step is safe to repeat and to run on several instances) ---

    def _seal_due(self) -> int:
        if not self._pauses_synced:  # the served groups only change with a restart
            self._sync_pauses()
            self._pauses_synced = True
        now = self._clock().isoformat()
        sealed = 0
        for row in self._repository.query_all(
            "SELECT id, chat_id FROM lotteries WHERE status='open' AND ends_at IS NOT NULL AND ends_at <= %s", (now,)
        ):
            if self._serves(database_integer(row["chat_id"])):
                sealed += self._repository.execute_write(
                    """
                    UPDATE lotteries SET status='sealed'
                    WHERE id=%s AND status='open' AND ends_at <= %s AND message_id IS NOT NULL
                    """,
                    (database_integer(row["id"]), now),
                )
        return sealed + self._cancel_unopened(now)

    def _cancel_unopened(self, now: str) -> int:
        """Cancel lotteries whose time ran out before any entry card was confirmed as sent.

        Nobody could enter, so nothing may be drawn, and a card posted now would be too late. The
        group is told, and a new lottery can be opened at once. Also covers ones that an earlier
        version already sealed like this. Binding a card and this update exclude each other.
        """
        cancelled = 0
        for row in self._repository.query_all(
            """
            SELECT id, chat_id FROM lotteries
            WHERE message_id IS NULL AND (status='sealed' OR (status='open' AND ends_at <= %s))
            """,
            (now,),
        ):
            if not self._serves(database_integer(row["chat_id"])):
                continue
            lottery_id = database_integer(row["id"])
            if self._repository.execute_write(
                """
                UPDATE lotteries SET status='cancelled', unopened_notice=1, card_retry_at=NULL, card_attempts=0
                WHERE id=%s AND message_id IS NULL AND (status='sealed' OR (status='open' AND ends_at <= %s))
                """,
                (lottery_id, now),
            ) == 1:
                logger.warning("lottery.cancelled_unopened lottery_id=%s", lottery_id)
                cancelled += 1
        return cancelled

    async def _tell_unopened(self, lottery: Lottery) -> None:
        """Say once that a lottery never opened; repeated with growing pauses until it was sent."""
        now = self._clock()
        if await self._db(
            self._repository.execute_write,
            """
            UPDATE lotteries SET card_retry_at=%s, card_attempts=card_attempts+1
            WHERE id=%s AND unopened_notice=1 AND (card_retry_at IS NULL OR card_retry_at <= %s)
            """,
            ((now + SEND_LEASE).isoformat(), lottery.id, now.isoformat()),
        ) != 1:
            return
        try:
            _ = await self._bot.send_message(
                lottery.chat_id,
                f"⚠️ <b>抽奖没有开始：{html.escape(lottery.prize)}</b>\n\n"
                + "报名卡没能在截止时间前发出，没有人能报名，所以本期已取消，没有开奖。\n"
                + "如需继续，请管理员重新发送 /lottery 命令发起。",
                parse_mode=ParseMode.HTML, request_timeout=SEND_TIMEOUT_SECONDS,
            )
        except Exception as error:
            delay = timedelta(minutes=min(1 << min(lottery.card_attempts, 6), MAX_NOTICE_BACKOFF_MINUTES))
            if isinstance(error, TelegramRetryAfter):
                delay = max(delay, timedelta(seconds=error.retry_after))
            _ = await self._db(
                self._repository.execute_write,
                "UPDATE lotteries SET card_retry_at=%s WHERE id=%s AND unopened_notice=1",
                ((self._clock() + delay).isoformat(), lottery.id),
            )
            logger.warning("lottery.unopened_notice_failed lottery_id=%s reason=%s", lottery.id, error)
            return
        _ = await self._db(
            self._repository.execute_write, "UPDATE lotteries SET unopened_notice=0 WHERE id=%s", (lottery.id,)
        )

    async def run_due(self) -> int:
        """Advance every lottery that owes a draw, redraw, announcement, card or notice."""
        async with self._run_lock:
            _ = await self._db(self._seal_due)
            while self._extended:
                self._schedule_refresh(self._extended.pop())
            now = self._clock()
            processed = 0
            jobs: list[tuple[Callable[[Lottery], Awaitable[None]], LiteralString, tuple[object, ...]]] = [
                (
                    self._draw,
                    "SELECT * FROM lotteries WHERE status='sealed' AND message_id IS NOT NULL ORDER BY id", (),
                ),
                (
                    self._redraw,
                    """
                    SELECT * FROM lotteries WHERE status='drawn' AND announced=1 AND id IN (
                        SELECT lottery_id FROM lottery_entries WHERE status='won' AND claim_expires_at <= %s
                    ) ORDER BY id
                    """,
                    (now.isoformat(),),
                ),
                (self._announce, "SELECT * FROM lotteries WHERE status='drawn' AND announced=0 ORDER BY id", ()),
                (
                    self._close_card,
                    """
                    SELECT * FROM lotteries WHERE status<>'open' AND card_closed=0 AND message_id IS NOT NULL
                    ORDER BY id
                    """,
                    (),
                ),
                (
                    # The Bot stopped between creating the lottery and storing its card.
                    self._recover_missing_card,
                    """
                    SELECT * FROM lotteries
                    WHERE status='open' AND message_id IS NULL AND created_at <= %s
                      AND (card_retry_at IS NULL OR card_retry_at <= %s)
                    ORDER BY id
                    """,
                    ((now - SEND_LEASE).isoformat(), now.isoformat()),
                ),
                (
                    self._post_lost_card,
                    """
                    SELECT * FROM lotteries
                    WHERE status='open' AND message_id=card_lost_id AND card_retry_at <= %s ORDER BY id
                    """,
                    (now.isoformat(),),
                ),
                (
                    self._tell_unopened,
                    """
                    SELECT * FROM lotteries
                    WHERE unopened_notice=1 AND (card_retry_at IS NULL OR card_retry_at <= %s) ORDER BY id
                    """,
                    (now.isoformat(),),
                ),
                (
                    self._show_result,
                    """
                    SELECT * FROM lotteries
                    WHERE status='drawn' AND announced=1 AND result_version > result_rendered
                      AND (result_lease_until IS NULL OR result_lease_until <= %s)
                    ORDER BY id
                    """,
                    (now.isoformat(),),
                ),
            ]
            for operation, query, parameters in jobs:
                for row in await self._db(self._repository.query_all, query, parameters):
                    lottery = self._to_lottery(row)
                    if not self._serves(lottery.chat_id):
                        continue
                    try:
                        await operation(lottery)
                        processed += 1
                    except Exception:
                        # State only changes in one transaction, so the next tick retries safely.
                        logger.exception("lottery.step_failed lottery_id=%s", lottery.id)
            await self._send_claim_notices()
            return processed

    def _serves(self, chat_id: int) -> bool:
        return self._allowed_group_ids is None or chat_id in self._allowed_group_ids

    def _sync_pauses(self) -> None:
        """Stop the entry and claim clocks while a group is not served; no button works then."""
        if self._allowed_group_ids is None:
            return
        now = self._clock()
        for row in self._repository.query_all(
            """
            SELECT id, chat_id, paused_at FROM lotteries
            WHERE paused_at IS NOT NULL OR (status='open' AND ends_at IS NOT NULL)
               OR id IN (SELECT lottery_id FROM lottery_entries WHERE status='won')
            """
        ):
            lottery_id, chat_id = database_integer(row["id"]), database_integer(row["chat_id"])
            if not self._serves(chat_id):
                _ = self._repository.execute_write(
                    "UPDATE lotteries SET paused_at=%s WHERE id=%s AND paused_at IS NULL", (now.isoformat(), lottery_id)
                )
            elif row["paused_at"] is not None:
                self._resume(lottery_id, chat_id, _as_datetime(row["paused_at"]), now)

    def _resume(self, lottery_id: int, chat_id: int, paused_at: datetime, now: datetime) -> None:
        with self._repository.write_transaction(chat_id) as connection:
            if connection.execute(
                "UPDATE lotteries SET paused_at=NULL WHERE id=%s AND paused_at IS NOT NULL", (lottery_id,)
            ).rowcount != 1:
                return
            row = connection.execute(
                "SELECT ends_at FROM lotteries WHERE id=%s AND status='open' AND ends_at > %s",
                (lottery_id, paused_at.isoformat()),
            ).fetchone()
            if row is not None:
                _ = connection.execute(
                    "UPDATE lotteries SET ends_at=%s WHERE id=%s",
                    ((_as_datetime(row[0]) + (now - paused_at)).isoformat(), lottery_id),
                )
                self._extended.add(lottery_id)
            for user_id, expires_at in connection.execute(
                """
                SELECT user_id, claim_expires_at FROM lottery_entries
                WHERE lottery_id=%s AND status='won' AND claim_expires_at > %s
                """,
                (lottery_id, paused_at.isoformat()),
            ).fetchall():
                _ = connection.execute(
                    "UPDATE lottery_entries SET claim_expires_at=%s WHERE lottery_id=%s AND user_id=%s",
                    ((_as_datetime(expires_at) + (now - paused_at)).isoformat(), lottery_id, user_id),
                )

    async def _show_result(self, lottery: Lottery) -> None:
        await self._refresh_result(lottery.id)

    async def _send_claim_notices(self) -> None:
        for row in await self._db(
            self._repository.query_all,
            """
            SELECT e.lottery_id, e.user_id, e.notice_attempts, l.chat_id FROM lottery_entries e
            JOIN lotteries l ON l.id = e.lottery_id
            WHERE e.status='claimed' AND e.notice_status='pending' AND e.notice_next_at <= %s
            ORDER BY e.claimed_at
            """,
            (self._clock().isoformat(),),
        ):
            if not self._serves(database_integer(row["chat_id"])):
                continue
            lottery_id, user_id = database_integer(row["lottery_id"]), database_integer(row["user_id"])
            try:
                await self._send_claim_notice(lottery_id, user_id, database_integer(row["notice_attempts"]))
            except Exception:
                logger.exception("lottery.notice_step_failed lottery_id=%s user_id=%s", lottery_id, user_id)

    async def _send_claim_notice(self, lottery_id: int, user_id: int, attempts: int) -> None:
        # Leased from this moment, not from when the batch was read: earlier sends may have been slow.
        # The attempt number identifies the holder, so a late answer cannot overwrite a newer attempt.
        now, attempt = self._clock(), attempts + 1
        if await self._db(
            self._repository.execute_write,
            """
            UPDATE lottery_entries SET notice_attempts=%s, notice_next_at=%s
            WHERE lottery_id=%s AND user_id=%s AND notice_status='pending' AND notice_attempts=%s
              AND notice_next_at <= %s
            """,
            (attempt, (now + SEND_LEASE).isoformat(), lottery_id, user_id, attempts, now.isoformat()),
        ) != 1:
            return
        lottery = await self._db(self._get, lottery_id)
        winner = await self._db(self._entry, lottery_id, user_id)
        if lottery is None or winner is None:
            return
        try:
            _ = await self._bot.send_message(
                lottery.created_by, self._notice_text(lottery, winner),
                parse_mode=ParseMode.HTML, request_timeout=SEND_TIMEOUT_SECONDS,
            )
        except (TelegramForbiddenError, TelegramBadRequest) as error:
            # Only the creator can fix this by opening a private chat; show it on the result.
            logger.warning("lottery.notice_undeliverable lottery_id=%s reason=%s", lottery_id, error)
            status, next_at, visible = "failed", self._clock(), True
        except Exception as error:
            delay = timedelta(minutes=min(1 << min(attempts, 6), MAX_NOTICE_BACKOFF_MINUTES))
            logger.info("lottery.notice_deferred lottery_id=%s reason=%s", lottery_id, error)
            status, next_at, visible = "pending", self._clock() + delay, False
        else:
            # An earlier attempt may have put a warning on the result.
            status, next_at, visible = "sent", self._clock(), attempts > 0
        if await self._db(self._store_notice, lottery, user_id, attempt, status, next_at, visible) and visible:
            await self._refresh_result(lottery_id)

    def _store_notice(
        self, lottery: Lottery, user_id: int, attempt: int, status: str, next_at: datetime, visible: bool
    ) -> bool:
        with self._repository.write_transaction(lottery.chat_id) as connection:
            stored = connection.execute(
                """
                UPDATE lottery_entries SET notice_status=%s, notice_next_at=%s
                WHERE lottery_id=%s AND user_id=%s AND notice_status='pending' AND notice_attempts=%s
                """,
                (status, next_at.isoformat(), lottery.id, user_id, attempt),
            ).rowcount == 1
            if stored and visible:
                _ = connection.execute(_RESULT_CHANGED, (lottery.id,))
        return stored

    def _notice_text(self, lottery: Lottery, winner: Entry) -> str:
        prize = html.escape(lottery.prize)
        if winner.user_id == lottery.created_by:
            return f"🎁 你抽中了自己发起的抽奖 #{lottery.id}（{prize}），已登记领奖，无需再私聊发奖。"
        handle = f"（@{html.escape(winner.username)}）" if winner.username else ""
        return (
            f"🎁 {self._mention(winner)}{handle} 已确认领奖，ID：<code>{winner.user_id}</code>\n"
            f"抽奖 #{lottery.id}，奖品：{prize}\n发奖前请核对对方的用户 ID（用户名可能会换人），兑换码不要发到群里。\n"
            "如果重复收到同一编号、同一 ID 的通知，只需发一次奖。"
        )

    async def _pick(self, lottery: Lottery, count: int) -> tuple[list[int], list[int]]:
        """Shuffle, then recheck in order: every eligible entrant has the same chance."""
        candidates = [
            database_integer(row["user_id"])
            for row in await self._db(
                self._repository.query_all,
                "SELECT user_id FROM lottery_entries WHERE lottery_id=%s AND status='entered'", (lottery.id,),
            )
        ]
        secrets.SystemRandom().shuffle(candidates)
        winners: list[int] = []
        rejected: list[int] = []
        for user_id in candidates:
            if len(winners) >= count:
                break
            # Stored joins are read last, so a rejoin during the Telegram lookup is still seen.
            if await self._gateway.is_member_in_good_standing(
                lottery.chat_id, user_id
            ) and not await self._db(self._lost_eligibility, lottery, user_id):
                winners.append(user_id)
            else:
                rejected.append(user_id)
        return winners, rejected

    def _selection_statements(
        self, lottery: Lottery, winners: list[int], rejected: list[int]
    ) -> list[tuple[LiteralString, tuple[object, ...]]]:
        # The claim deadline is set when the result is actually posted, not here.
        now = self._clock()
        statements: list[tuple[LiteralString, tuple[object, ...]]] = [
            (
                """
                UPDATE lottery_entries SET status='won', won_at=%s
                WHERE lottery_id=%s AND user_id=%s AND status='entered' AND
                """ + _STILL_ELIGIBLE,
                (now.isoformat(), lottery.id, user_id, *self._eligibility_parameters(lottery, user_id)),
            )
            for user_id in winners
        ]
        statements.extend(
            (
                """
                UPDATE lottery_entries SET status='disqualified'
                WHERE lottery_id=%s AND user_id=%s AND status='entered'
                """,
                (lottery.id, user_id),
            )
            for user_id in rejected
        )
        return statements

    async def _draw(self, lottery: Lottery) -> None:
        for _ in range(SELECTION_ATTEMPTS):
            winners, rejected = await self._pick(lottery, lottery.winner_count)
            if await self._db(
                self._repository.execute_all_or_nothing,
                [
                    (
                        "UPDATE lotteries SET status='drawn', announced=0, round=1 WHERE id=%s AND status='sealed'",
                        (lottery.id,),
                    ),
                    *self._selection_statements(lottery, winners, rejected),
                ],
                lock_key=lottery.chat_id,
            ):
                logger.warning(
                    "lottery.drawn lottery_id=%s chat_id=%s winners=%s disqualified=%s",
                    lottery.id, lottery.chat_id, winners, rejected,
                )
                return
            # Another instance drew, or a picked entrant stopped being eligible: then pick again.
            current = await self._db(self._get, lottery.id)
            if current is None or current.status != "sealed":
                return

    async def _redraw(self, lottery: Lottery) -> None:
        for _ in range(SELECTION_ATTEMPTS):
            overdue = [
                database_integer(row["user_id"])
                for row in await self._db(
                    self._repository.query_all,
                    """
                    SELECT user_id FROM lottery_entries
                    WHERE lottery_id=%s AND status='won' AND claim_expires_at <= %s
                    """,
                    (lottery.id, self._clock().isoformat()),
                )
            ]
            if not overdue:
                return
            expire: list[tuple[LiteralString, tuple[object, ...]]] = [
                (
                    "UPDATE lottery_entries SET status='expired' WHERE lottery_id=%s AND user_id=%s AND status='won'",
                    (lottery.id, user_id),
                )
                for user_id in overdue
            ]
            winners, rejected = await self._pick(lottery, len(overdue))
            if await self._db(
                self._repository.execute_all_or_nothing,
                [
                    (
                        """
                        UPDATE lotteries SET announced=0, round=round+1, announce_token=NULL, announce_lease_until=NULL
                        WHERE id=%s AND status='drawn' AND announced=1 AND round=%s
                          -- More claims may have run out while the candidates were checked.
                          AND (SELECT COUNT(*) FROM lottery_entries
                               WHERE lottery_id=%s AND status='won' AND claim_expires_at <= %s) = %s
                        """,
                        (lottery.id, lottery.round, lottery.id, self._clock().isoformat(), len(overdue)),
                    ),
                    *expire,
                    *self._selection_statements(lottery, winners, rejected),
                ],
                lock_key=lottery.chat_id,
            ):
                logger.warning(
                    "lottery.redrawn lottery_id=%s expired=%s winners=%s", lottery.id, overdue, winners
                )
                return
            current = await self._db(self._get, lottery.id)
            if current is None or not current.announced or current.round != lottery.round:
                return

    async def _announce(self, lottery: Lottery) -> None:
        """Post this round's stored result; the token keeps other instances from posting it too.

        If the Bot dies after Telegram accepted the message but before it is stored, the lease
        runs out and the same winners are posted again. Only the stored message can be claimed on.
        """
        now = self._clock()
        token = secrets.token_hex(16)
        if not await self._db(self._lease_announcement, lottery, token, now):
            return
        current = await self._db(self._get, lottery.id)
        assert current is not None
        entries = await self._db(self._entries, lottery.id)
        try:
            sent = await self._bot.send_message(
                lottery.chat_id, self._result_text(current, entries),
                parse_mode=ParseMode.HTML, reply_markup=self._claim_keyboard(lottery.id, entries),
                request_timeout=SEND_TIMEOUT_SECONDS,
            )
        except Exception:
            _ = await self._db(
                self._repository.execute_write,
                "UPDATE lotteries SET announce_lease_until=NULL WHERE id=%s AND announce_token=%s",
                (lottery.id, token),
            )
            raise
        stored = await self._db(self._store_announcement, lottery, token, sent.message_id, current.result_version)
        if not stored:
            await self._strip_buttons(lottery.chat_id, sent.message_id)
        elif lottery.result_message_id is not None:
            await self._strip_buttons(lottery.chat_id, lottery.result_message_id)

    def _lease_announcement(self, lottery: Lottery, token: str, now: datetime) -> bool:
        with self._repository.write_transaction(lottery.chat_id) as connection:
            if connection.execute(
                """
                UPDATE lotteries SET announce_token=%s, announce_lease_until=%s
                WHERE id=%s AND status='drawn' AND announced=0 AND round=%s
                  AND (announce_lease_until IS NULL OR announce_lease_until <= %s)
                """,
                (token, (now + SEND_LEASE).isoformat(), lottery.id, lottery.round, now.isoformat()),
            ).rowcount != 1:
                return False
            # Nobody can claim until this is posted. A claim that would run out before then, or right
            # after, starts anew with it; the others keep their deadline.
            _ = connection.execute(
                """
                UPDATE lottery_entries SET claim_expires_at=NULL
                WHERE lottery_id=%s AND status='won' AND claim_expires_at <= %s
                """,
                (lottery.id, (now + SEND_LEASE).isoformat()),
            )
        return True

    def _store_announcement(self, lottery: Lottery, token: str, message_id: int, shown_version: int) -> bool:
        with self._repository.write_transaction(lottery.chat_id) as connection:
            # Also ends any edit of the previous round, whose late answer then changes nothing here.
            stored = connection.execute(
                """
                UPDATE lotteries
                SET announced=1, result_message_id=%s, announce_token=NULL, announce_lease_until=NULL,
                    result_rendered=%s, result_token=NULL, result_lease_until=NULL
                WHERE id=%s AND announced=0 AND announce_token=%s AND round=%s
                """,
                (message_id, shown_version, lottery.id, token, lottery.round),
            ).rowcount == 1
            if stored:
                # Winners who already have a deadline keep it, unless it passed during a very slow send.
                now = self._clock()
                _ = connection.execute(
                    """
                    UPDATE lottery_entries SET claim_expires_at=%s
                    WHERE lottery_id=%s AND status='won' AND (claim_expires_at IS NULL OR claim_expires_at <= %s)
                    """,
                    ((now + timedelta(hours=CLAIM_HOURS)).isoformat(), lottery.id, now.isoformat()),
                )
        return stored

    async def _strip_buttons(self, chat_id: int, message_id: int) -> None:
        try:
            _ = await self._bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
        except Exception as error:
            logger.info("lottery.strip_buttons_failed chat_id=%s message_id=%s reason=%s", chat_id, message_id, error)

    # --- card rendering ----------------------------------------------------------

    def _schedule_refresh(self, lottery_id: int) -> None:
        """Coalesce bursts of entries into at most one card edit per interval."""
        if lottery_id in self._refresh_tasks:
            return
        task = asyncio.create_task(self._refresh_card(lottery_id))
        self._refresh_tasks[lottery_id] = task

    async def _refresh_card(self, lottery_id: int) -> None:
        if not await self._edit_open_card(lottery_id):
            return
        # This edit may have landed after the lottery closed and put the button back.
        if await self._db(
            self._repository.execute_write,
            """
            UPDATE lotteries SET card_closed=0, card_reopened=card_reopened+1
            WHERE id=%s AND status<>'open'
            """,
            (lottery_id,),
        ):
            self.wake()

    async def _edit_open_card(self, lottery_id: int) -> bool:
        """Return whether an edit was sent, even one whose answer was lost."""
        sent = False
        lottery: Lottery | None = None
        try:
            last = self._last_refresh.get(lottery_id)
            if last is not None:
                await asyncio.sleep(max(0.0, last + self._refresh_seconds - monotonic()))
            self._last_refresh[lottery_id] = monotonic()
            # Later entries may schedule the next edit while this one is in flight.
            _ = self._refresh_tasks.pop(lottery_id, None)
            lottery = await self._db(self._get, lottery_id)
            if lottery is None or lottery.status != "open" or lottery.message_id is None:
                return False
            entrants = await self._db(self._entry_count, lottery_id)
            sent = True
            _ = await self._bot.edit_message_text(
                self._card_text(lottery, entrants),
                chat_id=lottery.chat_id, message_id=lottery.message_id,
                parse_mode=ParseMode.HTML, reply_markup=self._join_keyboard(lottery_id),
            )
        except TelegramBadRequest as error:
            if lottery is not None and _is_lost_message(error):
                await self._db(self._mark_card_lost, lottery)
                await self._replace_card(lottery_id)
            else:
                logger.info("lottery.card_refresh_failed lottery_id=%s reason=%s", lottery_id, error)
        except Exception as error:
            logger.info("lottery.card_refresh_failed lottery_id=%s reason=%s", lottery_id, error)
        return sent

    def _mark_card_lost(self, lottery: Lottery) -> None:
        """Remember the loss before anything is sent; one already known keeps its retry time."""
        with self._repository.write_transaction(lottery.chat_id) as connection:
            row = connection.execute(
                "SELECT card_lost_id FROM lotteries WHERE id=%s", (lottery.id,)
            ).fetchone()
            if row is not None and lottery.message_id is not None and _optional_int(row[0]) != lottery.message_id:
                logger.warning("lottery.card_lost lottery_id=%s", lottery.id)
                self._owe_card(connection, lottery.id, lottery.message_id, self._clock().isoformat())

    async def _recover_missing_card(self, lottery: Lottery) -> None:
        """Post an initial card left unsent by a crash; lease prevents duplicate sends across instances."""
        now = self._clock()
        if await self._db(
            self._repository.execute_write,
            """
            UPDATE lotteries SET card_retry_at=%s
            WHERE id=%s AND status='open' AND message_id IS NULL
              AND (card_retry_at IS NULL OR card_retry_at <= %s)
            """,
            ((now + SEND_LEASE).isoformat(), lottery.id, now.isoformat()),
        ) != 1:
            return
        try:
            await self._post_card(lottery)
        except Exception:
            _ = await self._db(
                self._repository.execute_write,
                "UPDATE lotteries SET card_retry_at=%s WHERE id=%s AND message_id IS NULL",
                ((self._clock() + timedelta(seconds=RESULT_RETRY_SECONDS)).isoformat(), lottery.id),
            )
            raise

    async def _post_lost_card(self, lottery: Lottery) -> None:
        await self._replace_card(lottery.id)

    async def _replace_card(self, lottery_id: int) -> None:
        """Post the owed entry card, if it is due and nobody else is sending it."""
        now = self._clock()
        if await self._db(
            self._repository.execute_write,
            """
            UPDATE lotteries SET card_retry_at=%s, card_attempts=card_attempts+1
            WHERE id=%s AND status='open' AND message_id=card_lost_id AND card_retry_at <= %s
            """,
            ((now + SEND_LEASE).isoformat(), lottery_id, now.isoformat()),
        ) != 1:
            return
        lottery = await self._db(self._get, lottery_id)
        assert lottery is not None
        try:
            await self._post_card(lottery)
        except Exception as error:
            delay = timedelta(minutes=min(1 << min(lottery.card_attempts - 1, 6), MAX_NOTICE_BACKOFF_MINUTES))
            if isinstance(error, TelegramRetryAfter):
                delay = max(delay, timedelta(seconds=error.retry_after))
            _ = await self._db(
                self._repository.execute_write,
                "UPDATE lotteries SET card_retry_at=%s WHERE id=%s AND card_lost_id=%s AND card_attempts=%s",
                ((self._clock() + delay).isoformat(), lottery_id, lottery.message_id, lottery.card_attempts),
            )
            logger.warning("lottery.card_repost_failed lottery_id=%s reason=%s", lottery_id, error)

    async def _close_card(self, lottery: Lottery) -> None:
        """Remove the join button for good; transient failures raise and are retried."""
        task = self._refresh_tasks.pop(lottery.id, None)
        if task is not None:
            _ = task.cancel()
        _ = self._last_refresh.pop(lottery.id, None)
        _ = self._rejections.pop(lottery.id, None)
        if lottery.message_id is not None:
            notice = "❌ 抽奖已取消" if lottery.status == "cancelled" else "🎉 报名已结束，结果见群内公告"
            try:
                _ = await self._bot.edit_message_text(
                    f"{self._card_text(lottery, await self._db(self._entry_count, lottery.id))}\n\n<b>{notice}</b>",
                    chat_id=lottery.chat_id, message_id=lottery.message_id,
                    parse_mode=ParseMode.HTML, reply_markup=None,
                )
            except TelegramBadRequest as error:
                # Deleted or already closed: trying again cannot change anything.
                logger.info("lottery.card_close_failed lottery_id=%s reason=%s", lottery.id, error)
        if await self._db(
            self._repository.execute_write,
            # A card that was bound meanwhile still has its button. So may one that a late edit
            # reached after ours, although that one was answered first: it is closed once more.
            """
            UPDATE lotteries SET card_closed=1
            WHERE id=%s AND COALESCE(message_id, 0)=%s AND card_reopened=%s
            """,
            (lottery.id, lottery.message_id or 0, lottery.card_reopened),
        ) != 1:
            self.wake()

    def _local(self, value: datetime) -> str:
        return value.astimezone(self._tz).strftime("%m-%d %H:%M")

    def _card_text(self, lottery: Lottery, entrants: int) -> str:
        if lottery.target_entries is not None:
            missing = max(0, lottery.target_entries - entrants)
            progress = f"已参加 {entrants}/{lottery.target_entries} 人"
            progress += (
                f"，还差 {missing} 人，满员立即抽 {lottery.winner_count} 人" if missing else "，已满员"
            )
        else:
            assert lottery.ends_at is not None
            progress = (
                f"开奖时间：{self._local(lottery.ends_at)}（{self._tz.key}）\n已参加：{entrants} 人"
            )
        description = f"{html.escape(lottery.description)}\n\n" if lottery.description else ""
        return (
            f"🎁 <b>抽奖：{html.escape(lottery.prize)}</b>\n\n"
            f"{description}"
            f"中奖名额：{lottery.winner_count} 人\n"
            f"{progress}\n\n"
            f"参加条件：发布前入群满 {MIN_JOINED_DAYS} 天，且发布前 {ACTIVITY_WINDOW_DAYS} 天内"
            f"至少 {MIN_ACTIVE_DAYS} 天发过言（签到、贴纸不算）。\n"
            "点下方按钮参加即可，每人一次机会；现在发言不影响资格，请勿刷屏。"
        )

    @staticmethod
    def _mention(entry: Entry) -> str:
        # Names can carry advertising, so links and mentions are stripped first.
        name = sanitize_display_name(entry.display_name) or f"用户 {entry.user_id}"
        return f'<a href="tg://user?id={entry.user_id}">{html.escape(name)}</a>'

    def _result_text(self, lottery: Lottery, entries: list[Entry]) -> str:
        labels = {"won": "待领奖", "claimed": "✅ 已领奖"}
        lines = [
            f"🎉 <b>开奖：{html.escape(lottery.prize)}</b>", "",
            f"共 {lottery.entry_count} 人参加，中奖名单：",
        ]
        winners = [entry for entry in entries if entry.status in labels]
        deadlines = [entry.claim_expires_at for entry in winners if entry.status == "won"]
        known = [deadline for deadline in deadlines if deadline is not None]
        for entry in winners:
            label = labels[entry.status]
            if entry.status == "won":
                shown = self._mention(entry)
                # A winner from an earlier round has less time than the text below says.
                if entry.claim_expires_at is not None and (
                    len(known) < len(deadlines) or entry.claim_expires_at < max(known) - timedelta(hours=1)
                ):
                    label += f"（截止 {self._local(entry.claim_expires_at)}）"
            else:
                shown = html.escape(sanitize_display_name(entry.display_name) or f"用户 {entry.user_id}")
            lines.append(f"• {shown} — {label}")
        # Only counted: listing every no-show could outgrow Telegram's message limit.
        expired = sum(entry.status == "expired" for entry in entries)
        if not winners:
            lines.append("已没有可补抽的参加者。" if expired else "没有符合条件的参加者，本次无人中奖。")
        elif len(winners) + expired < lottery.winner_count:
            lines.append("复查后符合条件的人数不足名额，按实际人数开奖。")
        if expired:
            lines.append(f"另有 {expired} 人逾期未领，名额已作废或补抽。")
        if any(entry.status == "won" for entry in winners):
            lines += ["", f"中奖者请在 {CLAIM_HOURS} 小时内点下方按钮领奖，逾期自动补抽。"]
        if any(entry.notice_status == "failed" for entry in winners):
            lines += ["", "⚠️ 发起人收不到 Bot 私聊。请发起人先私聊 Bot 发送 /start，再由管理员在群里发 /lottery notify 补发。"]
        return "\n".join(lines)

    @staticmethod
    def _join_keyboard(lottery_id: int) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🎁 参加抽奖", callback_data=f"{JOIN_CALLBACK_PREFIX}{lottery_id}")
        ]])

    @staticmethod
    def _claim_keyboard(lottery_id: int, entries: list[Entry]) -> InlineKeyboardMarkup | None:
        if not any(entry.status == "won" for entry in entries):
            return None
        return InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="🏆 我要领奖", callback_data=f"{CLAIM_CALLBACK_PREFIX}{lottery_id}")
        ]])
