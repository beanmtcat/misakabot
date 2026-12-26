"""Finish what an outage or a restart left open: unknown outcomes and undelivered notices.

This never mutes anybody. It reads the member's state to settle a record, then sends the
missing notice or corrects one that could only say "unknown".
"""

from __future__ import annotations

import logging
from datetime import timedelta

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import ReplyParameters

from .chat_mute import mute_notice, mute_release_keyboard
from .mute_ledger import MuteLedger, MuteRecord

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


class MuteRecovery:
    def __init__(self, bot: Bot, ledger: MuteLedger, allowed_group_ids: frozenset[int]) -> None:
        self._allowed_group_ids: frozenset[int] = allowed_group_ids
        self._bot: Bot = bot
        self._ledger: MuteLedger = ledger

    async def run_once(self) -> None:
        for record in self._ledger.unresolved(self._allowed_group_ids):
            try:
                if self._ledger.begin_settling(record):
                    _ = await self._ledger.reconcile(record)
            except Exception:
                logger.exception("mute_recovery.settle_failed record_id=%s", record.id)
        for record in self._ledger.owed_notices(self._allowed_group_ids):
            try:
                if self._ledger.begin_notifying(record):
                    await self._deliver(record)
            except Exception:
                logger.exception("mute_recovery.notice_failed record_id=%s", record.id)

    async def _deliver(self, record: MuteRecord) -> None:
        token = self._ledger.claim_notice(record)
        if token is None:
            return
        try:
            message_id = await self._correct(record) or await self._send(record)
        except Exception as error:
            self._ledger.abandon_notice(record, token)
            if isinstance(error, TelegramRetryAfter):
                self._ledger.postpone_notice(record, timedelta(seconds=error.retry_after))
            raise
        self._ledger.finish_notice(record, token, message_id)

    async def _correct(self, record: MuteRecord) -> int | None:
        if record.notice_message_id is None:
            return None
        try:
            _ = await self._bot.edit_message_text(
                mute_notice(record, self._ledger.now()), chat_id=record.chat_id, message_id=record.notice_message_id,
                reply_markup=mute_release_keyboard(record, self._ledger.now()),
            )
        except TelegramBadRequest as error:
            if "message is not modified" not in str(error).casefold():
                logger.info("mute_recovery.edit_rejected record_id=%s reason=%s", record.id, error)
                return None  # deleted or no longer editable: say it in a new message
        return record.notice_message_id

    async def _send(self, record: MuteRecord) -> int:
        sent = await self._bot.send_message(
            record.chat_id, mute_notice(record, self._ledger.now()),
            reply_markup=mute_release_keyboard(record, self._ledger.now()),
            reply_parameters=ReplyParameters(
                message_id=record.trigger_message_id, allow_sending_without_reply=True
            ),
        )
        return sent.message_id
