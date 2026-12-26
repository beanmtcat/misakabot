from __future__ import annotations

from aiogram import Bot, Dispatcher

from ..domain import EMPTY_IDS
from ..group_reply import GroupReplyService
from ..llm import GroupReplyClient
from ..lottery import LotteryService
from ..onboarding import OnboardingService
from ..service import ModerationService
from .admin import AdminActions
from .commands import build_command_router
from .lottery import build_lottery_router
from .messages import build_channel_post_router, build_message_router
from .moderation import build_moderation_router
from .onboarding import build_onboarding_router

def build_dispatcher(
    bot: Bot,
    service: ModerationService,
    onboarding: OnboardingService,
    allowed_group_ids: frozenset[int],
    admin_user_ids: frozenset[int],
    audit_web_app_url: str = "",
    dmit_knowledge_group_ids: frozenset[int] = EMPTY_IDS,
    group_reply_client: GroupReplyClient | None = None,
    bot_user_id: int | None = None,
    bot_username: str | None = None,
    timezone_name: str = "Asia/Shanghai",
    checkin_enabled: bool = True,
    checkin_delete_after_seconds: int = 0,
    owner_user_id: int | None = None,
    lottery: LotteryService | None = None,
) -> Dispatcher:
    admin = AdminActions(service.gateway, onboarding.repository, admin_user_ids)
    replies = GroupReplyService(
        bot, onboarding.repository, group_reply_client,
        bot_user_id, bot_username, dmit_knowledge_group_ids,
        admin.is_authorized_admin,
        timezone_name=timezone_name,
        checkin_enabled=checkin_enabled,
        checkin_delete_after_seconds=checkin_delete_after_seconds,
        schedule_message_deletion=getattr(service.gateway, "schedule_message_deletion", None),
        owner_user_id=owner_user_id,
        restrict_member=getattr(service.gateway, "restrict_member", None),
        release_member=getattr(service.gateway, "release_member", None),
        is_member_unrestricted=getattr(service.gateway, "is_member_unrestricted", None),
        active_mute_until=getattr(service.gateway, "active_mute_until", None),
        download_picture=getattr(service.gateway, "download_picture", None),
    )
    dispatcher = Dispatcher()
    # Commands and service messages must precede the catch-all moderation handler.
    dispatcher.include_routers(
        build_channel_post_router(service, allowed_group_ids),  # first: a channel may use no command
        build_command_router(service, onboarding, allowed_group_ids, admin, replies, audit_web_app_url),
        *((build_lottery_router(service, allowed_group_ids, admin, lottery),) if lottery is not None else ()),
        build_onboarding_router(service, onboarding, allowed_group_ids, admin, bot_user_id),
        build_moderation_router(service, allowed_group_ids, admin),
        build_message_router(service, onboarding, allowed_group_ids, replies, lottery),
    )
    return dispatcher
