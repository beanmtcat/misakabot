from __future__ import annotations

import logging
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery

from ..domain import Action, ReviewStatus
from ..mute_ledger import MemberBusyError, MuteLedger
from ..service import ModerationService
from .admin import AdminActions

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


def build_moderation_router(
    service: ModerationService,
    allowed_group_ids: frozenset[int],
    admin: AdminActions,
) -> Router:
    router = Router(name="moderation")

    async def resolve_moderation_review(callback: CallbackQuery) -> None:
        if callback.message is None or not callback.data:
            return
        chat_id = callback.message.chat.id
        if chat_id not in allowed_group_ids or not await admin.is_authorized_admin(chat_id, callback.from_user.id):
            _ = await callback.answer("仅本群管理员可处理。", show_alert=True)
            return
        try:
            _, decision, event_value = callback.data.split(":", 2)
            event_id = int(event_value)
        except (TypeError, ValueError):
            _ = await callback.answer("审核操作无效。", show_alert=True)
            return
        if decision not in {"ban", "allow"}:
            _ = await callback.answer("审核操作无效。", show_alert=True)
            return

        target_user_id = service.repository.moderation_target_user(event_id, chat_id)
        if decision == "allow" or target_user_id is None:
            await decide(callback, chat_id, callback.message.message_id, decision, event_id)
            return
        try:
            # From the claim to the stored result, in turn with every other action on this member: a
            # restore on the audit page or an /unban must not end up between the ban and its record.
            async with MuteLedger(service.repository).member_lock(
                chat_id, target_user_id, wait_seconds=10.0, settled=False
            ):
                await decide(callback, chat_id, callback.message.message_id, decision, event_id)
        except MemberBusyError:
            _ = await callback.answer("正在处理该用户的另一项操作，请稍后再试。", show_alert=True)

    async def decide(
        callback: CallbackQuery, chat_id: int, review_message_id: int, decision: str, event_id: int
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        target = service.repository.claim_moderation_review(
            event_id, chat_id, now, review_message_id=review_message_id
        )
        if target is None:
            _ = await callback.answer("该审核已处理或不再待审核。", show_alert=True)
            return

        if decision == "ban":
            source_deleted = True
            try:
                await service.gateway.ban_member(chat_id, target.user_id)
            except Exception:
                service.repository.reopen_moderation_review(
                    event_id, chat_id, now, expected_version=target.content_version
                )
                logger.exception(
                    "moderation.review_ban_failed event_id=%s chat_id=%s target_user_id=%s",
                    event_id, chat_id, target.user_id,
                )
                _ = await callback.answer("封禁失败，审核已恢复为待处理。", show_alert=True)
                return
            try:
                await service.gateway.delete_message(chat_id, target.message_id)
            except TelegramBadRequest as error:
                source_deleted = False
                if "message to delete not found" in str(error).casefold():
                    logger.info(
                        (
                            "moderation.review_source_already_absent "
                            "event_id=%s chat_id=%s message_id=%s"
                        ),
                        event_id,
                        chat_id,
                        target.message_id,
                    )
                else:
                    logger.exception(
                        (
                            "moderation.review_source_delete_failed "
                            "event_id=%s chat_id=%s message_id=%s"
                        ),
                        event_id,
                        chat_id,
                        target.message_id,
                    )
            except Exception:
                source_deleted = False
                # The account is already banned; leave the audit decision final even if Telegram
                # no longer permits deletion of the original post.
                logger.exception(
                    "moderation.review_source_delete_failed event_id=%s chat_id=%s message_id=%s",
                    event_id, chat_id, target.message_id,
                )
            service.repository.block_user(target.user_id, "管理员确认广告", now)
            _ = service.repository.invalidate_group_message(chat_id, target.message_id, "invalidated", now)
            completed = service.repository.complete_moderation_review(
                event_id, chat_id, callback.from_user.id,
                Action.PERMANENT_BAN, ReviewStatus.CONFIRMED, now,
                expected_version=target.content_version,
            )
            if not completed:
                logger.warning(
                    "moderation.review_version_superseded event_id=%s chat_id=%s version=%s decision=ban",
                    event_id, chat_id, target.content_version,
                )
                _ = await callback.answer("消息已更新为新版本，旧卡裁决未覆盖新版本状态。", show_alert=True)
                return
            replacement = "🚫 管理员已确认广告，账号已封禁。"
            callback_text = (
                "已封禁并移除原消息。"
                if source_deleted
                else "已封禁；原消息已不存在或无法删除。"
            )
        else:
            completed = service.repository.complete_moderation_review(
                event_id, chat_id, callback.from_user.id,
                Action.ALLOW, ReviewStatus.FALSE_POSITIVE, now,
                expected_version=target.content_version,
            )
            if not completed:
                logger.warning(
                    "moderation.review_version_superseded event_id=%s chat_id=%s version=%s decision=allow",
                    event_id, chat_id, target.content_version,
                )
                _ = await callback.answer("消息已更新为新版本，请以最新审核卡为准。", show_alert=True)
                return
            replacement = "✅ 管理员已放行。"
            callback_text = "已放行，提示将在 1 分钟后删除。"

        try:
            await service.gateway.replace_moderation_review(
                chat_id,
                review_message_id,
                replacement,
                target.user_id if decision == "ban" else None,
            )
            if decision == "allow":
                await service.gateway.schedule_message_deletion(chat_id, review_message_id, 60)
        except Exception:
            logger.exception(
                "moderation.review_card_replace_failed event_id=%s chat_id=%s review_message_id=%s",
                event_id, chat_id, review_message_id,
            )
        _ = await callback.answer(callback_text)

    _ = router.callback_query.register(resolve_moderation_review, F.data.startswith("moderation_review:"))

    return router
