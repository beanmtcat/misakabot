from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timezone

from aiogram import Router
from aiogram.types import Message, Update

from ..domain import Action, MessageInput, ModerationOutcome
from ..group_reply import GroupReplyService
from ..lottery import LotteryService, is_lottery_chatter
from ..onboarding import OnboardingService
from ..service import ModerationService
from .commands import is_management_command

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
    if verdict is not None and verdict.reason:
        reason = " ".join(verdict.reason.split())[:180]
        confidence = round(verdict.confidence * 100)
        category = " ".join(verdict.category.split())[:40] or "广告"
        return f"AI 判定「{category}」{confidence}%：{reason}"
    reasons = outcome.signals.reasons
    detail = "；".join(" ".join(str(reason).split()) for reason in reasons if reason)[:180]
    return f"规则初筛：{detail or '需要管理员人工判断'}"


def build_message_router(
    service: ModerationService,
    onboarding: OnboardingService,
    allowed_group_ids: frozenset[int],
    replies: GroupReplyService,
    lottery: LotteryService | None = None,
) -> Router:
    router = Router(name="messages")

    def received(message: Message, update: Update | None, *, edited: bool) -> MessageInput:
        """Before the first request: from now on every result about an older text is outdated."""
        assert message.from_user is not None
        incoming = MessageInput(
            chat_id=message.chat.id,
            message_id=message.message_id,
            user_id=message.from_user.id,
            username=message.from_user.username,
            display_name=message.from_user.full_name,
            text=message.text or message.caption or "",
            media_type=message.content_type if message.content_type != "text" else None,
        )
        return replace(incoming, revision=service.repository.register_message_revision(
            incoming, (_edit_time(message) if edited else None) or _as_utc(message.date), edited=edited,
            update_id=None if update is None else update.update_id,
        ))

    async def moderate_incoming(message: Message, event_update: Update | None = None) -> None:
        if (
            message.from_user is None
            or message.from_user.is_bot
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id not in allowed_group_ids
        ):
            return
        incoming = received(message, event_update, edited=False)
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
            return
        outcome = None
        if not is_group_admin:
            is_first_observed = onboarding.mark_first_observed_message(
                message.chat.id, message.from_user.id, message.date
            )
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
                try:
                    review_message_id = await service.gateway.send_moderation_review(
                        message.chat.id, message.message_id, outcome.event_id, review_reason(outcome)
                    )
                    registered = service.repository.set_moderation_review_message(
                        outcome.event_id,
                        message.chat.id,
                        review_message_id,
                        expected_version=outcome.content_version,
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
        incoming = received(message, event_update, edited=True)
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

        outcome = await service.moderate(incoming, force_llm_review=False)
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
                try:
                    review_message_id = await service.gateway.send_moderation_review(
                        message.chat.id, message.message_id, outcome.event_id, review_reason(outcome)
                    )
                    registered = service.repository.set_moderation_review_message(
                        outcome.event_id,
                        message.chat.id,
                        review_message_id,
                        expected_version=outcome.content_version,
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
                    logger.exception(
                        "moderation.edited_review_card_failed chat_id=%s message_id=%s event_id=%s",
                        message.chat.id,
                        message.message_id,
                        outcome.event_id,
                    )
            return
        if outcome.action in {Action.ALLOW, Action.RELEASE}:
            _capture_group_message(service, message, revision=incoming.revision, is_edit=True)

    _ = router.message.register(moderate_incoming)
    _ = router.edited_message.register(capture_edited_message)

    return router
