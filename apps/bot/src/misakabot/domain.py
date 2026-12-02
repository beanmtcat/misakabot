from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum

EMPTY_IDS: frozenset[int] = frozenset()
MAX_GROUP_CHALLENGE_ATTEMPTS = 3


class Action(StrEnum):
    ALLOW = "allow"
    QUARANTINE = "quarantine"
    PERMANENT_BAN = "permanent_ban"
    NEEDS_REVIEW = "needs_review"
    RELEASE = "release"


class ReviewStatus(StrEnum):
    NOT_REQUIRED = "not_required"
    PENDING = "pending"
    CONFIRMED = "confirmed"
    FALSE_POSITIVE = "false_positive"


class OnboardingState(StrEnum):
    """A member is never trusted merely because time has passed after joining."""

    VERIFICATION_PENDING = "verification_pending"
    SECONDARY_VERIFICATION_PENDING = "secondary_verification_pending"
    VERIFICATION_DEPARTURE_PENDING = "verification_departure_pending"
    VERIFICATION_DEPARTURE_BANNED = "verification_departure_banned"
    PENDING_FIRST_MESSAGE = "pending_first_message"
    OBSERVING = "observing"
    DECLINED = "declined"
    BANNED = "banned"


@dataclass(frozen=True)
class MessageInput:
    chat_id: int
    message_id: int
    user_id: int
    text: str = ""
    username: str | None = None
    display_name: str | None = None
    media_type: str | None = None
    sent_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class JoinRequestInput:
    chat_id: int
    user_id: int
    user_chat_id: int
    group_title: str | None = None
    username: str | None = None
    display_name: str | None = None
    invite_link: str | None = None
    requested_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class DirectJoinInput:
    chat_id: int
    user_id: int
    username: str | None = None
    display_name: str | None = None
    joined_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


@dataclass(frozen=True)
class JoinVerificationOutcome:
    accepted: bool
    state: OnboardingState
    reason: str


@dataclass(frozen=True)
class NormalizedMessage:
    raw_text: str
    normalized_text: str
    urls: tuple[str, ...]
    mentions: tuple[str, ...]
    had_invisible_chars: bool
    sender_name_raw: str = ""
    normalized_sender_name: str = ""


@dataclass(frozen=True)
class SuspicionSignals:
    is_suspicious: bool
    score: int
    reasons: tuple[str, ...]
    # Routing-only signal: it asks the model to interpret a possible commercial
    # relationship, but is never sufficient to delete a message or ban a member.
    requires_semantic_review: bool = False


@dataclass(frozen=True)
class ModerationVerdict:
    is_ad: bool
    category: str
    confidence: float
    evidence: tuple[str, ...]
    reason: str


@dataclass(frozen=True)
class ModerationOutcome:
    action: Action
    verdict: ModerationVerdict | None
    signals: SuspicionSignals
    event_id: int | None = None
    content_version: int | None = None


@dataclass(frozen=True)
class GroupMessageRecord:
    chat_id: int
    message_id: int
    user_id: int
    display_name: str
    username: str | None
    is_bot: bool
    text: str
    reply_to_message_id: int | None
    sent_at: str
    edited_at: str | None = None
    status: str = "active"


@dataclass(frozen=True)
class GroupMemberRecord:
    chat_id: int
    user_id: int
    display_name: str
    username: str | None
    display_name_history: tuple[str, ...]
    public_profile: dict[str, str]
    first_seen_at: str
    last_seen_at: str


@dataclass(frozen=True)
class LongTermMemoryRecord:
    id: int
    chat_id: int
    user_id: int | None
    scope: str
    memory_key: str
    content: str
    source_message_id: int | None
    source_author_id: int | None
    source_excerpt: str
    confirmation_type: str
    status: str
    created_at: str
    updated_at: str
    expires_at: str | None = None
    version: int = 1


GROUP_RULE_CONFIRMATION_TYPES: frozenset[str] = frozenset({
    "admin_confirmed",
    "admin_auto_confirmed",
})


def is_group_rule_memory(record: LongTermMemoryRecord) -> bool:
    """Return True only when a group memory has verified admin provenance (fail closed)."""
    return record.scope == "group" and record.confirmation_type in GROUP_RULE_CONFIRMATION_TYPES


@dataclass(frozen=True)
class UserMemoryOptInRecord:
    chat_id: int
    user_id: int
    auto_extract_enabled: bool
    revoked_at: str | None
    updated_at: str


@dataclass(frozen=True)
class ExtractionCursorRecord:
    chat_id: int
    last_sent_at: str
    last_message_id: int
    updated_at: str


@dataclass(frozen=True)
class GroupMemberAliasRecord:
    id: int
    chat_id: int
    subject_user_id: int
    alias: str
    normalized_alias: str
    origin: str  # "self" | "admin"
    created_by_user_id: int
    source_message_id: int | None
    status: str  # "active" | "revoked" | "superseded"
    created_at: str
    updated_at: str
    version: int = 1


@dataclass(frozen=True)
class SubjectiveNoteRecord:
    id: int
    chat_id: int
    author_user_id: int
    subject_user_id: int | None
    subject_label: str
    content: str
    source_message_id: int | None
    status: str  # "active" | "revoked"
    created_at: str
    updated_at: str


@dataclass(frozen=True)
class MemoryCommandClarificationRecord:
    chat_id: int
    actor_user_id: int
    source_message_id: int
    pending_plan: dict[str, object]
    candidates: tuple[dict[str, object], ...]
    prompt_text: str
    created_at: str
    expires_at: str


@dataclass(frozen=True)
class ReplyRequest:
    """Rich request passed from GroupReplyService to PydanticGroupReplyClient."""

    chat_id: int
    user_id: int
    message_id: int | None
    user_message: str
    sender_display_name: str = ""
    sender_username: str | None = None
    replied_message: str | None = None
    replied_message_id: int | None = None
    replied_author_id: int | None = None
    replied_author_name: str | None = None
    replied_author_is_bot: bool = False
    conversation: tuple[tuple[str, str], ...] = ()
    memories: tuple[str, ...] = ()
    knowledge: tuple[str, ...] = ()
    dmit_allowed: bool = False
    now: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
