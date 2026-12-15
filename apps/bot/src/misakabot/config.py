from __future__ import annotations

import os
from dataclasses import dataclass
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .llm import GEMINI_API_BASE_URL, GEMINI_REASONING_EFFORTS, KIMI_REASONING_EFFORTS

CHAT_BACKENDS = frozenset({"legacy", "pydantic_ai"})
MODERATION_BACKENDS = frozenset({"legacy", "pydantic_ai"})
CHAT_PROVIDERS = frozenset({"", "gemini", "gemini_openai", "kimi_coding", "openai_compatible"})
CHAT_OUTPUT_MODES = frozenset({"auto", "native", "tool", "prompted"})


def _csv_ints(value: str) -> frozenset[int]:
    return frozenset(int(item.strip()) for item in value.split(",") if item.strip())


def _optional_positive_int(raw: str | None) -> int | None:
    cleaned = (raw or "").strip().lower()
    if cleaned in {"", "none", "null", "off", "false", "0", "unlimited"}:
        return None
    return int(cleaned)


def _optional_strict_positive_int(raw: str | None, name: str) -> int | None:
    cleaned = (raw or "").strip()
    if not cleaned:
        return None
    try:
        value = int(cleaned)
    except ValueError as error:
        raise ValueError(f"{name} must be a positive integer") from error
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer")
    return value


