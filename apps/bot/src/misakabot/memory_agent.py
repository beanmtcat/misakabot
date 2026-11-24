"""Background MemoryExtraction Agent with strict authorization, provenance, and fencing."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, UsageLimits

from .ai_models import ModelBundle, build_structured_agent
from .context_builder import format_message_line
from .domain import GroupMessageRecord
from .group_reply import is_sensitive_memory
from .repository import AuditRepository

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

_EXTRACTION_SYSTEM_PROMPT = (
    "你是社群记忆候选提炼器。只从提供的群聊消息中提炼高价值的长期事实候选：\n"
    "1. scope='user'：仅限消息作者本人明确表达的稳定偏好、常用技术环境或临时排障事项（绝不基于他人玩笑、转述或推断替他人写入档案）。\n"
    "2. scope='group'：仅限本群明确的群规、公共约定、术语解释或公共项目说明。\n"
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
    ) -> None:
        self.bundle: ModelBundle = bundle
        self.repository: AuditRepository = repository
        self.retention_hours: int = retention_hours
        self.timezone_name: str = timezone_name
        self.batch_size: int = batch_size
        self.budget_seconds: float = budget_seconds
        self.agent: Agent[None, MemoryExtractionResult] = build_structured_agent(
            bundle.model,
            MemoryExtractionResult,
            bundle.output_mode,
            deps_type=type(None),
            system_prompt=_EXTRACTION_SYSTEM_PROMPT,
            tool_name="propose_memory_candidates",
        )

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
                existing_group = (
                    self.repository.list_memories(
                        chat_id, scope="group", status="confirmed", now_iso=now_after_iso
                    )
                    + self.repository.list_memories(
                        chat_id, scope="group", status="candidate", now_iso=now_after_iso
                    )
                )
                if any(item.content.casefold() == content.casefold() for item in existing_group):
                    continue
                expires_at = (
                    (now_after + timedelta(days=candidate.ttl_days)).isoformat()
                    if candidate.ttl_days is not None
                    else None
                )
                _ = self.repository.create_memory_record(
                    chat_id=chat_id,
                    user_id=None,
                    scope="group",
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

        last = messages[-1]
        self.repository.advance_extraction_cursor(chat_id, last.sent_at, last.message_id, now_after_iso)
        logger.info(
            "memory_extraction.batch_done chat_id=%s scanned=%s stored_candidates=%s",
            chat_id,
            len(messages),
            stored,
        )
        return stored
