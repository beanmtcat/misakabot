from __future__ import annotations

import asyncio
import html as html_lib
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import datetime, timezone

from aiogram import Bot
from aiogram.enums import ChatAction, ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message, ReactionTypeEmoji

from .chat_mute import (
    MemberCheck,
    SelfMuteAction,
    mute_notice,
    mute_release_keyboard,
)
from .checkin import CHECKIN_MUTE_FAILED_REACTION, ToxicCheckinService
from .domain import OnboardingState, Picture, ReplyRequest, is_mute_length
from .knowledge import dmit_knowledge_for_query
from .llm import GroupReplyClient
from .memory_command import MemoryCommandService, might_be_memory_command
from .message_pictures import Albums, shows_a_picture, visible_pictures
from .mute_intent import (
    CLARIFICATION,
    DURATION_CLARIFICATION,
    MuteIntentClassifier,
    requested_minutes,
)
from .mute_ledger import MuteLedger, MuteLookup, MuteRecord
from .owner_moderation import (
    MemberReleaser,
    MemberRestrictor,
    OwnerModerationService,
)
from .repository import AuditRepository
from .telegram_format import can_send_telegram_html

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

BOT_WAKE_WORDS = ("猫猫",)
MOST_DISCUSSED = 4  # pictures for one answer
PictureLoader = Callable[[str], Awaitable[Picture | None]]
AdminChecker = Callable[[int, int], Awaitable[bool]]
MessageDeletionScheduler = Callable[[int, int, int], Awaitable[None]]

