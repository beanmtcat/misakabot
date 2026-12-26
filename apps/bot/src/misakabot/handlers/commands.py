from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode

from aiogram import F, Router
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramForbiddenError
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from ..chat_mute import MUTE_RELEASE_CALLBACK_PREFIX
from ..mute_ledger import VerificationPendingError
from ..group_reply import GroupReplyService
from ..join_guard import JoinGuardMode
from ..onboarding import OnboardingService
from ..service import ModerationService
from .admin import AdminActions

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


SINGAPORE_TIMEZONE = timezone(timedelta(hours=8), name="Asia/Singapore")
MANAGEMENT_COMMANDS = frozenset({"audit", "unban", "join_guard", "memory", "group_memory", "summary", "lottery"})


def _command(message: Message, bot_username: str | None) -> tuple[str, str]:
    """The command for this Bot that a message or caption begins with, and what follows it."""
    parts = (message.text or message.caption or "").split(maxsplit=1)
    if not parts or not parts[0].startswith("/"):
        return "", ""
    command, _, mention = parts[0][1:].partition("@")
    if mention and (not bot_username or mention.casefold() != bot_username.casefold()):
        return "", ""
    return command.casefold(), parts[1] if len(parts) == 2 else ""


def is_management_command(message: Message, bot_username: str | None) -> bool:
    """Recognize this Bot's admin-only commands, including ``/cmd@ThisBot``."""
    return _command(message, bot_username)[0] in MANAGEMENT_COMMANDS


def personal_memory_arguments(message: Message, bot_username: str | None) -> str | None:
    """What follows /my_memory. Everybody may use it, so it is carried out only after the review."""
    command, arguments = _command(message, bot_username)
    return arguments if command == "my_memory" else None


def format_join_guard_expiry(defense_until: datetime | None) -> str:
    if defense_until is None:
        return ""
    local_expiry = defense_until.astimezone(SINGAPORE_TIMEZONE)
    return f"\n预计结束（新加坡时间）：{local_expiry.strftime('%Y-%m-%d %H:%M:%S')}"


