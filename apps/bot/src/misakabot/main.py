from __future__ import annotations

import asyncio
import logging
from contextlib import suppress
from typing import Protocol
from urllib.request import getproxies_environment

import uvicorn
from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession

from .ai_models import build_chat_model_bundle, build_moderation_model_bundle
from .audit_api import create_app
from .bot_commands import register_bot_commands
from .config import Settings
from .context_builder import ContextBuilder
from .gateway import AiogramGateway
from .handlers import build_dispatcher
from .llm import (
    GeminiGroupReplyClient,
    GeminiModerationClient,
    GroupReplyClient,
    KimiCodingGroupReplyClient,
    KimiCodingModerationClient,
    ModerationClient,
    OpenAICompatibleModerationClient,
    RuleBasedModerationClient,
)
from .join_guard import JoinGuardPolicy
from .lottery import LotteryService
from .memory_agent import MemoryExtractionService
from .onboarding import OnboardingService
from .pydantic_chat import PydanticGroupReplyClient
from .pydantic_moderation import PydanticModerationClient
from .repository import AuditRepository, PostgresAuditRepository
from .service import ModerationService
from .webhook import build_webhook_app
from .mute_ledger import MuteLedger
from .mute_recovery import MuteRecovery
from .workers import lottery_worker, mute_recovery_worker, verification_expiry_worker


class _PollingDispatcher(Protocol):
    """The polling API we use, independent of aiogram's untyped UNSET default."""

    async def start_polling(self, *bots: Bot) -> None: ...


async def _start_polling(dispatcher: _PollingDispatcher, bot: Bot) -> None:
    await dispatcher.start_polling(bot)


logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

def build_runtime_repository(settings: Settings) -> PostgresAuditRepository:
    """Production services use PostgreSQL; SQLite is retained only for backup/migration tooling."""
    if not settings.database_url:
        raise RuntimeError("DATABASE_URL is required; runtime SQLite has been retired")
    return PostgresAuditRepository(settings.database_url)

def configure_logging(log_level: str) -> None:
    level = getattr(logging, log_level, logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        force=True,
    )
    logging.getLogger("aiogram").setLevel(level)

def build_moderation_client(settings: Settings) -> ModerationClient:
    if settings.llm_mode == "rule_based":
        return RuleBasedModerationClient()
    if settings.moderation_backend == "pydantic_ai":
        bundle = build_moderation_model_bundle(settings)
        return PydanticModerationClient(bundle, total_budget_seconds=45.0)
    if settings.llm_mode == "openai_compatible":
        if not (settings.llm_api_base_url and settings.llm_api_key and settings.llm_model):
            raise RuntimeError("LLM_API_BASE_URL, LLM_API_KEY and LLM_MODEL are required")
        return OpenAICompatibleModerationClient(
            settings.llm_api_base_url, settings.llm_api_key, settings.llm_model
        )
    if settings.llm_mode == "kimi_coding":
        if not (settings.kimi_api_key and settings.kimi_model):
            raise RuntimeError("KIMI_API_KEY and KIMI_MODEL are required for LLM_MODE=kimi_coding")
        return KimiCodingModerationClient(
            api_key=settings.kimi_api_key,
            model=settings.kimi_model,
            base_url=settings.kimi_api_base_url,
            reasoning_effort=settings.kimi_reasoning_effort or None,
        )
    if settings.llm_mode == "gemini":
        if not (settings.gemini_api_base_url and settings.gemini_api_key and settings.gemini_model):
            raise RuntimeError("GEMINI_API_BASE_URL, GEMINI_API_KEY and GEMINI_MODEL are required for LLM_MODE=gemini")
        return GeminiModerationClient(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            base_url=settings.gemini_api_base_url,
            reasoning_effort=settings.gemini_reasoning_effort or None,
        )
    raise RuntimeError(f"Unsupported LLM_MODE: {settings.llm_mode}")