def _optional_positive_float(raw: str | None, *, default: float | None = None) -> float | None:
    if raw is None:
        return default
    cleaned = raw.strip().lower()
    if cleaned == "":
        return default
    if cleaned in {"none", "null", "off", "false", "0", "unlimited"}:
        return None
    return float(cleaned)


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    admin_user_ids: frozenset[int]
    database_url: str = ""
    allowed_group_ids: frozenset[int] = frozenset()
    dmit_knowledge_group_ids: frozenset[int] = frozenset()
    dmit_channel_group_ids: frozenset[int] = frozenset()
    dmit_news_channel_url: str = "https://t.me/dmitnews"
    telegram_transport: str = "polling"
    telegram_webhook_url: str = ""
    telegram_webhook_secret: str = ""
    bot_api_host: str = "0.0.0.0"
    bot_api_port: int = 8081
    join_verify_url: str = ""
    turnstile_site_key: str = ""
    turnstile_secret_key: str = ""
    review_threshold: float = 0.60
    llm_mode: str = "rule_based"
    llm_api_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    kimi_api_base_url: str = "https://api.kimi.com/coding/v1"
    kimi_api_key: str = ""
    kimi_model: str = ""
    # Empty keeps each provider's default thinking level (Kimi K3.1 Pro: "max").
    kimi_reasoning_effort: str = ""
    gemini_api_base_url: str = GEMINI_API_BASE_URL
    gemini_api_key: str = ""
    gemini_model: str = ""
    gemini_reasoning_effort: str = ""
    chat_backend: str = "legacy"
    chat_llm_provider: str = ""
    chat_llm_model: str = ""
    chat_reasoning_effort: str = ""
    chat_output_mode: str = "auto"
    chat_total_budget_seconds: float | None = None
    chat_request_limit: int | None = None
    chat_tool_calls_limit: int | None = None
    web_search_enabled: bool = False
    web_search_timeout_seconds: float | None = 60.0
    webhook_inline_timeout_seconds: float = 45.0
    group_context_enabled: bool = True
    group_message_retention_hours: int = 24
    group_context_priority_minutes: int = 30
    group_context_max_messages: int = 40
    group_context_max_chars: int = 16000
    group_reply_chain_max_depth: int = 8
    group_timezone: str = "Asia/Shanghai"
    memory_extraction_enabled: bool = False
    memory_extraction_interval_seconds: int = 300
    group_memory_auto_confirm: bool = True
    moderation_backend: str = "legacy"
    verification_ttl_minutes: int = 5
    secondary_verification_ttl_minutes: int = 2
    secondary_verification_ban_hours: int = 1
    secondary_verification_show_username: bool = True
    join_guard_burst_per_minute: int = 30
    join_guard_burst_per_five_minutes: int = 100
    join_guard_lockdown_per_five_minutes: int = 300
    join_guard_quiet_minutes: int = 120
    join_guard_repeat_cooldown_hours: int = 24
    audit_api_host: str = "127.0.0.1"
    audit_api_port: int = 8080
    audit_web_app_url: str = ""
    bot_reply_enabled: bool = True
    checkin_enabled: bool = True
    checkin_delete_after_seconds: int = 300
    bot_owner_user_id: int | None = None
    bot_owner_display_name: str = "猫子"
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if not 0 <= self.secondary_verification_ban_hours <= 8784:
            raise ValueError("SECONDARY_VERIFICATION_BAN_HOURS must be 0..8784 (0 = permanent)")
        if (
            isinstance(self.checkin_delete_after_seconds, bool)
            or not 0 <= self.checkin_delete_after_seconds <= 86400
        ):
            raise ValueError("CHECKIN_DELETE_AFTER_SECONDS must be 0..86400 (0 = disable auto-delete)")
        for name, value, allowed in (
            ("KIMI_REASONING_EFFORT", self.kimi_reasoning_effort, KIMI_REASONING_EFFORTS),
            ("GEMINI_REASONING_EFFORT", self.gemini_reasoning_effort, GEMINI_REASONING_EFFORTS),
            ("CHAT_BACKEND", self.chat_backend, CHAT_BACKENDS),
            ("MODERATION_BACKEND", self.moderation_backend, MODERATION_BACKENDS),
            ("CHAT_LLM_PROVIDER", self.chat_llm_provider, CHAT_PROVIDERS),
            ("CHAT_OUTPUT_MODE", self.chat_output_mode, CHAT_OUTPUT_MODES),
        ):
            if value and value not in allowed:
                raise ValueError(f"{name} must be empty or one of: {', '.join(sorted(allowed))}")
        if self.chat_reasoning_effort and self.chat_reasoning_effort not in (
            GEMINI_REASONING_EFFORTS | KIMI_REASONING_EFFORTS
        ):
            allowed_efforts = ", ".join(sorted(GEMINI_REASONING_EFFORTS | KIMI_REASONING_EFFORTS))
            raise ValueError(f"CHAT_REASONING_EFFORT must be empty or one of: {allowed_efforts}")
        if self.chat_total_budget_seconds is not None and self.chat_total_budget_seconds <= 0:
            raise ValueError("CHAT_TOTAL_BUDGET_SECONDS must be positive or empty/none")
        if self.web_search_timeout_seconds is not None and self.web_search_timeout_seconds <= 0:
            raise ValueError("WEB_SEARCH_TIMEOUT_SECONDS must be positive or empty/none")
        if self.webhook_inline_timeout_seconds <= 0:
            raise ValueError("WEBHOOK_INLINE_TIMEOUT_SECONDS must be positive")
        if self.chat_request_limit is not None and self.chat_request_limit < 1:
            raise ValueError("CHAT_REQUEST_LIMIT must be >= 1 or empty/none")
        if self.chat_tool_calls_limit is not None and self.chat_tool_calls_limit < 0:
            raise ValueError("CHAT_TOOL_CALLS_LIMIT must be >= 0 or empty/none")
        if self.group_message_retention_hours < 1 or self.group_context_priority_minutes < 1:
            raise ValueError("Group context retention/priority windows must be >= 1")
        if self.group_context_max_messages < 1 or self.group_context_max_chars < 500:
            raise ValueError("Group context limits must be positive (max_chars >= 500)")
        if self.group_reply_chain_max_depth < 1:
            raise ValueError("GROUP_REPLY_CHAIN_MAX_DEPTH must be >= 1")
        if self.bot_owner_user_id is not None and (
            isinstance(self.bot_owner_user_id, bool) or self.bot_owner_user_id <= 0
        ):
            raise ValueError("BOT_OWNER_USER_ID must be a positive integer")
        try:
            _ = ZoneInfo(self.group_timezone)
        except ZoneInfoNotFoundError as error:
            raise ValueError(f"Invalid GROUP_TIMEZONE: {self.group_timezone}") from error

    @classmethod
    def from_environment(cls) -> "Settings":
        token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
        if not token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is required")
        transport = os.environ.get("TELEGRAM_TRANSPORT", "polling").lower()
        if transport not in {"polling", "webhook"}:
            raise RuntimeError("TELEGRAM_TRANSPORT must be polling or webhook")
        webhook_url = os.environ.get("TELEGRAM_WEBHOOK_URL", "")
        webhook_secret = os.environ.get("TELEGRAM_WEBHOOK_SECRET", "")
        if transport == "webhook" and not (webhook_url and webhook_secret):
            raise RuntimeError("TELEGRAM_WEBHOOK_URL and TELEGRAM_WEBHOOK_SECRET are required for webhook")
        join_verify_url = os.environ.get("JOIN_VERIFY_URL", "").rstrip("/")
        if join_verify_url:
            join_verify_url += "/"
        return cls(
            telegram_bot_token=token,
            admin_user_ids=_csv_ints(os.environ.get("ADMIN_USER_IDS", "")),
            database_url=os.environ.get("DATABASE_URL", "").strip(),
            allowed_group_ids=_csv_ints(os.environ.get("ALLOWED_GROUP_IDS", "")),
            dmit_knowledge_group_ids=_csv_ints(os.environ.get("DMIT_KNOWLEDGE_GROUP_IDS", "")),
            dmit_channel_group_ids=_csv_ints(os.environ.get("DMIT_CHANNEL_GROUP_IDS", "")),
            dmit_news_channel_url=os.environ.get("DMIT_NEWS_CHANNEL_URL", "https://t.me/dmitnews").strip(),
            telegram_transport=transport,
            telegram_webhook_url=webhook_url,
            telegram_webhook_secret=webhook_secret,
            bot_api_host=os.environ.get("BOT_API_HOST", "0.0.0.0"),
            bot_api_port=int(os.environ.get("BOT_API_PORT", "8081")),
            join_verify_url=join_verify_url,
            turnstile_site_key=os.environ.get("TURNSTILE_SITE_KEY", ""),
            turnstile_secret_key=os.environ.get("TURNSTILE_SECRET_KEY", ""),
            review_threshold=float(os.environ.get("REVIEW_THRESHOLD", "0.60")),
            llm_mode=os.environ.get("LLM_MODE", "rule_based"),
            llm_api_base_url=os.environ.get("LLM_API_BASE_URL", ""),
            llm_api_key=os.environ.get("LLM_API_KEY", ""),
            llm_model=os.environ.get("LLM_MODEL", ""),
            kimi_api_base_url=os.environ.get("KIMI_API_BASE_URL", "https://api.kimi.com/coding/v1"),
            kimi_api_key=os.environ.get("KIMI_API_KEY", ""),
            kimi_model=os.environ.get("KIMI_MODEL", ""),
            kimi_reasoning_effort=os.environ.get("KIMI_REASONING_EFFORT", "").strip().lower(),
            gemini_api_base_url=os.environ.get("GEMINI_API_BASE_URL", GEMINI_API_BASE_URL),
            gemini_api_key=os.environ.get("GEMINI_API_KEY", ""),
            gemini_model=os.environ.get("GEMINI_MODEL", ""),
            gemini_reasoning_effort=os.environ.get("GEMINI_REASONING_EFFORT", "").strip().lower(),
            chat_backend=os.environ.get("CHAT_BACKEND", "legacy").strip().lower() or "legacy",
            chat_llm_provider=os.environ.get("CHAT_LLM_PROVIDER", "").strip().lower(),
            chat_llm_model=os.environ.get("CHAT_LLM_MODEL", "").strip(),
            chat_reasoning_effort=os.environ.get("CHAT_REASONING_EFFORT", "").strip().lower(),
            chat_output_mode=os.environ.get("CHAT_OUTPUT_MODE", "auto").strip().lower() or "auto",
            chat_total_budget_seconds=_optional_positive_float(
                os.environ.get("CHAT_TOTAL_BUDGET_SECONDS"), default=None
            ),
            chat_request_limit=_optional_positive_int(os.environ.get("CHAT_REQUEST_LIMIT")),
            chat_tool_calls_limit=_optional_positive_int(os.environ.get("CHAT_TOOL_CALLS_LIMIT")),
            web_search_enabled=os.environ.get("WEB_SEARCH_ENABLED", "false").lower() in {"1", "true", "yes", "on"},
            web_search_timeout_seconds=_optional_positive_float(
                os.environ.get("WEB_SEARCH_TIMEOUT_SECONDS"), default=60.0
            ),
            webhook_inline_timeout_seconds=float(os.environ.get("WEBHOOK_INLINE_TIMEOUT_SECONDS", "45.0")),
            group_context_enabled=os.environ.get("GROUP_CONTEXT_ENABLED", "true").lower() in {"1", "true", "yes", "on"},
            group_message_retention_hours=int(os.environ.get("GROUP_MESSAGE_RETENTION_HOURS", "24")),
            group_context_priority_minutes=int(os.environ.get("GROUP_CONTEXT_PRIORITY_MINUTES", "30")),
            group_context_max_messages=int(os.environ.get("GROUP_CONTEXT_MAX_MESSAGES", "40")),
            group_context_max_chars=int(os.environ.get("GROUP_CONTEXT_MAX_CHARS", "16000")),
            group_reply_chain_max_depth=int(os.environ.get("GROUP_REPLY_CHAIN_MAX_DEPTH", "8")),
            group_timezone=os.environ.get("GROUP_TIMEZONE", "Asia/Shanghai").strip() or "Asia/Shanghai",
            memory_extraction_enabled=os.environ.get("MEMORY_EXTRACTION_ENABLED", "false").lower() in {"1", "true", "yes", "on"},
            memory_extraction_interval_seconds=int(os.environ.get("MEMORY_EXTRACTION_INTERVAL_SECONDS", "300")),
            group_memory_auto_confirm=os.environ.get("GROUP_MEMORY_AUTO_CONFIRM", "true").lower() in {"1", "true", "yes", "on"},
            moderation_backend=os.environ.get("MODERATION_BACKEND", "legacy").strip().lower() or "legacy",
            verification_ttl_minutes=int(os.environ.get("JOIN_VERIFICATION_TTL_MINUTES", "5")),
            secondary_verification_ttl_minutes=int(
                os.environ.get("SECONDARY_VERIFICATION_TTL_MINUTES", "2")
            ),
            secondary_verification_ban_hours=int(
                os.environ.get("SECONDARY_VERIFICATION_BAN_HOURS", "1")
            ),
            secondary_verification_show_username=os.environ.get(
                "SECONDARY_VERIFICATION_SHOW_USERNAME", "true"
            ).lower() in {"1", "true", "yes", "on"},
            join_guard_burst_per_minute=int(os.environ.get("JOIN_GUARD_BURST_PER_MINUTE", "30")),
            join_guard_burst_per_five_minutes=int(
                os.environ.get("JOIN_GUARD_BURST_PER_FIVE_MINUTES", "100")
            ),
            join_guard_lockdown_per_five_minutes=int(
                os.environ.get("JOIN_GUARD_LOCKDOWN_PER_FIVE_MINUTES", "300")
            ),
            join_guard_quiet_minutes=int(os.environ.get("JOIN_GUARD_QUIET_MINUTES", "120")),
            join_guard_repeat_cooldown_hours=int(
                os.environ.get("JOIN_GUARD_REPEAT_COOLDOWN_HOURS", "24")
            ),
            audit_api_host=os.environ.get("AUDIT_API_HOST", "127.0.0.1"),
            audit_api_port=int(os.environ.get("AUDIT_API_PORT", "8080")),
            audit_web_app_url=os.environ.get("AUDIT_WEB_APP_URL", "").rstrip("/"),
            bot_reply_enabled=os.environ.get("BOT_REPLY_ENABLED", "true").lower() in {"1", "true", "yes", "on"},
            checkin_enabled=os.environ.get("CHECKIN_ENABLED", "true").strip().lower() in {"1", "true", "yes", "on"},
            checkin_delete_after_seconds=int(os.environ.get("CHECKIN_DELETE_AFTER_SECONDS", "300")),
            bot_owner_user_id=_optional_strict_positive_int(
                os.environ.get("BOT_OWNER_USER_ID"), "BOT_OWNER_USER_ID"
            ),
            bot_owner_display_name=os.environ.get("BOT_OWNER_DISPLAY_NAME", "猫子").strip() or "猫子",
            log_level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        )
