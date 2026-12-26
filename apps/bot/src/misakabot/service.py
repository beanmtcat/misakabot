from __future__ import annotations

from dataclasses import replace
import logging

from .domain import Action, MessageInput, ModerationOutcome, ReviewStatus, SuspicionSignals
from .llm import ModerationClient
from .normalizer import normalize_message
from .repository import AuditRepository
from .signals import FORCED_FIRST_OBSERVED_REASON, detect_suspicion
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
                verdict = await self.llm.judge(normalized, signals)
            except Exception as error:
                logger.warning(
                    "moderation.first_observed_llm_failed_open chat_id=%s message_id=%s user_id=%s reason=%s",
                    incoming.chat_id,
                    incoming.message_id,
                    incoming.user_id,
                    error,
                )
                verdict = None
            if verdict is None:
                action, review, signals = self._without_verdict(incoming, signals)
            elif verdict.is_ad:
                action, review = Action.NEEDS_REVIEW, ReviewStatus.PENDING
            else:
                action, review = Action.ALLOW, ReviewStatus.NOT_REQUIRED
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
            stored = self.repository.record_judgement(
                incoming, normalized, signals, None, Action.ALLOW, ReviewStatus.NOT_REQUIRED
            )
            if stored is None:
                return self._superseded(incoming, signals)
            event_id, content_version = stored
            logger.info(
                "moderation.allowed chat_id=%s message_id=%s user_id=%s signal_score=%s",
                incoming.chat_id, incoming.message_id, incoming.user_id, signals.score,
            )
            return ModerationOutcome(Action.ALLOW, None, signals, event_id, content_version=content_version)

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
            verdict = await self.llm.judge(normalized, signals)
        except Exception as error:
            logger.warning(
                "moderation.llm_failed_open chat_id=%s message_id=%s user_id=%s reason=%s",
                incoming.chat_id,
                incoming.message_id,
                incoming.user_id,
                error,
            )
            action, review, signals = self._without_verdict(incoming, signals)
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
            action, review = Action.ALLOW, ReviewStatus.NOT_REQUIRED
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

    def _without_verdict(
        self, incoming: MessageInput, signals: SuspicionSignals
    ) -> tuple[Action, ReviewStatus, SuspicionSignals]:
        """The model has failed. That allows a message, but not an edit of one that waits for a decision."""
        if not self.repository.awaits_review(incoming):
            return Action.ALLOW, ReviewStatus.NOT_REQUIRED, signals
        return Action.NEEDS_REVIEW, ReviewStatus.PENDING, replace(
            signals, reasons=("待复核消息被编辑，自动审核暂不可用", *signals.reasons)
        )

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
