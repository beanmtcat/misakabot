from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timezone

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import CallbackQuery

from ..domain import Action, ReviewStatus
from ..mute_ledger import MemberBusyError, MuteLedger
from ..repository import OutstandingBan, edited_content_notice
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
        if target_user_id is None:
            _ = await callback.answer("该审核已处理或不再待审核。", show_alert=True)
            return
        ledger = MuteLedger(service.repository)
        try:
            # From the claim to the stored result, in turn with every other action on this member: a
            # restore on the audit page or an /unban must not end up between the ban and its record,
            # nor may "allow" while the audit page is still banning for the same message.
            async with ledger.member_lock(chat_id, target_user_id, wait_seconds=10.0, settled=False) as lock:
                await decide(
                    callback, chat_id, callback.message.message_id, decision, event_id, lambda: ledger.confirm(lock)
                )
        except MemberBusyError:
            _ = await callback.answer("正在处理该用户的另一项操作，请稍后再试。", show_alert=True)

    async def decide(
        callback: CallbackQuery, chat_id: int, review_message_id: int, decision: str, event_id: int,
        still_ours: Callable[[], None],
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        target = service.repository.claim_moderation_review(
            event_id, chat_id, now, review_message_id=review_message_id, take_over=True
        )
        if target is None:
            _ = await callback.answer("该审核已处理或不再待审核。", show_alert=True)
            return
        outstanding = service.repository.outstanding_ban(event_id, chat_id)
        if decision == "allow" and outstanding is not OutstandingBan.NONE:
            service.repository.reopen_moderation_review(
                event_id, chat_id, now, expected_version=target.content_version, claim=target.claim
            )
            # Allowing is about the message only; it must not look as if the member were restored.
            _ = await callback.answer(
                "未放行：该成员已因本条消息被封禁，尚未恢复。请在审计页恢复成员或再次确认封禁；仅解除封禁可用 /unban。"
                if outstanding is OutstandingBan.STANDS
                else "未放行：Telegram 是否仍封禁该成员尚不明确。请在审计页恢复成员或再次确认封禁。",
                show_alert=True,
            )
            return

        def edited_notice(*, banned: bool) -> str:
            return edited_content_notice(service.repository.edited_content(event_id, chat_id), banned=banned)

        def confirm_turn() -> None:
            """The requests can take so long that somebody else has acted since: then store nothing."""
            try:
                still_ours()
            except MemberBusyError:
                service.repository.reopen_moderation_review(
                    event_id, chat_id, now, expected_version=target.content_version, claim=target.claim
                )
                raise

        if decision == "ban":
            source_deleted = True
            if outstanding is not OutstandingBan.STANDS:
                announced = service.repository.begin_ban(event_id, chat_id)
                try:
                    await service.gateway.ban_member(chat_id, target.user_id)
                except Exception as error:
                    refused = isinstance(error, (TelegramBadRequest, TelegramForbiddenError))
                    if refused and announced:
                        confirm_turn()
                        service.repository.cancel_ban(event_id, chat_id)
                    service.repository.reopen_moderation_review(
                        event_id, chat_id, now, expected_version=target.content_version, claim=target.claim
                    )
                    logger.exception(
                        "moderation.review_ban_failed event_id=%s chat_id=%s target_user_id=%s",
                        event_id, chat_id, target.user_id,
                    )
                    _ = await callback.answer(
                        "封禁失败，审核已恢复为待处理。" if refused
                        else "未能确认 Telegram 是否已封禁，审核已恢复为待处理，请重新确认封禁。",
                        show_alert=True,
                    )
                    return
                confirm_turn()
                # At once: the member is banned, whatever becomes of the message and its review.
                service.repository.block_user(target.user_id, "管理员确认广告", now, banned_for=(event_id, chat_id))
            if service.repository.moderation_event_version(event_id, chat_id) != target.content_version:
                # Nobody has seen what would be deleted now.
                logger.warning(
                    "moderation.review_edited_during_ban event_id=%s chat_id=%s version=%s",
                    event_id, chat_id, target.content_version,
                )
                _ = await callback.answer(
                    f"已封禁该用户。消息在处理期间被编辑，未删除；{edited_notice(banned=True)}。", show_alert=True
                )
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
            confirm_turn()
            completed = service.repository.complete_moderation_review(
                event_id, chat_id, callback.from_user.id,
                Action.PERMANENT_BAN, ReviewStatus.CONFIRMED, now,
                expected_version=target.content_version, claim=target.claim,
            )
            if not completed:
                logger.warning(
                    "moderation.review_version_superseded event_id=%s chat_id=%s version=%s decision=ban",
                    event_id, chat_id, target.content_version,
                )
                _ = await callback.answer(
                    f"已封禁该用户。消息在删除期间被编辑，可能已被删除；{edited_notice(banned=True)}。", show_alert=True
                )
                return
            # Only now: a newer version keeps its place in the group context until it is decided about.
            _ = service.repository.invalidate_group_message(chat_id, target.message_id, "invalidated", now)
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
                expected_version=target.content_version, claim=target.claim,
            )
            if not completed:
                logger.warning(
                    "moderation.review_version_superseded event_id=%s chat_id=%s version=%s decision=allow",
                    event_id, chat_id, target.content_version,
                )
                _ = await callback.answer(f"未放行：消息已被编辑，{edited_notice(banned=False)}。", show_alert=True)
                return
            replacement = "✅ 管理员已放行。"
            callback_text = "已放行，提示将在 1 分钟后删除。"
            if service.repository.is_user_blocked(target.user_id):  # for something else
                replacement = "✅ 管理员已放行本条消息；该成员仍在封禁名单中。"
                callback_text = "仅放行了本条消息，该成员仍在封禁名单中。"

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
