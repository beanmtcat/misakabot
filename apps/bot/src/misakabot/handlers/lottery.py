from __future__ import annotations

import logging
import re

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from ..lottery import (
    CLAIM_CALLBACK_PREFIX,
    JOIN_CALLBACK_PREFIX,
    LotteryError,
    LotteryService,
    parse_lottery_command,
)
from ..service import ModerationService
from .admin import AdminActions

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

_NOTICE_SECONDS = 60

# With "<lottery>-<user>" it continues the list after that entry. Both are kept within BIGINT.
_NOTIFY_RE = re.compile(r"notify(?:\s+([0-9]{1,15})-([0-9]{1,15}))?", re.IGNORECASE)


def build_lottery_router(
    service: ModerationService,
    allowed_group_ids: frozenset[int],
    admin: AdminActions,
    lottery: LotteryService,
) -> Router:
    router = Router(name="lottery")

    async def lottery_command(message: Message) -> None:
        if (
            message.from_user is None
            or message.from_user.is_bot
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id not in allowed_group_ids
        ):
            return
        if not await admin.is_authorized_admin(message.chat.id, message.from_user.id):
            # Moderated like any message, then removed silently.
            raise SkipHandler()
        argument = ((message.text or "").split(maxsplit=1)[1:] or [""])[0].strip()

        async def show_notice(text: str) -> None:
            notice = await message.reply(text)
            await service.gateway.schedule_message_deletion(
                message.chat.id, notice.message_id, _NOTICE_SECONDS
            )

        notify = _NOTIFY_RE.fullmatch(argument)
        if notify is not None:
            after = (int(notify[1]), int(notify[2])) if notify[1] else None
            await show_notice(await lottery.retry_failed_notices(message.chat.id, after))
            return
        try:
            if argument.casefold() == "cancel":
                await lottery.cancel(message.chat.id, message.from_user.id, command_id=message.message_id)
            elif argument.casefold() == "repost":
                await lottery.repost(message.chat.id, command_id=message.message_id)
            else:
                await lottery.create(
                    message.chat.id, message.from_user.id, parse_lottery_command(argument),
                    command_id=message.message_id,
                )
        except LotteryError as error:
            await show_notice(str(error))
            return
        try:
            await service.gateway.delete_message(message.chat.id, message.message_id)
        except Exception as error:
            logger.info("lottery.command_delete_failed chat_id=%s reason=%s", message.chat.id, error)

    _ = router.message.register(lottery_command, Command("lottery"))

    async def lottery_button(callback: CallbackQuery) -> None:
        data = callback.data or ""
        prefix = JOIN_CALLBACK_PREFIX if data.startswith(JOIN_CALLBACK_PREFIX) else CLAIM_CALLBACK_PREFIX
        raw_id = data.removeprefix(prefix)
        if (
            callback.message is None
            or callback.message.chat.id not in allowed_group_ids
            # Modified clients can send arbitrary callback data; keep ids within BIGINT.
            or not (raw_id.isascii() and raw_id.isdigit() and len(raw_id) <= 15)
        ):
            _ = await callback.answer("抽奖操作无效。", show_alert=True)
            return
        chat_id, user = callback.message.chat.id, callback.from_user
        if prefix == JOIN_CALLBACK_PREFIX:
            text = await lottery.join(
                int(raw_id), chat_id, user.id, user.full_name, user.username, callback.message.message_id
            )
        else:
            text, newly_claimed = await lottery.claim(
                int(raw_id), chat_id, user.id, callback.message.message_id, (user.full_name, user.username)
            )
            try:
                _ = await callback.answer(text, show_alert=True)
            finally:
                # The claim is already stored, so publish it even if the popup expired.
                if newly_claimed:
                    await lottery.publish_claim(int(raw_id))
            return
        _ = await callback.answer(text, show_alert=True)

    _ = router.callback_query.register(
        lottery_button,
        F.data.startswith(JOIN_CALLBACK_PREFIX) | F.data.startswith(CLAIM_CALLBACK_PREFIX),
    )
    return router
