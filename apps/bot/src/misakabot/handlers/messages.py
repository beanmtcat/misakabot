from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timezone
from typing import cast

from aiogram import Router
from aiogram.types import (
    Audio, Chat, Checklist, Contact, Document, InlineKeyboardMarkup, Message, MessageEntity, PhotoSize, Poll,
    RichMessage, Update, Venue,
)

from ..domain import Action, MessageInput, ModerationOutcome
from ..group_reply import GroupReplyService
from ..lottery import LotteryService, is_lottery_chatter
from ..message_pictures import MOST_PICTURES, visible_pictures
from ..onboarding import OnboardingService
from ..service import ModerationService
from ..signals import EDIT_STILL_WAITS_REASON, EDIT_WITHOUT_MODEL_REASON, HIDDEN_LINK_MARK
from .commands import is_management_command, personal_memory_arguments

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


def _is_capturable_group_text(message: Message) -> bool:
    """Capture normal text or media captions only; exclude commands and empty service posts."""
    text = (message.text or message.caption or "").strip()
    if not text or text.startswith("/"):
        return False
    return True


def _as_utc(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc) if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _edit_time(message: Message) -> datetime | None:
    edited: object = message.edit_date
    if isinstance(edited, datetime):
        return _as_utc(edited)
    return datetime.fromtimestamp(edited, tz=timezone.utc) if isinstance(edited, int) else None


def _capture_group_message(
    service: ModerationService,
    message: Message,
    *,
    revision: int | None,
    is_edit: bool = False,
) -> None:
    """Best-effort 24h chat & member identity capture; never blocks moderation or replies."""
    if message.from_user is None or message.from_user.is_bot:
        return
    if not _is_capturable_group_text(message):
        return
    text = (message.text or message.caption or "").strip()
    now_iso = datetime.now(timezone.utc).isoformat()
    sent_dt = _as_utc(message.date)
    edited_iso: str | None = None
    if is_edit:
        edited_at = _edit_time(message)
        edited_iso = now_iso if edited_at is None else edited_at.isoformat()
    try:
        service.repository.upsert_group_member(
            chat_id=message.chat.id,
            user_id=message.from_user.id,
            display_name=message.from_user.full_name,
            username=message.from_user.username,
            observed_at=sent_dt.isoformat(),
        )
        service.repository.upsert_group_message(
            chat_id=message.chat.id,
            message_id=message.message_id,
            user_id=message.from_user.id,
            display_name=message.from_user.full_name,
            username=message.from_user.username,
            is_bot=False,
            text=text,
            reply_to_message_id=message.reply_to_message.message_id if message.reply_to_message else None,
            sent_at=sent_dt.isoformat(),
            now=now_iso,
            edited_at=edited_iso,
            revision=revision,
        )
    except Exception:
        logger.warning(
            "group_context.capture_failed chat_id=%s message_id=%s is_edit=%s",
            message.chat.id,
            message.message_id,
            is_edit,
            exc_info=True,
        )


def review_reason(outcome: ModerationOutcome) -> str:
    """Format a concise operator-facing reason without repeating the source post."""
    verdict = outcome.verdict
    if outcome.signals.reasons[:1] in {(EDIT_STILL_WAITS_REASON,), (EDIT_WITHOUT_MODEL_REASON,)}:
        return outcome.signals.reasons[0]
    if verdict is not None and verdict.reason:
        reason = " ".join(verdict.reason.split())[:180]
        confidence = round(verdict.confidence * 100)
        category = " ".join(verdict.category.split())[:40] or "广告"
        return f"AI 判定「{category}」{confidence}%：{reason}"
    reasons = outcome.signals.reasons
    detail = "；".join(" ".join(str(reason).split()) for reason in reasons if reason)[:180]
    return f"规则初筛：{detail or '需要管理员人工判断'}"


def _hidden_links(message: Message) -> list[str]:
    """Addresses behind words or buttons, which the text itself does not show."""
    text = message.text or message.caption or ""
    entities = getattr(message, "entities", None) or getattr(message, "caption_entities", None)
    markup = getattr(message, "reply_markup", None)
    links = [
        entity.url for entity in cast("list[MessageEntity]", entities or [])
        if entity.type == "text_link" and entity.url and not _shows(entity.extract_from(text), entity.url)
    ]
    for row in markup.inline_keyboard if isinstance(markup, InlineKeyboardMarkup) else []:
        links.extend(button.url for button in row if button.url)
    return list(dict.fromkeys(links))