async def _send_generated_reply(
    message: Message,
    plain: str,
    html: str | None = None,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> Message | None:
    """A deleted reply target is terminal. Let transient failures reach the webhook."""
    try:
        if html is not None and can_send_telegram_html(html):
            try:
                return await message.reply(html, parse_mode=ParseMode.HTML, reply_markup=reply_markup)
            except TelegramBadRequest as error:
                if "can't parse entities" not in error.message.casefold():
                    raise
                logger.warning("group_reply.html_parse_fallback message_id=%s", message.message_id)
        return await message.reply(plain, reply_markup=reply_markup)
    except TelegramBadRequest as error:
        if "message to be replied not found" not in error.message.casefold():
            raise
        logger.info("group_reply.reply_target_missing message_id=%s", message.message_id)
        return None


def _message_text(message: Message) -> str:
    """Return the user-visible text that is safe to send as short LLM context."""
    return message.text or message.caption or ""


def _is_explicit_bot_reply_trigger(
    message: Message,
    *,
    bot_user_id: int | None,
    bot_username: str | None,
    looks_at_pictures: bool = False,
) -> bool:
    """Only spend an LLM call when a member intentionally addresses this bot."""
    text = _message_text(message).strip()
    if text.startswith("/") or not (text or looks_at_pictures and shows_a_picture(message)):
        return False
    if bot_username and f"@{bot_username.casefold()}" in text.casefold():
        return True
    if any(text.startswith(wake_word) for wake_word in BOT_WAKE_WORDS):
        return True
    replied = message.reply_to_message
    return bool(
        replied
        and replied.from_user
        and bot_user_id is not None
        and replied.from_user.id == bot_user_id
    )


def _reply_prompt_text(text: str, bot_username: str | None) -> str:
    """Remove an explicit Bot address from the model input; preserve the question."""
    if bot_username:
        text = re.sub(rf"@{re.escape(bot_username)}\b", "", text, flags=re.IGNORECASE)
    for wake_word in BOT_WAKE_WORDS:
        text = re.sub(rf"^\s*{re.escape(wake_word)}\s*[，,：:！!?？]?\s*", "", text)
    return text.strip()


def _memory_request(text: str) -> tuple[str, str | None] | None:
    """Parse explicit, opt-in memory controls after the Bot mention was removed."""
    normalized = text.strip()
    command = normalized.casefold()
    if command == "/memory on":
        return "enable", None
    if command == "/memory off":
        return "disable", None
    if command == "/memory clear":
        return "clear", None
    match = re.fullmatch(r"(?:记住|记下)\s*[：:]\s*(.+)", normalized, flags=re.DOTALL)
    return ("remember", match.group(1).strip()[:400]) if match else None


def is_sensitive_memory(content: str) -> bool:
    """Never persist obvious credentials even if a member asks the Bot to remember them."""
    return bool(
        re.search(
            (
                r"(?i)(?:password|passwd|token|api[ _-]?key|private[ _-]?key|secret|"
                r"密码|口令|私钥|密钥|订阅链接|分享链接)"
            ),
            content,
        )
    )


_is_sensitive_memory = is_sensitive_memory


class GroupReplyService:
    """Explicitly addressed group conversations and opt-in memory controls."""

    def __init__(
        self,
        bot: Bot,
        repository: AuditRepository,
        client: GroupReplyClient | None,
        bot_user_id: int | None,
        bot_username: str | None,
        knowledge_group_ids: frozenset[int],
        is_authorized_admin: AdminChecker | None = None,
        memory_command_service: MemoryCommandService | None = None,
        timezone_name: str = "Asia/Shanghai",
        checkin_service: ToxicCheckinService | None = None,
        checkin_enabled: bool = True,
        checkin_delete_after_seconds: int = 0,
        schedule_message_deletion: MessageDeletionScheduler | None = None,
        owner_user_id: int | None = None,
        restrict_member: MemberRestrictor | None = None,
        release_member: MemberReleaser | None = None,
        is_member_unrestricted: MemberCheck | None = None,
        active_mute_until: MuteLookup | None = None,
        owner_moderation_service: OwnerModerationService | None = None,
        download_picture: PictureLoader | None = None,
    ) -> None:
        self.bot: Bot = bot
        # Only the Pydantic AI backend can look at pictures.
        self.download_picture: PictureLoader | None = download_picture if hasattr(client, "reply_structured") else None
        self.albums: Albums = Albums()
        # Which pictures an answer was about, so that one can go on asking by replying to it.
        self._discussed: OrderedDict[tuple[int, int], tuple[str, ...]] = OrderedDict()
        self.repository: AuditRepository = repository
        self.client: GroupReplyClient | None = client
        self.bot_user_id: int | None = bot_user_id
        self.bot_username: str | None = bot_username
        self.knowledge_group_ids: frozenset[int] = knowledge_group_ids
        self.is_authorized_admin: AdminChecker | None = is_authorized_admin
        self.checkin_enabled: bool = checkin_enabled
        self.restrict_member: MemberRestrictor | None = restrict_member
        self.is_member_unrestricted: MemberCheck | None = is_member_unrestricted
        self.owner_user_id: int | None = owner_user_id
        self.mute_ledger: MuteLedger = MuteLedger(repository, active_mute_until=active_mute_until)
        self.checkin_delete_after_seconds: int = checkin_delete_after_seconds
        self.schedule_message_deletion: MessageDeletionScheduler | None = schedule_message_deletion
        self.checkin_service: ToxicCheckinService = (
            checkin_service if checkin_service is not None else ToxicCheckinService(timezone_name=timezone_name)
        )
        pydantic_bundle = None
        if client is not None and hasattr(client, "bundle"):
            from .pydantic_chat import PydanticGroupReplyClient

            if isinstance(client, PydanticGroupReplyClient):
                pydantic_bundle = client.bundle
        self._mute_intent: MuteIntentClassifier = MuteIntentClassifier(pydantic_bundle)
        if memory_command_service is not None:
            self.memory_command_service: MemoryCommandService | None = memory_command_service
        elif pydantic_bundle is not None:
            self.memory_command_service = MemoryCommandService(
                pydantic_bundle,
                repository,
                is_authorized_admin,
                bot_user_id=bot_user_id,
                bot_username=bot_username,
                total_budget_seconds=15.0,
            )
        else:
            self.memory_command_service = None
        if owner_moderation_service is not None:
            self.owner_moderation_service: OwnerModerationService | None = owner_moderation_service
        elif owner_user_id is not None and (restrict_member is not None or release_member is not None):
            self.owner_moderation_service = OwnerModerationService(
                repository=repository,
                owner_user_id=owner_user_id,
                bot_user_id=bot_user_id,
                is_authorized_admin=is_authorized_admin,
                restrict_member=restrict_member,
                release_member=release_member,
                bundle=pydantic_bundle,
                ledger=self.mute_ledger,
            )
        else:
            self.owner_moderation_service = None

    async def handle_memory_request(
        self, message: Message, action: str, content: str | None = None
    ) -> None:
        """Handle explicit, per-group memory controls without invoking the model."""
        if message.from_user is None:
            return
        chat_id = message.chat.id
        user_id = message.from_user.id
        if action in {"enable", "disable", "clear", "help"}:
            checker = self.is_authorized_admin
            if checker is None or not await checker(chat_id, user_id):
                return
        repository = self.repository
        now = datetime.now(timezone.utc).isoformat()
        if action == "enable":
            repository.set_assistant_memory_enabled(chat_id, user_id, True, now)
            _ = await message.reply("已开启长期记忆。发送“记住：内容”可保存偏好；/memory off 可关闭。")
        elif action == "disable":
            repository.set_assistant_memory_enabled(chat_id, user_id, False, now)
            _ = await message.reply("已关闭长期记忆；已有记忆不会用于后续回答。/memory clear 可删除。")
        elif action == "clear":
            deleted = repository.revoke_all_user_memories(chat_id, user_id, now)
            _ = await message.reply(f"已删除 {deleted} 条长期记忆。")
        elif action == "help":
            state = "开启" if repository.assistant_memory_enabled(chat_id, user_id) else "关闭"
            _ = await message.reply(
                (
                    f"本群长期记忆当前：{state}。用法：/memory on、/memory off、/memory clear；"
                    "@我后发送“记住：内容”可保存一条。"
                )
            )
        elif action == "remember" and content:
            if not repository.assistant_memory_enabled(chat_id, user_id):
                # Only administrators can run /memory on, so pointing members at it
                # would just invite command spam.
                checker = self.is_authorized_admin
                if checker is not None and await checker(chat_id, user_id):
                    _ = await message.reply("长期记忆当前关闭。请先发送 /memory on。")
            elif _is_sensitive_memory(content):
                _ = await message.reply("为保护安全，我不会保存密码、密钥、Token 或订阅链接。")
            else:
                repository.remember_assistant_fact(chat_id, user_id, content, now)
                _ = await message.reply("记住了，仅用于本群后续与我的对话。")

    def addressed_memory_action(self, message: Message) -> str | None:
        """Identify controls before moderation or model calls can create side effects."""
        if not _is_explicit_bot_reply_trigger(
            message, bot_user_id=self.bot_user_id, bot_username=self.bot_username
        ):
            return None
        text = _reply_prompt_text(_message_text(message), self.bot_username)
        parts = text.split(maxsplit=1)
        if not parts or parts[0].casefold() != "/memory":
            return None
        argument = parts[1].strip().casefold() if len(parts) == 2 else ""
        return {"on": "enable", "off": "disable", "clear": "clear"}.get(argument, "help")

    async def keep_typing(self, message: Message) -> None:
        """Keep Telegram's transient typing indicator alive while Kimi is processing."""
        while True:
            try:
                _ = await self.bot.send_chat_action(message.chat.id, ChatAction.TYPING)
            except Exception:
                logger.debug("group_reply.typing_indicator_failed", exc_info=True)
            await asyncio.sleep(4)

    async def _reply_to_checkin(self, message: Message, text: str) -> None:
        try:
            _ = await message.reply(text)
        except Exception:
            logger.info(
                "group_reply.checkin_reply_failed chat_id=%s message_id=%s",
                message.chat.id,
                message.message_id,
                exc_info=True,
            )

    async def _react_to_checkin(self, message: Message, emoji: str) -> None:
        try:
            _ = await self.bot.set_message_reaction(
                message.chat.id,
                message.message_id,
                reaction=[ReactionTypeEmoji(emoji=emoji)],
            )
        except Exception:
            # Groups may disable reactions; a missing reaction must not break message handling.
            logger.info(
                "group_reply.checkin_reaction_failed chat_id=%s message_id=%s emoji=%s",
                message.chat.id,
                message.message_id,
                emoji,
                exc_info=True,
            )

    async def _mute_for_checkin(self, message: Message, user_id: int, minutes: int, taunt: str) -> MuteRecord | None:
        """Mute at most once per check-in message, and never on top of an existing restriction."""
        restrictor = self.restrict_member
        if restrictor is None:
            return None
        chat_id = message.chat.id
        previous = self.mute_ledger.find(chat_id, message.message_id)
        if previous is not None:
            return await self.mute_ledger.reconcile(previous)
        try:
            async with self.mute_ledger.member_lock(chat_id, user_id) as lock:
                # Before the claim: nothing has been sent if this fails, and the recorded
                # expiry then starts at the same moment as Telegram's.
                blocked = True
                error: Exception | None = None
                try:
                    state = self.repository.onboarding_state(chat_id, user_id)
                    blocked = state is OnboardingState.SECONDARY_VERIFICATION_PENDING or (
                        self.is_member_unrestricted is not None
                        and not await self.is_member_unrestricted(chat_id, user_id)
                    )
                except Exception as failure:
                    error = failure
                record = self.mute_ledger.claim(
                    kind="checkin", chat_id=chat_id, trigger_message_id=message.message_id,
                    actor_id=user_id, target_id=user_id, minutes=minutes, reason=taunt,
                )
                if isinstance(record, str):
                    return None
                if blocked:
                    record = self.mute_ledger.mark_failed(record)
                else:
                    record, error = await self.mute_ledger.execute(lock, record, restrictor)
        except Exception as failure:
            # Admins/owner cannot be restricted, or a lookup failed; never break message handling.
            error, record = failure, None
        if error is not None:
            logger.info(
                "group_reply.checkin_mute_failed chat_id=%s user_id=%s minutes=%s",
                chat_id, user_id, minutes, exc_info=error,
            )
        return record

    async def _try_handle_checkin(self, message: Message) -> bool:
        if not self.checkin_enabled or message.from_user is None:
            return False
        outcome = self.checkin_service.handle_message(
            message.chat.id,
            message.from_user.id,
            _message_text(message),
            bot_username=self.bot_username,
        )
        if not outcome.handled:
            return False
        record: MuteRecord | None = None
        if outcome.mute_minutes and outcome.reply_text:
            record = await self._mute_for_checkin(
                message, message.from_user.id, outcome.mute_minutes, outcome.reply_text
            )
        muted = record is not None and record.status == "muted"
        # Taunt only when the mute actually landed; otherwise (admins/owner, no rights)
        # silently react with an eye-roll on their message.
        if record is not None and muted:
            if not record.notified:
                await self._reply_to_checkin(message, record.reason)
                token = self.mute_ledger.claim_notice(record)
                if token is not None:
                    self.mute_ledger.finish_notice(record, token, None)
        else:
            await self._react_to_checkin(message, CHECKIN_MUTE_FAILED_REACTION)
        logger.info(
            "group_reply.checkin_handled chat_id=%s message_id=%s user_id=%s mute_minutes=%s muted=%s",
            message.chat.id,
            message.message_id,
            message.from_user.id,
            outcome.mute_minutes,
            muted,
        )
        return True

    def _self_mute_action(self, message: Message) -> SelfMuteAction | None:
        if (
            message.from_user is None
            or message.sender_chat is not None
            or self.restrict_member is None
            or self.is_authorized_admin is None
            or self.is_member_unrestricted is None
        ):
            return None
        return SelfMuteAction(
            chat_id=message.chat.id,
            actor_id=message.from_user.id,
            target_id=message.from_user.id,
            trigger_message_id=message.message_id,
            repository=self.repository,
            ledger=self.mute_ledger,
            is_authorized_admin=self.is_authorized_admin,
            restrict_member=self.restrict_member,
            is_member_unrestricted=self.is_member_unrestricted,
            owner_user_id=self.owner_user_id,
        )

    async def _send_mute_result(
        self,
        message: Message,
        record: MuteRecord,
        plain: str = "",
        html: str | None = None,
        *,
        append_notice: bool = True,
    ) -> Message | None:
        """Deliver a mute's outcome even if the triggering message is gone, then store it.

        Failures propagate: the webhook retries and ``handle`` then resends only this notice.
        """
        token = self.mute_ledger.claim_notice(record)
        if token is None:
            return None  # recovery is delivering it right now, or already has
        notice = mute_notice(record, self.mute_ledger.now())
        keyboard = mute_release_keyboard(record, self.mute_ledger.now())
        if not plain:
            plain, html = notice, None
        elif append_notice:
            plain = f"{plain}\n\n{notice}"
            html = f"{html}\n\n{html_lib.escape(notice)}" if html is not None else None
        try:
            sent = await _send_generated_reply(message, plain, html, keyboard)
            if sent is None:
                thread_id = message.message_thread_id if message.is_topic_message is True else None
                sent = await self.bot.send_message(
                    message.chat.id, notice, reply_markup=keyboard, message_thread_id=thread_id
                )
        except Exception:
            self.mute_ledger.abandon_notice(record, token)
            raise
        self.mute_ledger.finish_notice(record, token, sent.message_id)
        return sent

    def _pictures_to_discuss(self, messages: list[Message]) -> tuple[tuple[str, str], ...]:
        """Origin and file ID: first what the member sends, then what they reply to."""
        def of(message: Message, origin: str) -> list[tuple[str, str]]:
            preview = "" if shows_a_picture(message) else "，是视频、动画或文件的预览图"
            return [(origin + preview, picture.file_id) for picture in visible_pictures(message)]

        found = [picture for message in messages for picture in of(message, "当前提问者发来")]
        replied = messages[0].reply_to_message
        if replied is not None:
            author = replied.from_user.full_name if replied.from_user is not None else "群友"
            found += of(replied, f"被回复的消息，作者：{author}")
            found += [
                ("之前聊到的图片", file_id)
                for file_id in self._discussed.get((replied.chat.id, replied.message_id), ())
            ]
        origins: dict[str, str] = {}
        for origin, file_id in found:
            _ = origins.setdefault(file_id, origin)
        return tuple((origin, file_id) for file_id, origin in origins.items())[:MOST_DISCUSSED]

    async def _load_pictures(
        self, message: Message, wanted: tuple[tuple[str, str], ...]
    ) -> tuple[tuple[str, Picture], ...]:
        load = self.download_picture
        if load is None:
            return ()
        results = await asyncio.gather(*(load(file_id) for _, file_id in wanted), return_exceptions=True)
        failures = [type(item).__name__ for item in results if isinstance(item, BaseException)]
        if failures:
            logger.warning(
                "group_reply.picture_unavailable chat_id=%s message_id=%s reasons=%s",
                message.chat.id, message.message_id, ",".join(failures),
            )
        return tuple((origin, item) for (origin, _), item in zip(wanted, results) if isinstance(item, Picture))

    async def handle(self, message: Message) -> None:
        if message.from_user is None:
            return
        if await self._try_handle_checkin(message):
            return
        group_reply_client = self.client
        bot_username = self.bot_username
        if group_reply_client is None:
            return
        self.albums.add(message)
        if not _is_explicit_bot_reply_trigger(
            message, bot_user_id=self.bot_user_id, bot_username=bot_username,
            looks_at_pictures=self.download_picture is not None,
        ):
            return
        previous = self.mute_ledger.find(message.chat.id, message.message_id)
        if previous is not None:
            # A retried update: the punishment was already attempted, so only the notice may be due.
            if not previous.notified:
                _ = await self._send_mute_result(message, await self.mute_ledger.reconcile(previous))
            return
        user_message = _reply_prompt_text(_message_text(message), bot_username)
        wanted: tuple[tuple[str, str], ...] = ()
        if self.download_picture is not None:
            messages = await self.albums.gather(message)
            if messages is None:
                return
            wanted = self._pictures_to_discuss(messages)
        if not user_message:
            if not wanted:
                _ = await message.reply("想问什么？请在 @Bot 后补充具体问题。")
                return
            await self._converse(message, group_reply_client, "", wanted)
            return
        memory_request = _memory_request(user_message)
        if memory_request is not None:
            await self.handle_memory_request(message, *memory_request)
            return
        if self.owner_moderation_service is not None:
            mod_reply = await self.owner_moderation_service.try_handle(message, user_message)
            if mod_reply is not None:
                owner_mute = self.mute_ledger.find(message.chat.id, message.message_id)
                if owner_mute is not None:
                    _ = await self._send_mute_result(
                        message, owner_mute, mod_reply.text_plain, mod_reply.text_html, append_notice=False
                    )
                    return
                _ = await _send_generated_reply(message, mod_reply.text_plain, mod_reply.text_html)
                return
        if self.memory_command_service is not None and (
            self.memory_command_service.has_active_clarification(message.chat.id, message.from_user.id)
            or might_be_memory_command(user_message)
        ):
            cmd_reply = await self.memory_command_service.try_handle(message, user_message)
            if cmd_reply is not None:
                sent_cmd = await message.reply(cmd_reply)
                try:
                    now = datetime.now(timezone.utc).isoformat()
                    if self.bot_user_id is not None:
                        self.repository.upsert_group_message(
                            chat_id=message.chat.id,
                            message_id=sent_cmd.message_id,
                            user_id=self.bot_user_id,
                            display_name=self.bot_username or "Bot",
                            username=self.bot_username,
                            is_bot=True,
                            text=cmd_reply,
                            reply_to_message_id=message.message_id,
                            sent_at=now,
                            now=now,
                        )
                except Exception:
                    logger.exception(
                        "group_reply.memory_command_log_failed chat_id=%s message_id=%s",
                        message.chat.id,
                        message.message_id,
                    )
                return
        await self._converse(message, group_reply_client, user_message, wanted)

    async def _converse(
        self, message: Message, group_reply_client: GroupReplyClient, user_message: str,
        wanted: tuple[tuple[str, str], ...],
    ) -> None:
        """Answer with the model. Without words the pictures are what it is about."""
        if message.from_user is None:
            return
        bot_username = self.bot_username
        dmit_knowledge_group_ids = self.knowledge_group_ids
        replied = message.reply_to_message
        replied_text = _message_text(replied) if replied else None
        repository = self.repository
        now_dt = datetime.now(timezone.utc)
        use_pydantic = hasattr(group_reply_client, "reply_structured")
        conversation = (
            () if use_pydantic else tuple(repository.assistant_context(message.chat.id, message.from_user.id))
        )
        memories = (
            tuple(repository.assistant_memories(message.chat.id, message.from_user.id))
            if repository.assistant_memory_enabled(message.chat.id, message.from_user.id)
            else ()
        )
        knowledge = (
            () if use_pydantic
            else (dmit_knowledge_for_query(user_message) if message.chat.id in dmit_knowledge_group_ids else ())
        )
        self_mute: SelfMuteAction | None = None
        if use_pydantic and user_message and (candidate_self_mute := self._self_mute_action(message)) is not None:
            intent = await self._mute_intent.classify(user_message)
            if intent == "unclear":
                _ = await _send_generated_reply(message, CLARIFICATION)
                return
            if intent == "self":
                stated = requested_minutes(user_message)
                if stated is not None and (stated == "unclear" or not is_mute_length(stated)):
                    _ = await _send_generated_reply(message, DURATION_CLARIFICATION)
                    return
                self_mute = candidate_self_mute
                if stated is not None:
                    self_mute.minutes = stated
        mute_action = self_mute
        thinking_task = asyncio.create_task(self.keep_typing(message))
        formatted_html: str | None = None
        try:
            if use_pydantic:
                from .pydantic_chat import PydanticGroupReplyClient

                assert isinstance(group_reply_client, PydanticGroupReplyClient)
                pictures = await self._load_pictures(message, wanted)
                if not user_message and not pictures:
                    _ = await _send_generated_reply(message, "这张图片我没能打开，可以换一张，或者用文字告诉我。")
                    return
                question = user_message or "（只发了图片，没有文字）"
                if len(pictures) < len(wanted):
                    question += f"\n（另有 {len(wanted) - len(pictures)} 张图片没能打开，你看不到；相关时请如实说明。）"
                replied_from = replied.from_user if replied else None
                request = ReplyRequest(
                    chat_id=message.chat.id,
                    user_id=message.from_user.id,
                    message_id=message.message_id,
                    user_message=question,
                    pictures=pictures,
                    sender_display_name=message.from_user.full_name,
                    sender_username=message.from_user.username,
                    replied_message=replied_text,
                    replied_message_id=replied.message_id if replied else None,
                    replied_author_id=replied_from.id if replied_from else None,
                    replied_author_name=replied_from.full_name if replied_from else None,
                    replied_author_is_bot=bool(
                        replied_from is not None
                        and self.bot_user_id is not None
                        and replied_from.id == self.bot_user_id
                    ),
                    conversation=conversation,
                    memories=memories,
                    knowledge=knowledge,
                    dmit_allowed=message.chat.id in dmit_knowledge_group_ids,
                    self_mute=self_mute,
                    now=now_dt,
                )
                structured = await group_reply_client.reply_structured(request)
                answer = structured.answer
                formatted_html = structured.telegram_html
            else:
                answer = await group_reply_client.reply(
                    user_message,
                    replied_text,
                    conversation=conversation,
                    memories=memories,
                    knowledge=knowledge,
                )
        except Exception:
            logger.exception(
                "group_reply.failed chat_id=%s message_id=%s user_id=%s",
                message.chat.id,
                message.message_id,
                message.from_user.id,
            )
            # The mute may already have landed before the model failed; never leave it unannounced.
            if mute_action is not None and mute_action.record is not None:
                _ = await self._send_mute_result(message, mute_action.record)
            else:
                _ = await _send_generated_reply(message, "抱歉，暂时无法回复，请稍后再试。")
            return
        finally:
            _ = thinking_task.cancel()
            with suppress(asyncio.CancelledError):
                await thinking_task
        if mute_action is not None and mute_action.record is not None:
            sent = await self._send_mute_result(message, mute_action.record, answer, formatted_html)
        else:
            sent = await _send_generated_reply(message, answer, formatted_html)
        if sent is None:
            return
        try:
            if wanted:
                self._discussed[(message.chat.id, sent.message_id)] = tuple(file_id for _, file_id in wanted)
                while len(self._discussed) > 500:
                    _ = self._discussed.popitem(last=False)
            asked = f"[图片] {user_message}".rstrip() if wanted else user_message
            now = datetime.now(timezone.utc).isoformat()
            repository.record_assistant_message(message.chat.id, message.from_user.id, "user", asked, now)
            repository.record_assistant_message(message.chat.id, message.from_user.id, "assistant", answer, now)
            if self.bot_user_id is not None:
                repository.upsert_group_message(
                    chat_id=message.chat.id,
                    message_id=sent.message_id,
                    user_id=self.bot_user_id,
                    display_name=self.bot_username or "Bot",
                    username=self.bot_username,
                    is_bot=True,
                    text=answer,
                    reply_to_message_id=message.message_id,
                    sent_at=now,
                    now=now,
                )
        except Exception:
            # The user already received the reply. A history-write outage must not
            # turn this completed Telegram action into a webhook retry and duplicate it.
            logger.exception(
                "group_reply.history_record_failed chat_id=%s message_id=%s user_id=%s",
                message.chat.id,
                message.message_id,
                message.from_user.id,
            )
        logger.info(
            "group_reply.sent chat_id=%s message_id=%s user_id=%s trigger=%s",
            message.chat.id,
            message.message_id,
            message.from_user.id,
            "mention"
            if bot_username and f"@{bot_username.casefold()}" in _message_text(message).casefold()
            else "wake_word"
            if any(_message_text(message).strip().startswith(word) for word in BOT_WAKE_WORDS)
            else "reply",
        )

    async def handle_personal_memory_command(self, message: Message, raw_args: str) -> None:
        """Self-service personal memory & public profile controls scoped strictly to sender."""
        if message.from_user is None:
            return
        chat_id = message.chat.id
        user_id = message.from_user.id
        now = datetime.now(timezone.utc).isoformat()
        parts = raw_args.strip().split(maxsplit=1)
        sub = parts[0].casefold() if parts else "help"
        rest = parts[1].strip() if len(parts) == 2 else ""

        if sub == "optin":
            self.repository.set_user_auto_extract(chat_id, user_id, True, now)
            _ = await message.reply("已开启个人记忆自动提炼候选。提炼结果会先进入待确认状态，不会自动生效。")
            return
        if sub == "optout":
            self.repository.set_user_auto_extract(chat_id, user_id, False, now)
            _ = await message.reply("已关闭个人记忆自动提炼，并已撤销未确认候选。")
            return
        if sub == "clear":
            deleted = self.repository.revoke_all_user_memories(chat_id, user_id, now)
            _ = await message.reply(f"已清除你在本群的 {deleted} 条个人记忆及待确认候选。")
            return
        if sub == "list":
            confirmed = self.repository.list_memories(
                chat_id, scope="user", user_id=user_id, status="confirmed", now_iso=now, limit=20
            )
            candidates = self.repository.list_memories(
                chat_id, scope="user", user_id=user_id, status="candidate", now_iso=now, limit=10
            )
            opt_in = self.repository.get_user_memory_opt_in(chat_id, user_id)
            auto_state = "开启" if (opt_in and opt_in.auto_extract_enabled) else "关闭"
            lines = [f"本群个人记忆（自动提炼：{auto_state}）："]
            if confirmed:
                lines.append("已确认：")
                lines.extend(f"- #{m.id} {m.content}" for m in confirmed)
            else:
                lines.append("已确认：无")
            if candidates:
                lines.append("待确认候选（可用 /my_memory confirm <ID> 确认或 delete <ID> 删除）：")
                lines.extend(f"- #{m.id} {m.content}" for m in candidates)
            _ = await message.reply("\n".join(lines)[:3000])
            return
        if sub == "remember" and rest:
            if _is_sensitive_memory(rest):
                _ = await message.reply("为保护安全，不会保存密码、密钥、Token 或订阅链接。")
                return
            mem_id = self.repository.create_memory_record(
                chat_id=chat_id,
                user_id=user_id,
                scope="user",
                memory_key="explicit",
                content=rest[:400],
                source_message_id=message.message_id,
                source_author_id=user_id,
                source_excerpt=rest[:160],
                confirmation_type="explicit_user",
                status="confirmed",
                now=now,
            )
            _ = await message.reply(f"已保存个人记忆 #{mem_id}。")
            return
        if sub == "confirm" and rest.isdigit():
            ok = self.repository.confirm_memory_record(
                int(rest), chat_id, "explicit_user", now, user_id=user_id
            )
            _ = await message.reply("已确认该条个人记忆。" if ok else "未找到可确认的个人候选记忆。")
            return
        if sub == "delete" and rest.isdigit():
            ok = self.repository.revoke_memory_record(int(rest), chat_id, now, user_id=user_id)
            _ = await message.reply("已删除该条个人记忆。" if ok else "未找到对应的个人记忆。")
            return
        if sub == "update":
            upd = rest.split(maxsplit=1)
            if len(upd) == 2 and upd[0].isdigit() and upd[1].strip():
                if _is_sensitive_memory(upd[1]):
                    _ = await message.reply("为保护安全，不会保存密码、密钥、Token 或订阅链接。")
                    return
                new_id = self.repository.supersede_user_memory(
                    int(upd[0]), chat_id, user_id, upd[1].strip(), now
                )
                _ = await message.reply(
                    f"已更正个人记忆，新版本编号 #{new_id}。" if new_id is not None else "未找到可更正的个人记忆。"
                )
                return
        if sub == "profile":
            prof = rest.split(maxsplit=1)
            allowed_fields = {"nickname", "intro", "tech_stack"}
            if len(prof) == 2 and prof[0].casefold() in allowed_fields:
                field_name = prof[0].casefold()
                if _is_sensitive_memory(prof[1]):
                    _ = await message.reply("为保护安全，公开档案不保存密码、密钥或链接。")
                    return
                self.repository.update_member_public_profile(chat_id, user_id, field_name, prof[1].strip(), now)
                _ = await message.reply(f"已更新本人公开档案字段 {field_name}。")
                return
        _ = await message.reply(
            "\n".join((
                "个人记忆用法：",
                "/my_memory list — 查看我的记忆与候选",
                "/my_memory remember <内容> — 手动保存一条",
                "/my_memory confirm <ID> — 确认候选记忆",
                "/my_memory update <ID> <新内容> — 更正记忆",
                "/my_memory delete <ID> — 删除一条记忆",
                "/my_memory clear — 清空我在本群的全部个人记忆",
                "/my_memory optin / optout — 开启或关闭自动提炼候选",
                "/my_memory profile <nickname|intro|tech_stack> <内容> — 设置公开档案",
            ))
        )

    async def handle_group_memory_command(self, message: Message, raw_args: str) -> None:
        """Admin-only management of confirmed group memories and extracted candidates."""
        if message.from_user is None:
            return
        chat_id = message.chat.id
        now = datetime.now(timezone.utc).isoformat()
        parts = raw_args.strip().split(maxsplit=1)
        sub = parts[0].casefold() if parts else "list"
        rest = parts[1].strip() if len(parts) == 2 else ""

        if sub == "add" and rest:
            if _is_sensitive_memory(rest):
                _ = await message.reply("为保护安全，群记忆不保存密钥、Token 或订阅链接。")
                return
            mem_id = self.repository.create_memory_record(
                chat_id=chat_id,
                user_id=None,
                scope="group",
                memory_key="admin_note",
                content=rest[:400],
                source_message_id=message.message_id,
                source_author_id=message.from_user.id,
                source_excerpt=rest[:160],
                confirmation_type="admin_confirmed",
                status="confirmed",
                now=now,
            )
            _ = await message.reply(f"已确认并保存群公共记忆 #{mem_id}。")
            return
        if sub == "confirm" and rest.isdigit():
            ok = self.repository.confirm_memory_record(int(rest), chat_id, "admin_confirmed", now)
            _ = await message.reply("已确认该条群记忆。" if ok else "未找到待确认的群记忆候选。")
            return
        if sub in {"reject", "revoke", "delete"} and rest.isdigit():
            ok = self.repository.revoke_memory_record(int(rest), chat_id, now)
            _ = await message.reply("已撤销/拒绝该条群记忆。" if ok else "未找到对应的群记忆。")
            return
        if sub == "pending":
            pending = self.repository.list_memories(
                chat_id, scope="group", status="candidate", now_iso=now, limit=10
            )
            if not pending:
                _ = await message.reply("本群暂无待确认的群体记忆候选。")
                return
            for item in pending[:5]:
                kb = InlineKeyboardMarkup(
                    inline_keyboard=[[
                        InlineKeyboardButton(text="✅ 确认入库", callback_data=f"gmem:confirm:{item.id}"),
                        InlineKeyboardButton(text="❌ 拒绝", callback_data=f"gmem:reject:{item.id}"),
                    ]]
                )
                src = f"（来源消息 #{item.source_message_id}）" if item.source_message_id else ""
                _ = await message.reply(f"群记忆候选 #{item.id}{src}：\n{item.content}", reply_markup=kb)
            return
        confirmed = self.repository.list_memories(
            chat_id, scope="group", status="confirmed", now_iso=now, limit=20
        )
        if not confirmed:
            _ = await message.reply(
                "本群暂无已确认公共记忆。\n用法：/group_memory add <内容> | pending | confirm <ID> | revoke <ID>"
            )
            return
        lines = ["本群已确认公共记忆："] + [f"- #{m.id} {m.content}" for m in confirmed]
        _ = await message.reply("\n".join(lines)[:3000])

    async def handle_day_summary_command(self, message: Message, date_arg: str) -> None:
        """Run bounded paginated full-day discussion summary when Pydantic AI backend is active."""
        from .pydantic_chat import PydanticGroupReplyClient

        if not isinstance(self.client, PydanticGroupReplyClient):
            _ = await message.reply("全天讨论总结需要启用 Pydantic AI 聊天后端（CHAT_BACKEND=pydantic_ai）。")
            return
        thinking_task = asyncio.create_task(self.keep_typing(message))
        try:
            report = await self.client.summarize_day_discussions(
                message.chat.id,
                date_str=date_arg.strip() or "today",
            )
        except Exception:
            logger.exception("group_reply.day_summary_failed chat_id=%s", message.chat.id)
            _ = await _send_generated_reply(message, "抱歉，生成讨论总结时超时或失败，请稍后再试。")
            return
        finally:
            _ = thinking_task.cancel()
            with suppress(asyncio.CancelledError):
                await thinking_task
        _ = await _send_generated_reply(message, report.summary, report.telegram_html)