def build_group_reply_client(
    settings: Settings,
    repository: AuditRepository | None = None,
) -> GroupReplyClient | None:
    """Build the optional conversational client without enabling general chat listening."""
    if not settings.bot_reply_enabled:
        return None
    if settings.chat_backend == "pydantic_ai":
        if repository is None:
            raise RuntimeError("AuditRepository is required when CHAT_BACKEND=pydantic_ai")
        bundle = build_chat_model_bundle(settings)
        context_builder = ContextBuilder(
            repository,
            retention_hours=settings.group_message_retention_hours,
            priority_minutes=settings.group_context_priority_minutes,
            max_messages=settings.group_context_max_messages,
            max_chars=settings.group_context_max_chars,
            max_chain_depth=settings.group_reply_chain_max_depth,
            timezone_name=settings.group_timezone,
            group_context_enabled=settings.group_context_enabled,
        )
        return PydanticGroupReplyClient(
            bundle,
            repository,
            context_builder,
            total_budget_seconds=settings.chat_total_budget_seconds,
            request_limit=settings.chat_request_limit,
            tool_calls_limit=settings.chat_tool_calls_limit,
            retention_hours=settings.group_message_retention_hours,
            timezone_name=settings.group_timezone,
            max_chain_depth=settings.group_reply_chain_max_depth,
            group_context_enabled=settings.group_context_enabled,
            web_search_enabled=settings.web_search_enabled,
            web_search_timeout_seconds=settings.web_search_timeout_seconds,
            owner_user_id=settings.bot_owner_user_id,
            owner_display_name=settings.bot_owner_display_name,
        )
    if settings.llm_mode == "gemini":
        if not (settings.gemini_api_base_url and settings.gemini_api_key and settings.gemini_model):
            # The moderation builder reports the startup configuration error.
            return None
        return GeminiGroupReplyClient(
            api_key=settings.gemini_api_key,
            model=settings.gemini_model,
            base_url=settings.gemini_api_base_url,
            reasoning_effort=settings.gemini_reasoning_effort or None,
        )
    if settings.llm_mode != "kimi_coding":
        logger.info("group_reply.disabled reason=llm_mode mode=%s", settings.llm_mode)
        return None
    if not (settings.kimi_api_key and settings.kimi_model):
        # build_moderation_client provides the startup error for this invalid Kimi setup.
        return None
    return KimiCodingGroupReplyClient(
        api_key=settings.kimi_api_key,
        model=settings.kimi_model,
        base_url=settings.kimi_api_base_url,
        reasoning_effort=settings.kimi_reasoning_effort or None,
    )

TELEGRAM_API_HOST = "api.telegram.org"


def _no_proxy_matches(host: str, no_proxy: str) -> bool:
    """curl-style NO_PROXY: "*", an exact host, or a domain suffix (with or without a dot)."""
    for entry in no_proxy.split(","):
        candidate = entry.strip().lower()
        if candidate == "*":
            return True
        domain, separator, port = candidate.partition(":")
        if separator and port and (not port.isdigit() or int(port) != 443):
            continue
        domain = domain.lstrip(".")
        if domain and (host == domain or host.endswith(f".{domain}")):
            return True
    return False


def telegram_proxy_url() -> str | None:
    """Return HTTPS_PROXY for the Telegram API, honouring NO_PROXY.

    httpx clients (LLM, Turnstile) read these variables themselves; aiogram's
    aiohttp session does not, so the Bot gets the same proxy explicitly.
    """
    proxies = getproxies_environment()
    proxy = (proxies.get("https") or "").strip()
    if not proxy or _no_proxy_matches(TELEGRAM_API_HOST, proxies.get("no", "")):
        return None
    return proxy


def build_bot(token: str) -> Bot:
    proxy = telegram_proxy_url()
    if proxy is None:
        return Bot(token)
    return Bot(token, session=AiohttpSession(proxy=proxy))