def _shown_beside_the_text(message: Message) -> list[str]:
    """What else of a message can be read in the group: Telegram keeps it apart from text and caption."""
    parts: list[tuple[str, list[str | None]]] = []
    poll: Poll | None = getattr(message, "poll", None)
    if poll is not None:
        parts.append(("投票", [poll.question, *(option.text for option in poll.options), poll.explanation]))
    contact: Contact | None = getattr(message, "contact", None)
    if contact is not None:
        parts.append(("联系人", [contact.first_name, contact.last_name, contact.phone_number]))
    venue: Venue | None = getattr(message, "venue", None)
    if venue is not None:
        parts.append(("地点", [venue.title, venue.address]))
    document: Document | None = getattr(message, "document", None)
    if document is not None:
        parts.append(("文件", [document.file_name]))
    audio: Audio | None = getattr(message, "audio", None)
    if audio is not None:
        parts.append(("音频", [audio.title, audio.performer, audio.file_name]))
    if getattr(message, "external_reply", None) is not None and message.quote is not None:
        parts.append(("引用其他聊天", [message.quote.text]))
    checklist: Checklist | None = getattr(message, "checklist", None)
    if checklist is not None:
        parts.append(("清单", [checklist.title, *(task.text for task in checklist.tasks)]))
    rich: RichMessage | None = getattr(message, "rich_message", None)
    if rich is not None:
        words: list[str | None] = list(_words(rich.model_dump(mode="json", exclude_none=True)))
        parts.append(("富文本", ["".join(filter(None, words))]))
    return [f"[{kind}] {' / '.join(filter(None, words))}" for kind, words in parts if any(words)]


def _words(content: object) -> Iterator[str]:
    """All that a rich message shows or leads to. Its parts are nested in many ways, so rather too much."""
    if isinstance(content, str):
        yield content
    elif isinstance(content, list):
        for item in cast("list[object]", content):
            yield from _words(item)
    elif isinstance(content, dict):
        for key, item in cast("dict[str, object]", content).items():
            if key == "url":
                yield f" {item} "
            elif key not in _NOT_SHOWN and not key.endswith("_id"):
                yield from _words(item)
        if str(cast("dict[str, object]", content).get("type")) in _BLOCKS:
            yield "\n"


_NOT_SHOWN = frozenset({
    "type", "mime_type", "align", "valign", "language", "name", "anchor_name", "reference_name",
    "date_time_format", "style", "callback_data", "user",
})
_BLOCKS = frozenset({"paragraph", "section_heading", "preformatted", "footer", "list", "block_quotation", "table"})


def _picture_mark(picture: PhotoSize | Document) -> str:
    """Tells pictures apart in the stored text, so that exchanging one is an edit like any other.

    In letters only: digits could look like a price or an account number to the rules.
    """
    digest = hashlib.sha256(picture.file_unique_id.encode()).digest()
    return f"[图片 #{''.join(chr(ord('a') + byte % 16) for byte in digest[:8])}]"


def _shows(words: str, url: str) -> bool:
    def bare(value: str) -> str:
        return value.strip().casefold().removeprefix("https://").removeprefix("http://").rstrip("/")

    return bare(words) == bare(url)


def _received(
    service: ModerationService, message: Message, update: Update | None, *, edited: bool, posted_as: Chat | None = None
) -> MessageInput:
    """Before the first request: from now on every result about an older text is outdated."""
    sender = posted_as or message.from_user
    assert sender is not None
    pictures = visible_pictures(message)
    lines = [
        message.text or message.caption or "",
        *_shown_beside_the_text(message),
        *(f"{HIDDEN_LINK_MARK} {link}" for link in _hidden_links(message)),
        *map(_picture_mark, pictures),
        *([f"[另有 {len(pictures) - MOST_PICTURES} 张图片未经审核]"] if len(pictures) > MOST_PICTURES else []),
    ]
    incoming = MessageInput(
        chat_id=message.chat.id,
        message_id=message.message_id,
        user_id=sender.id,
        username=sender.username,
        display_name=sender.full_name,
        text="\n".join(lines).strip("\n"),
        pictures=tuple(picture.file_id for picture in pictures[:MOST_PICTURES]),
        media_type=message.content_type if message.content_type != "text" else None,
    )
    return replace(incoming, revision=service.repository.register_message_revision(
        incoming, (_edit_time(message) if edited else None) or _as_utc(message.date), edited=edited,
        update_id=None if update is None else update.update_id,
    ))


