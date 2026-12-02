"""Background MemoryExtraction Agent with strict authorization, provenance, and fencing."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, UsageLimits

from .ai_models import ModelBundle, build_structured_agent
from .context_builder import format_message_line
from .domain import GroupMessageRecord
from .group_reply import is_sensitive_memory
from .normalizer import normalize_message
from .repository import AuditRepository
from .signals import detect_suspicion

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

AdminChecker = Callable[[int, int], Awaitable[bool]]

# F1 pre-ingestion safety filters for group memory candidates (never applied to user memories).
_GROUP_LINK_OR_DOMAIN_RE = re.compile(
    r"(?i)(?:"
    + r"(?:https?://|tg://)[^\s<>]+"
    + r"|(?:t\.me|telegram\.me)/[^\s<>]+"
    + r"|\bwww\.[a-z0-9-]+(?:\.[a-z0-9-]+)+"
    + r"|(?<![a-z0-9@._-])(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    + r"(?:com|net|org|io|me|cn|cc|xyz|top|vip|shop|site|app|dev|ai|gg|tv|co|uk|de|jp|hk|tw|sg|us|be|info|biz|pro|cloud|online|store|tech|link|im|la|to|in|ru|eu|fr|nl|ca|au)(?![a-z0-9-])"
    + r")"
)
_GROUP_AT_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_])@[A-Za-z0-9_]{2,}")
_GROUP_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d{1,3}[-\s]?)?1[3-9]\d(?:[-\s]?\d){8}(?!\d)")
_GROUP_CONTACT_RE = re.compile(
    r"(?i)(?:"
    + r"(?:微信号|(?<![a-z0-9])(?:vx|wx|v信|qq)号|(?<![a-z0-9])qq群|扣扣号|企鹅号|手机号|电话号|联系方式)"
    + r"|(?:微信|(?<![a-z0-9])v信|扣扣|企鹅)\s*[:：号是=+\s]*[a-z0-9_-]{4,}"
    + r"|(?<![a-z0-9])(?:wx|vx|qq|wechat)(?:\s*(?:[:：号是=+]|群)\s*|\s+)[a-z0-9_-]{4,}"
    + r"|(?:加我|联系我?|私聊|私信|找我).{0,8}(?:微信|(?<![a-z0-9])(?:vx|v信|wechat|wx|qq|tg)(?![a-z0-9])|电报|纸飞机)"
    + r")"
)


def group_memory_rejection_reason(content: str) -> str | None:
    """Return a short rejection reason if a group memory candidate fails F1 safety checks."""
    normalized = normalize_message(content)
    signals = detect_suspicion(normalized)
    if signals.is_suspicious:
        return "suspicious_ad_signals"
    if normalized.urls or _GROUP_LINK_OR_DOMAIN_RE.search(content):
        return "contains_link_or_domain"
    if normalized.mentions or _GROUP_AT_MENTION_RE.search(content):
        return "contains_mention"
    if _GROUP_PHONE_RE.search(content) or _GROUP_CONTACT_RE.search(content):
        return "contains_contact_info"
    return None

_EXTRACTION_SYSTEM_PROMPT = (
    "你是社群记忆候选提炼器。只从提供的群聊消息中提炼高价值的长期事实候选：\n"
    "1. scope='user'：仅限消息作者本人明确表达的稳定偏好、常用技术环境或临时排障事项（绝不基于他人玩笑、转述或推断替他人写入档案）。\n"
    "2. scope='group'：仅限本群明确的群规、公共约定、术语解释、无害且多人共用的群内公共梗/黑话或公共项目说明（绝不把针对个人的人身攻击、辱骂或起哄当成群记忆）。\n"
    "3. 绝不提取密码、密钥、Token、订阅链接、健康/心理/私密推断。\n"
    "4. 每条候选必须给出准确的 source_message_id 和简短依据，临时排障事项给出 ttl_days（如 7 或 14）。"
)


class ExtractedMemoryCandidate(BaseModel):
    scope: Literal["user", "group"]
    subject_user_id: int | None = None
    memory_key: str = Field(default="", max_length=120)
    content: str = Field(min_length=2, max_length=400)
    source_message_id: int
    source_excerpt: str = Field(default="", max_length=200)
    ttl_days: int | None = Field(default=None, ge=1, le=90)


class MemoryExtractionResult(BaseModel):
    candidates: list[ExtractedMemoryCandidate] = Field(default_factory=list)


class MemoryExtractionService:
    """Low-frequency batched extraction: proposes candidates, never writes confirmed facts directly."""

    def __init__(
        self,
        bundle: ModelBundle,
        repository: AuditRepository,
        *,
        retention_hours: int = 24,
        timezone_name: str = "Asia/Shanghai",
        batch_size: int = 30,
        budget_seconds: float = 25.0,
        auto_confirm_group_memories: bool = False,
        is_authorized_admin: AdminChecker | None = None,
        max_auto_group_memes: int = 100,
    ) -> None:
        self.bundle: ModelBundle = bundle
        self.repository: AuditRepository = repository
        self.retention_hours: int = retention_hours
        self.timezone_name: str = timezone_name
        self.batch_size: int = batch_size
        self.budget_seconds: float = budget_seconds
        self.auto_confirm_group_memories: bool = auto_confirm_group_memories
        self.is_authorized_admin: AdminChecker | None = is_authorized_admin
        self.max_auto_group_memes: int = max(0, max_auto_group_memes)
        self.agent: Agent[None, MemoryExtractionResult] = build_structured_agent(
            bundle.model,
            MemoryExtractionResult,
            bundle.output_mode,
            deps_type=type(None),
            system_prompt=_EXTRACTION_SYSTEM_PROMPT,
            tool_name="propose_memory_candidates",
        )

    async def _is_group_admin(self, chat_id: int, user_id: int) -> bool:
        """Check admin status at ingestion time; fail closed to regular member on error."""
        checker = self.is_authorized_admin
        if checker is None:
            return False
        try:
            return bool(await checker(chat_id, user_id))
        except Exception:
            logger.warning(
                "memory_extraction.admin_check_failed chat_id=%s user_id=%s",
                chat_id,
                user_id,
                exc_info=True,
            )
            return False

    async def extract_for_chat(
        self,
        chat_id: int,
        *,
        now: datetime | None = None,
    ) -> int:
        """Process one bounded batch after the persisted cursor and store verified candidates."""
        started_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        started_iso = started_at.isoformat()
        cutoff_iso = (started_at - timedelta(hours=self.retention_hours)).isoformat()

        cursor = self.repository.get_extraction_cursor(chat_id)
        messages = self.repository.list_group_messages_page(
            chat_id,
            cutoff_iso,
            after_sent_at=cursor.last_sent_at if cursor else None,
            after_message_id=cursor.last_message_id if cursor else 0,
            limit=self.batch_size,
        )
        if not messages:
            return 0

        # Filter to messages eligible for extraction (non-bot messages).
        by_id: dict[int, GroupMessageRecord] = {m.message_id: m for m in messages if not m.is_bot}
        if not by_id:
            last = messages[-1]
            self.repository.advance_extraction_cursor(chat_id, last.sent_at, last.message_id, started_iso)
            return 0

        lines = [
            format_message_line(m, timezone_name=self.timezone_name, max_text_chars=360)
            for m in messages
            if not m.is_bot
        ]
        async with asyncio.timeout(self.budget_seconds):
            run_result = await self.agent.run(
                "以下为本群最新一批消息，请按规则提取记忆候选：\n" + "\n".join(lines),
                model_settings=self.bundle.model_settings,
                usage_limits=UsageLimits(request_limit=2, tool_calls_limit=0),
            )

        stored = 0
        now_after = datetime.now(timezone.utc)
        now_after_iso = now_after.isoformat()
        admin_cache: dict[int, bool] = {}

        for candidate in run_result.output.candidates:
            source = by_id.get(candidate.source_message_id)
            if source is None:
                continue
            content = candidate.content.strip()
            if not content or is_sensitive_memory(content):
                continue

            if candidate.scope == "user":
                # Subject must match the message's real author: never accept hearsay/jokes by others.
                if candidate.subject_user_id is None or candidate.subject_user_id != source.user_id:
                    continue
                # Re-check current /memory off switch, opt-in & revocation fence AFTER model call!
                if self.repository.user_memory_preference(chat_id, source.user_id) is False:
                    continue
                opt_in = self.repository.get_user_memory_opt_in(chat_id, source.user_id)
                if opt_in is None or not opt_in.auto_extract_enabled:
                    continue
                if opt_in.revoked_at is not None and (
                    opt_in.revoked_at >= started_iso or opt_in.revoked_at >= source.sent_at
                ):
                    continue
                existing = (
                    self.repository.list_memories(
                        chat_id, scope="user", user_id=source.user_id, status="confirmed", now_iso=now_after_iso
                    )
                    + self.repository.list_memories(
                        chat_id, scope="user", user_id=source.user_id, status="candidate", now_iso=now_after_iso
                    )
                )
                if any(item.content.casefold() == content.casefold() for item in existing):
                    continue
                expires_at = (
                    (now_after + timedelta(days=candidate.ttl_days)).isoformat()
                    if candidate.ttl_days is not None
                    else None
                )
                _ = self.repository.create_memory_record(
                    chat_id=chat_id,
                    user_id=source.user_id,
                    scope="user",
                    memory_key=candidate.memory_key,
                    content=content,
                    source_message_id=source.message_id,
                    source_author_id=source.user_id,
                    source_excerpt=candidate.source_excerpt or source.text[:160],
                    confirmation_type="candidate_extracted",
                    status="candidate",
                    now=now_after_iso,
                    expires_at=expires_at,
                )
                stored += 1
            else:
                if self.repository.is_user_blocked(source.user_id):
                    logger.info(
                        "memory_extraction.group_candidate_dropped chat_id=%s source_message_id=%s author_id=%s reason=author_blocked",
                        chat_id,
                        source.message_id,
                        source.user_id,
                    )
                    continue
                rejection = group_memory_rejection_reason(content)
                if rejection is not None:
                    logger.info(
                        "memory_extraction.group_candidate_dropped chat_id=%s source_message_id=%s author_id=%s reason=%s",
                        chat_id,
                        source.message_id,
                        source.user_id,
                        rejection,
                    )
                    continue
                existing_group = (
                    self.repository.list_memories(
                        chat_id, scope="group", status="confirmed", now_iso=now_after_iso, limit=200
                    )
                    + self.repository.list_memories(
                        chat_id, scope="group", status="candidate", now_iso=now_after_iso, limit=200
                    )
                )
                if any(item.content.casefold() == content.casefold() for item in existing_group):
                    continue
                if source.user_id not in admin_cache:
                    admin_cache[source.user_id] = await self._is_group_admin(chat_id, source.user_id)
                author_is_admin = admin_cache[source.user_id]
                expires_at = (
                    (now_after + timedelta(days=candidate.ttl_days)).isoformat()
                    if candidate.ttl_days is not None
                    else None
                )
                if self.auto_confirm_group_memories:
                    group_status = "confirmed"
                    group_confirmation_type = "admin_auto_confirmed" if author_is_admin else "auto_meme"
                else:
                    group_status = "candidate"
                    group_confirmation_type = "candidate_extracted"
                _ = self.repository.create_memory_record(
                    chat_id=chat_id,
                    user_id=None,
                    scope="group",
                    memory_key=candidate.memory_key,
                    content=content,
                    source_message_id=source.message_id,
                    source_author_id=source.user_id,
                    source_excerpt=candidate.source_excerpt or source.text[:160],
                    confirmation_type=group_confirmation_type,
                    status=group_status,
                    now=now_after_iso,
                    expires_at=expires_at,
                )
                if group_status == "confirmed" and group_confirmation_type == "auto_meme":
                    evicted = self.repository.evict_oldest_auto_group_memes(
                        chat_id, self.max_auto_group_memes, now_after_iso
                    )
                    if evicted > 0:
                        logger.info(
                            "memory_extraction.auto_group_memes_evicted chat_id=%s evicted=%s limit=%s",
                            chat_id,
                            evicted,
                            self.max_auto_group_memes,
                        )
                stored += 1

        last = messages[-1]
        self.repository.advance_extraction_cursor(chat_id, last.sent_at, last.message_id, now_after_iso)
        logger.info(
            "memory_extraction.batch_done chat_id=%s scanned=%s stored_candidates=%s",
            chat_id,
            len(messages),
            stored,
        )
        return stored
