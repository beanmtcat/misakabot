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
    from .memory_agent import MemoryExtractionService

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

_BACKGROUND_RETRY_DELAYS_SECONDS = (0.5, 1.5)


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
            if attempt >= len(retry_delays):
                logger.warning(
                    "verification_expiry_worker.%s_deferred attempts=%s reason=%s",
                    name,
                    attempt + 1,
                    error,
                )
                return False
            delay = retry_delays[attempt]
            logger.warning(
                "verification_expiry_worker.%s_retry attempt=%s delay=%.2f reason=%s",
                name,
                attempt + 1,
                delay,
                error,
            )
            await asyncio.sleep(delay)
    return False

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
            if allowed_group_ids:
                async def retry_undelivered() -> int:
                    return await onboarding.resume_undelivered_group_challenges(allowed_group_ids)

                _ = await _run_background_operation("challenge_delivery", retry_undelivered)
            _ = await _run_background_operation(
                "expiry_iteration", onboarding.expire_pending_verifications
            )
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

            _ = await _run_background_operation("group_message_pruning", prune_group_chat)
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