async def _send_review_card(service: ModerationService, message: Message, outcome: ModerationOutcome) -> None:
    if outcome.event_id is None:
        return
    try:
        review_message_id = await service.gateway.send_moderation_review(
            message.chat.id, message.message_id, outcome.event_id, review_reason(outcome)
        )
        registered = service.repository.set_moderation_review_message(
            outcome.event_id, message.chat.id, review_message_id, expected_version=outcome.content_version,
        )
        if not registered:
            try:
                await service.gateway.delete_message(message.chat.id, review_message_id)
            except Exception:
                logger.info(
                    "moderation.stale_review_card_cleanup_failed chat_id=%s review_message_id=%s",
                    message.chat.id, review_message_id,
                )
    except Exception:
        # The audit event remains pending even if Telegram cannot accept the
        # card, so an administrator can still resolve it from the audit UI.
        logger.exception(
            "moderation.review_card_failed chat_id=%s message_id=%s event_id=%s",
            message.chat.id, message.message_id, outcome.event_id,
        )


def is_channel_post(message: Message) -> bool:
    """Somebody posts as a channel of theirs: not an anonymous administrator, nor the group's own channel."""
    return (
        message.sender_chat is not None
        and message.sender_chat.id != message.chat.id
        and not message.is_automatic_forward
    )


def build_channel_post_router(service: ModerationService, allowed_group_ids: frozenset[int]) -> Router:
    """Review what is posted as a channel. Telegram names a bot as its sender, which all else ignores.

    The channel stands in for the member, with its negative ID. It gets no answers and does not enter the
    group context.
    """
    router = Router(name="channel_posts")

    async def review(message: Message, event_update: Update | None, *, edited: bool) -> None:
        channel = message.sender_chat
        if channel is None or message.chat.type != "supergroup" or message.chat.id not in allowed_group_ids:
            return
        incoming = _received(service, message, event_update, edited=edited, posted_as=channel)
        first = service.repository.edits_first_observed_message(incoming) if edited else (
            service.repository.mark_first_observed_message(
                message.chat.id, channel.id, message.date.isoformat(), message.message_id
            )
        )
        outcome = await service.moderate(incoming, force_llm_review=first)
        if not outcome.superseded and outcome.action is Action.NEEDS_REVIEW:
            await _send_review_card(service, message, outcome)

    async def posted(message: Message, event_update: Update | None = None) -> None:
        await review(message, event_update, edited=False)

    async def changed(message: Message, event_update: Update | None = None) -> None:
        await review(message, event_update, edited=True)

    _ = router.message.register(posted, is_channel_post)
    _ = router.edited_message.register(changed, is_channel_post)
    return router


