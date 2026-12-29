from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from time import monotonic
from typing import TYPE_CHECKING

from .domain import EMPTY_IDS
from .gateway import AiogramGateway
from .onboarding import OnboardingService

if TYPE_CHECKING:
    from .lottery import LotteryService
    from .memory_agent import MemoryExtractionService
    from .mute_recovery import MuteRecovery

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

_BACKGROUND_RETRY_DELAYS_SECONDS = (0.5, 1.5)


def _format_error_reason(error: Exception) -> str:
    detail = str(error).strip()
    if detail:
        return f"{type(error).__name__}: {detail}"
    return type(error).__name__


async def _run_background_operation(
    name: str,
    operation: Callable[[], Awaitable[object]],
    retry_delays: tuple[float, ...] = _BACKGROUND_RETRY_DELAYS_SECONDS,
) -> bool:
    """Run an idempotent worker operation with bounded transient retries."""
    for attempt in range(len(retry_delays) + 1):
        try:
            _ = await operation()
            return True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            reason = _format_error_reason(error)
            if attempt >= len(retry_delays):
                logger.warning(
                    "verification_expiry_worker.%s_deferred attempts=%s reason=%s",
                    name,
                    attempt + 1,
                    reason,
                )
                return False
            delay = retry_delays[attempt]
            logger.warning(
                "verification_expiry_worker.%s_retry attempt=%s delay=%.2f reason=%s",
                name,
                attempt + 1,
                delay,
                reason,
            )
            await asyncio.sleep(delay)
    return False


async def lottery_worker(lottery: LotteryService, interval_seconds: float = 30.0) -> None:
    """Run lottery steps on their own schedule, immediately when a lottery fills up."""
    while True:
        try:
            _ = await lottery.run_due()
        except Exception:
            logger.exception("lottery_worker.iteration_failed")
        await lottery.wait_for_work(interval_seconds)


async def mute_recovery_worker(recovery: MuteRecovery, interval_seconds: float = 30.0) -> None:
    """Settle mutes with an unknown outcome and deliver notices that never arrived."""
    while True:
        try:
            await recovery.run_once()
        except Exception:
            logger.exception("mute_recovery_worker.iteration_failed")
        await asyncio.sleep(interval_seconds)


async def verification_expiry_worker(
    onboarding: OnboardingService,
    gateway: AiogramGateway | None = None,
    interval_seconds: int = 30,
    allowed_group_ids: frozenset[int] = EMPTY_IDS,
    *,
    group_message_retention_hours: int = 24,
    memory_extractor: MemoryExtractionService | None = None,
    memory_extraction_interval_seconds: int = 300,
) -> None:
    """Keep join-request deadlines, 24h message retention, and memory extraction running."""
    last_extraction_at = 0.0
    try:
        while True:
            async def expire() -> int:
                # Always scoped, also when no group is served: then nobody may be removed anywhere.
                return await onboarding.expire_pending_verifications(allowed_group_ids=allowed_group_ids)

            if allowed_group_ids:
                async def retry_undelivered() -> int:
                    return await onboarding.resume_undelivered_group_challenges(allowed_group_ids)

                async def finish_decisions() -> int:
                    return await onboarding.resume_unfinished_group_decisions(allowed_group_ids)

                _ = await _run_background_operation("challenge_delivery", retry_undelivered)
                _ = await _run_background_operation("challenge_decisions", finish_decisions)
            _ = await _run_background_operation("expiry_iteration", expire)
            if gateway is not None:
                # Deletion queue and webhook retention are independent of an
                # onboarding failure and must still receive their next retry.
                _ = await _run_background_operation(
                    "housekeeping", gateway.process_scheduled_message_deletions
                )

            async def prune_group_chat() -> int:
                cutoff = (
                    datetime.now(timezone.utc) - timedelta(hours=group_message_retention_hours)
                ).isoformat()
                return onboarding.repository.prune_expired_group_messages(cutoff, batch_limit=500)

            async def prune_revisions() -> int:
                # Long after the last attempt to handle an update about the message.
                cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
                return onboarding.repository.prune_message_revisions(cutoff)

            _ = await _run_background_operation("group_message_pruning", prune_group_chat)
            _ = await _run_background_operation("message_revision_pruning", prune_revisions)
            if (
                memory_extractor is not None
                and allowed_group_ids
                and (monotonic() - last_extraction_at) >= memory_extraction_interval_seconds
            ):
                last_extraction_at = monotonic()
                for chat_id in allowed_group_ids:
                    async def run_extract(cid: int = chat_id) -> int:
                        return await memory_extractor.extract_for_chat(cid)

                    _ = await _run_background_operation("memory_extraction", run_extract)
            await asyncio.sleep(interval_seconds)
    except asyncio.CancelledError:
        raise