def build_command_router(
    service: ModerationService,
    onboarding: OnboardingService,
    allowed_group_ids: frozenset[int],
    admin: AdminActions,
    replies: GroupReplyService,
    audit_web_app_url: str,
) -> Router:
    router = Router(name="commands")
    is_authorized_admin = admin.is_authorized_admin
    perform_admin_unban = admin.perform_admin_unban
    handle_memory_request = replies.handle_memory_request

    async def start_private_chat(message: Message) -> None:
        if message.chat.type != "private":
            # Group messages must still reach moderation.
            raise SkipHandler()
        _ = await message.answer("本 Bot 不提供私聊对话，请在已启用群组中 @我或回复我的消息。")

    _ = router.message.register(start_private_chat, Command("start"))

    async def unban_member_command(message: Message) -> None:
        if (
            message.from_user is None
            or message.from_user.is_bot
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id not in allowed_group_ids
        ):
            return
        if not await is_authorized_admin(message.chat.id, message.from_user.id):
            logger.warning(
                "admin_unban.denied chat_id=%s actor_user_id=%s",
                message.chat.id,
                message.from_user.id,
            )
            # Non-admin commands are moderated like any message, then removed silently.
            raise SkipHandler()
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) == 2:
            try:
                target_user_id = int(parts[1].strip())
            except ValueError:
                _ = await message.answer("用户 ID 必须是数字；或直接回复该用户消息后发送 /unban。")
                return
        elif message.reply_to_message and message.reply_to_message.from_user:
            posted_as = message.reply_to_message.sender_chat
            target_user_id = message.reply_to_message.from_user.id if posted_as is None else posted_as.id
        else:
            _ = await message.answer("直接回复目标用户的消息发送 /unban，或使用 /unban <Telegram 用户 ID>。")
            return
        await perform_admin_unban(message, target_user_id, message.from_user.id)

    _ = router.message.register(unban_member_command, Command("unban"))

    async def open_audit_command(message: Message) -> None:
        if (
            message.from_user is None
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id not in allowed_group_ids
        ):
            return
        if not await is_authorized_admin(message.chat.id, message.from_user.id):
            logger.warning(
                "audit_open.denied chat_id=%s actor_user_id=%s",
                message.chat.id,
                message.from_user.id,
            )
            raise SkipHandler()
        if not audit_web_app_url:
            _ = await message.answer("审计页面尚未配置 AUDIT_WEB_APP_URL。")
            return
        separator = "&" if "?" in audit_web_app_url else "?"
        audit_query = urlencode({
            'chat_id': message.chat.id,
            # Display-only context. The API still authorizes strictly by chat_id.
            'chat_title': message.chat.title or str(message.chat.id),
        })
        audit_url = f"{audit_web_app_url}{separator}{audit_query}"
        try:
            await service.gateway.send_private_audit_link(message.from_user.id, audit_url)
        except TelegramForbiddenError:
            _ = await message.answer("请先私聊 Bot 并发送 /start，再回到此群发送 /audit。")
            return
        await service.gateway.delete_message(message.chat.id, message.message_id)
        logger.info(
            "audit_open.sent_privately chat_id=%s actor_user_id=%s",
            message.chat.id,
            message.from_user.id,
        )

    _ = router.message.register(open_audit_command, Command("audit"))

    async def join_guard_command(message: Message) -> None:
        if (
            message.from_user is None
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id not in allowed_group_ids
        ):
            return
        if not await is_authorized_admin(message.chat.id, message.from_user.id):
            logger.warning(
                "join_guard.command_denied chat_id=%s actor_user_id=%s",
                message.chat.id,
                message.from_user.id,
            )
            raise SkipHandler()
        argument = ((message.text or "").split(maxsplit=1)[1:] or [""])[0].strip().casefold()
        requested_mode = {
            "auto": JoinGuardMode.NORMAL,
            "off": JoinGuardMode.NORMAL,
            "high": JoinGuardMode.PERMANENT_HIGH,
            "on": JoinGuardMode.PERMANENT_HIGH,
            "lockdown": JoinGuardMode.PERMANENT_LOCKDOWN,
        }.get(argument)
        if argument and requested_mode is None:
            _ = await message.answer("用法：/join_guard、/join_guard auto、/join_guard high、/join_guard lockdown")
            return
        if requested_mode is not None:
            onboarding.set_join_guard_mode(message.chat.id, requested_mode)
        mode, defense_until = onboarding.join_guard_status(message.chat.id)
        labels = {
            JoinGuardMode.NORMAL: "自动防护（当前正常）",
            JoinGuardMode.HIGH: "自动高防",
            JoinGuardMode.LOCKDOWN: "自动完全封锁",
            JoinGuardMode.PERMANENT_HIGH: "手动高防",
            JoinGuardMode.PERMANENT_LOCKDOWN: "手动完全封锁",
        }
        expiry = format_join_guard_expiry(defense_until)
        _ = await message.answer(f"当前入群防护：{labels[mode]}{expiry}")

    _ = router.message.register(join_guard_command, Command("join_guard"))

    async def memory_command(message: Message) -> None:
        if (
            message.from_user is None
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id not in allowed_group_ids
        ):
            return
        if not await is_authorized_admin(message.chat.id, message.from_user.id):
            logger.info(
                "memory.command_ignored_non_admin chat_id=%s actor_user_id=%s",
                message.chat.id,
                message.from_user.id,
            )
            raise SkipHandler()
        argument = ((message.text or "").split(maxsplit=1)[1:] or [""])[0].strip().casefold()
        action = {"on": "enable", "off": "disable", "clear": "clear"}.get(argument, "help")
        await handle_memory_request(message, action)

    _ = router.message.register(memory_command, Command("memory"))

    def is_addressed_memory_command(message: Message) -> bool:
        return replies.addressed_memory_action(message) is not None

    async def addressed_memory_command(message: Message) -> None:
        if (
            message.from_user is None
            or message.from_user.is_bot
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id not in allowed_group_ids
        ):
            return
        if not await is_authorized_admin(message.chat.id, message.from_user.id):
            raise SkipHandler()
        action = replies.addressed_memory_action(message)
        if action is not None:
            await handle_memory_request(message, action)

    _ = router.message.register(addressed_memory_command, is_addressed_memory_command)

    async def unban_member_button(callback: CallbackQuery) -> None:
        if callback.message is None:
            return
        if not isinstance(callback.message, Message):
            # Telegram can deliver a callback for an inaccessible/expired message.
            # It has chat metadata but cannot be used for reply/answer operations.
            _ = await callback.answer("原管理消息已不可访问，请在群内使用 /unban。", show_alert=True)
            return
        if callback.message.chat.id not in allowed_group_ids or not await is_authorized_admin(
            callback.message.chat.id, callback.from_user.id
        ):
            _ = await callback.answer("无管理员权限。", show_alert=True)
            return
        try:
            target_user_id = int((callback.data or "").removeprefix("admin_unban:"))
        except ValueError:
            _ = await callback.answer("解除封禁请求无效。", show_alert=True)
            return
        await perform_admin_unban(callback.message, target_user_id, callback.from_user.id)
        _ = await callback.answer("已解除封禁。")

    _ = router.callback_query.register(unban_member_button, F.data.startswith("admin_unban:"))

    async def unmute_member_button(callback: CallbackQuery) -> None:
        if callback.message is None:
            return
        if not isinstance(callback.message, Message):
            _ = await callback.answer("原管理消息已不可访问。", show_alert=True)
            return
        chat_id = callback.message.chat.id
        if chat_id not in allowed_group_ids or not await is_authorized_admin(
            chat_id, callback.from_user.id
        ):
            _ = await callback.answer("无管理员权限。", show_alert=True)
            return
        raw_id = (callback.data or "").removeprefix(MUTE_RELEASE_CALLBACK_PREFIX)
        if not (raw_id.isascii() and raw_id.isdigit() and len(raw_id) <= 15):
            _ = await callback.answer("解除禁言请求无效。", show_alert=True)
            return
        record_id = int(raw_id)

        try:
            refusal = await replies.mute_ledger.release(
                record_id, chat_id, callback.message.message_id, service.gateway.release_member
            )
        except VerificationPendingError:
            _ = await callback.answer("该用户仍在二次验证中，请使用验证卡片上的「通过 / 拒绝」。", show_alert=True)
            return
        except Exception:
            logger.exception(
                "mute_release.failed chat_id=%s actor_user_id=%s record_id=%s",
                chat_id, callback.from_user.id, record_id,
            )
            _ = await callback.answer("解除禁言失败，请检查 Bot 权限或稍后重试。", show_alert=True)
            return
        if refusal is not None:
            _ = await callback.answer(refusal, show_alert=True)
            return
        logger.warning(
            "mute_release.completed chat_id=%s actor_user_id=%s record_id=%s",
            chat_id, callback.from_user.id, record_id,
        )
        try:
            _ = await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            logger.debug("mute_release.clear_markup_failed chat_id=%s message_id=%s", chat_id, callback.message.message_id)
        _ = await callback.answer("已解除禁言。")

    async def reject_legacy_unmute_button(callback: CallbackQuery) -> None:
        # Old buttons name only a member, so they could lift a newer, unrelated punishment.
        _ = await callback.answer("这个旧按钮已失效，请管理员在群成员管理里解除禁言。", show_alert=True)

    _ = router.callback_query.register(reject_legacy_unmute_button, F.data.startswith("admin_unmute:"))
    _ = router.callback_query.register(unmute_member_button, F.data.startswith(MUTE_RELEASE_CALLBACK_PREFIX))

    async def group_memory_command(message: Message) -> None:
        if (
            message.from_user is None
            or message.from_user.is_bot
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id not in allowed_group_ids
        ):
            return
        if not await is_authorized_admin(message.chat.id, message.from_user.id):
            raise SkipHandler()
        raw_args = ((message.text or "").split(maxsplit=1)[1:] or [""])[0]
        await replies.handle_group_memory_command(message, raw_args)

    _ = router.message.register(group_memory_command, Command("group_memory"))

    async def group_memory_callback(callback: CallbackQuery) -> None:
        if callback.message is None or not callback.data:
            return
        chat_id = callback.message.chat.id
        if chat_id not in allowed_group_ids or not await is_authorized_admin(chat_id, callback.from_user.id):
            _ = await callback.answer("仅本群管理员可确认群体记忆。", show_alert=True)
            return
        parts = callback.data.split(":", 2)
        if len(parts) != 3 or parts[1] not in {"confirm", "reject"} or not parts[2].isdigit():
            _ = await callback.answer("群体记忆操作无效。", show_alert=True)
            return
        mem_id = int(parts[2])
        now = datetime.now(timezone.utc).isoformat()
        if parts[1] == "confirm":
            ok = onboarding.repository.confirm_memory_record(mem_id, chat_id, "admin_confirmed", now)
            _ = await callback.answer("已确认入库。" if ok else "该候选已处理或不存在。")
        else:
            ok = onboarding.repository.revoke_memory_record(mem_id, chat_id, now)
            _ = await callback.answer("已拒绝该候选。" if ok else "该候选已处理或不存在。")

    _ = router.callback_query.register(group_memory_callback, F.data.startswith("gmem:"))

    async def summary_command(message: Message) -> None:
        if (
            message.from_user is None
            or message.from_user.is_bot
            or message.chat.type not in {"group", "supergroup"}
            or message.chat.id not in allowed_group_ids
        ):
            return
        if not await is_authorized_admin(message.chat.id, message.from_user.id):
            raise SkipHandler()
        date_arg = ((message.text or "").split(maxsplit=1)[1:] or [""])[0]
        await replies.handle_day_summary_command(message, date_arg)

    _ = router.message.register(summary_command, Command("summary"))

    return router