def build_message_router(
    service: ModerationService,
    onboarding: OnboardingService,
    allowed_group_ids: frozenset[int],
    replies: GroupReplyService,
    lottery: LotteryService | None = None,
) -> Router:
    router = Router(name="messages")

    async def moderate_incoming(message: Message, event_update: Update | None = None) -> None:
        if (
            message.from_user is None
            or message.from_user.is_bot
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id not in allowed_group_ids
        ):
            return
        incoming = _received(service, message, event_update, edited=False)
        # Before the first request as well: an edit that overtakes this has to know it.
        is_first_observed = onboarding.mark_first_observed_message(
            message.chat.id, message.from_user.id, message.date, message.message_id
        )
        is_group_admin = False
        try:
            is_group_admin = await service.gateway.is_group_administrator(
                message.chat.id, message.from_user.id
            )
            if is_group_admin:
                event_id = service.record_administrator_message(incoming)
                if event_id is None:
                    return
                logger.info(
                    "message.administrator_recorded chat_id=%s message_id=%s user_id=%s event_id=%s",
                    message.chat.id,
                    message.message_id,
                    message.from_user.id,
                    event_id,
                )
        except Exception as error:
            # Failing open is deliberate: an unknown administrator must never be
            # auto-moderated just because Telegram's membership lookup failed.
            logger.warning(
                "message.group_admin_lookup_deferred chat_id=%s user_id=%s reason=%s",
                message.chat.id,
                message.from_user.id,
                error,
            )
            service.repository.forget_first_observed_message(
                message.chat.id, message.from_user.id, message.message_id
            )
            return
        outcome = None
        if not is_group_admin:
            logger.info(
                "message.received chat_id=%s message_id=%s user_id=%s first_observed=%s media_type=%s text_length=%s",
                message.chat.id,
                message.message_id,
                message.from_user.id,
                is_first_observed,
                message.content_type,
                len(message.text or message.caption or ""),
            )
            outcome = await service.moderate(
                incoming,
                force_llm_review=is_first_observed,
            )
            if outcome.superseded:
                return
            logger.info(
                "message.moderated chat_id=%s message_id=%s action=%s event_id=%s",
                message.chat.id,
                message.message_id,
                outcome.action,
                outcome.event_id,
            )
            if outcome.action is Action.NEEDS_REVIEW and outcome.event_id is not None:
                await _send_review_card(service, message, outcome)

        if outcome is None or outcome.action in {Action.ALLOW, Action.RELEASE}:
            if not is_group_admin and (
                is_management_command(message, replies.bot_username)
                or replies.addressed_memory_action(message) is not None
            ):
                # Admin-only commands from members get no reply; removing them keeps
                # menu taps and probing from cluttering the group.
                try:
                    await service.gateway.delete_message(message.chat.id, message.message_id)
                except Exception as error:
                    logger.info(
                        "message.non_admin_command_delete_failed chat_id=%s message_id=%s reason=%s",
                        message.chat.id,
                        message.message_id,
                        error,
                    )
                return
            memory_arguments = personal_memory_arguments(message, replies.bot_username)
            if memory_arguments is not None:
                await replies.handle_personal_memory_command(message, memory_arguments)
                return
            if (
                lottery is not None
                and not is_group_admin
                and message.reply_to_message is None
                and is_lottery_chatter(message.text or "")
                and lottery.is_accepting(message.chat.id)
            ):
                # Entering is button-only; "参加" posts are just noise while a lottery runs.
                try:
                    await service.gateway.delete_message(message.chat.id, message.message_id)
                except Exception as error:
                    logger.info(
                        "lottery.chatter_delete_failed chat_id=%s message_id=%s reason=%s",
                        message.chat.id, message.message_id, error,
                    )
                return
            _capture_group_message(service, message, revision=incoming.revision, is_edit=False)
            if outcome is not None and outcome.verdict is None and (
                outcome.signals.is_suspicious or outcome.signals.requires_semantic_review
            ):
                # Do not spend a conversational LLM call when moderation failed open.
                return
            await replies.handle(message)

    async def capture_edited_message(message: Message, event_update: Update | None = None) -> None:
        if (
            message.from_user is None
            or message.from_user.is_bot
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id not in allowed_group_ids
        ):
            return
        incoming = _received(service, message, event_update, edited=True)
        try:
            is_group_admin = await service.gateway.is_group_administrator(
                message.chat.id, message.from_user.id
            )
            if is_group_admin:
                _ = service.record_administrator_message(incoming)
                _capture_group_message(service, message, revision=incoming.revision, is_edit=True)
                return
        except Exception as error:
            logger.warning(
                "edited_message.group_admin_lookup_deferred chat_id=%s user_id=%s reason=%s",
                message.chat.id,
                message.from_user.id,
                error,
            )
            return

        outcome = await service.moderate(
            incoming, force_llm_review=service.repository.edits_first_observed_message(incoming)
        )
        if outcome.superseded:
            return
        if outcome.action is Action.NEEDS_REVIEW:
            try:
                _ = service.repository.invalidate_group_message(
                    message.chat.id,
                    message.message_id,
                    "invalidated",
                    datetime.now(timezone.utc).isoformat(),
                    revision=incoming.revision,
                )
            except Exception:
                logger.warning(
                    "edited_message.invalidate_failed chat_id=%s message_id=%s",
                    message.chat.id,
                    message.message_id,
                    exc_info=True,
                )
            if outcome.event_id is not None:
                await _send_review_card(service, message, outcome)
            return
        if outcome.action in {Action.ALLOW, Action.RELEASE}:
            _capture_group_message(service, message, revision=incoming.revision, is_edit=True)

    _ = router.message.register(moderate_incoming)
    _ = router.edited_message.register(capture_edited_message)

    return router
