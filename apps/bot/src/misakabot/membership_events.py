"""What Telegram reported about who applied, joined and left, and the join guard's own notes.

These are the facts that every step of the entry verification is checked against, so they are
written in the turn of their group, like the steps themselves.
"""

from __future__ import annotations

import logging
from abc import ABC
from contextlib import closing
from datetime import datetime, timezone
from typing import LiteralString

from .database import DatabaseConnection, database_integer, optional_text, optional_timestamp
from .domain import JoinRequestInput
from .repository_base import RepositoryBase

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

# Why an accepted application is still without its link: Telegram did not say whether the member had left.
_MEMBERSHIP_UNKNOWN = "member_lookup_failed"


def application_key(request: JoinRequestInput) -> tuple[int, int, str]:
    return request.chat_id, request.user_id, request.requested_at.astimezone(timezone.utc).isoformat()


def in_chats(chat_ids: frozenset[int] | None) -> tuple[LiteralString, tuple[int, ...]]:
    """An additional condition limiting a query to these groups; None means every group."""
    if chat_ids is None:
        return "", ()
    placeholders: list[LiteralString] = ["%s"] * len(chat_ids)
    return " AND chat_id IN (" + ", ".join(placeholders) + ")", tuple(chat_ids)


class MembershipEvents(RepositoryBase, ABC):
    def _write_in_turn(self, chat_id: int, sql: LiteralString, parameters: tuple[object, ...]) -> int:
        with self.write_transaction(chat_id) as connection:
            return connection.execute(sql, parameters).rowcount

    def record_member_join(
        self, chat_id: int, user_id: int, joined_at: datetime, *, reported: bool = True
    ) -> None:
        """Remember the latest confirmed join; replays of older events never change it.

        Not ``reported`` if a lookup found the member inside: then the time is only the earliest possible.
        """
        with self.write_transaction(chat_id) as connection:
            self._store_join(connection, chat_id, user_id, joined_at, reported=reported)

    @staticmethod
    def _store_join(
        connection: DatabaseConnection, chat_id: int, user_id: int, joined_at: datetime, *, reported: bool
    ) -> None:
        _ = connection.execute(
            """
            INSERT INTO member_joins(chat_id, user_id, joined_at, reported) VALUES (%s, %s, %s, %s)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET joined_at=excluded.joined_at, reported=excluded.reported
            WHERE excluded.joined_at > member_joins.joined_at
               OR (excluded.joined_at = member_joins.joined_at AND excluded.reported=1
                   AND COALESCE(member_joins.reported, 0)=0)
            """,
            (chat_id, user_id, joined_at.astimezone(timezone.utc).isoformat(), int(reported)),
        )

    def member_joined_at(self, chat_id: int, user_id: int) -> datetime | None:
        row = self.query_one("SELECT joined_at FROM member_joins WHERE chat_id=%s AND user_id=%s", (chat_id, user_id))
        joined_at = None if row is None else optional_timestamp(row["joined_at"])
        return None if joined_at is None else datetime.fromisoformat(joined_at)

    def record_member_departure(self, chat_id: int, user_id: int, left_at: str) -> None:
        """Remember the latest departure, so that an older join arriving late is recognised.

        Under the lock of the group: new challenges and lottery results see it, or come first.
        """
        with self.write_transaction(chat_id) as connection:
            _ = connection.execute(
                """
                INSERT INTO member_departures(chat_id, user_id, left_at) VALUES (%s, %s, %s)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET left_at=excluded.left_at, rejoined=0
                WHERE excluded.left_at > member_departures.left_at
                """,
                (chat_id, user_id, left_at),
            )

    def confirm_same_second_rejoin(self, chat_id: int, user_id: int, joined_at: datetime) -> bool:
        """Telegram said that the member is back after a departure with the very same time.

        Times cannot tell that later, so it is stored. False if the member has left again since.
        """
        with self.write_transaction(chat_id) as connection:
            return connection.execute(
                "UPDATE member_departures SET rejoined=1 WHERE chat_id=%s AND user_id=%s AND left_at=%s",
                (chat_id, user_id, joined_at.astimezone(timezone.utc).isoformat()),
            ).rowcount == 1

    def rejoined_in_the_same_second(self, chat_id: int, user_id: int, left_at: str) -> bool:
        """Whether this departure was already recorded and is known to be over."""
        return self.query_one(
            """
            SELECT 1 AS found FROM member_departures
            WHERE chat_id=%s AND user_id=%s AND left_at=%s AND rejoined=1
            """,
            (chat_id, user_id, left_at),
        ) is not None

    def forget_same_second_rejoin(self, chat_id: int, user_id: int, left_at: str) -> None:
        with self.write_transaction(chat_id) as connection:
            _ = connection.execute(
                "UPDATE member_departures SET rejoined=0 WHERE chat_id=%s AND user_id=%s AND left_at=%s",
                (chat_id, user_id, left_at),
            )

    def member_left_at(self, chat_id: int, user_id: int) -> datetime | None:
        row = self.query_one(
            "SELECT left_at FROM member_departures WHERE chat_id=%s AND user_id=%s", (chat_id, user_id)
        )
        left_at = None if row is None else optional_timestamp(row["left_at"])
        return None if left_at is None else datetime.fromisoformat(left_at)

    def member_joined_after(self, chat_id: int, user_id: int, departed_at: str) -> datetime | None:
        """When the member came back, if the report of their departure was overtaken by that.

        Including the same second: Telegram sends no finer time, so the caller has to look.
        """
        joined_at = self.member_joined_at(chat_id, user_id)
        return joined_at if joined_at is not None and joined_at >= datetime.fromisoformat(departed_at) else None

    def application_revision(self, request: JoinRequestInput) -> int | None:
        """Changes with every attempt to handle this application and every decision about it.

        Its time cannot tell two attempts apart. Whoever sees another revision than their own has
        been overtaken: the decision is somebody else's, and nothing may be done about it any more.
        """
        row = self.query_one(
            "SELECT revision FROM join_request_events WHERE chat_id=%s AND user_id=%s AND requested_at=%s",
            application_key(request),
        )
        return None if row is None else database_integer(row["revision"])

    def last_applied_at(self, chat_id: int, user_id: int) -> datetime | None:
        row = self.query_one(
            "SELECT max(requested_at) AS last FROM join_request_events WHERE chat_id=%s AND user_id=%s",
            (chat_id, user_id),
        )
        last = None if row is None else optional_timestamp(row["last"])
        return None if last is None else datetime.fromisoformat(last)

    def leave_application_unresolved(self, request: JoinRequestInput, revision: int | None, now: str) -> bool:
        """Remember an accepted application that could not get its link yet, unless somebody else has it."""
        return self._write_in_turn(
            request.chat_id,
            """
            UPDATE join_request_events SET decision='verification', reason=%s, updated_at=%s, revision=revision+1
            WHERE chat_id=%s AND user_id=%s AND requested_at=%s AND revision=COALESCE(%s, revision)
            """,
            (_MEMBERSHIP_UNKNOWN, now, *application_key(request), revision),
        ) == 1

    def unresolved_applications(
        self, before: str, chat_ids: frozenset[int]
    ) -> list[tuple[JoinRequestInput, int]]:
        """Those applications as they came in, each with its revision."""
        if not chat_ids:
            return []
        condition, chats = in_chats(chat_ids)
        unresolved: list[tuple[JoinRequestInput, int]] = []
        for row in self.query_all(
            """
            SELECT chat_id, user_id, requested_at, display_name, username, invite_link,
                   user_chat_id, group_title, revision
            FROM join_request_events WHERE reason=%s AND updated_at<=%s
            """ + condition + " ORDER BY updated_at LIMIT 50",
            (_MEMBERSHIP_UNKNOWN, before, *chats),
        ):
            user_id = database_integer(row["user_id"])
            if row["user_chat_id"] is None:
                # Stored before that was kept. A private chat has the ID of its user; the chat of an
                # earlier application is not used, it says nothing about this one.
                logger.info("repository.application_without_contact chat_id=%s user_id=%s", row["chat_id"], user_id)
            unresolved.append((JoinRequestInput(
                chat_id=database_integer(row["chat_id"]), user_id=user_id,
                user_chat_id=user_id if row["user_chat_id"] is None else database_integer(row["user_chat_id"]),
                group_title=optional_text(row["group_title"]),
                username=optional_text(row["username"]), display_name=optional_text(row["display_name"]),
                invite_link=optional_text(row["invite_link"]),
                requested_at=datetime.fromisoformat(str(optional_timestamp(row["requested_at"]))),
            ), database_integer(row["revision"])))
        return unresolved

    def claim_unresolved_application(self, request: JoinRequestInput, revision: int, now: str) -> int | None:
        """Take on one attempt; returns the revision that is ours until somebody else decides."""
        claimed = self._write_in_turn(
            request.chat_id,
            """
            UPDATE join_request_events SET updated_at=%s, revision=revision+1
            WHERE chat_id=%s AND user_id=%s AND requested_at=%s AND reason=%s AND revision=%s
            """,
            (now, *application_key(request), _MEMBERSHIP_UNKNOWN, revision),
        )
        return revision + 1 if claimed == 1 else None

    def finish_unresolved_application(
        self, request: JoinRequestInput, revision: int, outcome: str, now: str
    ) -> bool:
        """Store the result of that attempt, unless another one has decided meanwhile."""
        return self._write_in_turn(
            request.chat_id,
            """
            UPDATE join_request_events SET reason=%s, updated_at=%s, revision=revision+1
            WHERE chat_id=%s AND user_id=%s AND requested_at=%s AND reason=%s AND revision=%s
            """,
            (outcome, now, *application_key(request), _MEMBERSHIP_UNKNOWN, revision),
        ) == 1

    def applied_after(self, chat_id: int, user_id: int, joined_at: datetime) -> bool:
        """Whether the member asked to join after this join, so was outside again by then."""
        return self.query_one(
            "SELECT 1 AS found FROM join_request_events WHERE chat_id=%s AND user_id=%s AND requested_at>%s",
            (chat_id, user_id, joined_at.astimezone(timezone.utc).isoformat()),
        ) is not None

    def record_join_request_event(
        self,
        *,
        chat_id: int,
        user_id: int,
        requested_at: str,
        display_name: str | None,
        username: str | None,
        invite_link: str | None,
        now: str,
        user_chat_id: int | None = None,
        group_title: str | None = None,
    ) -> None:
        with self.write_transaction(chat_id) as connection:
            _ = connection.execute(
                """
                INSERT INTO join_request_events(
                    chat_id,user_id,requested_at,display_name,username,invite_link,
                    decision,updated_at,user_chat_id,group_title,revision
                ) VALUES (%s,%s,%s,%s,%s,%s,'pending',%s,%s,%s,1)
                ON CONFLICT(chat_id,user_id,requested_at) DO UPDATE SET
                    display_name=excluded.display_name,username=excluded.username,
                    invite_link=excluded.invite_link,updated_at=excluded.updated_at,
                    user_chat_id=COALESCE(excluded.user_chat_id, join_request_events.user_chat_id),
                    group_title=COALESCE(excluded.group_title, join_request_events.group_title),
                    revision=join_request_events.revision+1
                """,
                (
                    chat_id, user_id, requested_at, display_name, username, invite_link, now,
                    user_chat_id, group_title,
                ),
            )

    def latest_join_request_display_name(self, chat_id: int, user_id: int) -> str | None:
        row = self.query_one(
            """
            SELECT display_name FROM join_request_events
            WHERE chat_id=%s AND user_id=%s AND display_name IS NOT NULL
            ORDER BY requested_at DESC LIMIT 1
            """,
            (chat_id, user_id),
        )
        return str(row["display_name"]) if row else None

    def recent_join_request_names(self, chat_id: int, since: str, until: str) -> list[str]:
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT user_id, COALESCE(display_name,'') FROM join_request_events
                WHERE chat_id=%s AND requested_at >= %s AND requested_at <= %s
                ORDER BY requested_at ASC
                """,
                (chat_id, since, until),
            ).fetchall()
        latest_by_user: dict[str, str] = {}
        for row in rows:
            latest_by_user[str(row[0])] = str(row[1])
        return list(latest_by_user.values())

    def has_recent_rejected_join_request(
        self, chat_id: int, user_id: int, since: str
    ) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT 1 FROM join_request_events
                WHERE chat_id=%s AND user_id=%s AND requested_at >= %s
                  AND decision='rejected'
                  AND COALESCE(reason, '') NOT IN ('stale_request', 'repeat_cooldown')
                LIMIT 1
                """,
                (chat_id, user_id, since),
            ).fetchone()
        return row is not None

    def mark_join_request_event(
        self,
        chat_id: int,
        user_id: int,
        requested_at: str,
        decision: str,
        reason: str,
        now: str,
    ) -> int | None:
        """Store the decision about an application; whoever stores last owns it, by this revision."""
        with self.write_transaction(chat_id) as connection:
            return self._store_decision(connection, chat_id, user_id, requested_at, decision, reason, now)

    @staticmethod
    def _store_decision(
        connection: DatabaseConnection, chat_id: int, user_id: int, requested_at: str,
        decision: str, reason: str, now: str,
    ) -> int | None:
        row = connection.execute(
            """
            UPDATE join_request_events SET decision=%s,reason=%s,updated_at=%s,revision=revision+1
            WHERE chat_id=%s AND user_id=%s AND requested_at=%s
            RETURNING revision
            """,
            (decision, reason, now, chat_id, user_id, requested_at),
        ).fetchone()
        return None if row is None else database_integer(row[0])

    @staticmethod
    def _clear_join_cooldown(connection: DatabaseConnection, chat_id: int, user_id: int) -> bool:
        """An administrator unbanned the member, who may apply again at once."""
        return connection.execute(
            """UPDATE join_request_events SET decision='cleared_by_admin'
               WHERE chat_id=%s AND user_id=%s AND decision='rejected'""",
            (chat_id, user_id),
        ).rowcount >= 1

    def join_guard_state(self, chat_id: int) -> tuple[str, str | None, str | None, str | None]:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                SELECT mode,defense_until,last_attack_at,last_notice_at
                FROM join_guard_state WHERE chat_id=%s
                """,
                (chat_id,),
            ).fetchone()
        if row is None:
            return "normal", None, None, None
        return str(row[0]), optional_timestamp(row[1]), optional_timestamp(row[2]), optional_timestamp(row[3])

    def save_join_guard_state(
        self,
        chat_id: int,
        mode: str,
        defense_until: str | None,
        last_attack_at: str | None,
        now: str,
    ) -> None:
        with closing(self._connect()) as connection:
            _ = connection.execute(
                """
                INSERT INTO join_guard_state(
                    chat_id,mode,defense_until,last_attack_at,updated_at
                ) VALUES (%s,%s,%s,%s,%s)
                ON CONFLICT(chat_id) DO UPDATE SET
                    mode=excluded.mode,defense_until=excluded.defense_until,
                    last_attack_at=excluded.last_attack_at,updated_at=excluded.updated_at
                """,
                (chat_id, mode, defense_until, last_attack_at, now),
            )
            connection.commit()

    def claim_join_guard_notice(self, chat_id: int, now: str, due_before: str) -> bool:
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                UPDATE join_guard_state SET last_notice_at=%s,updated_at=%s
                WHERE chat_id=%s AND (last_notice_at IS NULL OR last_notice_at <= %s)
                """,
                (now, now, chat_id, due_before),
            )
            connection.commit()
        return cursor.rowcount == 1
