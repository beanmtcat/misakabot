import asyncio
import hmac
import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta, timezone
from typing import Annotated, cast

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import Update
from aiogram.types.update import UpdateTypeLookupError
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ValidationError

from .audit_api import create_app
from .bot_commands import register_bot_commands
from .config import Settings
from .gateway import AiogramGateway
from .join_verify import TurnstileVerifier, join_verify_page
from .memory_agent import MemoryExtractionService
from .lottery import LotteryService
from .onboarding import OnboardingService
from .repository import AuditRepository
from .telegram_init_data import InitDataError, verify_init_data
from .mute_recovery import MuteRecovery
from .workers import lottery_worker, mute_recovery_worker, verification_expiry_worker

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


def _is_expired_callback_query_error(error: TelegramBadRequest) -> bool:
    detail = str(error).casefold()
    return "query is too old" in detail or "query id is invalid" in detail

class JoinVerifySubmission(BaseModel):
    session_token: str
    init_data: str
    turnstile_token: str


class JoinVerifySessionCheck(BaseModel):
    session_token: str
    init_data: str

def build_webhook_app(
    settings: Settings,
    bot: Bot,
    dispatcher: Dispatcher,
    repository: AuditRepository,
    onboarding: OnboardingService | None = None,
    turnstile: TurnstileVerifier | None = None,
    memory_extractor: MemoryExtractionService | None = None,
    *,
    lottery: LotteryService | None = None,
    mute_recovery: MuteRecovery | None = None,
    detached_retry_delay_seconds: float = 10.0,
    detached_recovery_interval_seconds: float = 5.0,
    detached_lease_ttl_seconds: float = 120.0,
    detached_shutdown_drain_seconds: float = 10.0,
) -> FastAPI:
    app = create_app(settings, repository)
    verifier = turnstile or TurnstileVerifier(settings.turnstile_secret_key)
    expiry_task: asyncio.Task[None] | None = None
    in_flight_tasks: set[asyncio.Task[None]] = set()
    in_flight_states: dict[int, str] = {}
    lease_renew_interval = max(0.05, min(30.0, detached_lease_ttl_seconds / 3.0))

    async def _renew_lease_loop(update_id: int) -> None:
        while True:
            await asyncio.sleep(lease_renew_interval)
            try:
                repository.renew_webhook_update_lease(
                    update_id, datetime.now(timezone.utc).isoformat()
                )
            except Exception:
                logger.warning("webhook.lease_renew_failed update_id=%s", update_id, exc_info=True)

    async def _run_recovered_update(update_id: int, payload_json: str) -> None:
        in_flight_states[update_id] = "detached"
        lease_task = asyncio.create_task(_renew_lease_loop(update_id))
        try:
            raw_obj = cast(object, json.loads(payload_json))
            update = Update.model_validate(raw_obj, context={"bot": bot})
            try:
                update_type = update.event_type
            except UpdateTypeLookupError:
                update_type = "unknown"
            await dispatcher.feed_update(bot, update)
        except asyncio.CancelledError:
            now_iso = datetime.now(timezone.utc).isoformat()
            _ = repository.mark_webhook_update_retry_pending(
                update_id,
                now=now_iso,
                next_retry_at=now_iso,
                error_name="shutdown_cancelled",
                count_against_limit=False,
            )
            logger.info("webhook.recovered_update_requeued_on_shutdown update_id=%s", update_id)
            raise
        except Exception as error:
            if isinstance(error, TelegramBadRequest) and _is_expired_callback_query_error(error):
                repository.complete_webhook_update(update_id, datetime.now(timezone.utc).isoformat())
                logger.info("webhook.expired_callback_acknowledged update_id=%s", update_id)
                return
            now_dt = datetime.now(timezone.utc)
            next_retry = (now_dt + timedelta(seconds=detached_retry_delay_seconds)).isoformat()
            final_state = repository.mark_webhook_update_retry_pending(
                update_id,
                now=now_dt.isoformat(),
                next_retry_at=next_retry,
                error_name=type(error).__name__,
            )
            logger.warning(
                "webhook.recovered_update_failed update_id=%s state=%s error_type=%s",
                update_id,
                final_state,
                type(error).__name__,
            )
        else:
            repository.complete_webhook_update(update_id, datetime.now(timezone.utc).isoformat())
            logger.info("webhook.recovered_update_processed update_id=%s type=%s", update_id, update_type)
        finally:
            _ = in_flight_states.pop(update_id, None)
            _ = lease_task.cancel()
            with suppress(asyncio.CancelledError):
                await lease_task

    async def _detached_recovery_worker() -> None:
        while True:
            try:
                now_dt = datetime.now(timezone.utc)
                stale_before = (now_dt - timedelta(seconds=detached_lease_ttl_seconds)).isoformat()
                due = repository.claim_recoverable_webhook_updates(
                    now_dt.isoformat(), stale_before, limit=10
                )
                for uid, payload_json in due:
                    if uid in in_flight_states:
                        continue
                    rec_task = asyncio.create_task(_run_recovered_update(uid, payload_json))
                    in_flight_tasks.add(rec_task)
                    rec_task.add_done_callback(in_flight_tasks.discard)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("webhook.detached_recovery_scan_failed")
            await asyncio.sleep(detached_recovery_interval_seconds)

    @asynccontextmanager
    async def webhook_lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        nonlocal expiry_task
        await register_bot_commands(bot, settings.allowed_group_ids)
        _ = await bot.set_webhook(
            settings.telegram_webhook_url,
            secret_token=settings.telegram_webhook_secret,
            allowed_updates=dispatcher.resolve_used_update_types(),
            drop_pending_updates=False,
        )
        recovery_task = asyncio.create_task(_detached_recovery_worker())
        if onboarding is not None:
            # The gateway also drains durable, delayed notice deletions after a restart.
            gateway = onboarding.gateway if isinstance(onboarding.gateway, AiogramGateway) else None
            expiry_task = asyncio.create_task(verification_expiry_worker(
                onboarding,
                gateway,
                allowed_group_ids=settings.allowed_group_ids,
                group_message_retention_hours=settings.group_message_retention_hours,
                memory_extractor=memory_extractor,
                memory_extraction_interval_seconds=settings.memory_extraction_interval_seconds,
            ))
        lottery_task = asyncio.create_task(lottery_worker(lottery)) if lottery is not None else None
        mute_task = asyncio.create_task(mute_recovery_worker(mute_recovery)) if mute_recovery is not None else None
        logger.info("webhook.registered url=%s", settings.telegram_webhook_url)
        try:
            yield
        finally:
            _ = recovery_task.cancel()
            with suppress(asyncio.CancelledError):
                await recovery_task
            if in_flight_tasks:
                _, pending = await asyncio.wait(
                    in_flight_tasks, timeout=detached_shutdown_drain_seconds
                )
                for task in pending:
                    _ = task.cancel()
                for task in pending:
                    with suppress(asyncio.CancelledError, Exception):
                        await task
            for worker_task in (expiry_task, lottery_task, mute_task):
                if worker_task is not None:
                    _ = worker_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await worker_task
            if lottery is not None:
                lottery.close()
            await bot.session.close()

    # create_app also hosts the audit API routes. Supplying the lifespan here keeps
    # both services on the supported FastAPI lifecycle API without duplicating routes.
    app.router.lifespan_context = webhook_lifespan

    async def receive_telegram_update(
        request: Request,
        secret_token: Annotated[str | None, Header(alias="X-Telegram-Bot-Api-Secret-Token")] = None,
    ) -> dict[str, bool]:
        if not hmac.compare_digest(secret_token or "", settings.telegram_webhook_secret):
            logger.warning("webhook.rejected invalid_secret")
            raise HTTPException(status_code=401, detail="invalid webhook secret")
        try:
            raw_payload = cast(object, await request.json())
            update = Update.model_validate(raw_payload, context={"bot": bot})
        except (ValueError, ValidationError) as error:
            logger.warning("webhook.rejected malformed_update error=%s", error)
            raise HTTPException(status_code=400, detail="invalid Telegram update") from error
        try:
            update_type = update.event_type
        except UpdateTypeLookupError:
            update_type = "unknown"
        logger.info("webhook.received update_id=%s type=%s", update.update_id, update_type)
        local_state = in_flight_states.get(update.update_id)
        if local_state == "detached":
            logger.info("webhook.detached_in_progress_ignored update_id=%s", update.update_id)
            return {"ok": True}
        if local_state == "processing":
            logger.warning("webhook.update_busy update_id=%s", update.update_id)
            raise HTTPException(status_code=503, detail="update is already processing")

        now = datetime.now(timezone.utc)
        claim = repository.claim_webhook_update(
            update.update_id,
            now.isoformat(),
            (now - timedelta(seconds=detached_lease_ttl_seconds)).isoformat(),
        )
        if claim == "processed":
            logger.info("webhook.duplicate_ignored update_id=%s", update.update_id)
            return {"ok": True}
        if claim == "accepted":
            logger.info("webhook.detached_in_progress_ignored update_id=%s", update.update_id)
            return {"ok": True}
        if claim == "busy":
            # A concurrent synchronous handler still owns this update. Tell Telegram to retry
            # instead of processing the same update twice in parallel.
            logger.warning("webhook.update_busy update_id=%s", update.update_id)
            raise HTTPException(status_code=503, detail="update is already processing")

        detached = False
        lease_task: asyncio.Task[None] | None = None
        in_flight_states[update.update_id] = "processing"

        async def _process_update() -> None:
            try:
                await dispatcher.feed_update(bot, update)
            except asyncio.CancelledError:
                if detached:
                    now_iso = datetime.now(timezone.utc).isoformat()
                    _ = repository.mark_webhook_update_retry_pending(
                        update.update_id,
                        now=now_iso,
                        next_retry_at=now_iso,
                        error_name="shutdown_cancelled",
                        count_against_limit=False,
                    )
                    logger.info("webhook.detached_update_requeued_on_shutdown update_id=%s", update.update_id)
                raise
            except Exception as error:
                if (
                    update_type == "callback_query"
                    and isinstance(error, TelegramBadRequest)
                    and _is_expired_callback_query_error(error)
                ):
                    repository.complete_webhook_update(
                        update.update_id, datetime.now(timezone.utc).isoformat()
                    )
                    logger.info(
                        "webhook.expired_callback_acknowledged update_id=%s reason=%s",
                        update.update_id,
                        error,
                    )
                    return
                if detached:
                    now_dt = datetime.now(timezone.utc)
                    next_retry = (now_dt + timedelta(seconds=detached_retry_delay_seconds)).isoformat()
                    final_state = repository.mark_webhook_update_retry_pending(
                        update.update_id,
                        now=now_dt.isoformat(),
                        next_retry_at=next_retry,
                        error_name=type(error).__name__,
                    )
                    logger.warning(
                        "webhook.detached_update_retry_scheduled update_id=%s type=%s state=%s error_type=%s",
                        update.update_id,
                        update_type,
                        final_state,
                        type(error).__name__,
                    )
                    return
                repository.release_webhook_update(
                    update.update_id, now=datetime.now(timezone.utc).isoformat()
                )
                logger.exception(
                    "webhook.update_failed update_id=%s type=%s", update.update_id, update_type
                )
                raise HTTPException(status_code=500, detail="update handling failed") from error
            else:
                repository.complete_webhook_update(
                    update.update_id, datetime.now(timezone.utc).isoformat()
                )
                logger.info(
                    "webhook.processed update_id=%s detached=%s", update.update_id, detached
                )
            finally:
                _ = in_flight_states.pop(update.update_id, None)
                if lease_task is not None:
                    _ = lease_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await lease_task

        task = asyncio.create_task(_process_update())
        in_flight_tasks.add(task)
        task.add_done_callback(in_flight_tasks.discard)

        done, _ = await asyncio.wait({task}, timeout=settings.webhook_inline_timeout_seconds)
        if task in done:
            await task
            return {"ok": True}

        # Durably persist payload & mark 'detached_processing' (NOT 'processed') BEFORE returning
        # early 200 ACK so failures or shutdown cancellations are recoverable without Telegram replay.
        detached = True
        payload_text = json.dumps(raw_payload, ensure_ascii=False)
        _ = repository.mark_webhook_update_detached(
            update.update_id, payload_text, datetime.now(timezone.utc).isoformat()
        )
        if not task.done():
            in_flight_states[update.update_id] = "detached"
            lease_task = asyncio.create_task(_renew_lease_loop(update.update_id))
        logger.info(
            "webhook.detached_long_update update_id=%s type=%s inline_timeout=%.2f",
            update.update_id,
            update_type,
            settings.webhook_inline_timeout_seconds,
        )
        return {"ok": True}

    _ = app.post("/telegram/webhook", include_in_schema=False)(receive_telegram_update)

    if onboarding is not None:
        async def show_join_verify_page() -> HTMLResponse:
            if not settings.turnstile_site_key:
                raise HTTPException(status_code=503, detail="Turnstile is not configured")
            return HTMLResponse(join_verify_page(settings.turnstile_site_key))

        _ = app.get("/join-verify/", include_in_schema=False)(show_join_verify_page)

        def require_served_group(session_token: str, user_id: int) -> None:
            """Leave applications alone whose group was taken off the list since the link was sent."""
            if not onboarding.initial_verification_is_served(session_token, user_id, settings.allowed_group_ids):
                logger.warning("join_verify.group_not_served user_id=%s", user_id)
                raise HTTPException(status_code=409, detail=OnboardingService.GROUP_NOT_SERVED_TEXT)

        async def check_join_verify_session(submission: JoinVerifySessionCheck) -> dict[str, bool]:
            try:
                identity = verify_init_data(submission.init_data, settings.telegram_bot_token)
            except InitDataError as error:
                logger.warning("join_verify.session_invalid_init_data reason=%s", error)
                raise HTTPException(status_code=401, detail="Telegram 身份校验失败") from error
            require_served_group(submission.session_token, identity.user_id)
            if not onboarding.has_current_initial_verification(
                submission.session_token, identity.user_id,
            ):
                raise HTTPException(
                    status_code=409,
                    detail=OnboardingService.STALE_INITIAL_VERIFICATION_TEXT,
                )
            return {"ok": True}

        _ = app.post("/join-verify/api/session-status", include_in_schema=False)(check_join_verify_session)

        async def complete_join_verify(submission: JoinVerifySubmission, request: Request) -> dict[str, object]:
            try:
                identity = verify_init_data(submission.init_data, settings.telegram_bot_token)
            except InitDataError as error:
                logger.warning("join_verify.invalid_init_data reason=%s", error)
                raise HTTPException(status_code=401, detail="Telegram 身份校验失败") from error
            require_served_group(submission.session_token, identity.user_id)
            remote_ip = request.client.host if request.client else None
            if not await verifier.verify(submission.turnstile_token, remote_ip):
                outcome = await onboarding.fail_initial_verification(
                    submission.session_token, identity.user_id
                )
                raise HTTPException(status_code=403, detail=outcome.reason)
            outcome = await onboarding.verify_token(submission.session_token, identity.user_id)
            if not outcome.accepted:
                raise HTTPException(status_code=409, detail=outcome.reason)
            logger.info("join_verify.completed user_id=%s", identity.user_id)
            return {"ok": True, "message": outcome.reason}

        _ = app.post("/join-verify/api/complete", include_in_schema=False)(complete_join_verify)

    return app
