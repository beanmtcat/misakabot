from __future__ import annotations

import hashlib
import json
import logging
import secrets
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import IntEnum
from pathlib import Path
from typing import Literal, LiteralString, cast

from typing_extensions import override

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

from .database import (
    DatabaseConnection, PostgresConnection, SqliteConnection, database_integer, optional_text as _optional_text,
    optional_timestamp as _optional_timestamp,
)
from .domain import (
    Action,
    ExtractionCursorRecord,
    GROUP_RULE_CONFIRMATION_TYPES,
    GroupMemberAliasRecord,
    GroupMemberRecord,
    GroupMessageRecord,
    LongTermMemoryRecord,
    MemoryCommandClarificationRecord,
    MessageInput,
    ModerationVerdict,
    NormalizedMessage,
    ReviewStatus,
    SubjectiveNoteRecord,
    SuspicionSignals,
    UserMemoryOptInRecord,
)
from .normalizer import normalize_message
from .verification_store import VerificationStore


def normalize_alias(alias: str) -> str:
    """Normalize a group member alias for case- and whitespace-insensitive matching."""
    return " ".join(alias.strip().split()).casefold()


def _parse_json_value(value: object) -> object:
    if isinstance(value, str):
        try:
            return cast(object, json.loads(value))
        except ValueError:
            return None
    return value


