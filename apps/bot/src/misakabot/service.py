from __future__ import annotations

import asyncio
from dataclasses import replace
import logging

from .domain import Action, MessageInput, ModerationOutcome, ModerationVerdict, NormalizedMessage, Picture, ReviewStatus, SuspicionSignals
from .llm import ModerationClient
from .normalizer import normalize_message
from .repository import AuditRepository
from .signals import (
    EDIT_STILL_WAITS_REASON,
    EDIT_WITHOUT_MODEL_REASON,
    FORCED_FIRST_OBSERVED_REASON,
    PICTURE_REASON,
    PICTURE_UNREAD_REASON,
    detect_suspicion,
)
from .telegram_gateway import TelegramGateway

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


class ModerationService:
    def __init__(
        self,
        repository: AuditRepository,
        gateway: TelegramGateway,
        llm: ModerationClient,
        review_threshold: float = 0.60,
    ) -> None:
        self.repository: AuditRepository = repository
        self.gateway: TelegramGateway = gateway
        self.llm: ModerationClient = llm
        self.review_threshold: float = review_threshold

    async def moderate(
        self,
        incoming: MessageInput,
        *,
        force_llm_review: bool = False,
    ) -> ModerationOutcome:
        sender_identity = " ".join(
            part for part in (incoming.display_name, incoming.username) if part
        )
        normalized = normalize_message(incoming.text, sender_name=sender_identity)
        signals = detect_suspicion(normalized, incoming.media_type)
        if not self.repository.is_latest_revision(incoming):
            return self._superseded(incoming, signals)
        if incoming.pictures:
            pictures = await self._pictures(incoming)
            normalized = replace(normalized, pictures=pictures)
            signals = replace(
                signals,
                requires_semantic_review=signals.requires_semantic_review or bool(pictures),
                reasons=(
                    *signals.reasons,
                    *((PICTURE_REASON,) if pictures else ()),
                    *((PICTURE_UNREAD_REASON,) if len(pictures) < len(incoming.pictures) else ()),
                ),
            )
        has_concrete_suspicion = signals.is_suspicious
        if force_llm_review and not signals.is_suspicious:
            signals = replace(
                signals,
                is_suspicious=True,
                score=max(signals.score, 1),
                reasons=(*signals.reasons, FORCED_FIRST_OBSERVED_REASON),
            )
        if force_llm_review and not has_concrete_suspicion:
            # First-observed messages (notably those from members who predate this Bot) are
            # audited by Kimi without the destructive quarantine path. A model-only verdict is
            # not enough evidence to delete a normal conversation or temporarily mute a member.
            try:
                verdict, signals = await self._judge(incoming, normalized, signals)
            except Exception as error:
                logger.warning(
                    "moderation.first_observed_llm_failed_open chat_id=%s message_id=%s user_id=%s reason=%s",
                    incoming.chat_id,
                    incoming.message_id,
                    incoming.user_id,
                    error,
                )
                verdict = None
            if verdict is not None and verdict.is_ad:
                action, review = Action.NEEDS_REVIEW, ReviewStatus.PENDING
            else:
                action, review, signals = self._not_flagged(incoming, signals, model_failed=verdict is None)
            stored = self.repository.record_judgement(incoming, normalized, signals, verdict, action, review)
            if stored is None:
                return self._superseded(incoming, signals)
            event_id, content_version = stored
            logger.info(
                "moderation.first_observed_audited chat_id=%s message_id=%s user_id=%s action=%s event_id=%s",
                incoming.chat_id,
                incoming.message_id,
                incoming.user_id,
                action,
                event_id,
            )
            return ModerationOutcome(action, verdict, signals, event_id, content_version=content_version)
        if not signals.is_suspicious and not signals.requires_semantic_review:
            action, review, signals = self._not_flagged(incoming, signals)
            stored = self.repository.record_judgement(incoming, normalized, signals, None, action, review)
            if stored is None:
                return self._superseded(incoming, signals)
            event_id, content_version = stored
            logger.info(
                "moderation.%s chat_id=%s message_id=%s user_id=%s signal_score=%s",
                "allowed" if action is Action.ALLOW else "edit_still_waits",
                incoming.chat_id, incoming.message_id, incoming.user_id, signals.score,
            )
            return ModerationOutcome(action, None, signals, event_id, content_version=content_version)

        # Rules are intentionally only a routing signal. Do not delete or mute before Kimi has
        # confirmed the content: Telegram cannot restore a false-positive message afterwards.
        logger.info(
            "moderation.llm_review_started chat_id=%s message_id=%s user_id=%s signal_score=%s reasons=%s",
            incoming.chat_id,
            incoming.message_id,
            incoming.user_id,
            signals.score,
            ",".join(signals.reasons),
        )
        try:
            verdict, signals = await self._judge(incoming, normalized, signals)
        except Exception as error:
            logger.warning(
                "moderation.llm_failed_open chat_id=%s message_id=%s user_id=%s reason=%s",
                incoming.chat_id,
                incoming.message_id,
                incoming.user_id,
                error,
            )
            action, review, signals = self._not_flagged(incoming, signals, model_failed=True)
            stored = self.repository.record_judgement(incoming, normalized, signals, None, action, review)
            if stored is None:
                return self._superseded(incoming, signals)
            return ModerationOutcome(action, None, signals, stored[0], content_version=stored[1])

        # Kimi only classifies the message. It never deletes or bans a member:
        # every advertising verdict that meets the review threshold is sent to
        # the in-group administrator approval card.
        if verdict.is_ad and verdict.confidence >= self.review_threshold:
            action, review = Action.NEEDS_REVIEW, ReviewStatus.PENDING
        else:
            action, review, signals = self._not_flagged(incoming, signals)
        stored = self.repository.record_judgement(incoming, normalized, signals, verdict, action, review)
        if stored is None:
            return self._superseded(incoming, signals)
        event_id, content_version = stored
        logger.info(
            "moderation.resolved chat_id=%s message_id=%s user_id=%s action=%s confidence=%.2f category=%s event_id=%s",
            incoming.chat_id, incoming.message_id, incoming.user_id, action,
            verdict.confidence, verdict.category, event_id,
        )
        return ModerationOutcome(action, verdict, signals, event_id, content_version=content_version)

    def _not_flagged(
        self, incoming: MessageInput, signals: SuspicionSignals, *, model_failed: bool = False
    ) -> tuple[Action, ReviewStatus, SuspicionSignals]:
        """Allows a message, but never an edit of one that waits for a decision: an advertisement has
        been seen by then, and changing it must not be a way out."""
        if not self.repository.awaits_review(incoming):
            return Action.ALLOW, ReviewStatus.NOT_REQUIRED, signals
        reason = EDIT_WITHOUT_MODEL_REASON if model_failed else EDIT_STILL_WAITS_REASON
        return Action.NEEDS_REVIEW, ReviewStatus.PENDING, replace(signals, reasons=(reason, *signals.reasons))

    async def _judge(
        self, incoming: MessageInput, normalized: NormalizedMessage, signals: SuspicionSignals
    ) -> tuple[ModerationVerdict, SuspicionSignals]:
        """With its pictures, or without them if the model refuses: a broken one must not keep the text from review."""
        try:
            return await self.llm.judge(normalized, signals), signals
        except Exception as error:
            if not normalized.pictures or isinstance(error, TimeoutError):
                raise
            logger.warning(
                "moderation.pictures_refused chat_id=%s message_id=%s reason=%s",
                incoming.chat_id, incoming.message_id, type(error).__name__,
            )
        signals = replace(signals, reasons=tuple(
            PICTURE_UNREAD_REASON if reason == PICTURE_REASON else reason for reason in signals.reasons
        ))
        return await self.llm.judge(replace(normalized, pictures=()), signals), signals

    async def _pictures(self, incoming: MessageInput) -> tuple[Picture, ...]:
        async def load(file_id: str) -> Picture | None:
            try:
                return await self.gateway.download_picture(file_id)
            except Exception as error:
                logger.warning(
                    "moderation.picture_unavailable chat_id=%s message_id=%s reason=%s",
                    incoming.chat_id, incoming.message_id, type(error).__name__,
                )
                return None

        loaded = await asyncio.gather(*(load(file_id) for file_id in incoming.pictures))
        return tuple(picture for picture in loaded if picture is not None)

    @staticmethod
    def _superseded(incoming: MessageInput, signals: SuspicionSignals) -> ModerationOutcome:
        logger.info(
            "moderation.superseded_by_edit chat_id=%s message_id=%s revision=%s",
            incoming.chat_id, incoming.message_id, incoming.revision,
        )
        return ModerationOutcome(Action.ALLOW, None, signals, superseded=True)

    def record_administrator_message(self, incoming: MessageInput) -> int | None:
        """Keep an audit trail for group administrators without moderating them. None if edited since."""
        sender_identity = " ".join(
            part for part in (incoming.display_name, incoming.username) if part
        )
        normalized = normalize_message(incoming.text, sender_name=sender_identity)
        signals = detect_suspicion(normalized, incoming.media_type)
        signals = replace(
            signals,
            reasons=(*signals.reasons, "群管理员发言：仅记录，跳过审核"),
        )
        stored = self.repository.record_judgement(
            incoming, normalized, signals, None, Action.ALLOW, ReviewStatus.NOT_REQUIRED,
        )
        return None if stored is None else stored[0]
