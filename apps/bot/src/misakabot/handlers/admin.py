from __future__ import annotations

import logging

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import Message

from ..mute_ledger import MemberBusyError, MuteLedger
from ..repository import AuditRepository
from ..telegram_gateway import TelegramGateway

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


class AdminActions:
    """Shared authorization and unban operations for commands and callbacks."""

    def __init__(
        self, gateway: TelegramGateway, repository: AuditRepository, admin_user_ids: frozenset[int]
    ) -> None:
        self.gateway: TelegramGateway = gateway
        self.repository: AuditRepository = repository
        self.admin_user_ids: frozenset[int] = admin_user_ids

    async def is_authorized_admin(self, chat_id: int, user_id: int) -> bool:
        # Group moderation must be decided by administrators of that specific
        # Telegram group.  A configured Bot operator is not an authorization
        # bypass for a group where they are not an administrator.
        return await self.gateway.is_group_administrator(chat_id, user_id)

    async def perform_admin_unban(
        self, message: Message, target_user_id: int, actor_user_id: int
    ) -> None:
        gateway = self.gateway
        try:
            # In turn with the Bot's own removals: one that still waits then sees that the block is gone.
            ledger = MuteLedger(self.repository)
            async with ledger.member_lock(
                message.chat.id, target_user_id, wait_seconds=30.0, settled=False
            ) as lock:
                doubted = self.repository.doubt_bans(message.chat.id, target_user_id)
                try:
                    await gateway.unban_member(message.chat.id, target_user_id)
                except (TelegramBadRequest, TelegramForbiddenError):  # refused, so nothing has changed
                    ledger.confirm(lock)
                    self.repository.trust_bans(message.chat.id, doubted)
                    raise
                ledger.confirm(lock)  # after a very slow request the result may be somebody else's by now
                local_indicator_removed = self.repository.unblock_user(target_user_id, message.chat.id)
        except MemberBusyError:
            _ = await message.answer("正在处理该用户的另一项操作，尚未解除封禁，请稍后再试。")
            return
        logger.warning(
            "admin_unban.completed chat_id=%s actor_user_id=%s target_user_id=%s local_indicator_removed=%s",
            message.chat.id,
            actor_user_id,
            target_user_id,
            local_indicator_removed,
        )
        _ = await message.answer("已解除 Telegram 封禁和本地黑名单。请让该用户重新申请入群以接收验证。")