def _json_str_list(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        try:
            loaded: object = cast(object, json.loads(value))
        except ValueError:
            return ()
    else:
        loaded = value
    if not isinstance(loaded, list):
        return ()
    items = cast(list[object], loaded)
    return tuple(item for item in items if isinstance(item, str) and item)


def _json_str_dict(value: object) -> dict[str, str]:
    if isinstance(value, str):
        try:
            loaded: object = cast(object, json.loads(value))
        except ValueError:
            return {}
    else:
        loaded = value
    if not isinstance(loaded, dict):
        return {}
    mapping = cast(dict[object, object], loaded)
    return {
        k: v
        for k, v in mapping.items()
        if isinstance(k, str) and isinstance(v, str)
    }


@dataclass(frozen=True)
class ModerationReviewTarget:
    event_id: int
    chat_id: int
    message_id: int
    user_id: int
    content_version: int = 1
    claim: str | None = None


# Once, when the source of a join is first kept: joins of 16638f8 and before that Telegram certainly
# reported. Needed only for those in the very second of the application, which could also stand for a
# lookup. A lookup of that kind needs a verified membership from before the application. Here the
# application began the record itself (from a private chat), and its join led to the question of a
# reported join. All others keep NULL, "not known": a wrong guess would mute a member twice.
_RECOVER_REPORTED_JOINS: LiteralString = """
    UPDATE member_joins SET reported=1 WHERE reported IS NULL AND EXISTS (
        SELECT 1 FROM member_onboarding m
        WHERE m.chat_id=member_joins.chat_id AND m.user_id=member_joins.user_id
          AND m.verification_flow='direct_join' AND m.user_chat_id<>m.chat_id
          AND m.verification_requested_at=member_joins.joined_at
          AND m.verification_session_at=member_joins.joined_at
          AND m.created_at>=member_joins.joined_at
    ) AND NOT EXISTS (
        SELECT 1 FROM member_departures d
        WHERE d.chat_id=member_joins.chat_id AND d.user_id=member_joins.user_id
          AND d.left_at>=member_joins.joined_at
    )
"""


# Shown as the evidence of an event whose text was edited, until the new one has been judged.
_EDIT_UNJUDGED = "消息已被编辑，新内容尚未完成自动审核"

EditedContent = Literal["review", "judging", "allowed", "decided"]


def edited_content_notice(content: EditedContent, *, banned: bool) -> str:
    """What administrators are told about the new text of a message that was edited meanwhile."""
    if content == "review":
        return "新内容仍需单独审核"
    if content == "judging":
        return "新内容正在自动审核，结果请以审计页为准"
    notice = "新内容已自动放行" if content == "allowed" else "新内容已有审核结果，请查看审计页"
    return notice + ("；该用户仍被封禁，如需解除，请在审计页「全部」中打开本条恢复成员，或使用 /unban" if banned else "")


class OutstandingBan(IntEnum):
    """What is known about the ban of a member for one audit event (``ban_carried_out``)."""

    NONE = 0
    STANDS = 1
    # A ban or an unban is on its way, or its result was lost: Telegram may or may not ban the member.
    IN_DOUBT = 2


class AuditRepository(VerificationStore):
    def __init__(self, database_path: str | Path) -> None:
        self.database_path: str = str(database_path)

    @property
    def is_postgres(self) -> bool:
        return False

    @override
    def _connect(self) -> DatabaseConnection:
        return SqliteConnection(self.database_path)

    def _json_value(self, value: str) -> object:
        """Return a database-native JSON parameter when the backend supports one."""
        return value

    def initialize(self) -> None:
        Path(self.database_path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS moderation_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    username TEXT,
                    raw_text TEXT NOT NULL,
                    normalized_text TEXT NOT NULL,
                    urls_json TEXT NOT NULL,
                    signals_json TEXT NOT NULL,
                    verdict_json TEXT,
                    action TEXT NOT NULL,
                    review_status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(chat_id, message_id)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS member_onboarding (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    user_chat_id INTEGER NOT NULL,
                    username TEXT,
                    invite_link TEXT,
                    verification_flow TEXT NOT NULL DEFAULT 'join_request',
                    state TEXT NOT NULL,
                    verification_token_hash TEXT,
                    verification_expires_at TEXT,
                    verification_attempts INTEGER NOT NULL DEFAULT 0,
                    verification_answer_index INTEGER,
                    verification_message_id INTEGER,
                    verification_remaining_seconds INTEGER,
                    verification_ban_until TEXT,
                    joined_at TEXT,
                    first_message_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(chat_id, user_id)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_moderation_events_chat_action_id
                ON moderation_events(chat_id, action, id DESC)
                """
            )
            moderation_columns = {row[1] for row in connection.execute("PRAGMA table_info(moderation_events)")}
            if "review_message_id" not in moderation_columns:
                _ = connection.execute("ALTER TABLE moderation_events ADD COLUMN review_message_id INTEGER")
            if "reviewed_by_user_id" not in moderation_columns:
                _ = connection.execute("ALTER TABLE moderation_events ADD COLUMN reviewed_by_user_id INTEGER")
            if "reviewed_at" not in moderation_columns:
                _ = connection.execute("ALTER TABLE moderation_events ADD COLUMN reviewed_at TEXT")
            if "content_version" not in moderation_columns:
                _ = connection.execute(
                    "ALTER TABLE moderation_events ADD COLUMN content_version INTEGER NOT NULL DEFAULT 1"
                )
            if "ban_carried_out" not in moderation_columns:
                _ = connection.execute(
                    "ALTER TABLE moderation_events ADD COLUMN ban_carried_out INTEGER NOT NULL DEFAULT 0"
                )
            if "decision_version" not in moderation_columns:
                _ = connection.execute(
                    "ALTER TABLE moderation_events ADD COLUMN decision_version INTEGER NOT NULL DEFAULT 0"
                )
            if "flagged_text" not in moderation_columns:
                _ = connection.execute("ALTER TABLE moderation_events ADD COLUMN flagged_text TEXT")
            if "review_claim" not in moderation_columns:
                _ = connection.execute("ALTER TABLE moderation_events ADD COLUMN review_claim TEXT")
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS message_revisions (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    revision INTEGER NOT NULL,
                    judged INTEGER NOT NULL DEFAULT 0,
                    content TEXT NOT NULL,
                    changed_at TEXT NOT NULL,
                    edited INTEGER NOT NULL,
                    update_id INTEGER,
                    received_at TEXT NOT NULL,
                    PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            _ = connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_message_revisions_received ON message_revisions(received_at)"
            )
            columns = {row[1] for row in connection.execute("PRAGMA table_info(member_onboarding)")}
            if "verification_flow" not in columns:
                _ = connection.execute(
                    "ALTER TABLE member_onboarding ADD COLUMN verification_flow TEXT NOT NULL DEFAULT 'join_request'"
                )
            if "verification_answer_index" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_answer_index INTEGER")
            if "verification_message_id" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_message_id INTEGER")
            if "verification_remaining_seconds" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_remaining_seconds INTEGER")
            if "verification_ban_until" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_ban_until TEXT")
            if "verification_decided_at" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_decided_at TEXT")
            if "verification_held_until" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_held_until TEXT")
            if "verification_hold_confirmed" not in columns:
                _ = connection.execute(
                    "ALTER TABLE member_onboarding ADD COLUMN verification_hold_confirmed INTEGER NOT NULL DEFAULT 0"
                )
            if "verification_held_at" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_held_at TEXT")
            if "verification_hold_replaced" not in columns:
                _ = connection.execute(
                    "ALTER TABLE member_onboarding ADD COLUMN verification_hold_replaced INTEGER NOT NULL DEFAULT 0"
                )
            if "verification_prior_mute" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_prior_mute TEXT")
            if "verification_left_hold" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_left_hold TEXT")
            if "verification_session_at" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_session_at TEXT")
            if "verification_review_at" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_review_at TEXT")
            if "verification_review_attempts" not in columns:
                _ = connection.execute(
                    "ALTER TABLE member_onboarding ADD COLUMN verification_review_attempts INTEGER NOT NULL DEFAULT 0"
                )
            if "verification_admission" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_admission TEXT")
            if "verification_requested_at" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_requested_at TEXT")
            if "verification_blocked_state" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_blocked_state TEXT")
            if "verification_retry_at" not in columns:
                _ = connection.execute("ALTER TABLE member_onboarding ADD COLUMN verification_retry_at TEXT")
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS blocked_indicators (
                    indicator_type TEXT NOT NULL,
                    indicator_value TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(indicator_type, indicator_value)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS member_first_observations (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    first_message_at TEXT NOT NULL,
                    PRIMARY KEY(chat_id, user_id)
                )
                """
            )
            if "message_id" not in {
                row[1] for row in connection.execute("PRAGMA table_info(member_first_observations)")
            }:
                _ = connection.execute("ALTER TABLE member_first_observations ADD COLUMN message_id INTEGER")
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS join_request_events (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    requested_at TEXT NOT NULL,
                    display_name TEXT,
                    username TEXT,
                    invite_link TEXT,
                    decision TEXT NOT NULL DEFAULT 'pending',
                    reason TEXT,
                    updated_at TEXT NOT NULL,
                    user_chat_id INTEGER,
                    group_title TEXT,
                    revision INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(chat_id, user_id, requested_at)
                )
                """
            )
            event_columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(join_request_events)").fetchall()}
            if "user_chat_id" not in event_columns:
                _ = connection.execute("ALTER TABLE join_request_events ADD COLUMN user_chat_id INTEGER")
            if "group_title" not in event_columns:
                _ = connection.execute("ALTER TABLE join_request_events ADD COLUMN group_title TEXT")
            if "revision" not in event_columns:
                _ = connection.execute(
                    "ALTER TABLE join_request_events ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"
                )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_join_request_events_chat_time
                ON join_request_events(chat_id, requested_at)
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS join_guard_state (
                    chat_id INTEGER PRIMARY KEY,
                    mode TEXT NOT NULL,
                    defense_until TEXT,
                    last_attack_at TEXT,
                    last_notice_at TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS assistant_sessions (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(chat_id, user_id)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS assistant_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_assistant_messages_context
                ON assistant_messages(chat_id, user_id, id DESC)
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS assistant_memory_preferences (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    memory_enabled INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(chat_id, user_id)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS assistant_user_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(chat_id, user_id, content)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS webhook_updates (
                    update_id INTEGER PRIMARY KEY,
                    status TEXT NOT NULL,
                    leased_at TEXT NOT NULL,
                    processed_at TEXT,
                    payload_json TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 1,
                    next_retry_at TEXT,
                    last_error TEXT
                )
                """
            )
            webhook_cols = {
                str(row[1]) for row in connection.execute("PRAGMA table_info(webhook_updates)").fetchall()
            }
            if "payload_json" not in webhook_cols:
                _ = connection.execute("ALTER TABLE webhook_updates ADD COLUMN payload_json TEXT")
            if "attempt_count" not in webhook_cols:
                _ = connection.execute(
                    "ALTER TABLE webhook_updates ADD COLUMN attempt_count INTEGER NOT NULL DEFAULT 1"
                )
            if "next_retry_at" not in webhook_cols:
                _ = connection.execute("ALTER TABLE webhook_updates ADD COLUMN next_retry_at TEXT")
            if "last_error" not in webhook_cols:
                _ = connection.execute("ALTER TABLE webhook_updates ADD COLUMN last_error TEXT")
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS scheduled_message_deletions (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    due_at TEXT NOT NULL,
                    verification_user_id INTEGER,
                    PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            deletion_columns = {row[1] for row in connection.execute("PRAGMA table_info(scheduled_message_deletions)")}
            if "verification_user_id" not in deletion_columns:
                _ = connection.execute("ALTER TABLE scheduled_message_deletions ADD COLUMN verification_user_id INTEGER")
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_scheduled_message_deletions_due
                ON scheduled_message_deletions(due_at)
                """
            )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_webhook_updates_processed_at
                ON webhook_updates(status, processed_at)
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS group_messages (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    username TEXT,
                    is_bot INTEGER NOT NULL DEFAULT 0,
                    text TEXT NOT NULL,
                    reply_to_message_id INTEGER,
                    sent_at TEXT NOT NULL,
                    edited_at TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_group_messages_chat_sent_msg
                ON group_messages(chat_id, sent_at, message_id)
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS group_members (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    username TEXT,
                    display_name_history_json TEXT NOT NULL DEFAULT '[]',
                    public_profile_json TEXT NOT NULL DEFAULT '{}',
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(chat_id, user_id)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_group_members_chat_username
                ON group_members(chat_id, username)
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS long_term_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER,
                    scope TEXT NOT NULL,
                    memory_key TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    source_message_id INTEGER,
                    source_author_id INTEGER,
                    source_excerpt TEXT NOT NULL DEFAULT '',
                    confirmation_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    expires_at TEXT,
                    version INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_long_term_memories_scope
                ON long_term_memories(chat_id, scope, status, user_id)
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS user_memory_opt_in (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    auto_extract_enabled INTEGER NOT NULL DEFAULT 0,
                    revoked_at TEXT,
                    updated_at TEXT NOT NULL,
                    clear_generation INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(chat_id, user_id)
                )
                """
            )
            opt_in_cols = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(user_memory_opt_in)").fetchall()
            }
            if "clear_generation" not in opt_in_cols:
                _ = connection.execute(
                    "ALTER TABLE user_memory_opt_in ADD COLUMN clear_generation INTEGER NOT NULL DEFAULT 0"
                )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_extraction_cursors (
                    chat_id INTEGER PRIMARY KEY,
                    last_sent_at TEXT NOT NULL,
                    last_message_id INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS group_member_aliases (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    subject_user_id INTEGER NOT NULL,
                    alias TEXT NOT NULL,
                    normalized_alias TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    created_by_user_id INTEGER NOT NULL,
                    source_message_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_group_member_aliases_lookup
                ON group_member_aliases(chat_id, status, normalized_alias)
                """
            )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_group_member_aliases_subject
                ON group_member_aliases(chat_id, subject_user_id, status)
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS member_subjective_notes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    author_user_id INTEGER NOT NULL,
                    subject_user_id INTEGER,
                    subject_label TEXT NOT NULL DEFAULT '',
                    content TEXT NOT NULL,
                    source_message_id INTEGER,
                    status TEXT NOT NULL DEFAULT 'active',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_member_subjective_notes_author
                ON member_subjective_notes(chat_id, author_user_id, subject_user_id, status)
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_command_operations (
                    chat_id INTEGER NOT NULL,
                    command_message_id INTEGER NOT NULL,
                    action_index INTEGER NOT NULL DEFAULT 0,
                    actor_user_id INTEGER NOT NULL,
                    intent TEXT NOT NULL,
                    result_status TEXT NOT NULL,
                    reply_text TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(chat_id, command_message_id, action_index)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS memory_command_clarifications (
                    chat_id INTEGER NOT NULL,
                    actor_user_id INTEGER NOT NULL,
                    source_message_id INTEGER NOT NULL,
                    pending_plan_json TEXT NOT NULL,
                    candidates_json TEXT NOT NULL,
                    prompt_text TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    PRIMARY KEY(chat_id, actor_user_id)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS lotteries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER,
                    result_message_id INTEGER,
                    prize TEXT NOT NULL,
                    prize_description TEXT NOT NULL DEFAULT '',
                    winner_count INTEGER NOT NULL,
                    created_by INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    announced INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    ends_at TEXT,
                    target_entries INTEGER,
                    round INTEGER NOT NULL DEFAULT 0,
                    activity_frozen INTEGER NOT NULL DEFAULT 0,
                    card_closed INTEGER NOT NULL DEFAULT 0,
                    announce_token TEXT,
                    announce_lease_until TEXT
                )
                """
            )
            self._upgrade_sqlite_lotteries(connection)
            _ = connection.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS idx_lotteries_one_open_per_chat
                    ON lotteries(chat_id) WHERE status = 'open'
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS lottery_entries (
                    lottery_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    display_name TEXT NOT NULL DEFAULT '',
                    username TEXT,
                    status TEXT NOT NULL,
                    entered_at TEXT NOT NULL,
                    won_at TEXT,
                    claim_expires_at TEXT,
                    claimed_at TEXT,
                    notice_status TEXT,
                    notice_attempts INTEGER NOT NULL DEFAULT 0,
                    notice_next_at TEXT,
                    PRIMARY KEY(lottery_id, user_id)
                )
                """
            )
            entry_columns = {row[1] for row in connection.execute("PRAGMA table_info(lottery_entries)")}
            if "notice_status" not in entry_columns:
                _ = connection.execute("ALTER TABLE lottery_entries ADD COLUMN notice_status TEXT")
            if "notice_attempts" not in entry_columns:
                _ = connection.execute(
                    "ALTER TABLE lottery_entries ADD COLUMN notice_attempts INTEGER NOT NULL DEFAULT 0"
                )
            if "notice_next_at" not in entry_columns:
                _ = connection.execute("ALTER TABLE lottery_entries ADD COLUMN notice_next_at TEXT")
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS lottery_activity (
                    lottery_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    active_days INTEGER NOT NULL,
                    PRIMARY KEY(lottery_id, user_id)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS member_joins (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    joined_at TEXT NOT NULL,
                    reported INTEGER,
                    PRIMARY KEY(chat_id, user_id)
                )
                """
            )
            joins_without_source = "reported" not in {
                row[1] for row in connection.execute("PRAGMA table_info(member_joins)")
            }
            if joins_without_source:
                _ = connection.execute("ALTER TABLE member_joins ADD COLUMN reported INTEGER")
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS member_departures (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    left_at TEXT NOT NULL,
                    rejoined INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(chat_id, user_id)
                )
                """
            )
            if "rejoined" not in {row[1] for row in connection.execute("PRAGMA table_info(member_departures)")}:
                _ = connection.execute(
                    "ALTER TABLE member_departures ADD COLUMN rejoined INTEGER NOT NULL DEFAULT 0"
                )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS mute_actions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    trigger_message_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    actor_user_id INTEGER NOT NULL,
                    target_user_id INTEGER NOT NULL,
                    target_name TEXT NOT NULL DEFAULT '',
                    reported_message_id INTEGER,
                    minutes INTEGER NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    muted_until TEXT NOT NULL,
                    notified INTEGER NOT NULL DEFAULT 0,
                    notice_message_id INTEGER,
                    UNIQUE(chat_id, trigger_message_id)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_mute_actions_target
                    ON mute_actions(chat_id, target_user_id, id)
                """
            )
            mute_columns = {row[1] for row in connection.execute("PRAGMA table_info(mute_actions)")}
            if "notice_status" not in mute_columns:
                _ = connection.execute("ALTER TABLE mute_actions ADD COLUMN notice_status TEXT")
            if "notice_token" not in mute_columns:
                _ = connection.execute("ALTER TABLE mute_actions ADD COLUMN notice_token TEXT")
            if "notice_lease_until" not in mute_columns:
                _ = connection.execute("ALTER TABLE mute_actions ADD COLUMN notice_lease_until TEXT")
            if "settle_attempts" not in mute_columns:
                _ = connection.execute("ALTER TABLE mute_actions ADD COLUMN settle_attempts INTEGER NOT NULL DEFAULT 0")
                _ = connection.execute("ALTER TABLE mute_actions ADD COLUMN settle_retry_at TEXT")
            if "notice_attempts" not in mute_columns:
                _ = connection.execute("ALTER TABLE mute_actions ADD COLUMN notice_attempts INTEGER NOT NULL DEFAULT 0")
                _ = connection.execute("ALTER TABLE mute_actions ADD COLUMN notice_retry_at TEXT")
            _ = connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_mute_actions_created ON mute_actions(created_at)"
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS member_action_leases (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    token TEXT NOT NULL,
                    lease_until TEXT NOT NULL,
                    PRIMARY KEY(chat_id, user_id)
                )
                """
            )
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS member_pending_writes (
                    chat_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    token TEXT NOT NULL,
                    until TEXT NOT NULL,
                    PRIMARY KEY(chat_id, user_id, token)
                )
                """
            )
            lottery_columns = {row[1] for row in connection.execute("PRAGMA table_info(lotteries)")}
            if "result_version" not in lottery_columns:
                _ = connection.execute("ALTER TABLE lotteries ADD COLUMN result_version INTEGER NOT NULL DEFAULT 0")
            if "result_rendered" not in lottery_columns:
                _ = connection.execute("ALTER TABLE lotteries ADD COLUMN result_rendered INTEGER NOT NULL DEFAULT 0")
            if "result_token" not in lottery_columns:
                _ = connection.execute("ALTER TABLE lotteries ADD COLUMN result_token TEXT")
            if "result_lease_until" not in lottery_columns:
                _ = connection.execute("ALTER TABLE lotteries ADD COLUMN result_lease_until TEXT")
            if "card_reopened" not in lottery_columns:
                _ = connection.execute("ALTER TABLE lotteries ADD COLUMN card_reopened INTEGER NOT NULL DEFAULT 0")
            if "card_lost_id" not in lottery_columns:
                _ = connection.execute("ALTER TABLE lotteries ADD COLUMN card_lost_id INTEGER")
                _ = connection.execute("ALTER TABLE lotteries ADD COLUMN card_retry_at TEXT")
                _ = connection.execute("ALTER TABLE lotteries ADD COLUMN card_attempts INTEGER NOT NULL DEFAULT 0")
            _ = connection.execute(
                """
                CREATE TABLE IF NOT EXISTS lottery_commands (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    lottery_id INTEGER,
                    refusal TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(chat_id, message_id)
                )
                """
            )
            if "unopened_notice" not in lottery_columns:
                _ = connection.execute("ALTER TABLE lotteries ADD COLUMN unopened_notice INTEGER NOT NULL DEFAULT 0")
            if "paused_at" not in lottery_columns:
                _ = connection.execute("ALTER TABLE lotteries ADD COLUMN paused_at TEXT")
            if "entry_count" not in lottery_columns:
                _ = connection.execute("ALTER TABLE lotteries ADD COLUMN entry_count INTEGER NOT NULL DEFAULT 0")
                _ = connection.execute(
                    """
                    UPDATE lotteries SET entry_count=(
                        SELECT COUNT(*) FROM lottery_entries WHERE lottery_entries.lottery_id=lotteries.id
                    )
                    """
                )
            if "prize_description" not in lottery_columns:
                _ = connection.execute(
                    "ALTER TABLE lotteries ADD COLUMN prize_description TEXT NOT NULL DEFAULT ''"
                )
            _ = connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_moderation_events_member_time
                    ON moderation_events(chat_id, user_id, created_at)
                """
            )
            if joins_without_source:
                _ = connection.execute(_RECOVER_REPORTED_JOINS)
            connection.commit()

    @staticmethod
    def _upgrade_sqlite_lotteries(connection: DatabaseConnection) -> None:
        """Rebuild a pre-target ``lotteries`` table once; SQLite cannot drop NOT NULL in place."""
        connection.commit()
        # Serialises two processes starting together; the loser sees the finished upgrade.
        _ = connection.execute("BEGIN IMMEDIATE")
        columns = {str(row[1]) for row in connection.execute("PRAGMA table_info(lotteries)")}
        if "target_entries" in columns:
            connection.commit()
            return
        try:
            for statement in (
                """
                CREATE TABLE lotteries_upgrade (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER,
                    result_message_id INTEGER,
                    prize TEXT NOT NULL,
                    prize_description TEXT NOT NULL DEFAULT '',
                    winner_count INTEGER NOT NULL,
                    created_by INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    announced INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    ends_at TEXT,
                    target_entries INTEGER,
                    round INTEGER NOT NULL DEFAULT 0,
                    activity_frozen INTEGER NOT NULL DEFAULT 0,
                    card_closed INTEGER NOT NULL DEFAULT 0,
                    announce_token TEXT,
                    announce_lease_until TEXT
                )
                """,
                """
                INSERT INTO lotteries_upgrade(
                    id, chat_id, message_id, result_message_id, prize, winner_count,
                    created_by, status, announced, created_at, ends_at
                )
                SELECT id, chat_id, message_id, result_message_id, prize, winner_count,
                       created_by, status, announced, created_at, ends_at
                FROM lotteries
                """,
                "DROP TABLE lotteries",
                "ALTER TABLE lotteries_upgrade RENAME TO lotteries",
            ):
                _ = connection.execute(statement)
        except BaseException:
            connection.rollback()
            raise
        connection.commit()

    @override
    def _lock_for_write(self, connection: DatabaseConnection, lock_key: int) -> None:
        del lock_key  # SQLite has a single writer, so its write lock already covers every key.
        _ = connection.execute("BEGIN IMMEDIATE")

    def record(
        self,
        incoming: MessageInput,
        normalized: NormalizedMessage,
        signals: SuspicionSignals,
        verdict: ModerationVerdict | None,
        action: Action,
        review_status: ReviewStatus,
    ) -> int:
        """Store the result of a review; for messages without a registered revision."""
        stored = self.record_judgement(incoming, normalized, signals, verdict, action, review_status)
        if stored is not None:
            return stored[0]
        row = self.query_one(  # somebody has decided about this text already
            "SELECT id FROM moderation_events WHERE chat_id=%s AND message_id=%s", (incoming.chat_id, incoming.message_id)
        )
        if row is None:
            raise RuntimeError("Saved moderation event was not found")
        return database_integer(row["id"])

    def record_judgement(
        self,
        incoming: MessageInput,
        normalized: NormalizedMessage,
        signals: SuspicionSignals,
        verdict: ModerationVerdict | None,
        action: Action,
        review_status: ReviewStatus,
    ) -> tuple[int, int] | None:
        """Store the result of a review and return the event with its content version.

        None, changing nothing, if the text it is about is no longer the latest one of the message,
        or an administrator has decided about it in the meantime.
        """
        now = incoming.sent_at.isoformat()
        payload = None if verdict is None else json.dumps(
            {
                "is_ad": verdict.is_ad,
                "category": verdict.category,
                "confidence": verdict.confidence,
                "evidence": verdict.evidence,
                "reason": verdict.reason,
            }, ensure_ascii=False,
        )
        with self.write_transaction(incoming.chat_id) as connection:
            if not self._is_latest(connection, incoming.chat_id, incoming.message_id, incoming.revision):
                return None
            stored = connection.execute(
                """
                INSERT INTO moderation_events (
                    chat_id, message_id, user_id, username, raw_text, normalized_text,
                    urls_json, signals_json, verdict_json, action, review_status, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(chat_id, message_id) DO UPDATE SET
                    username=excluded.username,
                    raw_text=excluded.raw_text,
                    normalized_text=excluded.normalized_text,
                    urls_json=excluded.urls_json,
                    signals_json=excluded.signals_json,
                    verdict_json=excluded.verdict_json,
                    action=excluded.action,
                    review_status=excluded.review_status,
                    content_version=CASE
                        WHEN moderation_events.raw_text <> excluded.raw_text
                        THEN moderation_events.content_version + 1
                        ELSE moderation_events.content_version
                    END,
                    review_message_id=CASE
                        WHEN moderation_events.raw_text <> excluded.raw_text
                             OR excluded.review_status <> 'pending'
                        THEN NULL
                        ELSE moderation_events.review_message_id
                    END,
                    reviewed_by_user_id=CASE
                        WHEN moderation_events.raw_text <> excluded.raw_text THEN NULL
                        ELSE moderation_events.reviewed_by_user_id
                    END,
                    reviewed_at=CASE
                        WHEN moderation_events.raw_text <> excluded.raw_text THEN NULL
                        ELSE moderation_events.reviewed_at
                    END,
                    decision_version=moderation_events.decision_version + 1,
                    review_claim=NULL,
                    flagged_text=CASE
                        WHEN moderation_events.review_status NOT IN ('pending', 'resolving') THEN NULL
                        WHEN moderation_events.raw_text <> excluded.raw_text
                        THEN COALESCE(moderation_events.flagged_text, moderation_events.raw_text)
                        ELSE moderation_events.flagged_text
                    END,
                    updated_at=excluded.updated_at
                WHERE moderation_events.review_status <> 'confirmed'
                  AND (
                      moderation_events.raw_text <> excluded.raw_text
                      OR moderation_events.review_status NOT IN ('false_positive', 'resolving')
                  )
                """,
                (
                    incoming.chat_id, incoming.message_id, incoming.user_id, incoming.username,
                    normalized.raw_text, normalized.normalized_text,
                    self._json_value(json.dumps(normalized.urls, ensure_ascii=False)),
                    self._json_value(json.dumps({"score": signals.score, "reasons": signals.reasons}, ensure_ascii=False)),
                    self._json_value(payload) if payload is not None else None,
                    action.value, review_status.value, now, now,
                ),
            ).rowcount == 1
            if incoming.revision is not None:
                _ = connection.execute(
                    "UPDATE message_revisions SET judged=revision WHERE chat_id=%s AND message_id=%s",
                    (incoming.chat_id, incoming.message_id),
                )
            row = connection.execute(
                "SELECT id, content_version FROM moderation_events WHERE chat_id=%s AND message_id=%s",
                (incoming.chat_id, incoming.message_id),
            ).fetchone()
            if row is None:
                raise RuntimeError("Saved moderation event was not found")
            return (database_integer(row[0]), database_integer(row[1])) if stored else None

    # --- revisions of a message ---------------------------------------------------------------------

    def register_message_revision(
        self, incoming: MessageInput, changed_at: datetime, *, edited: bool, update_id: int | None
    ) -> int:
        """Say that this text of a message has come in, before anything is asked about it.

        Returns its number for ``MessageInput.revision``, or 0 if a later text is known already. Later
        is by Telegram's own time; within one second an edit comes after the original, and among edits
        the update number decides. Without that number the one that comes in last counts as later.

        An event that still waits for a decision shows the new text from here on. So nobody decides
        about the old one while the new one is being reviewed, or if that review never finishes.
        """
        chat_id, message_id = incoming.chat_id, incoming.message_id
        at = changed_at.astimezone(timezone.utc).replace(microsecond=0)
        content = hashlib.sha256(f"{incoming.media_type or ''}\0{incoming.text}".encode(errors="replace")).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        with self.write_transaction(chat_id) as connection:
            row = connection.execute(
                """
                SELECT revision, content, changed_at, edited, update_id FROM message_revisions
                WHERE chat_id=%s AND message_id=%s
                """,
                (chat_id, message_id),
            ).fetchone()
            if row is None:
                _ = connection.execute(
                    """
                    INSERT INTO message_revisions(
                        chat_id, message_id, revision, content, changed_at, edited, update_id, received_at
                    ) VALUES (%s, %s, 1, %s, %s, %s, %s, %s)
                    """,
                    (chat_id, message_id, content, at.isoformat(), int(edited), update_id, now),
                )
                revision = 1
            else:
                known = (datetime.fromisoformat(str(_optional_timestamp(row[2]))), database_integer(row[3]))
                known_update = None if row[4] is None else database_integer(row[4])
                same = (at, int(edited)) == known
                outdated = (at, int(edited)) < known or (
                    same and update_id is not None and known_update is not None and update_id < known_update
                )
                revision = database_integer(row[0])
                if content != str(row[1]):
                    if outdated:
                        return 0
                    revision += 1
                if not outdated:
                    _ = connection.execute(
                        """
                        UPDATE message_revisions
                        SET revision=%s, content=%s, changed_at=%s, edited=%s, update_id=%s, received_at=%s
                        WHERE chat_id=%s AND message_id=%s
                        """,
                        (
                            revision, content, at.isoformat(), int(edited),
                            known_update if same and update_id is None else update_id, now, chat_id, message_id,
                        ),
                    )
            normalized = normalize_message(incoming.text)
            _ = connection.execute(
                """
                UPDATE moderation_events
                SET flagged_text=COALESCE(flagged_text, raw_text), raw_text=%s, normalized_text=%s, urls_json=%s,
                    signals_json=%s, verdict_json=NULL,
                    review_status=%s, content_version=content_version+1, decision_version=decision_version+1,
                    review_message_id=NULL, review_claim=NULL, updated_at=%s
                WHERE chat_id=%s AND message_id=%s AND action=%s AND review_status IN (%s, %s) AND raw_text<>%s
                """,
                (
                    normalized.raw_text, normalized.normalized_text,
                    self._json_value(json.dumps(normalized.urls, ensure_ascii=False)),
                    self._json_value(json.dumps({"score": 0, "reasons": [_EDIT_UNJUDGED]}, ensure_ascii=False)),
                    ReviewStatus.PENDING.value, now, chat_id, message_id,
                    Action.NEEDS_REVIEW.value, ReviewStatus.PENDING.value, "resolving", normalized.raw_text,
                ),
            )
        return revision

    @staticmethod
    def _is_latest(connection: DatabaseConnection, chat_id: int, message_id: int, revision: int | None) -> bool:
        if revision is None:
            return True
        row = connection.execute(
            "SELECT revision FROM message_revisions WHERE chat_id=%s AND message_id=%s", (chat_id, message_id)
        ).fetchone()
        return revision != 0 and (row is None or database_integer(row[0]) == revision)

    def is_latest_revision(self, incoming: MessageInput) -> bool:
        with closing(self._connect()) as connection:
            return self._is_latest(connection, incoming.chat_id, incoming.message_id, incoming.revision)

    def prune_message_revisions(self, cutoff_iso: str, batch_limit: int = 500) -> int:
        """Forget them once no older update about the message can still be on its way."""
        return self.execute_write(
            """
            DELETE FROM message_revisions WHERE (chat_id, message_id) IN (
                SELECT chat_id, message_id FROM message_revisions WHERE received_at < %s LIMIT %s
            )
            """,
            (cutoff_iso, batch_limit),
        )

    def edited_content(self, event_id: int, chat_id: int) -> EditedContent:
        """What has become of the text that replaced the one somebody was deciding about."""
        row = self.query_one(
            """
            SELECT e.action, e.review_status, r.revision, r.judged FROM moderation_events e
            LEFT JOIN message_revisions r ON r.chat_id=e.chat_id AND r.message_id=e.message_id
            WHERE e.id=%s AND e.chat_id=%s
            """,
            (event_id, chat_id),
        )
        if row is None or row["action"] == Action.NEEDS_REVIEW.value:
            return "review" if row is None or row["revision"] == row["judged"] else "judging"
        return "allowed" if row["review_status"] == ReviewStatus.NOT_REQUIRED.value else "decided"

    def moderation_event_version(self, event_id: int, chat_id: int) -> int | None:
        row = self.query_one(
            "SELECT content_version FROM moderation_events WHERE id=%s AND chat_id=%s",
            (event_id, chat_id),
        )
        return database_integer(row["content_version"]) if row is not None else None

    def set_moderation_review_message(
        self,
        event_id: int,
        chat_id: int,
        review_message_id: int,
        *,
        expected_version: int | None = None,
    ) -> bool:
        """Bind a Telegram review card ID strictly to the pending version it was sent for."""
        with closing(self._connect()) as connection:
            if expected_version is not None:
                cursor = connection.execute(
                    """UPDATE moderation_events SET review_message_id=%s
                    WHERE id=%s AND chat_id=%s AND action=%s AND review_status=%s
                      AND content_version=%s""",
                    (
                        review_message_id, event_id, chat_id,
                        Action.NEEDS_REVIEW.value, ReviewStatus.PENDING.value, expected_version,
                    ),
                )
            else:
                cursor = connection.execute(
                    """UPDATE moderation_events SET review_message_id=%s
                    WHERE id=%s AND chat_id=%s AND action=%s AND review_status=%s""",
                    (review_message_id, event_id, chat_id, Action.NEEDS_REVIEW.value, ReviewStatus.PENDING.value),
                )
            connection.commit()
            return cursor.rowcount == 1

    def moderation_target_user(self, event_id: int, chat_id: int) -> int | None:
        row = self.query_one(
            "SELECT user_id FROM moderation_events WHERE id=%s AND chat_id=%s", (event_id, chat_id)
        )
        return None if row is None else database_integer(row["user_id"])

    def claim_moderation_review(
        self,
        event_id: int,
        chat_id: int,
        now: str,
        *,
        review_message_id: int | None = None,
        take_over: bool = False,
    ) -> ModerationReviewTarget | None:
        """Atomically reserve one pending moderation review for an administrator decision.

        When ``review_message_id`` is supplied (Telegram card callback path), the event
        must already have that exact card bound; ``review_message_id IS NULL`` is strictly
        rejected so stale cards cannot claim a newly edited version before its card is bound.
        Omitting ``review_message_id`` is reserved for non-card internal/API callers.

        ``take_over`` also claims a review that somebody else had claimed. Only for the holder of the
        member's lock: every claim is made under it, so that other one was cut off or has lost its
        turn. It can no longer finish, as only the latest ``claim`` does.
        """
        claim = secrets.token_hex(8)
        claimable = (ReviewStatus.PENDING.value, "resolving" if take_over else ReviewStatus.PENDING.value)
        with closing(self._connect()) as connection:
            _ = connection.execute("BEGIN IMMEDIATE")
            if review_message_id is not None:
                cursor = connection.execute(
                    """UPDATE moderation_events SET review_status=%s,updated_at=%s,review_claim=%s
                    WHERE id=%s AND chat_id=%s AND action=%s AND review_status IN (%s, %s)
                      AND review_message_id=%s""",
                    (
                        "resolving", now, claim, event_id, chat_id,
                        Action.NEEDS_REVIEW.value, *claimable, review_message_id,
                    ),
                )
            else:
                cursor = connection.execute(
                    """UPDATE moderation_events SET review_status=%s,updated_at=%s,review_claim=%s
                    WHERE id=%s AND chat_id=%s AND action=%s AND review_status IN (%s, %s)""",
                    ("resolving", now, claim, event_id, chat_id, Action.NEEDS_REVIEW.value, *claimable),
                )
            if cursor.rowcount != 1:
                connection.rollback()
                return None
            row = connection.execute(
                "SELECT message_id,user_id,content_version FROM moderation_events WHERE id=%s AND chat_id=%s",
                (event_id, chat_id),
            ).fetchone()
            connection.commit()
        if row is None:
            return None
        return ModerationReviewTarget(
            event_id,
            chat_id,
            database_integer(row[0]),
            database_integer(row[1]),
            content_version=database_integer(row[2]),
            claim=claim,
        )

    def complete_moderation_review(
        self,
        event_id: int,
        chat_id: int,
        actor_user_id: int,
        action: Action,
        review_status: ReviewStatus,
        now: str,
        *,
        expected_version: int | None = None,
        claim: str | None = None,
    ) -> bool:
        condition, parameters = self._own_claim(event_id, chat_id, expected_version, claim)
        return self.execute_write(
            """UPDATE moderation_events SET action=%s,review_status=%s,reviewed_by_user_id=%s,
            reviewed_at=%s,updated_at=%s,review_claim=NULL,decision_version=decision_version+1""" + condition,
            (action.value, review_status.value, actor_user_id, now, now, *parameters),
        ) == 1

    def reopen_moderation_review(
        self,
        event_id: int,
        chat_id: int,
        now: str,
        *,
        expected_version: int | None = None,
        claim: str | None = None,
    ) -> None:
        condition, parameters = self._own_claim(event_id, chat_id, expected_version, claim)
        _ = self.execute_write(
            "UPDATE moderation_events SET review_status=%s,updated_at=%s,review_claim=NULL" + condition,
            (ReviewStatus.PENDING.value, now, *parameters),
        )

    @staticmethod
    def _own_claim(
        event_id: int, chat_id: int, version: int | None, claim: str | None
    ) -> tuple[LiteralString, tuple[object, ...]]:
        condition: LiteralString = " WHERE id=%s AND chat_id=%s AND review_status=%s"
        parameters: tuple[object, ...] = (event_id, chat_id, "resolving")
        if version is not None:
            condition, parameters = condition + " AND content_version=%s", (*parameters, version)
        if claim is not None:
            condition, parameters = condition + " AND review_claim=%s", (*parameters, claim)
        return condition, parameters

    def execute_all_or_nothing(
        self,
        statements: list[tuple[LiteralString, tuple[object, ...]]],
        *,
        lock_key: int | None = None,
    ) -> bool:
        """Commit only if every statement changed exactly one row; otherwise change nothing."""
        with closing(self._connect()) as connection:
            if lock_key is not None:
                self._lock_for_write(connection, lock_key)
            for sql, parameters in statements:
                if connection.execute(sql, parameters).rowcount != 1:
                    connection.rollback()
                    return False
            connection.commit()
        return True

    def assistant_memory_enabled(self, chat_id: int, user_id: int) -> bool:
        row = self.query_one(
            "SELECT memory_enabled FROM assistant_memory_preferences WHERE chat_id=%s AND user_id=%s",
            (chat_id, user_id),
        )
        return bool(row and row["memory_enabled"])

    def user_memory_preference(self, chat_id: int, user_id: int) -> bool | None:
        """Return explicit /memory on (True) or /memory off (False), or None if unset."""
        row = self.query_one(
            "SELECT memory_enabled FROM assistant_memory_preferences WHERE chat_id=%s AND user_id=%s",
            (chat_id, user_id),
        )
        return bool(row["memory_enabled"]) if row is not None else None

    def set_assistant_memory_enabled(self, chat_id: int, user_id: int, enabled: bool, now: str) -> None:
        with closing(self._connect()) as connection:
            _ = connection.execute(
                """
                INSERT INTO assistant_memory_preferences(chat_id, user_id, memory_enabled, updated_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    memory_enabled=excluded.memory_enabled, updated_at=excluded.updated_at
                """,
                (chat_id, user_id, enabled, now),
            )
            connection.commit()

    def remember_assistant_fact(self, chat_id: int, user_id: int, content: str, now: str) -> None:
        with closing(self._connect()) as connection:
            _ = connection.execute(
                """
                INSERT INTO assistant_user_memories(chat_id, user_id, content, created_at, updated_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT(chat_id, user_id, content) DO UPDATE SET updated_at=excluded.updated_at
                """,
                (chat_id, user_id, content, now, now),
            )
            connection.commit()

    def clear_assistant_memories(self, chat_id: int, user_id: int) -> int:
        return self.execute_write(
            "DELETE FROM assistant_user_memories WHERE chat_id=%s AND user_id=%s", (chat_id, user_id)
        )

    def assistant_memories(self, chat_id: int, user_id: int, limit: int = 20) -> list[str]:
        rows = self.query_all(
            """
            SELECT content FROM assistant_user_memories
            WHERE chat_id=%s AND user_id=%s
            ORDER BY updated_at DESC, id DESC LIMIT %s
            """,
            (chat_id, user_id, limit),
        )
        return [str(row["content"]) for row in rows]

    def assistant_context(self, chat_id: int, user_id: int, limit: int = 12) -> list[tuple[str, str]]:
        rows = self.query_all(
            """
            SELECT role, content FROM assistant_messages
            WHERE chat_id=%s AND user_id=%s
            ORDER BY id DESC LIMIT %s
            """,
            (chat_id, user_id, limit),
        )
        return [(str(row["role"]), str(row["content"])) for row in reversed(rows)]

    def record_assistant_message(
        self, chat_id: int, user_id: int, role: str, content: str, now: str, keep: int = 12
    ) -> None:
        with closing(self._connect()) as connection:
            _ = connection.execute(
                """
                INSERT INTO assistant_sessions(chat_id, user_id, created_at, updated_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET updated_at=excluded.updated_at
                """,
                (chat_id, user_id, now, now),
            )
            _ = connection.execute(
                """
                INSERT INTO assistant_messages(chat_id, user_id, role, content, created_at)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (chat_id, user_id, role, content, now),
            )
            _ = connection.execute(
                """
                DELETE FROM assistant_messages
                WHERE chat_id=%s AND user_id=%s AND id NOT IN (
                    SELECT id FROM assistant_messages
                    WHERE chat_id=%s AND user_id=%s ORDER BY id DESC LIMIT %s
                )
                """,
                (chat_id, user_id, chat_id, user_id, keep),
            )
            connection.commit()

    def assistant_context_with_timestamps(
        self, chat_id: int, user_id: int, limit: int = 12
    ) -> list[tuple[str, str, str]]:
        rows = self.query_all(
            """
            SELECT role, content, created_at FROM assistant_messages
            WHERE chat_id=%s AND user_id=%s
            ORDER BY id DESC LIMIT %s
            """,
            (chat_id, user_id, limit),
        )
        return [
            (str(row["role"]), str(row["content"]), _optional_timestamp(row["created_at"]) or "")
            for row in reversed(rows)
        ]

    # --- 24h group chat message store ---

    @staticmethod
    def _row_to_group_message(row: dict[str, object]) -> GroupMessageRecord:
        reply_id = row["reply_to_message_id"]
        return GroupMessageRecord(
            chat_id=database_integer(row["chat_id"]),
            message_id=database_integer(row["message_id"]),
            user_id=database_integer(row["user_id"]),
            display_name=str(row["display_name"] or ""),
            username=_optional_text(row["username"]),
            is_bot=bool(row["is_bot"]),
            text=str(row["text"] or ""),
            reply_to_message_id=database_integer(reply_id) if reply_id is not None else None,
            sent_at=_optional_timestamp(row["sent_at"]) or "",
            edited_at=_optional_timestamp(row["edited_at"]),
            status=str(row["status"]),
        )

    def upsert_group_message(
        self,
        *,
        chat_id: int,
        message_id: int,
        user_id: int,
        display_name: str,
        username: str | None,
        is_bot: bool,
        text: str,
        reply_to_message_id: int | None,
        sent_at: str,
        now: str,
        edited_at: str | None = None,
        revision: int | None = None,
    ) -> None:
        """Store or idempotently update one active group message without resurrecting invalidated rows.

        Nothing is stored if that ``revision`` is no longer the latest one of the message.
        """
        with self.write_transaction(chat_id) as connection:
            if not self._is_latest(connection, chat_id, message_id, revision):
                return
            _ = connection.execute(
                """
                INSERT INTO group_messages(
                    chat_id, message_id, user_id, display_name, username, is_bot,
                    text, reply_to_message_id, sent_at, edited_at, status, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active', %s, %s)
                ON CONFLICT(chat_id, message_id) DO UPDATE SET
                    display_name=CASE WHEN excluded.display_name <> '' THEN excluded.display_name ELSE group_messages.display_name END,
                    username=COALESCE(excluded.username, group_messages.username),
                    text=CASE WHEN excluded.edited_at IS NOT NULL THEN excluded.text ELSE group_messages.text END,
                    edited_at=COALESCE(excluded.edited_at, group_messages.edited_at),
                    updated_at=excluded.updated_at
                WHERE group_messages.status='active'
                """,
                (
                    chat_id, message_id, user_id, display_name, username, is_bot,
                    text, reply_to_message_id, sent_at, edited_at, now, now,
                ),
            )

    def invalidate_group_message(
        self, chat_id: int, message_id: int, status: str, now: str, *, revision: int | None = None
    ) -> bool:
        """Exclude a message from group context after confirmed ad review or bot deletion."""
        if status not in {"invalidated", "deleted"}:
            raise ValueError(f"Unsupported group message status: {status}")
        with self.write_transaction(chat_id) as connection:
            if not self._is_latest(connection, chat_id, message_id, revision):
                return False
            updated = connection.execute(
                """
                UPDATE group_messages SET status=%s, updated_at=%s
                WHERE chat_id=%s AND message_id=%s
                """,
                (status, now, chat_id, message_id),
            ).rowcount == 1
        try:
            revoked = self.revoke_group_memories_by_source(
                now=now, chat_id=chat_id, source_message_id=message_id
            )
            if revoked:
                logger.info(
                    "repository.group_memories_revoked_by_message chat_id=%s message_id=%s count=%s",
                    chat_id,
                    message_id,
                    revoked,
                )
        except Exception:
            logger.warning(
                "repository.revoke_group_memories_by_message_failed chat_id=%s message_id=%s",
                chat_id,
                message_id,
                exc_info=True,
            )
        return updated

    def prune_expired_group_messages(self, cutoff_iso: str, batch_limit: int = 500) -> int:
        """Delete expired group chat messages in bounded batches."""
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                DELETE FROM group_messages
                WHERE (chat_id, message_id) IN (
                    SELECT chat_id, message_id FROM group_messages
                    WHERE sent_at < %s
                    ORDER BY sent_at ASC, message_id ASC
                    LIMIT %s
                )
                """,
                (cutoff_iso, batch_limit),
            )
            connection.commit()
            return int(cursor.rowcount)

    def get_group_message(
        self, chat_id: int, message_id: int, cutoff_iso: str
    ) -> GroupMessageRecord | None:
        row = self.query_one(
            """
            SELECT chat_id, message_id, user_id, display_name, username, is_bot,
                   text, reply_to_message_id, sent_at, edited_at, status
            FROM group_messages
            WHERE chat_id=%s AND message_id=%s AND status='active' AND sent_at >= %s
            """,
            (chat_id, message_id, cutoff_iso),
        )
        return self._row_to_group_message(row) if row is not None else None

    def recent_group_messages(
        self,
        chat_id: int,
        cutoff_iso: str,
        *,
        since_iso: str | None = None,
        until_iso: str | None = None,
        limit: int = 40,
    ) -> list[GroupMessageRecord]:
        effective_since = max(cutoff_iso, since_iso) if since_iso else cutoff_iso
        if until_iso is not None:
            rows = self.query_all(
                """
                SELECT chat_id, message_id, user_id, display_name, username, is_bot,
                       text, reply_to_message_id, sent_at, edited_at, status
                FROM group_messages
                WHERE chat_id=%s AND status='active'
                  AND sent_at >= %s AND sent_at <= %s
                ORDER BY sent_at DESC, message_id DESC
                LIMIT %s
                """,
                (chat_id, effective_since, until_iso, limit),
            )
        else:
            rows = self.query_all(
                """
                SELECT chat_id, message_id, user_id, display_name, username, is_bot,
                       text, reply_to_message_id, sent_at, edited_at, status
                FROM group_messages
                WHERE chat_id=%s AND status='active' AND sent_at >= %s
                ORDER BY sent_at DESC, message_id DESC
                LIMIT %s
                """,
                (chat_id, effective_since, limit),
            )
        return [self._row_to_group_message(row) for row in reversed(rows)]

    def list_group_messages_page(
        self,
        chat_id: int,
        cutoff_iso: str,
        *,
        since_iso: str | None = None,
        until_iso: str | None = None,
        after_sent_at: str | None = None,
        after_message_id: int = 0,
        limit: int = 100,
    ) -> list[GroupMessageRecord]:
        """Iterate active group messages chronologically using keyset pagination."""
        effective_since = max(cutoff_iso, since_iso) if since_iso else cutoff_iso
        if after_sent_at is not None and until_iso is not None:
            rows = self.query_all(
                """
                SELECT chat_id, message_id, user_id, display_name, username, is_bot,
                       text, reply_to_message_id, sent_at, edited_at, status
                FROM group_messages
                WHERE chat_id=%s AND status='active'
                  AND sent_at >= %s AND sent_at <= %s
                  AND (sent_at > %s OR (sent_at = %s AND message_id > %s))
                ORDER BY sent_at ASC, message_id ASC
                LIMIT %s
                """,
                (chat_id, effective_since, until_iso, after_sent_at, after_sent_at, after_message_id, limit),
            )
        elif after_sent_at is not None:
            rows = self.query_all(
                """
                SELECT chat_id, message_id, user_id, display_name, username, is_bot,
                       text, reply_to_message_id, sent_at, edited_at, status
                FROM group_messages
                WHERE chat_id=%s AND status='active'
                  AND sent_at >= %s
                  AND (sent_at > %s OR (sent_at = %s AND message_id > %s))
                ORDER BY sent_at ASC, message_id ASC
                LIMIT %s
                """,
                (chat_id, effective_since, after_sent_at, after_sent_at, after_message_id, limit),
            )
        elif until_iso is not None:
            rows = self.query_all(
                """
                SELECT chat_id, message_id, user_id, display_name, username, is_bot,
                       text, reply_to_message_id, sent_at, edited_at, status
                FROM group_messages
                WHERE chat_id=%s AND status='active'
                  AND sent_at >= %s AND sent_at <= %s
                ORDER BY sent_at ASC, message_id ASC
                LIMIT %s
                """,
                (chat_id, effective_since, until_iso, limit),
            )
        else:
            rows = self.query_all(
                """
                SELECT chat_id, message_id, user_id, display_name, username, is_bot,
                       text, reply_to_message_id, sent_at, edited_at, status
                FROM group_messages
                WHERE chat_id=%s AND status='active' AND sent_at >= %s
                ORDER BY sent_at ASC, message_id ASC
                LIMIT %s
                """,
                (chat_id, effective_since, limit),
            )
        return [self._row_to_group_message(row) for row in rows]

    def search_group_messages(
        self,
        chat_id: int,
        terms: set[str],
        cutoff_iso: str,
        *,
        since_iso: str | None = None,
        until_iso: str | None = None,
        limit: int = 15,
        max_scan_messages: int = 4000,
    ) -> list[GroupMessageRecord]:
        """Scan indexed active messages across the full retention window and return top matches."""
        if not terms:
            return self.recent_group_messages(
                chat_id, cutoff_iso, since_iso=since_iso, until_iso=until_iso, limit=limit
            )
        scored: list[tuple[int, str, int, GroupMessageRecord]] = []
        after_sent_at: str | None = None
        after_message_id = 0
        scanned = 0
        page_size = 200
        while scanned < max_scan_messages:
            page = self.list_group_messages_page(
                chat_id,
                cutoff_iso,
                since_iso=since_iso,
                until_iso=until_iso,
                after_sent_at=after_sent_at,
                after_message_id=after_message_id,
                limit=min(page_size, max_scan_messages - scanned),
            )
            if not page:
                break
            scanned += len(page)
            for item in page:
                haystack = f"{item.display_name} {item.username or ''} {item.text}".casefold()
                score = sum(
                    min(haystack.count(term), 3) * (3 if len(term) >= 3 else 1)
                    for term in terms
                    if term in haystack
                )
                if score > 0:
                    scored.append((score, item.sent_at, item.message_id, item))
            last = page[-1]
            after_sent_at = last.sent_at
            after_message_id = last.message_id
            if len(page) < page_size:
                break
        scored.sort(key=lambda entry: (entry[0], entry[1], entry[2]), reverse=True)
        selected = [entry[3] for entry in scored[:limit]]
        selected.sort(key=lambda item: (item.sent_at, item.message_id))
        return selected

    def get_reply_chain(
        self,
        chat_id: int,
        message_id: int,
        cutoff_iso: str,
        *,
        max_depth: int = 8,
    ) -> list[GroupMessageRecord]:
        """Follow reply_to_message_id inside one chat within retention bounds."""
        chain: list[GroupMessageRecord] = []
        seen: set[int] = set()
        current_id: int | None = message_id
        while current_id is not None and len(chain) < max_depth and current_id not in seen:
            seen.add(current_id)
            record = self.get_group_message(chat_id, current_id, cutoff_iso)
            if record is None:
                break
            chain.append(record)
            current_id = record.reply_to_message_id
        chain.reverse()
        return chain

    # --- Group member identity profiles ---

    @staticmethod
    def _row_to_group_member(row: dict[str, object]) -> GroupMemberRecord:
        return GroupMemberRecord(
            chat_id=database_integer(row["chat_id"]),
            user_id=database_integer(row["user_id"]),
            display_name=str(row["display_name"] or ""),
            username=_optional_text(row["username"]),
            display_name_history=_json_str_list(row["display_name_history_json"]),
            public_profile=_json_str_dict(row["public_profile_json"]),
            first_seen_at=_optional_timestamp(row["first_seen_at"]) or "",
            last_seen_at=_optional_timestamp(row["last_seen_at"]) or "",
        )

    def upsert_group_member(
        self,
        *,
        chat_id: int,
        user_id: int,
        display_name: str,
        username: str | None,
        observed_at: str,
    ) -> None:
        """Record observed identity keyed strictly by (chat_id, user_id)."""
        cleaned_name = display_name.strip()
        cleaned_username = username.strip().lstrip("@") if username and username.strip() else None
        existing = self.get_group_member(chat_id, user_id)
        history = list(existing.display_name_history) if existing else []
        if existing and existing.display_name and cleaned_name and existing.display_name != cleaned_name:
            if existing.display_name not in history:
                history.append(existing.display_name)
                history = history[-10:]
        effective_name = cleaned_name or (existing.display_name if existing else "")
        first_seen = existing.first_seen_at if existing and existing.first_seen_at < observed_at else observed_at
        last_seen = existing.last_seen_at if existing and existing.last_seen_at > observed_at else observed_at
        with closing(self._connect()) as connection:
            _ = connection.execute(
                """
                INSERT INTO group_members(
                    chat_id, user_id, display_name, username,
                    display_name_history_json, public_profile_json,
                    first_seen_at, last_seen_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    display_name=excluded.display_name,
                    username=excluded.username,
                    display_name_history_json=excluded.display_name_history_json,
                    first_seen_at=excluded.first_seen_at,
                    last_seen_at=excluded.last_seen_at,
                    updated_at=excluded.updated_at
                """,
                (
                    chat_id, user_id, effective_name, cleaned_username,
                    self._json_value(json.dumps(history, ensure_ascii=False)),
                    self._json_value(json.dumps(existing.public_profile if existing else {}, ensure_ascii=False)),
                    first_seen, last_seen, observed_at,
                ),
            )
            connection.commit()

    def get_group_member(self, chat_id: int, user_id: int) -> GroupMemberRecord | None:
        row = self.query_one(
            """
            SELECT chat_id, user_id, display_name, username,
                   display_name_history_json, public_profile_json,
                   first_seen_at, last_seen_at
            FROM group_members
            WHERE chat_id=%s AND user_id=%s
            """,
            (chat_id, user_id),
        )
        return self._row_to_group_member(row) if row is not None else None

    def update_member_public_profile(
        self, chat_id: int, user_id: int, field: str, value: str, now: str
    ) -> None:
        """Persist a self-confirmed public profile field (e.g. nickname/intro/tech_stack)."""
        existing = self.get_group_member(chat_id, user_id)
        if existing is None:
            self.upsert_group_member(
                chat_id=chat_id, user_id=user_id, display_name="", username=None, observed_at=now
            )
            profile: dict[str, str] = {}
        else:
            profile = dict(existing.public_profile)
        old_nick = profile.get("nickname", "") if field == "nickname" else ""
        cleaned = value.strip()[:300]
        if cleaned:
            profile[field] = cleaned
        else:
            _ = profile.pop(field, None)
        _ = self.execute_write(
            """
            UPDATE group_members SET public_profile_json=%s, updated_at=%s
            WHERE chat_id=%s AND user_id=%s
            """,
            (self._json_value(json.dumps(profile, ensure_ascii=False)), now, chat_id, user_id),
        )
        if field == "nickname":
            if old_nick and normalize_alias(old_nick) != normalize_alias(cleaned):
                _ = self.revoke_member_alias(
                    chat_id=chat_id,
                    subject_user_id=user_id,
                    alias=old_nick,
                    now=now,
                    origin="self",
                    sync_profile=False,
                )
            if cleaned:
                _ = self.set_member_alias(
                    chat_id=chat_id,
                    subject_user_id=user_id,
                    alias=cleaned,
                    origin="self",
                    created_by_user_id=user_id,
                    source_message_id=None,
                    now=now,
                )

    def find_group_members(
        self, chat_id: int, member_ref: str, *, limit: int = 10
    ) -> list[GroupMemberRecord]:
        """Resolve a member reference inside one group without merging distinct user_ids."""
        ref = member_ref.strip()
        if not ref:
            return []
        if ref.isdigit():
            direct = self.get_group_member(chat_id, int(ref))
            return [direct] if direct is not None else []
        rows = self.query_all(
            """
            SELECT chat_id, user_id, display_name, username,
                   display_name_history_json, public_profile_json,
                   first_seen_at, last_seen_at
            FROM group_members
            WHERE chat_id=%s
            ORDER BY last_seen_at DESC
            LIMIT 500
            """,
            (chat_id,),
        )
        members = [self._row_to_group_member(row) for row in rows]
        if ref.startswith("@"):
            needle = ref[1:].casefold()
            return [m for m in members if m.username and m.username.casefold() == needle][:limit]
        needle = ref.casefold()
        norm_ref = normalize_alias(ref)
        alias_rows = self.query_all(
            """
            SELECT DISTINCT subject_user_id
            FROM group_member_aliases
            WHERE chat_id=%s AND normalized_alias=%s AND status='active'
            """,
            (chat_id, norm_ref),
        )
        alias_user_ids = {database_integer(row["subject_user_id"]) for row in alias_rows}
        exact_by_id: dict[int, GroupMemberRecord] = {}
        for m in members:
            nick = m.public_profile.get("nickname", "")
            if (
                m.user_id in alias_user_ids
                or (nick and normalize_alias(nick) == norm_ref)
                or m.display_name.casefold() == needle
                or (m.username is not None and m.username.casefold() == needle)
            ):
                exact_by_id[m.user_id] = m
        for uid in sorted(alias_user_ids):
            if uid not in exact_by_id:
                fetched = self.get_group_member(chat_id, uid)
                if fetched is not None:
                    exact_by_id[uid] = fetched
                else:
                    exact_by_id[uid] = GroupMemberRecord(
                        chat_id=chat_id,
                        user_id=uid,
                        display_name="",
                        username=None,
                        display_name_history=(),
                        public_profile={},
                        first_seen_at="",
                        last_seen_at="",
                    )
        if exact_by_id:
            return list(exact_by_id.values())[:limit]
        history_matches = [
            m for m in members
            if any(prev.casefold() == needle for prev in m.display_name_history)
            or needle in m.display_name.casefold()
        ]
        return history_matches[:limit]

    # --- Group member aliases, subjective notes, idempotency, clarifications ---

    @staticmethod
    def _row_to_member_alias(row: object) -> GroupMemberAliasRecord:
        if isinstance(row, dict):
            mapping = cast(dict[str, object], row)
            src_msg = mapping["source_message_id"]
            return GroupMemberAliasRecord(
                id=database_integer(mapping["id"]),
                chat_id=database_integer(mapping["chat_id"]),
                subject_user_id=database_integer(mapping["subject_user_id"]),
                alias=str(mapping["alias"]),
                normalized_alias=str(mapping["normalized_alias"]),
                origin=str(mapping["origin"]),
                created_by_user_id=database_integer(mapping["created_by_user_id"]),
                source_message_id=database_integer(src_msg) if src_msg is not None else None,
                status=str(mapping["status"]),
                version=database_integer(mapping["version"]),
                created_at=_optional_timestamp(mapping["created_at"]) or "",
                updated_at=_optional_timestamp(mapping["updated_at"]) or "",
            )
        seq = cast(tuple[object, ...], row)
        src_msg = seq[7]
        return GroupMemberAliasRecord(
            id=database_integer(seq[0]),
            chat_id=database_integer(seq[1]),
            subject_user_id=database_integer(seq[2]),
            alias=str(seq[3]),
            normalized_alias=str(seq[4]),
            origin=str(seq[5]),
            created_by_user_id=database_integer(seq[6]),
            source_message_id=database_integer(src_msg) if src_msg is not None else None,
            status=str(seq[8]),
            version=database_integer(seq[9]),
            created_at=_optional_timestamp(seq[10]) or "",
            updated_at=_optional_timestamp(seq[11]) or "",
        )

    @staticmethod
    def _row_to_subjective_note(row: object) -> SubjectiveNoteRecord:
        if isinstance(row, dict):
            mapping = cast(dict[str, object], row)
            subj = mapping["subject_user_id"]
            src_msg = mapping["source_message_id"]
            return SubjectiveNoteRecord(
                id=database_integer(mapping["id"]),
                chat_id=database_integer(mapping["chat_id"]),
                author_user_id=database_integer(mapping["author_user_id"]),
                subject_user_id=database_integer(subj) if subj is not None else None,
                subject_label=str(mapping["subject_label"] or ""),
                content=str(mapping["content"]),
                source_message_id=database_integer(src_msg) if src_msg is not None else None,
                status=str(mapping["status"]),
                created_at=_optional_timestamp(mapping["created_at"]) or "",
                updated_at=_optional_timestamp(mapping["updated_at"]) or "",
            )
        seq = cast(tuple[object, ...], row)
        subj = seq[3]
        src_msg = seq[6]
        return SubjectiveNoteRecord(
            id=database_integer(seq[0]),
            chat_id=database_integer(seq[1]),
            author_user_id=database_integer(seq[2]),
            subject_user_id=database_integer(subj) if subj is not None else None,
            subject_label=str(seq[4] or ""),
            content=str(seq[5]),
            source_message_id=database_integer(src_msg) if src_msg is not None else None,
            status=str(seq[7]),
            created_at=_optional_timestamp(seq[8]) or "",
            updated_at=_optional_timestamp(seq[9]) or "",
        )

    def set_member_alias(
        self,
        *,
        chat_id: int,
        subject_user_id: int,
        alias: str,
        origin: str,
        created_by_user_id: int,
        source_message_id: int | None,
        now: str,
    ) -> tuple[GroupMemberAliasRecord, bool]:
        """Add an active alias for a member idempotently without erasing other aliases."""
        cleaned = " ".join(alias.strip().split())[:64]
        norm = normalize_alias(cleaned)
        if not norm:
            raise ValueError("Alias must not be empty")
        with closing(self._connect()) as connection:
            existing_row = connection.execute(
                """
                SELECT id, chat_id, subject_user_id, alias, normalized_alias, origin,
                       created_by_user_id, source_message_id, status, version, created_at, updated_at
                FROM group_member_aliases
                WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s AND status='active'
                ORDER BY id DESC
                LIMIT 1
                """,
                (chat_id, subject_user_id, norm),
            ).fetchone()
            if existing_row is not None:
                return self._row_to_member_alias(existing_row), False
            cursor = connection.execute(
                """
                INSERT INTO group_member_aliases(
                    chat_id, subject_user_id, alias, normalized_alias, origin,
                    created_by_user_id, source_message_id, status, version, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', 1, %s, %s)
                RETURNING id, chat_id, subject_user_id, alias, normalized_alias, origin,
                          created_by_user_id, source_message_id, status, version, created_at, updated_at
                """,
                (
                    chat_id, subject_user_id, cleaned, norm, origin,
                    created_by_user_id, source_message_id, now, now,
                ),
            )
            row = cursor.fetchone()
            assert row is not None
            connection.commit()
            return self._row_to_member_alias(row), True

    def replace_member_alias(
        self,
        *,
        chat_id: int,
        subject_user_id: int,
        old_alias: str,
        new_alias: str,
        origin: str,
        actor_user_id: int,
        source_message_id: int | None,
        now: str,
    ) -> GroupMemberAliasRecord | None:
        """Supersede an existing active alias with a new one and bump its version."""
        old_norm = normalize_alias(old_alias)
        cleaned_new = " ".join(new_alias.strip().split())[:64]
        new_norm = normalize_alias(cleaned_new)
        if not old_norm or not new_norm:
            return None
        old_origin = ""
        with closing(self._connect()) as connection:
            old_row = connection.execute(
                """
                SELECT id, chat_id, subject_user_id, alias, normalized_alias, origin,
                       created_by_user_id, source_message_id, status, version, created_at, updated_at
                FROM group_member_aliases
                WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s AND status='active'
                ORDER BY id DESC
                LIMIT 1
                """,
                (chat_id, subject_user_id, old_norm),
            ).fetchone()
            if old_row is None:
                return None
            old_record = self._row_to_member_alias(old_row)
            old_origin = old_record.origin
            if old_norm == new_norm:
                return old_record
            _ = connection.execute(
                """
                UPDATE group_member_aliases
                SET status='superseded', updated_at=%s
                WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s AND status='active'
                """,
                (now, chat_id, subject_user_id, old_norm),
            )
            existing_new = connection.execute(
                """
                SELECT id, chat_id, subject_user_id, alias, normalized_alias, origin,
                       created_by_user_id, source_message_id, status, version, created_at, updated_at
                FROM group_member_aliases
                WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s AND status='active'
                ORDER BY id DESC
                LIMIT 1
                """,
                (chat_id, subject_user_id, new_norm),
            ).fetchone()
            if existing_new is not None:
                connection.commit()
                result = self._row_to_member_alias(existing_new)
            else:
                cursor = connection.execute(
                    """
                    INSERT INTO group_member_aliases(
                        chat_id, subject_user_id, alias, normalized_alias, origin,
                        created_by_user_id, source_message_id, status, version, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', %s, %s, %s)
                    RETURNING id, chat_id, subject_user_id, alias, normalized_alias, origin,
                              created_by_user_id, source_message_id, status, version, created_at, updated_at
                    """,
                    (
                        chat_id, subject_user_id, cleaned_new, new_norm, origin,
                        actor_user_id, source_message_id, old_record.version + 1, now, now,
                    ),
                )
                row = cursor.fetchone()
                assert row is not None
                connection.commit()
                result = self._row_to_member_alias(row)
        if old_origin == "self":
            member = self.get_group_member(chat_id, subject_user_id)
            if member is not None and normalize_alias(member.public_profile.get("nickname", "")) == old_norm:
                profile = dict(member.public_profile)
                profile["nickname"] = cleaned_new
                _ = self.execute_write(
                    """
                    UPDATE group_members SET public_profile_json=%s, updated_at=%s
                    WHERE chat_id=%s AND user_id=%s
                    """,
                    (self._json_value(json.dumps(profile, ensure_ascii=False)), now, chat_id, subject_user_id),
                )
        return result

    def revoke_member_alias(
        self,
        *,
        chat_id: int,
        subject_user_id: int,
        alias: str,
        now: str,
        origin: str | None = None,
        sync_profile: bool = True,
    ) -> int:
        """Revoke active alias(es) for one member in one group."""
        norm = normalize_alias(alias)
        if not norm:
            return 0
        if origin is not None:
            updated = self.execute_write(
                """
                UPDATE group_member_aliases
                SET status='revoked', updated_at=%s
                WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s
                  AND origin=%s AND status='active'
                """,
                (now, chat_id, subject_user_id, norm, origin),
            )
        else:
            updated = self.execute_write(
                """
                UPDATE group_member_aliases
                SET status='revoked', updated_at=%s
                WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s
                  AND status='active'
                """,
                (now, chat_id, subject_user_id, norm),
            )
        if sync_profile:
            member = self.get_group_member(chat_id, subject_user_id)
            if member is not None and normalize_alias(member.public_profile.get("nickname", "")) == norm:
                profile = dict(member.public_profile)
                _ = profile.pop("nickname", None)
                _ = self.execute_write(
                    """
                    UPDATE group_members SET public_profile_json=%s, updated_at=%s
                    WHERE chat_id=%s AND user_id=%s
                    """,
                    (self._json_value(json.dumps(profile, ensure_ascii=False)), now, chat_id, subject_user_id),
                )
                if updated == 0:
                    updated = 1
        return updated

    def list_member_aliases(
        self,
        chat_id: int,
        *,
        subject_user_id: int | None = None,
        alias: str | None = None,
        active_only: bool = True,
        limit: int = 50,
    ) -> list[GroupMemberAliasRecord]:
        rows = self.query_all(
            """
            SELECT id, chat_id, subject_user_id, alias, normalized_alias, origin,
                   created_by_user_id, source_message_id, status, version, created_at, updated_at
            FROM group_member_aliases
            WHERE chat_id=%s
            ORDER BY id DESC
            LIMIT 500
            """,
            (chat_id,),
        )
        records = [self._row_to_member_alias(row) for row in rows]
        norm_target = normalize_alias(alias) if alias is not None else None
        filtered = [
            rec
            for rec in records
            if (not active_only or rec.status == "active")
            and (subject_user_id is None or rec.subject_user_id == subject_user_id)
            and (norm_target is None or rec.normalized_alias == norm_target)
        ]
        return filtered[:limit]

    def find_aliases_mentioned_in_text(
        self, chat_id: int, text: str, *, limit: int = 10
    ) -> list[GroupMemberAliasRecord]:
        """Return active group aliases whose normalized form appears in text."""
        lowered = normalize_alias(text)
        if not lowered:
            return []
        active = self.list_member_aliases(chat_id, active_only=True, limit=300)
        matched = [
            rec for rec in active
            if len(rec.normalized_alias) >= 2 and rec.normalized_alias in lowered
        ]
        return matched[:limit]

    def add_subjective_note(
        self,
        *,
        chat_id: int,
        author_user_id: int,
        subject_user_id: int | None,
        subject_label: str,
        content: str,
        source_message_id: int | None,
        now: str,
    ) -> tuple[SubjectiveNoteRecord, bool]:
        """Store a personal subjective note strictly scoped to (chat_id, author_user_id)."""
        cleaned = content.strip()[:400]
        label = subject_label.strip()[:120]
        with closing(self._connect()) as connection:
            if subject_user_id is not None:
                existing = connection.execute(
                    """
                    SELECT id, chat_id, author_user_id, subject_user_id, subject_label,
                           content, source_message_id, status, created_at, updated_at
                    FROM member_subjective_notes
                    WHERE chat_id=%s AND author_user_id=%s AND subject_user_id=%s
                      AND content=%s AND status='active'
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (chat_id, author_user_id, subject_user_id, cleaned),
                ).fetchone()
            else:
                existing = connection.execute(
                    """
                    SELECT id, chat_id, author_user_id, subject_user_id, subject_label,
                           content, source_message_id, status, created_at, updated_at
                    FROM member_subjective_notes
                    WHERE chat_id=%s AND author_user_id=%s AND subject_user_id IS NULL
                      AND subject_label=%s AND content=%s AND status='active'
                    ORDER BY id DESC
                    LIMIT 1
                    """,
                    (chat_id, author_user_id, label, cleaned),
                ).fetchone()
            if existing is not None:
                return self._row_to_subjective_note(existing), False
            cursor = connection.execute(
                """
                INSERT INTO member_subjective_notes(
                    chat_id, author_user_id, subject_user_id, subject_label,
                    content, source_message_id, status, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, 'active', %s, %s)
                RETURNING id, chat_id, author_user_id, subject_user_id, subject_label,
                          content, source_message_id, status, created_at, updated_at
                """,
                (
                    chat_id, author_user_id, subject_user_id, label,
                    cleaned, source_message_id, now, now,
                ),
            )
            row = cursor.fetchone()
            assert row is not None
            connection.commit()
            return self._row_to_subjective_note(row), True

    def list_subjective_notes(
        self,
        chat_id: int,
        author_user_id: int,
        *,
        subject_user_id: int | None = None,
        active_only: bool = True,
        limit: int = 20,
    ) -> list[SubjectiveNoteRecord]:
        """List subjective notes strictly for one author inside one group."""
        rows = self.query_all(
            """
            SELECT id, chat_id, author_user_id, subject_user_id, subject_label,
                   content, source_message_id, status, created_at, updated_at
            FROM member_subjective_notes
            WHERE chat_id=%s AND author_user_id=%s
            ORDER BY id DESC
            LIMIT 200
            """,
            (chat_id, author_user_id),
        )
        records = [self._row_to_subjective_note(row) for row in rows]
        filtered = [
            rec
            for rec in records
            if (not active_only or rec.status == "active")
            and (subject_user_id is None or rec.subject_user_id == subject_user_id)
        ]
        return filtered[:limit]

    def revoke_subjective_notes_matching(
        self,
        *,
        chat_id: int,
        author_user_id: int,
        query: str,
        subject_user_id: int | None = None,
        now: str,
    ) -> int:
        """Revoke active subjective notes owned by author_user_id matching query/subject."""
        notes = self.list_subjective_notes(
            chat_id, author_user_id, subject_user_id=subject_user_id, active_only=True, limit=100
        )
        needle = query.strip().casefold()
        matched_ids = [
            note.id
            for note in notes
            if not needle
            or needle in note.content.casefold()
            or needle in note.subject_label.casefold()
        ]
        if not matched_ids:
            return 0
        revoked = 0
        with closing(self._connect()) as connection:
            for note_id in matched_ids:
                cursor = connection.execute(
                    """
                    UPDATE member_subjective_notes
                    SET status='revoked', updated_at=%s
                    WHERE id=%s AND chat_id=%s AND author_user_id=%s AND status='active'
                    """,
                    (now, note_id, chat_id, author_user_id),
                )
                revoked += max(cursor.rowcount, 0)
            connection.commit()
        return revoked

    def revoke_personal_memories_matching(
        self, chat_id: int, user_id: int, query: str, now: str
    ) -> int:
        """Revoke confirmed/candidate personal memories matching a natural-language description."""
        needle = query.strip().casefold()
        if not needle:
            return 0
        rows = self.query_all(
            """
            SELECT id, content, memory_key
            FROM long_term_memories
            WHERE chat_id=%s AND user_id=%s AND scope='user' AND status IN ('confirmed', 'candidate')
            """,
            (chat_id, user_id),
        )
        matched_ids = [
            database_integer(row["id"])
            for row in rows
            if needle in str(row["content"]).casefold()
            or (row["memory_key"] and needle in str(row["memory_key"]).casefold())
        ]
        legacy_rows = self.query_all(
            """
            SELECT id, content FROM assistant_user_memories
            WHERE chat_id=%s AND user_id=%s
            """,
            (chat_id, user_id),
        )
        legacy_ids = [
            database_integer(row["id"])
            for row in legacy_rows
            if needle in str(row["content"]).casefold()
        ]
        revoked = 0
        with closing(self._connect()) as connection:
            for mem_id in matched_ids:
                cursor = connection.execute(
                    """
                    UPDATE long_term_memories SET status='revoked', updated_at=%s
                    WHERE id=%s AND chat_id=%s AND user_id=%s AND scope='user'
                    """,
                    (now, mem_id, chat_id, user_id),
                )
                revoked += max(cursor.rowcount, 0)
            for leg_id in legacy_ids:
                cursor = connection.execute(
                    "DELETE FROM assistant_user_memories WHERE id=%s AND chat_id=%s AND user_id=%s",
                    (leg_id, chat_id, user_id),
                )
                revoked += max(cursor.rowcount, 0)
            connection.commit()
        return revoked

    def find_personal_memory_candidates(
        self, chat_id: int, user_id: int, query: str
    ) -> list[dict[str, object]]:
        """Find candidate personal memories (structured + legacy assistant_user_memories) without modifying DB."""
        needle = query.strip().casefold()
        if not needle:
            return []
        candidates: list[dict[str, object]] = []
        rows = self.query_all(
            """
            SELECT id, content, memory_key, version
            FROM long_term_memories
            WHERE chat_id=%s AND user_id=%s AND scope='user' AND status IN ('confirmed', 'candidate')
            ORDER BY id ASC
            """,
            (chat_id, user_id),
        )
        for row in rows:
            content = str(row["content"])
            mkey = str(row["memory_key"] or "")
            if needle in content.casefold() or (mkey and needle in mkey.casefold()):
                candidates.append(
                    {
                        "kind": "long_term_user",
                        "id": database_integer(row["id"]),
                        "version": database_integer(row["version"]),
                        "content": content,
                    }
                )
        legacy_rows = self.query_all(
            """
            SELECT id, content FROM assistant_user_memories
            WHERE chat_id=%s AND user_id=%s
            ORDER BY id ASC
            """,
            (chat_id, user_id),
        )
        for row in legacy_rows:
            content = str(row["content"])
            if needle in content.casefold():
                candidates.append(
                    {
                        "kind": "legacy_user",
                        "id": database_integer(row["id"]),
                        "version": 1,
                        "content": content,
                    }
                )
        return candidates

    def find_group_memory_candidates(
        self, chat_id: int, query: str
    ) -> list[dict[str, object]]:
        """Find candidate group memories without modifying DB."""
        needle = query.strip().casefold()
        if not needle:
            return []
        rows = self.query_all(
            """
            SELECT id, content, memory_key, version
            FROM long_term_memories
            WHERE chat_id=%s AND scope='group' AND user_id IS NULL
              AND status IN ('confirmed', 'candidate')
            ORDER BY id ASC
            """,
            (chat_id,),
        )
        candidates: list[dict[str, object]] = []
        for row in rows:
            content = str(row["content"])
            mkey = str(row["memory_key"] or "")
            if needle in content.casefold() or (mkey and needle in mkey.casefold()):
                candidates.append(
                    {
                        "kind": "long_term_group",
                        "id": database_integer(row["id"]),
                        "version": database_integer(row["version"]),
                        "content": content,
                    }
                )
        return candidates

    def find_subjective_note_candidates(
        self,
        chat_id: int,
        author_user_id: int,
        query: str,
        *,
        subject_user_id: int | None = None,
    ) -> list[dict[str, object]]:
        """Find candidate subjective notes owned by author_user_id without modifying DB."""
        needle = query.strip().casefold()
        if not needle and subject_user_id is None:
            return []
        notes = self.list_subjective_notes(
            chat_id, author_user_id, subject_user_id=subject_user_id, active_only=True, limit=100
        )
        candidates: list[dict[str, object]] = []
        for note in reversed(notes):
            if (
                not needle
                or needle in note.content.casefold()
                or needle in note.subject_label.casefold()
            ):
                candidates.append(
                    {
                        "kind": "subjective_note",
                        "id": note.id,
                        "updated_at": note.updated_at,
                        "subject_label": note.subject_label,
                        "content": note.content,
                    }
                )
        return candidates

    def get_user_clear_generation(self, chat_id: int, user_id: int) -> int:
        """Return the current monotonic clear generation for (chat_id, user_id)."""
        row = self.query_one(
            "SELECT clear_generation FROM user_memory_opt_in WHERE chat_id=%s AND user_id=%s",
            (chat_id, user_id),
        )
        if row is None or row["clear_generation"] is None:
            return 0
        return database_integer(row["clear_generation"])

    def run_memory_command_atomic(
        self,
        *,
        chat_id: int,
        command_message_id: int,
        action_index: int = 0,
        actor_user_id: int,
        intent: str,
        now: str,
        clear_clarification: bool = False,
        expected_clear_generation: int | None = None,
        operation: Callable[[DatabaseConnection], tuple[str, str]],
    ) -> tuple[bool, str]:
        """Atomically execute a memory command business change and record its idempotency row.

        When ``expected_clear_generation`` is provided, acquires a row-level exclusive lock on
        ``user_memory_opt_in(chat_id, actor_user_id)`` inside the same transaction (via
        ``INSERT ... ON CONFLICT DO UPDATE ... RETURNING clear_generation``) to serialize with
        concurrent ``revoke_all_user_memories`` on both PostgreSQL and SQLite without TOCTOU.
        """
        with closing(self._connect()) as connection:
            try:
                cursor = connection.execute(
                    """
                    INSERT INTO memory_command_operations(
                        chat_id, command_message_id, action_index, actor_user_id,
                        intent, result_status, reply_text, created_at
                    ) VALUES (%s, %s, %s, %s, %s, 'pending', '', %s)
                    ON CONFLICT(chat_id, command_message_id, action_index) DO NOTHING
                    """,
                    (chat_id, command_message_id, action_index, actor_user_id, intent, now),
                )
                if cursor.rowcount == 0:
                    existing = connection.execute(
                        """
                        SELECT reply_text FROM memory_command_operations
                        WHERE chat_id=%s AND command_message_id=%s AND action_index=%s
                        """,
                        (chat_id, command_message_id, action_index),
                    ).fetchone()
                    connection.rollback()
                    return False, str(existing[0]) if existing is not None else ""
                if expected_clear_generation is not None:
                    gen_row = connection.execute(
                        """
                        INSERT INTO user_memory_opt_in(
                            chat_id, user_id, auto_extract_enabled, revoked_at, updated_at, clear_generation
                        ) VALUES (%s, %s, %s, NULL, %s, 0)
                        ON CONFLICT(chat_id, user_id) DO UPDATE SET
                            clear_generation=user_memory_opt_in.clear_generation
                        RETURNING clear_generation
                        """,
                        (chat_id, actor_user_id, False, now),
                    ).fetchone()
                    current_gen = database_integer(gen_row[0]) if gen_row is not None else 0
                    if current_gen != expected_clear_generation:
                        cancelled_reply = "你刚刚清空了个人记忆，本次操作已取消，未保存任何内容。"
                        _ = connection.execute(
                            """
                            UPDATE memory_command_operations
                            SET result_status='cancelled_by_clear', reply_text=%s
                            WHERE chat_id=%s AND command_message_id=%s AND action_index=%s
                            """,
                            (cancelled_reply, chat_id, command_message_id, action_index),
                        )
                        connection.commit()
                        return True, cancelled_reply
                result_status, reply_text = operation(connection)
                _ = connection.execute(
                    """
                    UPDATE memory_command_operations
                    SET result_status=%s, reply_text=%s
                    WHERE chat_id=%s AND command_message_id=%s AND action_index=%s
                    """,
                    (result_status, reply_text, chat_id, command_message_id, action_index),
                )
                if clear_clarification:
                    _ = connection.execute(
                        "DELETE FROM memory_command_clarifications WHERE chat_id=%s AND actor_user_id=%s",
                        (chat_id, actor_user_id),
                    )
                connection.commit()
                return True, reply_text
            except Exception:
                connection.rollback()
                raise

    def save_memory_clarification_tx(
        self,
        connection: DatabaseConnection,
        *,
        chat_id: int,
        actor_user_id: int,
        source_message_id: int,
        pending_plan: dict[str, object],
        candidates: list[dict[str, object]],
        prompt_text: str,
        created_at: str,
        expires_at: str,
    ) -> None:
        _ = connection.execute(
            """
            INSERT INTO memory_command_clarifications(
                chat_id, actor_user_id, source_message_id, pending_plan_json,
                candidates_json, prompt_text, created_at, expires_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(chat_id, actor_user_id) DO UPDATE SET
                source_message_id=excluded.source_message_id,
                pending_plan_json=excluded.pending_plan_json,
                candidates_json=excluded.candidates_json,
                prompt_text=excluded.prompt_text,
                created_at=excluded.created_at,
                expires_at=excluded.expires_at
            """,
            (
                chat_id,
                actor_user_id,
                source_message_id,
                self._json_value(json.dumps(pending_plan, ensure_ascii=False)),
                self._json_value(json.dumps(candidates, ensure_ascii=False)),
                prompt_text,
                created_at,
                expires_at,
            ),
        )

    def set_assistant_memory_enabled_tx(
        self,
        connection: DatabaseConnection,
        chat_id: int,
        user_id: int,
        enabled: bool,
        now: str,
    ) -> None:
        _ = connection.execute(
            """
            INSERT INTO assistant_memory_preferences(chat_id, user_id, memory_enabled, updated_at)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT(chat_id, user_id) DO UPDATE SET
                memory_enabled=excluded.memory_enabled,
                updated_at=excluded.updated_at
            """,
            (chat_id, user_id, enabled, now),
        )

    def set_member_alias_tx(
        self,
        connection: DatabaseConnection,
        *,
        chat_id: int,
        subject_user_id: int,
        alias: str,
        origin: str,
        created_by_user_id: int,
        source_message_id: int | None,
        now: str,
        sync_self_profile: bool = False,
    ) -> tuple[GroupMemberAliasRecord, bool]:
        cleaned = " ".join(alias.strip().split())[:64]
        norm = normalize_alias(cleaned)
        if not norm:
            raise ValueError("Alias must not be empty")
        existing_row = connection.execute(
            """
            SELECT id, chat_id, subject_user_id, alias, normalized_alias, origin,
                   created_by_user_id, source_message_id, status, version, created_at, updated_at
            FROM group_member_aliases
            WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s AND status='active'
            ORDER BY id DESC
            LIMIT 1
            """,
            (chat_id, subject_user_id, norm),
        ).fetchone()
        if existing_row is not None:
            record = self._row_to_member_alias(existing_row)
            created = False
        else:
            cursor = connection.execute(
                """
                INSERT INTO group_member_aliases(
                    chat_id, subject_user_id, alias, normalized_alias, origin,
                    created_by_user_id, source_message_id, status, version, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', 1, %s, %s)
                RETURNING id, chat_id, subject_user_id, alias, normalized_alias, origin,
                          created_by_user_id, source_message_id, status, version, created_at, updated_at
                """,
                (
                    chat_id, subject_user_id, cleaned, norm, origin,
                    created_by_user_id, source_message_id, now, now,
                ),
            )
            row = cursor.fetchone()
            assert row is not None
            record = self._row_to_member_alias(row)
            created = True
        if sync_self_profile:
            mrow = connection.execute(
                "SELECT public_profile_json FROM group_members WHERE chat_id=%s AND user_id=%s",
                (chat_id, subject_user_id),
            ).fetchone()
            profile: dict[str, str] = _json_str_dict(mrow[0]) if mrow is not None else {}
            profile["nickname"] = cleaned
            if mrow is None:
                _ = connection.execute(
                    """
                    INSERT INTO group_members(
                        chat_id, user_id, display_name, username,
                        display_name_history_json, public_profile_json,
                        first_seen_at, last_seen_at, updated_at
                    ) VALUES (%s, %s, '', NULL, %s, %s, %s, %s, %s)
                    """,
                    (
                        chat_id, subject_user_id,
                        self._json_value("[]"),
                        self._json_value(json.dumps(profile, ensure_ascii=False)),
                        now, now, now,
                    ),
                )
            else:
                _ = connection.execute(
                    "UPDATE group_members SET public_profile_json=%s, updated_at=%s WHERE chat_id=%s AND user_id=%s",
                    (self._json_value(json.dumps(profile, ensure_ascii=False)), now, chat_id, subject_user_id),
                )
        return record, created

    def replace_member_alias_tx(
        self,
        connection: DatabaseConnection,
        *,
        chat_id: int,
        subject_user_id: int,
        old_alias: str,
        new_alias: str,
        origin: str,
        actor_user_id: int,
        source_message_id: int | None,
        now: str,
    ) -> GroupMemberAliasRecord | None:
        old_norm = normalize_alias(old_alias)
        cleaned_new = " ".join(new_alias.strip().split())[:64]
        new_norm = normalize_alias(cleaned_new)
        if not old_norm or not new_norm:
            return None
        old_row = connection.execute(
            """
            SELECT id, chat_id, subject_user_id, alias, normalized_alias, origin,
                   created_by_user_id, source_message_id, status, version, created_at, updated_at
            FROM group_member_aliases
            WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s AND status='active'
            ORDER BY id DESC
            LIMIT 1
            """,
            (chat_id, subject_user_id, old_norm),
        ).fetchone()
        if old_row is None:
            return None
        old_record = self._row_to_member_alias(old_row)
        if old_norm == new_norm:
            return old_record
        _ = connection.execute(
            """
            UPDATE group_member_aliases
            SET status='superseded', updated_at=%s
            WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s AND status='active'
            """,
            (now, chat_id, subject_user_id, old_norm),
        )
        existing_new = connection.execute(
            """
            SELECT id, chat_id, subject_user_id, alias, normalized_alias, origin,
                   created_by_user_id, source_message_id, status, version, created_at, updated_at
            FROM group_member_aliases
            WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s AND status='active'
            ORDER BY id DESC
            LIMIT 1
            """,
            (chat_id, subject_user_id, new_norm),
        ).fetchone()
        if existing_new is not None:
            result = self._row_to_member_alias(existing_new)
        else:
            cursor = connection.execute(
                """
                INSERT INTO group_member_aliases(
                    chat_id, subject_user_id, alias, normalized_alias, origin,
                    created_by_user_id, source_message_id, status, version, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, 'active', %s, %s, %s)
                RETURNING id, chat_id, subject_user_id, alias, normalized_alias, origin,
                          created_by_user_id, source_message_id, status, version, created_at, updated_at
                """,
                (
                    chat_id, subject_user_id, cleaned_new, new_norm, origin,
                    actor_user_id, source_message_id, old_record.version + 1, now, now,
                ),
            )
            row = cursor.fetchone()
            assert row is not None
            result = self._row_to_member_alias(row)
        if old_record.origin == "self":
            mrow = connection.execute(
                "SELECT public_profile_json FROM group_members WHERE chat_id=%s AND user_id=%s",
                (chat_id, subject_user_id),
            ).fetchone()
            if mrow is not None:
                profile = _json_str_dict(mrow[0])
                if normalize_alias(profile.get("nickname", "")) == old_norm:
                    profile["nickname"] = cleaned_new
                    _ = connection.execute(
                        "UPDATE group_members SET public_profile_json=%s, updated_at=%s WHERE chat_id=%s AND user_id=%s",
                        (self._json_value(json.dumps(profile, ensure_ascii=False)), now, chat_id, subject_user_id),
                    )
        return result

    def revoke_member_alias_tx(
        self,
        connection: DatabaseConnection,
        *,
        chat_id: int,
        subject_user_id: int,
        alias: str,
        now: str,
        origin: str | None = None,
        sync_profile: bool = True,
    ) -> int:
        norm = normalize_alias(alias)
        if not norm:
            return 0
        if origin is not None:
            updated = max(
                connection.execute(
                    """
                    UPDATE group_member_aliases
                    SET status='revoked', updated_at=%s
                    WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s
                      AND origin=%s AND status='active'
                    """,
                    (now, chat_id, subject_user_id, norm, origin),
                ).rowcount,
                0,
            )
        else:
            updated = max(
                connection.execute(
                    """
                    UPDATE group_member_aliases
                    SET status='revoked', updated_at=%s
                    WHERE chat_id=%s AND subject_user_id=%s AND normalized_alias=%s
                      AND status='active'
                    """,
                    (now, chat_id, subject_user_id, norm),
                ).rowcount,
                0,
            )
        if sync_profile:
            mrow = connection.execute(
                "SELECT public_profile_json FROM group_members WHERE chat_id=%s AND user_id=%s",
                (chat_id, subject_user_id),
            ).fetchone()
            if mrow is not None:
                profile = _json_str_dict(mrow[0])
                if normalize_alias(profile.get("nickname", "")) == norm:
                    _ = profile.pop("nickname", None)
                    _ = connection.execute(
                        "UPDATE group_members SET public_profile_json=%s, updated_at=%s WHERE chat_id=%s AND user_id=%s",
                        (self._json_value(json.dumps(profile, ensure_ascii=False)), now, chat_id, subject_user_id),
                    )
                    if updated == 0:
                        updated = 1
        return updated

    def create_memory_record_tx(
        self,
        connection: DatabaseConnection,
        *,
        chat_id: int,
        user_id: int | None,
        scope: str,
        memory_key: str,
        content: str,
        source_message_id: int | None,
        source_author_id: int | None,
        source_excerpt: str,
        confirmation_type: str,
        status: str,
        now: str,
        expires_at: str | None = None,
    ) -> int:
        row = connection.execute(
            """
            INSERT INTO long_term_memories(
                chat_id, user_id, scope, memory_key, content,
                source_message_id, source_author_id, source_excerpt,
                confirmation_type, status, created_at, updated_at, expires_at, version
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 1)
            RETURNING id
            """,
            (
                chat_id, user_id, scope, memory_key[:80], content[:400],
                source_message_id, source_author_id, source_excerpt[:300],
                confirmation_type, status, now, now, expires_at,
            ),
        ).fetchone()
        assert row is not None
        return database_integer(row[0])

    def add_subjective_note_tx(
        self,
        connection: DatabaseConnection,
        *,
        chat_id: int,
        author_user_id: int,
        subject_user_id: int | None,
        subject_label: str,
        content: str,
        source_message_id: int | None,
        now: str,
    ) -> tuple[SubjectiveNoteRecord, bool]:
        cleaned = content.strip()[:400]
        label = subject_label.strip()[:120]
        if subject_user_id is not None:
            existing = connection.execute(
                """
                SELECT id, chat_id, author_user_id, subject_user_id, subject_label,
                       content, source_message_id, status, created_at, updated_at
                FROM member_subjective_notes
                WHERE chat_id=%s AND author_user_id=%s AND subject_user_id=%s
                  AND content=%s AND status='active'
                ORDER BY id DESC
                LIMIT 1
                """,
                (chat_id, author_user_id, subject_user_id, cleaned),
            ).fetchone()
        else:
            existing = connection.execute(
                """
                SELECT id, chat_id, author_user_id, subject_user_id, subject_label,
                       content, source_message_id, status, created_at, updated_at
                FROM member_subjective_notes
                WHERE chat_id=%s AND author_user_id=%s AND subject_user_id IS NULL
                  AND subject_label=%s AND content=%s AND status='active'
                ORDER BY id DESC
                LIMIT 1
                """,
                (chat_id, author_user_id, label, cleaned),
            ).fetchone()
        if existing is not None:
            return self._row_to_subjective_note(existing), False
        cursor = connection.execute(
            """
            INSERT INTO member_subjective_notes(
                chat_id, author_user_id, subject_user_id, subject_label,
                content, source_message_id, status, created_at, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, 'active', %s, %s)
            RETURNING id, chat_id, author_user_id, subject_user_id, subject_label,
                      content, source_message_id, status, created_at, updated_at
            """,
            (
                chat_id, author_user_id, subject_user_id, label,
                cleaned, source_message_id, now, now,
            ),
        )
        row = cursor.fetchone()
        assert row is not None
        return self._row_to_subjective_note(row), True

    def revoke_exact_item_tx(
        self,
        connection: DatabaseConnection,
        *,
        chat_id: int,
        kind: str,
        item_id: int,
        now: str,
        user_id: int | None = None,
        expected_version: int | None = None,
        expected_updated_at: str | None = None,
    ) -> bool:
        """Revoke one exact record by ID + scope + optimistic version/timestamp inside a transaction."""
        if kind == "long_term_user":
            if user_id is None:
                return False
            if expected_version is not None:
                return connection.execute(
                    """
                    UPDATE long_term_memories SET status='revoked', updated_at=%s
                    WHERE id=%s AND chat_id=%s AND scope='user' AND user_id=%s
                      AND status IN ('confirmed', 'candidate') AND version=%s
                    """,
                    (now, item_id, chat_id, user_id, expected_version),
                ).rowcount == 1
            return connection.execute(
                """
                UPDATE long_term_memories SET status='revoked', updated_at=%s
                WHERE id=%s AND chat_id=%s AND scope='user' AND user_id=%s
                  AND status IN ('confirmed', 'candidate')
                """,
                (now, item_id, chat_id, user_id),
            ).rowcount == 1
        if kind == "legacy_user":
            if user_id is None:
                return False
            return connection.execute(
                "DELETE FROM assistant_user_memories WHERE id=%s AND chat_id=%s AND user_id=%s",
                (item_id, chat_id, user_id),
            ).rowcount == 1
        if kind == "long_term_group":
            if expected_version is not None:
                return connection.execute(
                    """
                    UPDATE long_term_memories SET status='revoked', updated_at=%s
                    WHERE id=%s AND chat_id=%s AND scope='group' AND user_id IS NULL
                      AND status IN ('confirmed', 'candidate') AND version=%s
                    """,
                    (now, item_id, chat_id, expected_version),
                ).rowcount == 1
            return connection.execute(
                """
                UPDATE long_term_memories SET status='revoked', updated_at=%s
                WHERE id=%s AND chat_id=%s AND scope='group' AND user_id IS NULL
                  AND status IN ('confirmed', 'candidate')
                """,
                (now, item_id, chat_id),
            ).rowcount == 1
        if kind == "subjective_note":
            if user_id is None:
                return False
            if expected_updated_at is not None:
                return connection.execute(
                    """
                    UPDATE member_subjective_notes SET status='revoked', updated_at=%s
                    WHERE id=%s AND chat_id=%s AND author_user_id=%s
                      AND status='active' AND updated_at=%s
                    """,
                    (now, item_id, chat_id, user_id, expected_updated_at),
                ).rowcount == 1
            return connection.execute(
                """
                UPDATE member_subjective_notes SET status='revoked', updated_at=%s
                WHERE id=%s AND chat_id=%s AND author_user_id=%s AND status='active'
                """,
                (now, item_id, chat_id, user_id),
            ).rowcount == 1
        return False

    def revoke_group_memories_matching(
        self, chat_id: int, query: str, now: str
    ) -> int:
        """Revoke confirmed/candidate group memories matching a natural-language description."""
        needle = query.strip().casefold()
        if not needle:
            return 0
        rows = self.query_all(
            """
            SELECT id, content, memory_key
            FROM long_term_memories
            WHERE chat_id=%s AND scope='group' AND status IN ('confirmed', 'candidate')
            """,
            (chat_id,),
        )
        matched_ids = [
            database_integer(row["id"])
            for row in rows
            if needle in str(row["content"]).casefold()
            or (row["memory_key"] and needle in str(row["memory_key"]).casefold())
        ]
        revoked = 0
        with closing(self._connect()) as connection:
            for mem_id in matched_ids:
                cursor = connection.execute(
                    """
                    UPDATE long_term_memories SET status='revoked', updated_at=%s
                    WHERE id=%s AND chat_id=%s AND scope='group'
                    """,
                    (now, mem_id, chat_id),
                )
                revoked += max(cursor.rowcount, 0)
            connection.commit()
        return revoked

    def get_memory_command_operation(
        self, chat_id: int, command_message_id: int, action_index: int = 0
    ) -> dict[str, str] | None:
        row = self.query_one(
            """
            SELECT intent, result_status, reply_text
            FROM memory_command_operations
            WHERE chat_id=%s AND command_message_id=%s AND action_index=%s
            """,
            (chat_id, command_message_id, action_index),
        )
        if row is None:
            return None
        return {
            "intent": str(row["intent"]),
            "result_status": str(row["result_status"]),
            "reply_text": str(row["reply_text"]),
        }

    def record_memory_command_operation(
        self,
        *,
        chat_id: int,
        command_message_id: int,
        action_index: int,
        actor_user_id: int,
        intent: str,
        result_status: str,
        reply_text: str,
        now: str,
    ) -> bool:
        """Record an executed command action idempotently; return False if already recorded."""
        inserted = self.execute_write(
            """
            INSERT INTO memory_command_operations(
                chat_id, command_message_id, action_index, actor_user_id,
                intent, result_status, reply_text, created_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(chat_id, command_message_id, action_index) DO NOTHING
            """,
            (
                chat_id, command_message_id, action_index, actor_user_id,
                intent, result_status, reply_text, now,
            ),
        )
        return inserted > 0

    def save_memory_clarification(
        self,
        *,
        chat_id: int,
        actor_user_id: int,
        source_message_id: int,
        pending_plan: dict[str, object],
        candidates: list[dict[str, object]],
        prompt_text: str,
        created_at: str,
        expires_at: str,
    ) -> None:
        _ = self.execute_write(
            """
            INSERT INTO memory_command_clarifications(
                chat_id, actor_user_id, source_message_id, pending_plan_json,
                candidates_json, prompt_text, created_at, expires_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT(chat_id, actor_user_id) DO UPDATE SET
                source_message_id=excluded.source_message_id,
                pending_plan_json=excluded.pending_plan_json,
                candidates_json=excluded.candidates_json,
                prompt_text=excluded.prompt_text,
                created_at=excluded.created_at,
                expires_at=excluded.expires_at
            """,
            (
                chat_id,
                actor_user_id,
                source_message_id,
                self._json_value(json.dumps(pending_plan, ensure_ascii=False)),
                self._json_value(json.dumps(candidates, ensure_ascii=False)),
                prompt_text,
                created_at,
                expires_at,
            ),
        )

    def get_active_memory_clarification(
        self, chat_id: int, actor_user_id: int, now_iso: str
    ) -> MemoryCommandClarificationRecord | None:
        row = self.query_one(
            """
            SELECT chat_id, actor_user_id, source_message_id, pending_plan_json,
                   candidates_json, prompt_text, created_at, expires_at
            FROM memory_command_clarifications
            WHERE chat_id=%s AND actor_user_id=%s AND expires_at > %s
            """,
            (chat_id, actor_user_id, now_iso),
        )
        if row is None:
            return None
        raw_plan = _parse_json_value(row["pending_plan_json"])
        raw_candidates = _parse_json_value(row["candidates_json"])
        pending_plan: dict[str, object] = {}
        if isinstance(raw_plan, dict):
            for k, v in cast(dict[object, object], raw_plan).items():
                pending_plan[str(k)] = v
        candidates: list[dict[str, object]] = []
        if isinstance(raw_candidates, list):
            for item in cast(list[object], raw_candidates):
                if isinstance(item, dict):
                    candidates.append(
                        {str(k): v for k, v in cast(dict[object, object], item).items()}
                    )
        return MemoryCommandClarificationRecord(
            chat_id=database_integer(row["chat_id"]),
            actor_user_id=database_integer(row["actor_user_id"]),
            source_message_id=database_integer(row["source_message_id"]),
            pending_plan=pending_plan,
            candidates=tuple(candidates),
            prompt_text=str(row["prompt_text"]),
            created_at=_optional_timestamp(row["created_at"]) or "",
            expires_at=_optional_timestamp(row["expires_at"]) or "",
        )

    def clear_memory_clarification(self, chat_id: int, actor_user_id: int) -> None:
        _ = self.execute_write(
            "DELETE FROM memory_command_clarifications WHERE chat_id=%s AND actor_user_id=%s",
            (chat_id, actor_user_id),
        )

    # --- Structured long-term memories (personal + group) & opt-in ---

    @staticmethod
    def _row_to_memory(row: dict[str, object]) -> LongTermMemoryRecord:
        uid = row["user_id"]
        src_msg = row["source_message_id"]
        src_author = row["source_author_id"]
        return LongTermMemoryRecord(
            id=database_integer(row["id"]),
            chat_id=database_integer(row["chat_id"]),
            user_id=database_integer(uid) if uid is not None else None,
            scope=str(row["scope"]),
            memory_key=str(row["memory_key"] or ""),
            content=str(row["content"]),
            source_message_id=database_integer(src_msg) if src_msg is not None else None,
            source_author_id=database_integer(src_author) if src_author is not None else None,
            source_excerpt=str(row["source_excerpt"] or ""),
            confirmation_type=str(row["confirmation_type"]),
            status=str(row["status"]),
            created_at=_optional_timestamp(row["created_at"]) or "",
            updated_at=_optional_timestamp(row["updated_at"]) or "",
            expires_at=_optional_timestamp(row["expires_at"]),
            version=database_integer(row["version"]),
        )

    def get_user_memory_opt_in(self, chat_id: int, user_id: int) -> UserMemoryOptInRecord | None:
        row = self.query_one(
            """
            SELECT chat_id, user_id, auto_extract_enabled, revoked_at, updated_at
            FROM user_memory_opt_in
            WHERE chat_id=%s AND user_id=%s
            """,
            (chat_id, user_id),
        )
        if row is None:
            return None
        return UserMemoryOptInRecord(
            chat_id=database_integer(row["chat_id"]),
            user_id=database_integer(row["user_id"]),
            auto_extract_enabled=bool(row["auto_extract_enabled"]),
            revoked_at=_optional_timestamp(row["revoked_at"]),
            updated_at=_optional_timestamp(row["updated_at"]) or "",
        )

    def set_user_auto_extract(
        self, chat_id: int, user_id: int, enabled: bool, now: str
    ) -> None:
        revoked_at = None if enabled else now
        with closing(self._connect()) as connection:
            _ = connection.execute(
                """
                INSERT INTO user_memory_opt_in(chat_id, user_id, auto_extract_enabled, revoked_at, updated_at)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    auto_extract_enabled=excluded.auto_extract_enabled,
                    revoked_at=CASE WHEN excluded.auto_extract_enabled THEN user_memory_opt_in.revoked_at ELSE excluded.revoked_at END,
                    updated_at=excluded.updated_at
                """,
                (chat_id, user_id, enabled, revoked_at, now),
            )
            if not enabled:
                _ = connection.execute(
                    """
                    UPDATE long_term_memories SET status='revoked', updated_at=%s
                    WHERE chat_id=%s AND user_id=%s AND scope='user' AND status='candidate'
                    """,
                    (now, chat_id, user_id),
                )
            connection.commit()

    def create_memory_record(
        self,
        *,
        chat_id: int,
        user_id: int | None,
        scope: str,
        memory_key: str,
        content: str,
        source_message_id: int | None,
        source_author_id: int | None,
        source_excerpt: str,
        confirmation_type: str,
        status: str,
        now: str,
        expires_at: str | None = None,
        version: int = 1,
    ) -> int:
        with closing(self._connect()) as connection:
            row = connection.execute(
                """
                INSERT INTO long_term_memories(
                    chat_id, user_id, scope, memory_key, content,
                    source_message_id, source_author_id, source_excerpt,
                    confirmation_type, status, created_at, updated_at, expires_at, version
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    chat_id, user_id, scope, memory_key[:120], content[:400],
                    source_message_id, source_author_id, source_excerpt[:240],
                    confirmation_type, status, now, now, expires_at, version,
                ),
            ).fetchone()
            connection.commit()
            if row is None:
                raise RuntimeError("Inserted long_term_memories row did not return id")
            return database_integer(row[0])

    def confirm_memory_record(
        self,
        memory_id: int,
        chat_id: int,
        confirmation_type: str,
        now: str,
        *,
        user_id: int | None = None,
    ) -> bool:
        if user_id is not None:
            return self.execute_write(
                """
                UPDATE long_term_memories
                SET status='confirmed', confirmation_type=%s, updated_at=%s
                WHERE id=%s AND chat_id=%s AND scope='user' AND user_id=%s AND status='candidate'
                """,
                (confirmation_type, now, memory_id, chat_id, user_id),
            ) == 1
        return self.execute_write(
            """
            UPDATE long_term_memories
            SET status='confirmed', confirmation_type=%s, updated_at=%s
            WHERE id=%s AND chat_id=%s AND scope='group' AND user_id IS NULL AND status='candidate'
            """,
            (confirmation_type, now, memory_id, chat_id),
        ) == 1

    def revoke_memory_record(
        self,
        memory_id: int,
        chat_id: int,
        now: str,
        *,
        user_id: int | None = None,
    ) -> bool:
        if user_id is not None:
            return self.execute_write(
                """
                UPDATE long_term_memories SET status='revoked', updated_at=%s
                WHERE id=%s AND chat_id=%s AND scope='user' AND user_id=%s
                  AND status IN ('candidate', 'confirmed')
                """,
                (now, memory_id, chat_id, user_id),
            ) == 1
        return self.execute_write(
            """
            UPDATE long_term_memories SET status='revoked', updated_at=%s
            WHERE id=%s AND chat_id=%s AND scope='group' AND user_id IS NULL
              AND status IN ('candidate', 'confirmed')
            """,
            (now, memory_id, chat_id),
        ) == 1

    def revoke_group_memories_by_source(
        self,
        *,
        now: str,
        chat_id: int | None = None,
        source_message_id: int | None = None,
        source_author_id: int | None = None,
    ) -> int:
        """Soft-revoke group memories tied to an invalidated source message or blocked author."""
        total = 0
        if chat_id is not None and source_message_id is not None:
            total += self.execute_write(
                """
                UPDATE long_term_memories
                SET status='revoked', updated_at=%s
                WHERE scope='group' AND chat_id=%s AND source_message_id=%s
                  AND status IN ('candidate', 'confirmed')
                """,
                (now, chat_id, source_message_id),
            )
        if source_author_id is not None:
            if chat_id is not None:
                total += self.execute_write(
                    """
                    UPDATE long_term_memories
                    SET status='revoked', updated_at=%s
                    WHERE scope='group' AND chat_id=%s AND source_author_id=%s
                      AND status IN ('candidate', 'confirmed')
                    """,
                    (now, chat_id, source_author_id),
                )
            else:
                total += self.execute_write(
                    """
                    UPDATE long_term_memories
                    SET status='revoked', updated_at=%s
                    WHERE scope='group' AND source_author_id=%s
                      AND status IN ('candidate', 'confirmed')
                    """,
                    (now, source_author_id),
                )
        return total

    def evict_oldest_auto_group_memes(
        self, chat_id: int, keep_limit: int, now: str
    ) -> int:
        """Soft-revoke oldest non-admin auto group memes when exceeding keep_limit (admin rules untouched)."""
        if keep_limit < 0:
            keep_limit = 0
        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT id FROM long_term_memories
                WHERE chat_id=%s AND scope='group' AND status='confirmed'
                  AND confirmation_type NOT IN ('admin_confirmed', 'admin_auto_confirmed')
                  AND (expires_at IS NULL OR expires_at > %s)
                ORDER BY updated_at ASC, id ASC
                """,
                (chat_id, now),
            ).fetchall()
            excess = len(rows) - keep_limit
            if excess <= 0:
                return 0
            evicted = 0
            for row in rows[:excess]:
                mem_id = database_integer(row[0])
                evicted += connection.execute(
                    """
                    UPDATE long_term_memories
                    SET status='revoked', updated_at=%s
                    WHERE id=%s AND chat_id=%s AND status='confirmed'
                    """,
                    (now, mem_id, chat_id),
                ).rowcount
            connection.commit()
            return int(evicted)

    def supersede_user_memory(
        self,
        memory_id: int,
        chat_id: int,
        user_id: int,
        new_content: str,
        now: str,
    ) -> int | None:
        """Replace a user's own memory with a newer version while preserving audit trail."""
        existing_row = self.query_one(
            """
            SELECT id, chat_id, user_id, scope, memory_key, content,
                   source_message_id, source_author_id, source_excerpt,
                   confirmation_type, status, created_at, updated_at, expires_at, version
            FROM long_term_memories
            WHERE id=%s AND chat_id=%s AND user_id=%s AND scope='user'
              AND status IN ('candidate', 'confirmed')
            """,
            (memory_id, chat_id, user_id),
        )
        if existing_row is None:
            return None
        old = self._row_to_memory(existing_row)
        with closing(self._connect()) as connection:
            _ = connection.execute(
                "UPDATE long_term_memories SET status='superseded', updated_at=%s WHERE id=%s",
                (now, old.id),
            )
            row = connection.execute(
                """
                INSERT INTO long_term_memories(
                    chat_id, user_id, scope, memory_key, content,
                    source_message_id, source_author_id, source_excerpt,
                    confirmation_type, status, created_at, updated_at, expires_at, version
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'explicit_user', 'confirmed', %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    chat_id, user_id, old.scope, old.memory_key, new_content[:400],
                    old.source_message_id, user_id, old.source_excerpt,
                    now, now, old.expires_at, old.version + 1,
                ),
            ).fetchone()
            connection.commit()
            return database_integer(row[0]) if row is not None else None

    def revoke_all_user_memories(self, chat_id: int, user_id: int, now: str) -> int:
        """Revoke all user memories/notes/candidates and advance monotonic clear_generation fence."""
        with closing(self._connect()) as connection:
            # Acquire row-level exclusive lock on (chat_id, user_id) FIRST to serialize with
            # in-flight MemoryCommandService commits on PostgreSQL & SQLite.
            _ = connection.execute(
                """
                INSERT INTO user_memory_opt_in(
                    chat_id, user_id, auto_extract_enabled, revoked_at, updated_at, clear_generation
                ) VALUES (%s, %s, %s, %s, %s, 1)
                ON CONFLICT(chat_id, user_id) DO UPDATE SET
                    revoked_at=excluded.revoked_at,
                    updated_at=excluded.updated_at,
                    clear_generation=user_memory_opt_in.clear_generation + 1
                """,
                (chat_id, user_id, False, now, now),
            )
            legacy_deleted = connection.execute(
                "DELETE FROM assistant_user_memories WHERE chat_id=%s AND user_id=%s",
                (chat_id, user_id),
            ).rowcount
            structured_revoked = connection.execute(
                """
                UPDATE long_term_memories SET status='revoked', updated_at=%s
                WHERE chat_id=%s AND user_id=%s AND scope='user'
                  AND status IN ('candidate', 'confirmed')
                """,
                (now, chat_id, user_id),
            ).rowcount
            notes_revoked = connection.execute(
                """
                UPDATE member_subjective_notes SET status='revoked', updated_at=%s
                WHERE chat_id=%s AND author_user_id=%s AND status='active'
                """,
                (now, chat_id, user_id),
            ).rowcount
            _ = connection.execute(
                "DELETE FROM memory_command_clarifications WHERE chat_id=%s AND actor_user_id=%s",
                (chat_id, user_id),
            )
            connection.commit()
        return max(int(legacy_deleted), 0) + max(int(structured_revoked), 0) + max(int(notes_revoked), 0)

    def list_memories(
        self,
        chat_id: int,
        *,
        scope: str,
        user_id: int | None = None,
        status: str = "confirmed",
        now_iso: str | None = None,
        limit: int = 50,
    ) -> list[LongTermMemoryRecord]:
        if user_id is not None and now_iso is not None:
            rows = self.query_all(
                """
                SELECT id, chat_id, user_id, scope, memory_key, content,
                       source_message_id, source_author_id, source_excerpt,
                       confirmation_type, status, created_at, updated_at, expires_at, version
                FROM long_term_memories
                WHERE chat_id=%s AND scope=%s AND user_id=%s AND status=%s
                  AND (expires_at IS NULL OR expires_at > %s)
                ORDER BY updated_at DESC, id DESC LIMIT %s
                """,
                (chat_id, scope, user_id, status, now_iso, limit),
            )
        elif user_id is not None:
            rows = self.query_all(
                """
                SELECT id, chat_id, user_id, scope, memory_key, content,
                       source_message_id, source_author_id, source_excerpt,
                       confirmation_type, status, created_at, updated_at, expires_at, version
                FROM long_term_memories
                WHERE chat_id=%s AND scope=%s AND user_id=%s AND status=%s
                ORDER BY updated_at DESC, id DESC LIMIT %s
                """,
                (chat_id, scope, user_id, status, limit),
            )
        elif now_iso is not None:
            rows = self.query_all(
                """
                SELECT id, chat_id, user_id, scope, memory_key, content,
                       source_message_id, source_author_id, source_excerpt,
                       confirmation_type, status, created_at, updated_at, expires_at, version
                FROM long_term_memories
                WHERE chat_id=%s AND scope=%s AND status=%s
                  AND (expires_at IS NULL OR expires_at > %s)
                ORDER BY updated_at DESC, id DESC LIMIT %s
                """,
                (chat_id, scope, status, now_iso, limit),
            )
        else:
            rows = self.query_all(
                """
                SELECT id, chat_id, user_id, scope, memory_key, content,
                       source_message_id, source_author_id, source_excerpt,
                       confirmation_type, status, created_at, updated_at, expires_at, version
                FROM long_term_memories
                WHERE chat_id=%s AND scope=%s AND status=%s
                ORDER BY updated_at DESC, id DESC LIMIT %s
                """,
                (chat_id, scope, status, limit),
            )
        return [self._row_to_memory(row) for row in rows]

    def search_memories(
        self,
        chat_id: int,
        terms: set[str],
        *,
        scope: str,
        user_id: int | None = None,
        now_iso: str,
        limit: int = 8,
    ) -> list[LongTermMemoryRecord]:
        records = self.list_memories(
            chat_id, scope=scope, user_id=user_id, status="confirmed", now_iso=now_iso, limit=100
        )
        if not terms:
            return records[:limit]
        scored: list[tuple[int, str, int, LongTermMemoryRecord]] = []
        for rec in records:
            haystack = f"{rec.memory_key} {rec.content}".casefold()
            score = sum(
                min(haystack.count(term), 3) * (3 if len(term) >= 3 else 1)
                for term in terms
                if term in haystack
            )
            if score > 0:
                scored.append((score, rec.updated_at, rec.id, rec))
        scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        return [item[3] for item in scored[:limit]]

    @staticmethod
    def _group_rule_confirmation_types() -> tuple[str, str]:
        types = tuple(sorted(GROUP_RULE_CONFIRMATION_TYPES))
        assert len(types) == 2
        return types[0], types[1]

    @staticmethod
    def _escape_like_term(term: str) -> str:
        escaped = term.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return f"%{escaped}%"

    def list_group_memories_by_kind(
        self,
        chat_id: int,
        *,
        kind: Literal["rule", "meme"],
        now_iso: str,
        limit: int = 10,
    ) -> list[LongTermMemoryRecord]:
        """Fetch only confirmed, unexpired group rules or group memes on demand (SQLite & PG)."""
        if limit <= 0:
            return []
        t1, t2 = self._group_rule_confirmation_types()
        if kind == "rule":
            rows = self.query_all(
                """
                SELECT id, chat_id, user_id, scope, memory_key, content,
                       source_message_id, source_author_id, source_excerpt,
                       confirmation_type, status, created_at, updated_at, expires_at, version
                FROM long_term_memories
                WHERE chat_id=%s AND scope='group' AND status='confirmed'
                  AND confirmation_type IN (%s, %s)
                  AND (expires_at IS NULL OR expires_at > %s)
                ORDER BY updated_at DESC, id DESC LIMIT %s
                """,
                (chat_id, t1, t2, now_iso, limit),
            )
        else:
            rows = self.query_all(
                """
                SELECT id, chat_id, user_id, scope, memory_key, content,
                       source_message_id, source_author_id, source_excerpt,
                       confirmation_type, status, created_at, updated_at, expires_at, version
                FROM long_term_memories
                WHERE chat_id=%s AND scope='group' AND status='confirmed'
                  AND confirmation_type NOT IN (%s, %s)
                  AND (expires_at IS NULL OR expires_at > %s)
                ORDER BY updated_at DESC, id DESC LIMIT %s
                """,
                (chat_id, t1, t2, now_iso, limit),
            )
        return [self._row_to_memory(row) for row in rows]

    def search_group_memories_by_kind(
        self,
        chat_id: int,
        terms: set[str],
        *,
        kind: Literal["rule", "meme"],
        now_iso: str,
        limit: int = 10,
    ) -> list[LongTermMemoryRecord]:
        """Search confirmed, unexpired group rules or memes by keyword on demand (SQLite & PG)."""
        if limit <= 0 or not terms:
            return []
        t1, t2 = self._group_rule_confirmation_types()
        ordered_terms = sorted(
            {t.casefold() for t in terms if t.strip()},
            key=lambda item: (-len(item), item),
        )[:16]
        if not ordered_terms:
            return []
        sql: LiteralString = (
            """
            SELECT id, chat_id, user_id, scope, memory_key, content,
                   source_message_id, source_author_id, source_excerpt,
                   confirmation_type, status, created_at, updated_at, expires_at, version
            FROM long_term_memories
            WHERE chat_id=%s AND scope='group' AND status='confirmed'
              AND confirmation_type IN (%s, %s)
              AND (expires_at IS NULL OR expires_at > %s)
              AND (LOWER(memory_key) LIKE %s ESCAPE '\\' OR LOWER(content) LIKE %s ESCAPE '\\')
            ORDER BY updated_at DESC, id DESC LIMIT %s
            """
            if kind == "rule"
            else """
            SELECT id, chat_id, user_id, scope, memory_key, content,
                   source_message_id, source_author_id, source_excerpt,
                   confirmation_type, status, created_at, updated_at, expires_at, version
            FROM long_term_memories
            WHERE chat_id=%s AND scope='group' AND status='confirmed'
              AND confirmation_type NOT IN (%s, %s)
              AND (expires_at IS NULL OR expires_at > %s)
              AND (LOWER(memory_key) LIKE %s ESCAPE '\\' OR LOWER(content) LIKE %s ESCAPE '\\')
            ORDER BY updated_at DESC, id DESC LIMIT %s
            """
        )
        per_term_limit = max(limit * 2, 20)
        matched_by_id: dict[int, LongTermMemoryRecord] = {}
        with closing(self._connect()) as connection:
            for term in ordered_terms:
                pattern = self._escape_like_term(term)
                cursor = connection.execute(
                    sql,
                    (chat_id, t1, t2, now_iso, pattern, pattern, per_term_limit),
                )
                columns = cursor.columns
                for raw in cursor.fetchall():
                    record = self._row_to_memory(dict(zip(columns, raw, strict=True)))
                    matched_by_id[record.id] = record
        if not matched_by_id:
            return []
        scored: list[tuple[int, str, int, LongTermMemoryRecord]] = []
        for rec in matched_by_id.values():
            haystack = f"{rec.memory_key} {rec.content}".casefold()
            score = sum(
                min(haystack.count(term), 3) * (3 if len(term) >= 3 else 1)
                for term in ordered_terms
                if term in haystack
            )
            if score > 0:
                scored.append((score, rec.updated_at, rec.id, rec))
        scored.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
        return [item[3] for item in scored[:limit]]

    def get_extraction_cursor(self, chat_id: int) -> ExtractionCursorRecord | None:
        row = self.query_one(
            """
            SELECT chat_id, last_sent_at, last_message_id, updated_at
            FROM memory_extraction_cursors WHERE chat_id=%s
            """,
            (chat_id,),
        )
        if row is None:
            return None
        return ExtractionCursorRecord(
            chat_id=database_integer(row["chat_id"]),
            last_sent_at=_optional_timestamp(row["last_sent_at"]) or "",
            last_message_id=database_integer(row["last_message_id"]),
            updated_at=_optional_timestamp(row["updated_at"]) or "",
        )

    def advance_extraction_cursor(
        self, chat_id: int, last_sent_at: str, last_message_id: int, now: str
    ) -> None:
        with closing(self._connect()) as connection:
            _ = connection.execute(
                """
                INSERT INTO memory_extraction_cursors(chat_id, last_sent_at, last_message_id, updated_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT(chat_id) DO UPDATE SET
                    last_sent_at=excluded.last_sent_at,
                    last_message_id=excluded.last_message_id,
                    updated_at=excluded.updated_at
                """,
                (chat_id, last_sent_at, last_message_id, now),
            )
            connection.commit()

    def claim_webhook_update(self, update_id: int, now: str, stale_before: str) -> str:
        """Claim one Telegram update; stale leases and retry_pending detached updates may be claimed."""
        with closing(self._connect()) as connection:
            inserted = connection.execute(
                """
                INSERT INTO webhook_updates(update_id, status, leased_at, attempt_count)
                VALUES (%s, 'processing', %s, 1)
                ON CONFLICT(update_id) DO NOTHING
                """,
                (update_id, now),
            ).rowcount
            if inserted == 1:
                connection.commit()
                return "claimed"
            reclaimed = connection.execute(
                """
                UPDATE webhook_updates
                SET status='processing', leased_at=%s, processed_at=NULL,
                    next_retry_at=NULL, attempt_count=attempt_count + 1
                WHERE update_id=%s
                  AND (
                      status='retry_pending'
                      OR (status IN ('processing', 'detached_processing') AND leased_at <= %s)
                  )
                """,
                (now, update_id, stale_before),
            ).rowcount
            if reclaimed == 1:
                connection.commit()
                return "claimed"
            row = connection.execute(
                "SELECT status FROM webhook_updates WHERE update_id=%s",
                (update_id,),
            ).fetchone()
            connection.commit()
            if row is None:
                return "busy"
            status = str(row[0])
            if status in {"processed", "failed_permanent"}:
                return "processed"
            if status == "detached_processing":
                return "accepted"
            return "busy"

    def mark_webhook_update_detached(
        self, update_id: int, payload_json: str, now: str
    ) -> bool:
        """Durably persist an accepted long-running update before early 200 ACK to Telegram."""
        return self.execute_write(
            """
            UPDATE webhook_updates
            SET status='detached_processing', payload_json=%s, leased_at=%s, next_retry_at=NULL
            WHERE update_id=%s AND status='processing'
            """,
            (payload_json, now, update_id),
        ) == 1

    def renew_webhook_update_lease(self, update_id: int, now: str) -> None:
        _ = self.execute_write(
            """
            UPDATE webhook_updates
            SET leased_at=%s
            WHERE update_id=%s AND status='detached_processing'
            """,
            (now, update_id),
        )

    def complete_webhook_update(self, update_id: int, now: str) -> None:
        _ = self.execute_write(
            """
            UPDATE webhook_updates
            SET status='processed', processed_at=%s, payload_json=NULL, next_retry_at=NULL
            WHERE update_id=%s
            """,
            (now, update_id),
        )

    def mark_webhook_update_retry_pending(
        self,
        update_id: int,
        *,
        now: str,
        next_retry_at: str,
        error_name: str,
        max_attempts: int = 5,
        count_against_limit: bool = True,
    ) -> str:
        """Record a retryable failure or shutdown cancellation on a detached update without marking processed."""
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT status, attempt_count FROM webhook_updates WHERE update_id=%s",
                (update_id,),
            ).fetchone()
            if row is None or str(row[0]) not in {"detached_processing", "processing"}:
                connection.commit()
                return str(row[0]) if row is not None else "missing"
            attempts = database_integer(row[1])
            if count_against_limit and attempts >= max_attempts:
                _ = connection.execute(
                    """
                    UPDATE webhook_updates
                    SET status='failed_permanent', processed_at=%s, payload_json=NULL,
                        next_retry_at=NULL, last_error=%s
                    WHERE update_id=%s AND status IN ('detached_processing', 'processing')
                    """,
                    (now, error_name[:120], update_id),
                )
                connection.commit()
                return "failed_permanent"
            _ = connection.execute(
                """
                UPDATE webhook_updates
                SET status='retry_pending', next_retry_at=%s, last_error=%s,
                    attempt_count=CASE
                        WHEN %s = 0 AND attempt_count > 0 THEN attempt_count - 1
                        ELSE attempt_count
                    END
                WHERE update_id=%s AND status IN ('detached_processing', 'processing')
                """,
                (next_retry_at, error_name[:120], 1 if count_against_limit else 0, update_id),
            )
            connection.commit()
            return "retry_pending"

    def claim_recoverable_webhook_updates(
        self, now: str, stale_before: str, *, limit: int = 10
    ) -> list[tuple[int, str]]:
        """Atomically claim retry_pending or stale detached_processing updates for background recovery."""
        candidates = self.query_all(
            """
            SELECT update_id
            FROM webhook_updates
            WHERE payload_json IS NOT NULL
              AND (
                  (status='retry_pending' AND (next_retry_at IS NULL OR next_retry_at <= %s))
                  OR (status='detached_processing' AND leased_at <= %s)
              )
            ORDER BY leased_at ASC
            LIMIT %s
            """,
            (now, stale_before, limit),
        )
        claimed: list[tuple[int, str]] = []
        if not candidates:
            return claimed
        with closing(self._connect()) as connection:
            for item in candidates:
                uid = database_integer(item["update_id"])
                row = connection.execute(
                    """
                    UPDATE webhook_updates
                    SET status='detached_processing', leased_at=%s, next_retry_at=NULL,
                        attempt_count=attempt_count + 1
                    WHERE update_id=%s
                      AND payload_json IS NOT NULL
                      AND (
                          (status='retry_pending' AND (next_retry_at IS NULL OR next_retry_at <= %s))
                          OR (status='detached_processing' AND leased_at <= %s)
                      )
                    RETURNING update_id, payload_json
                    """,
                    (now, uid, now, stale_before),
                ).fetchone()
                if row is not None and isinstance(row[1], str):
                    claimed.append((database_integer(row[0]), row[1]))
            connection.commit()
        return claimed

    def release_webhook_update(self, update_id: int, *, now: str | None = None) -> None:
        with closing(self._connect()) as connection:
            deleted = connection.execute(
                "DELETE FROM webhook_updates WHERE update_id=%s AND status='processing' AND payload_json IS NULL",
                (update_id,),
            ).rowcount
            if deleted == 0:
                _ = connection.execute(
                    """
                    UPDATE webhook_updates
                    SET status='retry_pending', next_retry_at=%s
                    WHERE update_id=%s AND status='processing' AND payload_json IS NOT NULL
                    """,
                    (now, update_id),
                )
            connection.commit()

    def prune_webhook_updates(self, processed_before: str, processing_before: str) -> int:
        """Bound completed records and abandoned synchronous processing leases."""
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                DELETE FROM webhook_updates
                WHERE (status IN ('processed', 'failed_permanent') AND processed_at < %s)
                   OR (status='processing' AND leased_at < %s)
                """,
                (processed_before, processing_before),
            )
            connection.commit()
            return int(cursor.rowcount)

    def schedule_message_deletion(
        self, chat_id: int, message_id: int, due_at: str, *, verification_user_id: int | None = None,
    ) -> None:
        _ = self.execute_write(
            """
            INSERT INTO scheduled_message_deletions(chat_id, message_id, due_at, verification_user_id)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT(chat_id, message_id) DO UPDATE SET due_at=excluded.due_at,
                verification_user_id=COALESCE(excluded.verification_user_id, scheduled_message_deletions.verification_user_id)
            """,
            (chat_id, message_id, due_at, verification_user_id),
        )

    def cancel_message_deletion(self, chat_id: int, message_id: int) -> bool:
        """Cancel exactly one card's durable deletion, if it is still queued."""
        return self.execute_write(
            "DELETE FROM scheduled_message_deletions WHERE chat_id=%s AND message_id=%s",
            (chat_id, message_id),
        ) == 1

    def due_message_deletions(self, now: str, limit: int = 100) -> list[tuple[int, int]]:
        rows = self.query_all(
            """
            SELECT chat_id, message_id FROM scheduled_message_deletions
            WHERE due_at <= %s ORDER BY due_at ASC LIMIT %s
            """,
            (now, limit),
        )
        return [
            (database_integer(row["chat_id"]), database_integer(row["message_id"]))
            for row in rows
        ]

    def claim_message_deletion(
        self, chat_id: int, message_id: int, now: str, claimed_until: str
    ) -> bool:
        """Atomically postpone eligibility while one worker performs the deletion.

        Both the timer and the recovery worker must claim before calling Telegram.
        The row remains durable; a crashed claimant becomes retryable after the lease.
        """
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                UPDATE scheduled_message_deletions SET due_at=%s
                WHERE chat_id=%s AND message_id=%s AND due_at <= %s
                """,
                (claimed_until, chat_id, message_id, now),
            )
            claimed = cursor.rowcount == 1
            connection.commit()
            return claimed

    def complete_message_deletion(
        self, chat_id: int, message_id: int, claimed_until: str
    ) -> None:
        _ = self.execute_write(
            """
            DELETE FROM scheduled_message_deletions
            WHERE chat_id=%s AND message_id=%s AND due_at=%s
            """,
            (chat_id, message_id, claimed_until),
        )

    def outstanding_ban(self, event_id: int, chat_id: int) -> OutstandingBan:
        """Whether the member was banned for this event, and nobody has completely restored them since."""
        row = self.query_one(
            """
            SELECT ban_carried_out FROM moderation_events WHERE id=%s AND chat_id=%s AND (
                ban_carried_out=%s OR EXISTS (
                    SELECT 1 FROM blocked_indicators
                    WHERE indicator_type='telegram_user_id' AND indicator_value=CAST(moderation_events.user_id AS TEXT)
                )
            )
            """,
            (event_id, chat_id, int(OutstandingBan.IN_DOUBT)),
        )
        return OutstandingBan.NONE if row is None else OutstandingBan(database_integer(row["ban_carried_out"]))

    def begin_ban(self, event_id: int, chat_id: int) -> bool:
        """Store that a ban for this event is about to be sent, so that a lost result is known as one.

        False if an earlier one is in doubt already. ``block_user`` stores the success.
        """
        with self.write_transaction(chat_id) as connection:
            announced = connection.execute(
                "UPDATE moderation_events SET ban_carried_out=%s WHERE id=%s AND chat_id=%s AND ban_carried_out<>%s",
                (int(OutstandingBan.IN_DOUBT), event_id, chat_id, int(OutstandingBan.IN_DOUBT)),
            ).rowcount == 1
            self._outdate_decisions(connection, event_id, chat_id)
            return announced

    @staticmethod
    def _outdate_decisions(connection: DatabaseConnection, event_id: int, chat_id: int) -> None:
        """The member is being banned: no page from before may decide about any event of theirs."""
        _ = connection.execute(
            """
            UPDATE moderation_events SET decision_version=decision_version+1 WHERE chat_id=%s
              AND user_id=(SELECT e.user_id FROM moderation_events e WHERE e.id=%s AND e.chat_id=%s)
            """,
            (chat_id, event_id, chat_id),
        )

    def cancel_ban(self, event_id: int, chat_id: int) -> None:
        """Telegram refused the ban that ``begin_ban`` was the first to announce."""
        _ = self.execute_write(
            "UPDATE moderation_events SET ban_carried_out=%s WHERE id=%s AND chat_id=%s AND ban_carried_out=%s",
            (int(OutstandingBan.NONE), event_id, chat_id, int(OutstandingBan.IN_DOUBT)),
        )

    def doubt_bans(self, chat_id: int, user_id: int) -> list[int]:
        """Store that an unban is on its way, before it is sent; whatever interrupts it, no later step
        may rely on the ban. Returns the events this changed, for ``trust_bans``."""
        with self.write_transaction(chat_id) as connection:
            rows = connection.execute(
                """
                UPDATE moderation_events SET ban_carried_out=%s, decision_version=decision_version+1
                WHERE chat_id=%s AND user_id=%s AND ban_carried_out=%s RETURNING id
                """,
                (int(OutstandingBan.IN_DOUBT), chat_id, user_id, int(OutstandingBan.STANDS)),
            ).fetchall()
        return [database_integer(row[0]) for row in rows]

    def trust_bans(self, chat_id: int, event_ids: list[int]) -> None:
        """Telegram refused that unban, so those bans still stand."""
        with self.write_transaction(chat_id) as connection:
            for event_id in event_ids:
                _ = connection.execute(
                    """
                    UPDATE moderation_events SET ban_carried_out=%s, decision_version=decision_version+1
                    WHERE id=%s AND chat_id=%s AND ban_carried_out=%s
                    """,
                    (int(OutstandingBan.STANDS), event_id, chat_id, int(OutstandingBan.IN_DOUBT)),
                )

    def block_user(
        self, user_id: int, reason: str, created_at: str, *, banned_for: tuple[int, int] | None = None
    ) -> None:
        """Put an account on the block list. ``banned_for`` is the audit event and the group that
        Telegram has just banned it for: finishing that review later must not ban once more."""
        with self.write_transaction(user_id if banned_for is None else banned_for[1]) as connection:
            _ = connection.execute(
                """
                INSERT INTO blocked_indicators(indicator_type, indicator_value, reason, created_at)
                VALUES ('telegram_user_id', %s, %s, %s)
                ON CONFLICT(indicator_type, indicator_value) DO UPDATE SET reason=excluded.reason
                """,
                (str(user_id), reason, created_at),
            )
            if banned_for is not None:
                _ = connection.execute(
                    "UPDATE moderation_events SET ban_carried_out=1 WHERE id=%s AND chat_id=%s", banned_for
                )
                self._outdate_decisions(connection, *banned_for)
        try:
            revoked = self.revoke_group_memories_by_source(
                now=created_at, source_author_id=user_id
            )
            if revoked:
                logger.info(
                    "repository.group_memories_revoked_by_blocked_user user_id=%s count=%s",
                    user_id,
                    revoked,
                )
        except Exception:
            logger.warning(
                "repository.revoke_group_memories_by_blocked_user_failed user_id=%s",
                user_id,
                exc_info=True,
            )

    def is_user_blocked(self, user_id: int) -> bool:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT 1 FROM blocked_indicators WHERE indicator_type='telegram_user_id' AND indicator_value=%s",
                (str(user_id),),
            ).fetchone()
        return row is not None

    def mark_first_observed_message(
        self, chat_id: int, user_id: int, timestamp: str, message_id: int | None = None
    ) -> bool:
        """Return true for the first message of every sender in a group, also when it is handled again."""
        with closing(self._connect()) as connection:
            cursor = connection.execute(
                """
                INSERT INTO member_first_observations(chat_id, user_id, first_message_at, message_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT(chat_id, user_id) DO NOTHING
                """,
                (chat_id, user_id, timestamp, message_id),
            )
            connection.commit()
        return cursor.rowcount == 1 or (
            message_id is not None and self._first_observed_message(chat_id, user_id) == (message_id,)
        )

    def _first_observed_message(self, chat_id: int, user_id: int) -> tuple[int | None] | None:
        row = self.query_one(
            "SELECT message_id FROM member_first_observations WHERE chat_id=%s AND user_id=%s", (chat_id, user_id)
        )
        if row is None:
            return None
        return (None if row["message_id"] is None else database_integer(row["message_id"]),)

    def edits_first_observed_message(self, incoming: MessageInput) -> bool:
        """Whether this edit needs the review of a member's first message: otherwise changing one
        character would be a way around it. Also if the edit has overtaken the message itself."""
        first = self._first_observed_message(incoming.chat_id, incoming.user_id)
        return incoming.revision == 1 if first is None else first == (incoming.message_id,)

    def awaits_review(self, incoming: MessageInput) -> bool:
        """Whether an administrator still has to decide about this message."""
        return self.query_one(
            """
            SELECT id FROM moderation_events
            WHERE chat_id=%s AND message_id=%s AND action=%s AND review_status IN (%s, %s)
            """,
            (
                incoming.chat_id, incoming.message_id, Action.NEEDS_REVIEW.value,
                ReviewStatus.PENDING.value, "resolving",
            ),
        ) is not None

    def forget_first_observed_message(self, chat_id: int, user_id: int, message_id: int) -> None:
        """It could not be reviewed, so that the next one is the first."""
        _ = self.execute_write(
            "DELETE FROM member_first_observations WHERE chat_id=%s AND user_id=%s AND message_id=%s",
            (chat_id, user_id, message_id),
        )

POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS moderation_events (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    username TEXT,
    raw_text TEXT NOT NULL,
    normalized_text TEXT NOT NULL,
    urls_json JSONB NOT NULL,
    signals_json JSONB NOT NULL,
    verdict_json JSONB,
    action TEXT NOT NULL,
    review_status TEXT NOT NULL,
    review_message_id BIGINT,
    reviewed_by_user_id BIGINT,
    reviewed_at TIMESTAMPTZ,
    content_version INTEGER NOT NULL DEFAULT 1,
    ban_carried_out INTEGER NOT NULL DEFAULT 0,
    decision_version INTEGER NOT NULL DEFAULT 0,
    review_claim TEXT,
    flagged_text TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    UNIQUE(chat_id, message_id)
);
CREATE TABLE IF NOT EXISTS message_revisions (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    revision INTEGER NOT NULL,
    judged INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL,
    changed_at TIMESTAMPTZ NOT NULL,
    edited INTEGER NOT NULL,
    update_id BIGINT,
    received_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_message_revisions_received ON message_revisions(received_at);
CREATE TABLE IF NOT EXISTS member_onboarding (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    user_chat_id BIGINT NOT NULL,
    username TEXT,
    invite_link TEXT,
    verification_flow TEXT NOT NULL DEFAULT 'join_request',
    state TEXT NOT NULL,
    verification_token_hash TEXT,
    verification_expires_at TIMESTAMPTZ,
    verification_attempts INTEGER NOT NULL DEFAULT 0,
    verification_answer_index INTEGER,
    verification_message_id BIGINT,
    verification_remaining_seconds INTEGER,
    verification_ban_until TIMESTAMPTZ,
    verification_decided_at TIMESTAMPTZ,
    verification_held_until TIMESTAMPTZ,
    verification_hold_confirmed INTEGER NOT NULL DEFAULT 0,
    verification_held_at TIMESTAMPTZ,
    verification_hold_replaced INTEGER NOT NULL DEFAULT 0,
    verification_prior_mute TEXT,
    verification_left_hold TIMESTAMPTZ,
    verification_session_at TIMESTAMPTZ,
    verification_review_at TIMESTAMPTZ,
    verification_review_attempts INTEGER NOT NULL DEFAULT 0,
    verification_admission TEXT,
    verification_requested_at TIMESTAMPTZ,
    verification_blocked_state TEXT,
    verification_retry_at TIMESTAMPTZ,
    joined_at TIMESTAMPTZ,
    first_message_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS blocked_indicators (
    indicator_type TEXT NOT NULL,
    indicator_value TEXT NOT NULL,
    reason TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(indicator_type, indicator_value)
);
CREATE TABLE IF NOT EXISTS member_first_observations (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    first_message_at TIMESTAMPTZ NOT NULL,
    message_id BIGINT,
    PRIMARY KEY(chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS join_request_events (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    requested_at TIMESTAMPTZ NOT NULL,
    display_name TEXT,
    username TEXT,
    invite_link TEXT,
    decision TEXT NOT NULL DEFAULT 'pending',
    reason TEXT,
    updated_at TIMESTAMPTZ NOT NULL,
    user_chat_id BIGINT,
    group_title TEXT,
    revision INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(chat_id, user_id, requested_at)
);
CREATE INDEX IF NOT EXISTS idx_join_request_events_chat_time
    ON join_request_events(chat_id, requested_at);
CREATE TABLE IF NOT EXISTS join_guard_state (
    chat_id BIGINT PRIMARY KEY,
    mode TEXT NOT NULL,
    defense_until TIMESTAMPTZ,
    last_attack_at TIMESTAMPTZ,
    last_notice_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_moderation_events_chat_action_id
    ON moderation_events(chat_id, action, id DESC);
CREATE TABLE IF NOT EXISTS assistant_sessions (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS assistant_messages (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assistant_messages_context
    ON assistant_messages(chat_id, user_id, id DESC);
CREATE TABLE IF NOT EXISTS assistant_memory_preferences (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    memory_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS assistant_user_memories (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    content TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    UNIQUE(chat_id, user_id, content)
);
CREATE TABLE IF NOT EXISTS webhook_updates (
    update_id BIGINT PRIMARY KEY,
    status TEXT NOT NULL,
    leased_at TIMESTAMPTZ NOT NULL,
    processed_at TIMESTAMPTZ,
    payload_json TEXT,
    attempt_count INTEGER NOT NULL DEFAULT 1,
    next_retry_at TIMESTAMPTZ,
    last_error TEXT
);
CREATE TABLE IF NOT EXISTS scheduled_message_deletions (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    due_at TIMESTAMPTZ NOT NULL,
    verification_user_id BIGINT,
    PRIMARY KEY(chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_scheduled_message_deletions_due
    ON scheduled_message_deletions(due_at);
CREATE INDEX IF NOT EXISTS idx_webhook_updates_processed_at
    ON webhook_updates(status, processed_at);
CREATE TABLE IF NOT EXISTS group_messages (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    username TEXT,
    is_bot BOOLEAN NOT NULL DEFAULT FALSE,
    text TEXT NOT NULL,
    reply_to_message_id BIGINT,
    sent_at TIMESTAMPTZ NOT NULL,
    edited_at TIMESTAMPTZ,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_group_messages_chat_sent_msg
    ON group_messages(chat_id, sent_at, message_id);
CREATE TABLE IF NOT EXISTS group_members (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    username TEXT,
    display_name_history_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    public_profile_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    first_seen_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(chat_id, user_id)
);
CREATE INDEX IF NOT EXISTS idx_group_members_chat_username
    ON group_members(chat_id, username);
CREATE TABLE IF NOT EXISTS long_term_memories (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    user_id BIGINT,
    scope TEXT NOT NULL,
    memory_key TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    source_message_id BIGINT,
    source_author_id BIGINT,
    source_excerpt TEXT NOT NULL DEFAULT '',
    confirmation_type TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_long_term_memories_scope
    ON long_term_memories(chat_id, scope, status, user_id);
CREATE TABLE IF NOT EXISTS user_memory_opt_in (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    auto_extract_enabled BOOLEAN NOT NULL DEFAULT FALSE,
    revoked_at TIMESTAMPTZ,
    updated_at TIMESTAMPTZ NOT NULL,
    clear_generation BIGINT NOT NULL DEFAULT 0,
    PRIMARY KEY(chat_id, user_id)
);
ALTER TABLE user_memory_opt_in
    ADD COLUMN IF NOT EXISTS clear_generation BIGINT NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS memory_extraction_cursors (
    chat_id BIGINT PRIMARY KEY,
    last_sent_at TIMESTAMPTZ NOT NULL,
    last_message_id BIGINT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
CREATE TABLE IF NOT EXISTS group_member_aliases (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    subject_user_id BIGINT NOT NULL,
    alias TEXT NOT NULL,
    normalized_alias TEXT NOT NULL,
    origin TEXT NOT NULL,
    created_by_user_id BIGINT NOT NULL,
    source_message_id BIGINT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_group_member_aliases_lookup
    ON group_member_aliases(chat_id, status, normalized_alias);
CREATE INDEX IF NOT EXISTS idx_group_member_aliases_subject
    ON group_member_aliases(chat_id, subject_user_id, status);
CREATE TABLE IF NOT EXISTS member_subjective_notes (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    author_user_id BIGINT NOT NULL,
    subject_user_id BIGINT,
    subject_label TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    source_message_id BIGINT,
    status TEXT NOT NULL DEFAULT 'active',
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_member_subjective_notes_author
    ON member_subjective_notes(chat_id, author_user_id, subject_user_id, status);
CREATE TABLE IF NOT EXISTS memory_command_operations (
    chat_id BIGINT NOT NULL,
    command_message_id BIGINT NOT NULL,
    action_index INTEGER NOT NULL DEFAULT 0,
    actor_user_id BIGINT NOT NULL,
    intent TEXT NOT NULL,
    result_status TEXT NOT NULL,
    reply_text TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(chat_id, command_message_id, action_index)
);
CREATE TABLE IF NOT EXISTS memory_command_clarifications (
    chat_id BIGINT NOT NULL,
    actor_user_id BIGINT NOT NULL,
    source_message_id BIGINT NOT NULL,
    pending_plan_json TEXT NOT NULL,
    candidates_json TEXT NOT NULL,
    prompt_text TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(chat_id, actor_user_id)
);
CREATE TABLE IF NOT EXISTS lotteries (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    message_id BIGINT,
    result_message_id BIGINT,
    prize TEXT NOT NULL,
    winner_count INTEGER NOT NULL,
    created_by BIGINT NOT NULL,
    status TEXT NOT NULL,
    announced INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL,
    ends_at TIMESTAMPTZ
);
ALTER TABLE lotteries ALTER COLUMN ends_at DROP NOT NULL;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS target_entries INTEGER;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS round INTEGER NOT NULL DEFAULT 0;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS activity_frozen INTEGER NOT NULL DEFAULT 0;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS card_closed INTEGER NOT NULL DEFAULT 0;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS announce_token TEXT;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS announce_lease_until TIMESTAMPTZ;
CREATE UNIQUE INDEX IF NOT EXISTS idx_lotteries_one_open_per_chat
    ON lotteries(chat_id) WHERE status = 'open';
CREATE TABLE IF NOT EXISTS lottery_entries (
    lottery_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    display_name TEXT NOT NULL DEFAULT '',
    username TEXT,
    status TEXT NOT NULL,
    entered_at TIMESTAMPTZ NOT NULL,
    won_at TIMESTAMPTZ,
    claim_expires_at TIMESTAMPTZ,
    claimed_at TIMESTAMPTZ,
    PRIMARY KEY(lottery_id, user_id)
);
ALTER TABLE lottery_entries ADD COLUMN IF NOT EXISTS notice_status TEXT;
ALTER TABLE lottery_entries ADD COLUMN IF NOT EXISTS notice_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE lottery_entries ADD COLUMN IF NOT EXISTS notice_next_at TIMESTAMPTZ;
CREATE TABLE IF NOT EXISTS lottery_activity (
    lottery_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    active_days INTEGER NOT NULL,
    PRIMARY KEY(lottery_id, user_id)
);
CREATE TABLE IF NOT EXISTS member_joins (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    joined_at TIMESTAMPTZ NOT NULL,
    reported INTEGER,
    PRIMARY KEY(chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS member_departures (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    left_at TIMESTAMPTZ NOT NULL,
    rejoined INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(chat_id, user_id)
);
ALTER TABLE member_departures ADD COLUMN IF NOT EXISTS rejoined INTEGER NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS mute_actions (
    id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    chat_id BIGINT NOT NULL,
    trigger_message_id BIGINT NOT NULL,
    kind TEXT NOT NULL,
    actor_user_id BIGINT NOT NULL,
    target_user_id BIGINT NOT NULL,
    target_name TEXT NOT NULL DEFAULT '',
    reported_message_id BIGINT,
    minutes INTEGER NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    muted_until TIMESTAMPTZ NOT NULL,
    notified INTEGER NOT NULL DEFAULT 0,
    notice_message_id BIGINT,
    UNIQUE(chat_id, trigger_message_id)
);
CREATE INDEX IF NOT EXISTS idx_mute_actions_target
    ON mute_actions(chat_id, target_user_id, id);
ALTER TABLE mute_actions ADD COLUMN IF NOT EXISTS notice_status TEXT;
ALTER TABLE mute_actions ADD COLUMN IF NOT EXISTS notice_token TEXT;
ALTER TABLE mute_actions ADD COLUMN IF NOT EXISTS notice_lease_until TIMESTAMPTZ;
ALTER TABLE mute_actions ADD COLUMN IF NOT EXISTS settle_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE mute_actions ADD COLUMN IF NOT EXISTS settle_retry_at TIMESTAMPTZ;
ALTER TABLE mute_actions ADD COLUMN IF NOT EXISTS notice_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE mute_actions ADD COLUMN IF NOT EXISTS notice_retry_at TIMESTAMPTZ;
CREATE INDEX IF NOT EXISTS idx_mute_actions_created ON mute_actions(created_at);
CREATE TABLE IF NOT EXISTS member_action_leases (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    token TEXT NOT NULL,
    lease_until TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(chat_id, user_id)
);
CREATE TABLE IF NOT EXISTS member_pending_writes (
    chat_id BIGINT NOT NULL,
    user_id BIGINT NOT NULL,
    token TEXT NOT NULL,
    until TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(chat_id, user_id, token)
);
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS result_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS result_rendered INTEGER NOT NULL DEFAULT 0;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS result_token TEXT;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS result_lease_until TIMESTAMPTZ;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS paused_at TIMESTAMPTZ;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS card_reopened INTEGER NOT NULL DEFAULT 0;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS card_lost_id BIGINT;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS card_retry_at TIMESTAMPTZ;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS card_attempts INTEGER NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS lottery_commands (
    chat_id BIGINT NOT NULL,
    message_id BIGINT NOT NULL,
    action TEXT NOT NULL,
    lottery_id BIGINT,
    refusal TEXT,
    created_at TIMESTAMPTZ NOT NULL,
    PRIMARY KEY(chat_id, message_id)
);
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS unopened_notice INTEGER NOT NULL DEFAULT 0;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS entry_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE lotteries ADD COLUMN IF NOT EXISTS prize_description TEXT NOT NULL DEFAULT '';
UPDATE lotteries SET entry_count=(
    SELECT COUNT(*) FROM lottery_entries WHERE lottery_entries.lottery_id=lotteries.id
) WHERE entry_count=0 AND EXISTS (SELECT 1 FROM lottery_entries WHERE lottery_entries.lottery_id=lotteries.id);
CREATE INDEX IF NOT EXISTS idx_moderation_events_member_time
    ON moderation_events(chat_id, user_id, created_at);
"""


class PostgresAuditRepository(AuditRepository):
    """PostgreSQL implementation of the Bot and audit repository.

    The public repository API intentionally stays identical to ``AuditRepository`` so
    moderation and onboarding use the same transactional behaviour after cutover.
    """

    def __init__(self, database_url: str) -> None:
        if not database_url.startswith(("postgres://", "postgresql://")):
            raise ValueError("DATABASE_URL must be a PostgreSQL URL")
        self.database_url: str = database_url
        # Kept only for compatibility with code that logs the repository location.
        super().__init__("postgresql")

    @property
    @override
    def is_postgres(self) -> bool:
        return True

    @override
    def _connect(self) -> DatabaseConnection:
        return PostgresConnection(self.database_url)

    @override
    def _lock_for_write(self, connection: DatabaseConnection, lock_key: int) -> None:
        _ = connection.execute("SELECT pg_advisory_xact_lock(%s)", (lock_key,))

    @override
    def _json_value(self, value: str) -> object:
        try:
            from psycopg.types.json import Jsonb
        except ImportError as error:  # pragma: no cover - covered by _connect in deployment
            raise RuntimeError("PostgreSQL requires psycopg; install the project dependencies") from error
        return Jsonb(json.loads(value))

    @override
    def initialize(self) -> None:
        with closing(self._connect()) as connection:
            # Bot and audit-api start independently and can both initialise a
            # fresh database.  PostgreSQL's CREATE TABLE IF NOT EXISTS is not
            # race-free in that case: concurrent table creation can collide on
            # the internal composite type.  Keep all schema DDL behind one
            # transaction-scoped advisory lock.
            _ = connection.execute("SELECT pg_advisory_xact_lock(619420431)")
            # psycopg accepts multiple statements on a simple query, but execute each
            # one separately so this remains safe with prepared-statement settings.
            for statement in POSTGRES_SCHEMA.split(";"):
                if statement.strip():
                    _ = connection.execute(statement)
            joins_without_source = connection.execute(
                "SELECT 1 FROM pg_attribute WHERE attrelid='member_joins'::regclass AND attname='reported'"
            ).fetchone() is None
            for statement in (
                "ALTER TABLE moderation_events ADD COLUMN IF NOT EXISTS review_message_id BIGINT",
                "ALTER TABLE moderation_events ADD COLUMN IF NOT EXISTS reviewed_by_user_id BIGINT",
                "ALTER TABLE moderation_events ADD COLUMN IF NOT EXISTS reviewed_at TIMESTAMPTZ",
                "ALTER TABLE moderation_events ADD COLUMN IF NOT EXISTS content_version INTEGER NOT NULL DEFAULT 1",
                "ALTER TABLE moderation_events ADD COLUMN IF NOT EXISTS ban_carried_out INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE moderation_events ADD COLUMN IF NOT EXISTS decision_version INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE moderation_events ADD COLUMN IF NOT EXISTS review_claim TEXT",
                "ALTER TABLE moderation_events ADD COLUMN IF NOT EXISTS flagged_text TEXT",
                "ALTER TABLE member_first_observations ADD COLUMN IF NOT EXISTS message_id BIGINT",
                "ALTER TABLE member_joins ADD COLUMN IF NOT EXISTS reported INTEGER",
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_remaining_seconds INTEGER",
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_ban_until TIMESTAMPTZ",
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_decided_at TIMESTAMPTZ",
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_held_until TIMESTAMPTZ",
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_retry_at TIMESTAMPTZ",
                (
                    "ALTER TABLE member_onboarding "
                    "ADD COLUMN IF NOT EXISTS verification_hold_confirmed INTEGER NOT NULL DEFAULT 0"
                ),
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_held_at TIMESTAMPTZ",
                (
                    "ALTER TABLE member_onboarding "
                    "ADD COLUMN IF NOT EXISTS verification_hold_replaced INTEGER NOT NULL DEFAULT 0"
                ),
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_prior_mute TEXT",
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_left_hold TIMESTAMPTZ",
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_session_at TIMESTAMPTZ",
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_review_at TIMESTAMPTZ",
                (
                    "ALTER TABLE member_onboarding "
                    "ADD COLUMN IF NOT EXISTS verification_review_attempts INTEGER NOT NULL DEFAULT 0"
                ),
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_admission TEXT",
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_requested_at TIMESTAMPTZ",
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_blocked_state TEXT",
                "ALTER TABLE join_request_events ADD COLUMN IF NOT EXISTS user_chat_id BIGINT",
                "ALTER TABLE join_request_events ADD COLUMN IF NOT EXISTS group_title TEXT",
                "ALTER TABLE join_request_events ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE scheduled_message_deletions ADD COLUMN IF NOT EXISTS verification_user_id BIGINT",
                "ALTER TABLE webhook_updates ADD COLUMN IF NOT EXISTS payload_json TEXT",
                "ALTER TABLE webhook_updates ADD COLUMN IF NOT EXISTS attempt_count INTEGER NOT NULL DEFAULT 1",
                "ALTER TABLE webhook_updates ADD COLUMN IF NOT EXISTS next_retry_at TIMESTAMPTZ",
                "ALTER TABLE webhook_updates ADD COLUMN IF NOT EXISTS last_error TEXT",
            ):
                _ = connection.execute(statement)
            if joins_without_source:
                _ = connection.execute(_RECOVER_REPORTED_JOINS)
            connection.commit()