async def run_bot(settings: Settings) -> None:
    configure_logging(settings.log_level)
    repository = build_runtime_repository(settings)
    repository.initialize()
    bot = build_bot(settings.telegram_bot_token)
    moderation_client: ModerationClient | None = None
    group_reply_client: GroupReplyClient | None = None
    memory_extractor: MemoryExtractionService | None = None
    lottery: LotteryService | None = None
    try:
        bot_identity = await bot.get_me()
        gateway = AiogramGateway(
            bot,
            repository,
            show_secondary_verification_username=settings.secondary_verification_show_username,
        )
        moderation_client = build_moderation_client(settings)
        service = ModerationService(
            repository=repository,
            gateway=gateway,
            llm=moderation_client,
            review_threshold=settings.review_threshold,
        )
        onboarding = OnboardingService(
            repository,
            gateway,
            settings.verification_ttl_minutes,
            settings.join_verify_url,
            settings.secondary_verification_ttl_minutes,
            {
                chat_id: settings.dmit_news_channel_url
                for chat_id in settings.dmit_channel_group_ids
                if settings.dmit_news_channel_url
            },
            JoinGuardPolicy(
                burst_per_minute=settings.join_guard_burst_per_minute,
                burst_per_five_minutes=settings.join_guard_burst_per_five_minutes,
                lockdown_per_five_minutes=settings.join_guard_lockdown_per_five_minutes,
                quiet_minutes=settings.join_guard_quiet_minutes,
                repeat_cooldown_hours=settings.join_guard_repeat_cooldown_hours,
            ),
            settings.admin_user_ids,
            secondary_verification_ban_hours=settings.secondary_verification_ban_hours,
        )
        _ = await onboarding.resume_pending_direct_join_challenges(settings.allowed_group_ids)
        _ = await onboarding.resume_undelivered_group_challenges(settings.allowed_group_ids)
        _ = await onboarding.resume_unfinished_group_decisions(settings.allowed_group_ids)
        group_reply_client = build_group_reply_client(settings, repository=repository)
        if settings.memory_extraction_enabled and isinstance(group_reply_client, PydanticGroupReplyClient):
            memory_extractor = MemoryExtractionService(
                group_reply_client.bundle,
                repository,
                retention_hours=settings.group_message_retention_hours,
                timezone_name=settings.group_timezone,
                auto_confirm_group_memories=settings.group_memory_auto_confirm,
                is_authorized_admin=gateway.is_group_administrator,
            )
        lottery = LotteryService(
            bot, repository, gateway,
            timezone_name=settings.group_timezone, bot_username=bot_identity.username,
            allowed_group_ids=settings.allowed_group_ids,
        )
        mute_recovery = MuteRecovery(
            bot, MuteLedger(repository, active_mute_until=gateway.active_mute_until), settings.allowed_group_ids
        )
        dispatcher = build_dispatcher(
            bot,
            service,
            onboarding,
            settings.allowed_group_ids,
            settings.admin_user_ids,
            settings.audit_web_app_url,
            settings.dmit_knowledge_group_ids,
            group_reply_client=group_reply_client,
            bot_user_id=bot_identity.id,
            bot_username=bot_identity.username,
            timezone_name=settings.group_timezone,
            checkin_enabled=settings.checkin_enabled,
            checkin_delete_after_seconds=settings.checkin_delete_after_seconds,
            owner_user_id=settings.bot_owner_user_id,
            lottery=lottery,
        )
        logger.info(
            "bot.starting allowed_group_count=%s llm_mode=%s chat_backend=%s moderation_backend=%s transport=%s group_reply_enabled=%s",
            len(settings.allowed_group_ids),
            settings.llm_mode,
            settings.chat_backend,
            settings.moderation_backend,
            settings.telegram_transport,
            group_reply_client is not None,
        )
        if settings.telegram_transport == "webhook":
            server = uvicorn.Server(
                uvicorn.Config(
                    build_webhook_app(
                        settings,
                        bot,
                        dispatcher,
                        repository,
                        onboarding,
                        memory_extractor=memory_extractor,
                        lottery=lottery,
                        mute_recovery=mute_recovery,
                    ),
                    host=settings.bot_api_host,
                    port=settings.bot_api_port,
                    access_log=True,
                )
            )
            await server.serve()
            return
        await register_bot_commands(bot, settings.allowed_group_ids)
        expiry_task = asyncio.create_task(verification_expiry_worker(
            onboarding,
            gateway,
            allowed_group_ids=settings.allowed_group_ids,
            group_message_retention_hours=settings.group_message_retention_hours,
            memory_extractor=memory_extractor,
            memory_extraction_interval_seconds=settings.memory_extraction_interval_seconds,
        ))
        lottery_task = asyncio.create_task(lottery_worker(lottery))
        mute_task = asyncio.create_task(mute_recovery_worker(mute_recovery))
        try:
            await _start_polling(dispatcher, bot)
        finally:
            for worker_task in (expiry_task, lottery_task, mute_task):
                _ = worker_task.cancel()
                with suppress(asyncio.CancelledError):
                    await worker_task
    finally:
        if lottery is not None:
            lottery.close()
        if isinstance(group_reply_client, PydanticGroupReplyClient):
            await group_reply_client.aclose()
        if isinstance(moderation_client, PydanticModerationClient):
            await moderation_client.aclose()
        await bot.session.close()


def main() -> None:
    settings = Settings.from_environment()
    asyncio.run(run_bot(settings))


def run_audit_api() -> None:
    settings = Settings.from_environment()
    configure_logging(settings.log_level)
    repository = build_runtime_repository(settings)
    repository.initialize()
    uvicorn.run(
        create_app(settings, repository),
        host=settings.audit_api_host,
        port=settings.audit_api_port,
        access_log=True,
    )
