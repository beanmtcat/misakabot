from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlencode

from .domain import DirectJoinInput, EMPTY_IDS, FOREVER, JoinRequestInput, JoinVerificationOutcome, OnboardingState, MAX_GROUP_CHALLENGE_ATTEMPTS
from .join_guard import JoinGuard, JoinGuardDecision, JoinGuardMode, JoinGuardPolicy
from .join_questions import GLOSSARY_QUESTIONS
from .mute_ledger import (
    VERIFICATION_BAN,
    VERIFICATION_HOLD,
    VERIFICATION_RELEASE,
    MemberBusyError,
    MemberLock,
    MuteLedger,
    is_unknown_outcome,
    same_expiry,
)
from .repository import (
    PRIOR_MUTE_UNKNOWN,
    AuditRepository,
    GroupChallengeDecision,
    GroupChallengeSnapshot,
    OwedChallenge,
    approving_admission,
)
from .telegram_gateway import TelegramGateway

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())


@dataclass(frozen=True)
class PendingJoin:
    state: OnboardingState
    callback_data: str | None


class OnboardingService:
    """Automatic join verification plus per-group first-observed-message scrutiny."""

    GROUP_CHALLENGE_PREFIX: str = "vps_verify:"
    GROUP_CHALLENGE_ADMIN_APPROVE_PREFIX: str = "vps_admin_approve:"
    GROUP_CHALLENGE_ADMIN_REJECT_PREFIX: str = "vps_admin_reject:"
    GROUP_CHALLENGE_WELCOME_TEXT: str = (
        "✅ 入群二次验证通过\n\n"
        "欢迎加入群组。请遵守群规；首次发言仍会进行 AI 内容审核。"
    )
    GROUP_CHALLENGE_KEPT_TEXT: str = (
        "✅ 入群二次验证通过\n\n"
        "该成员当前的限制不是由本次验证设置的，已保留。如需解除，请管理员在群成员管理中操作。"
    )
    GROUP_CHALLENGE_UNCLEAR_TEXT: str = (
        "✅ 入群二次验证通过\n\n"
        "⚠️ 该成员入群时未能查询到是否已有禁言。为避免误解除管理员的禁言，当前限制已保留，"
        "请管理员核实后在群成员管理中解除。"
    )
    GROUP_CHALLENGE_LEFT_TEXT: str = "✅ 入群二次验证通过\n\n该用户已自行退出群组，再次入群时需重新验证。"
    GROUP_CHALLENGE_REMOVED_TEXT: str = "✅ 入群二次验证通过\n\n该用户之后已被移出群组，再次入群时需重新验证。"
    GROUP_CHALLENGE_FAILURE_TEXT: str = "❌ 入群二次验证未通过\n\n该用户已被移出群组。"
    GROUP_CHALLENGE_FAILURE_SKIPPED_TEXT: str = (
        "❌ 入群二次验证未通过\n\n该成员当前已由管理员另行处理，未自动移出群组。"
    )
    REJECTION_PENDING_TEXT: str = "已记录验证未通过，移出群组的结果暂未确认，后台会继续处理，无需重复操作。"
    REJECTION_KEPT_TEXT: str = "已记录验证未通过；该成员的限制已被另行调整，因此没有自动移出，如需移出请在群成员管理中操作。"
    ALREADY_PASSED_TEXT: str = "验证已通过，正在或已经处理完成，请以群内的验证消息为准。"
    INITIAL_VERIFICATION_TIMEOUT_TEXT: str = "⌛ 入群申请已超时\n\n该用户未在规定时间内完成安全验证，申请已自动拒绝。"
    INITIAL_VERIFICATION_FAILURE_TEXT: str = "❌ 入群申请验证失败\n\n该用户未通过安全验证，申请已自动拒绝。"
    STALE_INITIAL_VERIFICATION_TEXT: str = "此验证会话已失效，请在 Telegram 私聊中点击最新的“开始安全验证”按钮。"
    # Retry window for second-stage prompts Telegram never accepted (bot lost
    # permissions, member already left, ...). Afterwards the normal timeout applies.
    UNDELIVERED_CHALLENGE_GRACE_MINUTES: int = 30
    RECOVERED_CHALLENGE_MINIMUM_SECONDS: int = 60
    TEMPORARY_NOTICE_DELETE_SECONDS: int = 60
    # Longer than chat commands wait: this restriction protects the group.
    MEMBER_LOCK_WAIT_SECONDS: float = 30.0
    # An unverified member must not be able to speak while Telegram is slow to say what is in force.
    PRIOR_MUTE_LOOKUP_SECONDS: float = 5.0
    # How often a lookup is repeated because a change was reported while it was under way.
    HOLD_LOOKUPS: int = 3
    REVIEW_TIMEOUT_SECONDS: float = 30.0
    # Telegram takes an end closer than this as "forever", so such a mute runs out here instead.
    MIN_RESTORED_MUTE: timedelta = timedelta(seconds=40)
    # A settled challenge older than this no longer has a running handler that will finish it.
    UNFINISHED_DECISION_SECONDS: int = 60
    # Older releases set verification restrictions that end; those challenges are still recognised.
    VERIFICATION_HOLD_DAYS: int = 365
    HOLD_SAFETY_MARGIN: timedelta = timedelta(minutes=5)
    MANUAL_JOIN_WELCOME_TEXT: str = (
        "✅ 管理员已批准入群申请\n\n"
        "欢迎加入群组。请完成下方二次验证；完成前暂不能发言。"
    )

    @staticmethod
    def _is_terminal_expiry_error(error: Exception) -> bool:
        """Telegram may have already removed a join request before our expiry worker sees it."""
        detail = str(error).casefold()
        return any(
            marker in detail
            for marker in (
                "user is deactivated",
                "join request not found",
                "request not found",
                "user not found",
                "hide_requester_missing",
            )
        )

    @staticmethod
    def _is_terminal_private_message_error(error: Exception) -> bool:
        """Return whether Telegram has definitively refused the verification DM."""
        detail = str(error).casefold()
        return any(
            marker in detail
            for marker in (
                "bot can't initiate conversation with a user",
                "bot was blocked by the user",
                "user is deactivated",
                "chat not found",
            )
        )

    @staticmethod
    def _is_absent_member_lookup_error(error: Exception) -> bool:
        """Telegram cannot return membership for a requester who never joined.

        A timed-out join request commonly produces ``member not found`` from
        getChatMember. That means "not already admitted", so the request should
        proceed to the normal decline path instead of being retried forever.
        """
        detail = str(error).casefold()
        return any(marker in detail for marker in (
            "member not found", "user not found", "user is deactivated",
        ))

    @staticmethod
    def _is_already_group_member_error(error: Exception) -> bool:
        """Telegram reports this when an administrator won the approval race."""
        detail = str(error).casefold()
        return "user_already_participant" in detail or "user already participant" in detail

    @staticmethod
    def _is_hide_requester_missing_error(error: Exception) -> bool:
        """Telegram reports this when a join request is gone (e.g. approved before a dropped reply)."""
        return "hide_requester_missing" in str(error).casefold()

    def __init__(
        self,
        repository: AuditRepository,
        gateway: TelegramGateway,
        verification_ttl_minutes: int = 5,
        join_verify_url: str = "",
        secondary_verification_ttl_minutes: int = 2,
        welcome_channel_url_by_group: Mapping[int, str] | None = None,
        join_guard_policy: JoinGuardPolicy | None = None,
        admin_user_ids: frozenset[int] = EMPTY_IDS,
        secondary_verification_ban_hours: int = 1,
    ) -> None:
        self.repository: AuditRepository = repository
        self.gateway: TelegramGateway = gateway
        self._members: MuteLedger = MuteLedger(
            repository, active_mute_until=lambda chat_id, user_id: self.gateway.active_mute_until(chat_id, user_id)
        )
        self.verification_ttl_minutes: int = verification_ttl_minutes
        self.secondary_verification_ttl_minutes: int = secondary_verification_ttl_minutes
        self.secondary_verification_ban_hours: int = secondary_verification_ban_hours
        self.join_verify_url: str = join_verify_url.rstrip("/") + "/" if join_verify_url else ""
        self.welcome_channel_url_by_group: dict[int, str] = dict(welcome_channel_url_by_group or {})
        self.join_guard: JoinGuard = JoinGuard(repository, join_guard_policy or JoinGuardPolicy())
        self.admin_user_ids: frozenset[int] = admin_user_ids

    BLOCKED_APPLICATION_TEXT: str = "该账号目前不能加入本群，申请不会通过。"
    BLOCKED_MEMBER_TEXT: str = "该账号已被列入封禁名单，验证已终止。"
    UNBLOCKED_MEMBER_TEXT: str = "该账号的封禁刚刚解除，请重新作答。"
    GROUP_CHALLENGE_BLOCKED_TEXT: str = "❌ 入群验证已终止\n\n该账号已被列入封禁名单，已移出群组。"
    GROUP_NOT_SERVED_TEXT: str = "本群目前未启用入群验证，请稍后再试或联系群管理员。"

    @property
    def verification_ban_summary(self) -> str:
        if self.secondary_verification_ban_hours == 0:
            return "永久封禁。"
        return f"封禁 {self.secondary_verification_ban_hours} 小时，到期后可重新申请入群。"

    @property
    def group_challenge_failure_text(self) -> str:
        return f"{self.GROUP_CHALLENGE_FAILURE_TEXT}\n{self.verification_ban_summary}"

    async def _ban_failed_verification(self, chat_id: int, user_id: int) -> None:
        if self.repository.is_user_blocked(user_id):
            await self.gateway.ban_member(chat_id, user_id)  # for good, as when a blocked account joins
            logger.warning("onboarding.blocked_member_banned chat_id=%s user_id=%s", chat_id, user_id)
            return
        await self.gateway.ban_member(
            chat_id, user_id, duration_hours=self.secondary_verification_ban_hours
        )
        logger.info(
            "onboarding.verification_failed_ban chat_id=%s user_id=%s duration_hours=%s",
            chat_id, user_id, self.secondary_verification_ban_hours,
        )

    async def _remove_blocked(self, chat_id: int, user_id: int, applies: Callable[[], bool]) -> bool:
        """Ban an account on the block list. A restriction on its way must land first: it could undo the ban.

        False, doing nothing, if it was unblocked or this is not about its membership any more
        (``applies``) once its turn has come: then the caller goes on as for anybody else.
        """
        async with self._members.member_lock(
            chat_id, user_id, wait_seconds=self.MEMBER_LOCK_WAIT_SECONDS, settled=False
        ):
            if not self.repository.is_user_blocked(user_id) or not applies():
                logger.info("onboarding.blocked_removal_not_needed chat_id=%s user_id=%s", chat_id, user_id)
                return False
            await self.gateway.ban_member(chat_id, user_id)
        logger.warning("onboarding.blocked_member_banned chat_id=%s user_id=%s", chat_id, user_id)
        return True

    async def start(self, request: JoinRequestInput) -> PendingJoin:
        if self.repository.join_request_superseded(request):
            logger.info("onboarding.outdated_request_ignored chat_id=%s user_id=%s", request.chat_id, request.user_id)
            return PendingJoin(
                self.repository.onboarding_state(request.chat_id, request.user_id) or OnboardingState.DECLINED, None
            )
        if self.repository.departure_blocks_join(request.chat_id, request.user_id, datetime.now(timezone.utc).isoformat()):
            await self._decline_request(request)
            return PendingJoin(self.repository.onboarding_state(request.chat_id, request.user_id) or OnboardingState.DECLINED, None)
        try:
            rejected = await self._rejection_blocks_join(request.chat_id, request.user_id)
        except Exception:
            logger.warning(
                "onboarding.rejection_unfinished_at_join chat_id=%s user_id=%s",
                request.chat_id, request.user_id, exc_info=True,
            )
            rejected = True  # it still stands, so there is no new question yet
        if rejected:
            await self._decline_request(request)
            return PendingJoin(OnboardingState.DECLINED, None)
        guard = self.join_guard.evaluate(request)
        # Another attempt at this very application may overtake this one at every request that
        # follows. From then on the decision is theirs, whether that is a link or a refusal.
        revision = guard.revision
        if guard.notify_admins:
            await self._notify_join_guard(request, guard)
        if guard.reject:
            await self._decline_request(request, revision)
            logger.warning(
                (
                    "join_guard.request_rejected chat_id=%s user_id=%s mode=%s reason=%s "
                    "one_minute=%s five_minutes=%s"
                ),
                request.chat_id,
                request.user_id,
                guard.mode,
                guard.reason,
                guard.one_minute_count,
                guard.five_minute_count,
            )
            return PendingJoin(OnboardingState.DECLINED, None)
        if self.repository.is_user_blocked(request.user_id):
            await self._decline_request(request, revision)
            logger.warning("onboarding.blocked_user_declined chat_id=%s user_id=%s", request.chat_id, request.user_id)
            return PendingJoin(OnboardingState.BANNED, None)
        if not self.join_verify_url:
            raise RuntimeError("JOIN_VERIFY_URL is required for join-request verification")

        token = secrets.token_urlsafe(24)
        expires_at = request.requested_at + timedelta(minutes=self.verification_ttl_minutes)
        verification_created = self.repository.create_pending_verification(
            request, self._token_hash(token), expires_at.isoformat(), revision=revision
        )
        if not verification_created and self.repository.application_revision(request) != revision:
            logger.info("onboarding.attempt_overtaken chat_id=%s user_id=%s", request.chat_id, request.user_id)
        elif not verification_created:
            current_state = self.repository.onboarding_state(request.chat_id, request.user_id)
            # A user who left and applies again can still have a trusted state from
            # their previous membership. Telegram's current member status separates
            # that new application from a delayed retry of the old webhook update.
            try:
                still_in_group = await self.gateway.is_group_member(request.chat_id, request.user_id)
            except Exception as error:
                logger.warning(
                    "onboarding.verification_retry_member_lookup_failed chat_id=%s user_id=%s state=%s reason=%s",
                    request.chat_id,
                    request.user_id,
                    current_state,
                    error,
                )
                still_in_group = True
                # Neither dropped nor taken for a new membership: the background asks again.
                _ = self.repository.leave_application_unresolved(
                    request, revision, datetime.now(timezone.utc).isoformat()
                )
            else:
                if still_in_group and await self._verify_who_rejoined(request):
                    return PendingJoin(
                        self.repository.onboarding_state(request.chat_id, request.user_id) or OnboardingState.DECLINED,
                        None,
                    )
            if not still_in_group:
                verification_created = self.repository.create_pending_verification(
                    request,
                    self._token_hash(token),
                    expires_at.isoformat(),
                    restart_existing=True,
                    revision=revision,
                )
                if verification_created:
                    logger.info(
                        "onboarding.rejoin_verification_restarted chat_id=%s user_id=%s old_state=%s",
                        request.chat_id,
                        request.user_id,
                        current_state,
                    )
            # A retry of an old join-request update arrived after this member had
            # already advanced. Acknowledge it without sending a stale first-stage
            # link or regressing the persisted state.
        if not verification_created:
            current_state = self.repository.onboarding_state(request.chat_id, request.user_id)
            logger.info(
                "onboarding.verification_retry_ignored chat_id=%s user_id=%s state=%s",
                request.chat_id,
                request.user_id,
                current_state,
            )
            return PendingJoin(current_state or OnboardingState.VERIFICATION_PENDING, None)
        return await self._send_verification_link(request, token)

    async def _send_verification_link(self, request: JoinRequestInput, token: str) -> PendingJoin:
        verification_url = f"{self.join_verify_url}?{urlencode({'session': token})}"
        try:
            await self.gateway.send_join_verification(
                request.user_chat_id, verification_url, request.group_title
            )
        except Exception as error:
            if not self._is_terminal_private_message_error(error):
                raise
            # The pending row deliberately remains active: an administrator may still
            # approve the request, after which the chat-member update starts stage two.
            logger.warning(
                "onboarding.verification_dm_unavailable chat_id=%s user_id=%s reason=%s",
                request.chat_id,
                request.user_id,
                error,
            )
            return PendingJoin(OnboardingState.VERIFICATION_PENDING, None)
        logger.info(
            "onboarding.verification_sent chat_id=%s user_id=%s ttl_minutes=%s",
            request.chat_id, request.user_id, self.verification_ttl_minutes,
        )
        return PendingJoin(OnboardingState.VERIFICATION_PENDING, verification_url)

    async def _decline_request(self, request: JoinRequestInput, revision: int | None = None) -> None:
        """Decline this request, not a newer one: Telegram only knows the group and the member.

        Nor one that a newer attempt has decided about, which ``revision`` tells.
        """
        if self.repository.join_request_superseded(request) or (
            revision is not None and self.repository.application_revision(request) != revision
        ):
            return
        # Whatever becomes of the request: a link from an earlier attempt must not undo this.
        _ = self.repository.close_refused_application(request, datetime.now(timezone.utc).isoformat())
        try:
            await self.gateway.decline_join_request(request.chat_id, request.user_id)
        except Exception as error:
            # Replayed updates frequently refer to a requester that is already gone. That counts as
            # closed, so the webhook is acknowledged instead of retried forever.
            if not self._is_terminal_expiry_error(error):
                raise
            logger.info(
                "onboarding.request_already_closed chat_id=%s user_id=%s reason=%s",
                request.chat_id, request.user_id, error,
            )

    async def _notify_join_guard(
        self, request: JoinRequestInput, decision: JoinGuardDecision
    ) -> None:
        if not self.admin_user_ids:
            return
        mode = {
            JoinGuardMode.HIGH: "高防",
            JoinGuardMode.LOCKDOWN: "完全封锁",
            JoinGuardMode.PERMANENT_HIGH: "永久高防",
            JoinGuardMode.PERMANENT_LOCKDOWN: "永久完全封锁",
        }.get(decision.mode, "正常")
        try:
            await self.gateway.send_private_join_guard_alert(
                self.admin_user_ids,
                (
                    f"🛡 入群防护：{mode}\n"
                    f"群组：{request.group_title or request.chat_id}\n"
                    f"最近 1 分钟：{decision.one_minute_count}\n"
                    f"最近 5 分钟：{decision.five_minute_count}\n"
                    f"纯英文单词昵称占比：{decision.suspicious_name_ratio:.0%}\n\n"
                    "邀请链接保持不变；可在群内使用 /join_guard 查看或调整。"
                ),
            )
        except Exception:
            logger.exception("join_guard.admin_notice_failed chat_id=%s", request.chat_id)

    def set_join_guard_mode(self, chat_id: int, mode: JoinGuardMode) -> None:
        self.join_guard.set_mode(chat_id, mode)

    def join_guard_status(self, chat_id: int) -> tuple[JoinGuardMode, datetime | None]:
        return self.join_guard.status(chat_id)

    async def mark_member_departed(
        self, chat_id: int, user_id: int, departed_at: datetime, *, kicked: bool = False,
    ) -> bool:
        """An unfinished voluntary departure fails verification; kicks never add a ban of ours.

        Either ends a passed membership, so coming back means a new question.
        """
        now = datetime.now(timezone.utc)
        left_at = departed_at.astimezone(timezone.utc).isoformat()
        if self.repository.rejoined_in_the_same_second(chat_id, user_id, left_at):
            # Repeated after the member was found to be back, unless they have really left again.
            if not await self._left_the_group(chat_id, user_id):
                logger.info("onboarding.repeated_departure_ignored chat_id=%s user_id=%s", chat_id, user_id)
                return False
            self.repository.forget_same_second_rejoin(chat_id, user_id, left_at)
        self.repository.record_member_departure(chat_id, user_id, left_at)
        if self.repository.claim_verification_departure(
            chat_id, user_id, now.isoformat(), kicked=kicked, departed_at=left_at
        ):
            if kicked:
                snapshot = self.repository.group_challenge_snapshot(chat_id, user_id)
                await self._replace_group_challenge_message(
                    chat_id, snapshot.message_id if snapshot else None, user_id,
                    "❌ 入群二次验证已终止\n\n该用户已被移出群组。",
                    delete_after_seconds=self.TEMPORARY_NOTICE_DELETE_SECONDS,
                )
                await self._verify_who_came_back(chat_id, user_id, left_at)
            else:
                _ = await self._complete_verification_departure(chat_id, user_id, now.isoformat())
            return True
        # Before the state is retired: an unfinished pass still has its question in the group.
        snapshot = self.repository.group_challenge_snapshot(chat_id, user_id)
        changed = self.repository.mark_member_departed(chat_id, user_id, left_at, kicked=kicked)
        if not changed:
            return False
        logger.info("onboarding.member_departed chat_id=%s user_id=%s", chat_id, user_id)
        await self._close_left_card(
            chat_id, user_id, snapshot, self.GROUP_CHALLENGE_REMOVED_TEXT if kicked else self.GROUP_CHALLENGE_LEFT_TEXT
        )
        await self._verify_who_came_back(chat_id, user_id, left_at)
        return True

    async def _verify_who_rejoined(self, request: JoinRequestInput) -> bool:
        """Ask a member who has applied since being verified and is in the group: they had left.

        True if this started a new membership. Then its question is owed, whatever interrupts this.
        """
        chat_id, user_id = request.chat_id, request.user_id
        snapshot = self.repository.group_challenge_snapshot(chat_id, user_id)
        admission = self.repository.begin_rejoined_membership(request)
        if admission is None:
            return False
        logger.warning("onboarding.unreported_departure chat_id=%s user_id=%s", chat_id, user_id)
        self.repository.record_member_join(chat_id, user_id, request.requested_at)  # no earlier than that
        await self._close_left_card(chat_id, user_id, snapshot, self.GROUP_CHALLENGE_LEFT_TEXT)
        await self._begin_second_stage(
            chat_id, user_id, admission, datetime.now(timezone.utc),
            username=request.username, display_name=request.display_name, joined_at=request.requested_at,
        )
        return True

    async def _close_left_card(
        self, chat_id: int, user_id: int, snapshot: GroupChallengeSnapshot | None, text: str
    ) -> None:
        """The card of an unfinished pass, or the one that waits for an administrator: it is over."""
        if snapshot is not None and (snapshot.token_hash is not None or snapshot.prior_mute == PRIOR_MUTE_UNKNOWN):
            await self._replace_group_challenge_message(
                chat_id, snapshot.message_id, user_id, text,
                delete_after_seconds=self.TEMPORARY_NOTICE_DELETE_SECONDS,
            )

    async def _begin_second_stage(
        self, chat_id: int, user_id: int, admission: str, started_at: datetime, *,
        username: str | None = None, display_name: str | None = None, joined_at: datetime | None = None,
    ) -> None:
        """Welcome and ask a member whom an administrator let in; what fails stays owed."""
        if self.repository.is_user_blocked(user_id):
            try:
                if await self._remove_blocked(
                    chat_id, user_id, lambda: self.repository.owed_admission(chat_id, user_id) == admission
                ):
                    _ = self.repository.drop_admission(chat_id, user_id, admission)
            except Exception:  # still owed, so the background removes them
                logger.exception("onboarding.blocked_member_ban_failed chat_id=%s user_id=%s", chat_id, user_id)
                return
        if self.repository.owed_admission(chat_id, user_id) != admission:
            return
        await self._send_manual_join_welcome(chat_id, user_id)
        try:
            _ = await self._start_group_challenge(
                chat_id=chat_id,
                user_id=user_id,
                username=username,
                verification_flow="join_request",
                started_at=started_at,
                admission=admission,
                display_name=display_name,
                joined_at=joined_at,
            )
        except Exception:
            logger.exception(
                "onboarding.manual_join_group_challenge_start_failed chat_id=%s user_id=%s", chat_id, user_id
            )

    async def _verify_who_came_back(self, chat_id: int, user_id: int, left_at: str) -> None:
        """Reports can arrive in the wrong order: the member is back, and was still taken for known."""
        joined_at = self.repository.member_joined_after(chat_id, user_id, left_at)
        if joined_at is not None and self.repository.challenge_owed(chat_id, user_id):
            _ = await self.start_direct_join(DirectJoinInput(
                chat_id=chat_id, user_id=user_id, joined_at=joined_at,
                username=self.repository.onboarding_username(chat_id, user_id),
            ))

    def _still_joined(self, joined: DirectJoinInput) -> bool:
        """Whether nothing is known to have ended the membership that began with this join."""
        left_at = self.repository.member_left_at(joined.chat_id, joined.user_id)
        return (left_at is None or left_at <= joined.joined_at) and not self.repository.applied_after(
            joined.chat_id, joined.user_id, joined.joined_at
        )

    async def _join_is_outdated(self, joined: DirectJoinInput) -> bool:
        """Whether this join is from before the member last left or applied, and only arrived now.

        Within the same second Telegram's times do not tell, so it is asked. Raises if it cannot say.
        """
        if self.repository.applied_after(joined.chat_id, joined.user_id, joined.joined_at):
            return True  # outside again since, even if nobody reported that
        left_at = self.repository.member_left_at(joined.chat_id, joined.user_id)
        if left_at is None or joined.joined_at > left_at:
            return False
        if joined.joined_at < left_at or await self._left_the_group(joined.chat_id, joined.user_id):
            return True
        # Remembered, or a repeated report of that departure would end this membership.
        return not self.repository.confirm_same_second_rejoin(joined.chat_id, joined.user_id, joined.joined_at)

    async def _complete_verification_departure(
        self, chat_id: int, user_id: int, claimed_at: str, *, retry: bool = False
    ) -> bool:
        snapshot = self.repository.group_challenge_snapshot(chat_id, user_id)
        try:
            # An action cannot outlive the two-minute durable retry lease.
            async with asyncio.timeout(60), self._members.member_lock(
                # A verification restriction on its way must land first: it could undo the ban.
                chat_id, user_id, wait_seconds=self.MEMBER_LOCK_WAIT_SECONDS, settled=False
            ):
                if self.repository.onboarding_state(
                    chat_id, user_id
                ) is not OnboardingState.VERIFICATION_DEPARTURE_PENDING:
                    return False  # unbanned by an administrator while this waited
                # The attempt before this one may have worked although its answer was lost.
                if not retry or not await self._removal_landed(chat_id, user_id, None, datetime.now(timezone.utc)):
                    await self._ban_failed_verification(chat_id, user_id)
        except Exception:
            # Keep the claimed state and all used attempts durably. The maintenance
            # worker can acquire this job again after its two-minute lease expires.
            logger.exception("onboarding.departure_ban_failed chat_id=%s user_id=%s", chat_id, user_id)
            await self._replace_group_challenge_message(
                chat_id, snapshot.message_id if snapshot else None, user_id,
                "❌ 入群二次验证未完成，用户已退出群组。封禁处理中。",
                delete_after_seconds=self.TEMPORARY_NOTICE_DELETE_SECONDS,
            )
            return False
        now = datetime.now(timezone.utc)
        until = (now + timedelta(hours=self.secondary_verification_ban_hours)).isoformat() if self.secondary_verification_ban_hours else None
        finished = self.repository.finish_verification_departure(chat_id, user_id, claimed_at, now.isoformat(), until)
        if finished:
            await self._replace_group_challenge_message(
                chat_id, snapshot.message_id if snapshot else None, user_id,
                self.group_challenge_failure_text,
                delete_after_seconds=self.TEMPORARY_NOTICE_DELETE_SECONDS,
            )
        return finished

    async def start_direct_join(self, joined: DirectJoinInput) -> PendingJoin:
        """Handle ordinary joins where Telegram did not create a join-request update."""
        # Every confirmed join lands here, including approved requests and known members
        # who return, so a rejoin restarts the seniority used by lotteries.
        self.repository.record_member_join(joined.chat_id, joined.user_id, joined.joined_at)
        if await self._join_is_outdated(joined):
            logger.info("onboarding.outdated_join_ignored chat_id=%s user_id=%s", joined.chat_id, joined.user_id)
            return PendingJoin(
                self.repository.onboarding_state(joined.chat_id, joined.user_id) or OnboardingState.DECLINED, None
            )
        if self.repository.departure_blocks_join(joined.chat_id, joined.user_id, datetime.now(timezone.utc).isoformat()):
            return PendingJoin(self.repository.onboarding_state(joined.chat_id, joined.user_id) or OnboardingState.DECLINED, None)
        if await self._rejection_blocks_join(joined.chat_id, joined.user_id):
            return PendingJoin(OnboardingState.DECLINED, None)
        if self.repository.is_user_blocked(joined.user_id) and await self._remove_blocked(
            joined.chat_id, joined.user_id, lambda: self._still_joined(joined)  # maybe only blocked since the application
        ):
            return PendingJoin(OnboardingState.BANNED, None)
        previous = self.repository.group_challenge_snapshot(joined.chat_id, joined.user_id)
        rejoined = self.repository.begin_rejoined_membership(joined)
        if rejoined is not None:  # verified before they last applied: they had left, though nobody said so
            logger.warning("onboarding.unreported_departure chat_id=%s user_id=%s", joined.chat_id, joined.user_id)
            await self._close_left_card(joined.chat_id, joined.user_id, previous, self.GROUP_CHALLENGE_LEFT_TEXT)
            await self._send_manual_join_welcome(joined.chat_id, joined.user_id)
            if self.repository.owed_admission(joined.chat_id, joined.user_id) != rejoined:
                return PendingJoin(  # as below
                    self.repository.onboarding_state(joined.chat_id, joined.user_id) or OnboardingState.DECLINED, None
                )
        existing_state = self.repository.onboarding_state(joined.chat_id, joined.user_id)
        if existing_state is OnboardingState.VERIFICATION_PENDING:
            # An administrator can approve the Telegram join request without ever opening
            # our Mini App. The new-member update is the signal to retire that first-stage
            # deadline, then begin the required in-group second stage with a fresh deadline.
            approved = self.repository.mark_join_request_manually_approved(
                joined.chat_id, joined.user_id, joined.joined_at.isoformat()
            )
            if approved is not None:
                logger.info(
                    "onboarding.join_request_manually_approved chat_id=%s user_id=%s",
                    joined.chat_id,
                    joined.user_id,
                )
                await self._send_manual_join_welcome(joined.chat_id, joined.user_id)
                if self.repository.owed_admission(joined.chat_id, joined.user_id) != approved:
                    # Left meanwhile, or the second report of this join has started the question.
                    return PendingJoin(
                        self.repository.onboarding_state(joined.chat_id, joined.user_id)
                        or OnboardingState.DECLINED, None,
                    )
            existing_state = self.repository.onboarding_state(joined.chat_id, joined.user_id)
        # Admitted, but the second stage never began: cut off, or its own handler is still waiting.
        owed = self.repository.owed_admission(joined.chat_id, joined.user_id)
        if existing_state is not None and existing_state in {
            OnboardingState.SECONDARY_VERIFICATION_PENDING,
            OnboardingState.PENDING_FIRST_MESSAGE,
            OnboardingState.OBSERVING,
        } and owed is None:
            logger.info(
                "onboarding.direct_join_known_member chat_id=%s user_id=%s state=%s",
                joined.chat_id,
                joined.user_id,
                existing_state,
            )
            return PendingJoin(existing_state, None)
        if self.repository.is_user_blocked(joined.user_id) and await self._remove_blocked(
            joined.chat_id, joined.user_id, lambda: self._still_joined(joined)
        ):
            return PendingJoin(OnboardingState.BANNED, None)

        return await self._start_group_challenge(
            chat_id=joined.chat_id,
            user_id=joined.user_id,
            username=joined.username,
            verification_flow="direct_join",
            started_at=joined.joined_at,
            joined_at=joined.joined_at,
            display_name=joined.display_name,
            admission=owed,
            reported_join=True,
        )

    async def resume_pending_direct_join_challenges(self, allowed_group_ids: frozenset[int]) -> int:
        """Replace old click-to-pass buttons after a deployment without stranding members."""
        resumed = 0
        for chat_id, user_id, username in self.repository.pending_direct_join_verifications():
            if chat_id not in allowed_group_ids:
                continue
            try:
                _ = await self._start_group_challenge(
                    chat_id=chat_id,
                    user_id=user_id,
                    username=username,
                    verification_flow="direct_join",
                    started_at=datetime.now(timezone.utc),
                    joined_at=self.repository.member_joined_after(chat_id, user_id, FOREVER.isoformat()),
                )
            except Exception:
                logger.exception(
                    "onboarding.group_challenge_resume_failed chat_id=%s user_id=%s",
                    chat_id,
                    user_id,
                )
                continue
            resumed += 1
        if resumed:
            logger.info("onboarding.group_challenge_resumed count=%s", resumed)
        return resumed

    def _undelivered_challenge_deadline(self, now: datetime) -> str:
        """Challenges still undelivered this long after their deadline stop retrying."""
        return (now - timedelta(minutes=self.UNDELIVERED_CHALLENGE_GRACE_MINUTES)).isoformat()

    async def resume_undelivered_group_challenges(self, allowed_group_ids: frozenset[int]) -> int:
        """Retry active second-stage checks that have no Telegram prompt message, or never began."""
        now = datetime.now(timezone.utc)
        retry_before = (now - timedelta(minutes=2)).isoformat()
        resumed = await self._start_owed_challenges(retry_before, allowed_group_ids)
        await self._resume_unresolved_applications(retry_before, allowed_group_ids)
        for chat_id, user_id, username, verification_flow in self.repository.undelivered_group_challenges(
            retry_before, self._undelivered_challenge_deadline(now)
        ):
            if chat_id not in allowed_group_ids:
                continue
            try:
                outcome = await self._start_group_challenge(
                    chat_id=chat_id,
                    user_id=user_id,
                    username=username,
                    verification_flow=verification_flow,
                    started_at=now,
                    only_if_undelivered=True,
                    retry_before=retry_before,
                )
            except Exception:
                logger.exception(
                    "onboarding.undelivered_group_challenge_resume_failed chat_id=%s user_id=%s",
                    chat_id,
                    user_id,
                )
                continue
            if outcome.callback_data is not None:
                resumed += 1
        if resumed:
            logger.info("onboarding.undelivered_group_challenges_resumed count=%s", resumed)
        return resumed

    async def _resume_unresolved_applications(self, before: str, allowed_group_ids: frozenset[int]) -> None:
        """Send the link for applications that came in while Telegram could not say who is in the group."""
        for request, revision in self.repository.unresolved_applications(before, allowed_group_ids):
            now = datetime.now(timezone.utc)
            claim = self.repository.claim_unresolved_application(request, revision, now.isoformat())
            if claim is None:
                continue
            chat_id, user_id = request.chat_id, request.user_id
            try:
                if not await self._left_the_group(chat_id, user_id):
                    outcome = "rejoined" if await self._verify_who_rejoined(request) else "already_member"
                elif self.repository.is_user_blocked(user_id):
                    await self._decline_request(request, claim)
                    outcome = "blocked"
                else:
                    token = secrets.token_urlsafe(24)
                    # Refused if anything newer is known by now, or if the application was delivered
                    # again and decided meanwhile. The time to answer starts here.
                    expires_at = datetime.now(timezone.utc) + timedelta(minutes=self.verification_ttl_minutes)
                    outcome = "superseded"
                    if self.repository.create_pending_verification(
                        request, self._token_hash(token), expires_at.isoformat(), restart_existing=True, revision=claim
                    ):
                        _ = await self._send_verification_link(request, token)
                        outcome = "verification"
            except Exception:
                logger.exception("onboarding.application_still_unresolved chat_id=%s user_id=%s", chat_id, user_id)
                continue
            if not self.repository.finish_unresolved_application(
                request, claim, outcome, datetime.now(timezone.utc).isoformat()
            ):
                outcome = "overtaken"
            logger.info("onboarding.application_resolved chat_id=%s user_id=%s outcome=%s", chat_id, user_id, outcome)

    async def _start_owed_challenges(self, before: str, allowed_group_ids: frozenset[int]) -> int:
        """Finish admissions that were cut off between the first and the second stage."""
        started = 0
        for owed in self.repository.owed_challenges(before, allowed_group_ids):
            claimed_at = datetime.now(timezone.utc)
            if not self.repository.claim_owed_challenge(owed, claimed_at.isoformat()):
                continue
            try:
                admitted = await self._was_admitted(owed)
                if admitted is None:
                    continue
                if not admitted:
                    if self.repository.drop_owed_challenge(owed):
                        logger.info(
                            "onboarding.admission_dropped chat_id=%s user_id=%s", owed.chat_id, owed.user_id
                        )
                    continue
                if not self._is_owed(owed):
                    continue
                if self.repository.is_user_blocked(owed.user_id):
                    if await self._remove_blocked(
                        owed.chat_id, owed.user_id, lambda owed=owed: self._is_owed(owed)
                    ):
                        _ = self.repository.drop_owed_challenge(owed)
                        continue
                    if not self._is_owed(owed):
                        continue
                if not owed.is_approving and owed.member_since is not None:
                    _ = self.repository.confirm_same_second_rejoin(owed.chat_id, owed.user_id, owed.member_since)
                outcome = await self._start_group_challenge(
                    chat_id=owed.chat_id, user_id=owed.user_id, username=owed.username,
                    verification_flow=owed.verification_flow, started_at=claimed_at,
                    joined_at=owed.member_since, admission=owed.admission,
                )
            except Exception:
                logger.exception(
                    "onboarding.owed_challenge_failed chat_id=%s user_id=%s", owed.chat_id, owed.user_id
                )
                continue
            started += outcome.callback_data is not None
        return started

    def _is_owed(self, owed: OwedChallenge) -> bool:
        """Still this very admission: the member may have left, or applied again, during a request."""
        return self.repository.owed_admission(owed.chat_id, owed.user_id) == owed.admission

    async def _was_admitted(self, owed: OwedChallenge) -> bool | None:
        """Whether the member is in the group. An approval that may never have been sent is sent again.

        None if they left or applied again while Telegram was asked: the answer may be from before.
        Raises if Telegram cannot say: an unknown result is neither a join nor a refusal.
        """
        chat_id, user_id = owed.chat_id, owed.user_id
        known = self._last_seen(chat_id, user_id)
        if not await self._left_the_group(chat_id, user_id):
            return True if self._last_seen(chat_id, user_id) == known else None
        # An approval has no reference to one application: it would accept a newer one unchecked.
        if (
            not owed.is_approving or not self._is_owed(owed) or self.repository.is_user_blocked(user_id)
            or not self.repository.application_is_current(chat_id, user_id)
        ):
            return False
        try:
            await self.gateway.approve_join_request(chat_id, user_id)
        except Exception as error:
            if self._is_already_group_member_error(error):
                return True
            if self._is_terminal_expiry_error(error):  # no such request, unless it was approved just now
                return not await self._left_the_group(chat_id, user_id)
            raise
        return True

    def _last_seen(self, chat_id: int, user_id: int) -> tuple[datetime | None, datetime | None]:
        """The last application and departure known now; a membership lookup is outdated once they change."""
        return self.repository.last_applied_at(chat_id, user_id), self.repository.member_left_at(chat_id, user_id)

    async def _start_group_challenge(
        self,
        *,
        chat_id: int,
        user_id: int,
        username: str | None,
        verification_flow: str,
        started_at: datetime,
        only_if_undelivered: bool = False,
        retry_before: str | None = None,
        display_name: str | None = None,
        joined_at: datetime | None = None,
        admission: str | None = None,
        reported_join: bool = False,
    ) -> PendingJoin:
        prompt, options, answer_index, token = self._new_group_question()
        expires_at = started_at + timedelta(minutes=self.secondary_verification_ttl_minutes)
        created = self.repository.create_group_challenge(
            chat_id=chat_id,
            user_id=user_id,
            username=username,
            token_hash=self._token_hash(token),
            answer_index=answer_index,
            expires_at=expires_at.isoformat(),
            now=started_at.isoformat(),
            verification_flow=verification_flow,
            only_if_undelivered=only_if_undelivered,
            retry_before=retry_before,
            joined_at=joined_at,
            admission=admission,
            reported_join=reported_join,
        )
        if not created:
            state = self.repository.onboarding_state(chat_id, user_id) or OnboardingState.DECLINED
            return PendingJoin(state, None)
        snapshot = self.repository.group_challenge_snapshot(chat_id, user_id)
        if (
            snapshot is None
            or snapshot.state is not OnboardingState.SECONDARY_VERIFICATION_PENDING
            or snapshot.token_hash != self._token_hash(token)
        ):
            return PendingJoin(snapshot.state if snapshot else OnboardingState.DECLINED, None)
        recovering = snapshot.remaining_seconds is not None
        if snapshot.attempts > 0 and not recovering:
            raise RuntimeError("answered challenge recovery is missing its paused answer budget")
        choices = self._group_choices(options, token)
        # Shared with every chat mute and unmute, so neither can overwrite the other. An earlier
        # request with an unknown outcome is not waited for: an unverified member must not speak
        # meanwhile, and the release later checks what is really in force.
        async with self._members.member_lock(
            chat_id, user_id, wait_seconds=self.MEMBER_LOCK_WAIT_SECONDS, settled=False
        ) as lock:
            self._members.confirm(lock)
            held = await self._hold_until_verified(
                lock, chat_id, user_id, self._token_hash(token), retry=only_if_undelivered
            )
        if not held or self._open_challenge(chat_id, user_id, self._token_hash(token)) is None:
            # Settled meanwhile, or not in the group; then the normal timeout ends it.
            return PendingJoin(self.repository.onboarding_state(chat_id, user_id) or OnboardingState.DECLINED, None)
        if self.repository.is_user_blocked(user_id):
            _ = await self._reject_blocked(chat_id, user_id, self._token_hash(token))
            return PendingJoin(OnboardingState.BANNED, None)
        if display_name is None:
            # Join requests already recorded the applicant's name; avoid an extra API call.
            display_name = self.repository.latest_join_request_display_name(chat_id, user_id)
        message_id = await self.gateway.send_group_vps_challenge(
            chat_id, user_id, username, prompt, choices,
            self.secondary_verification_ttl_minutes, display_name=display_name,
            preparing=recovering,
        )
        current_snapshot = self.repository.group_challenge_snapshot(chat_id, user_id)
        if current_snapshot is None or current_snapshot.state is not OnboardingState.SECONDARY_VERIFICATION_PENDING or current_snapshot.token_hash != self._token_hash(token):
            await self._handle_unregistered_group_challenge(chat_id, user_id, message_id)
            return PendingJoin(current_snapshot.state if current_snapshot else OnboardingState.DECLINED, None)
        delivered_at = datetime.now(timezone.utc)
        answer_deadline = (
            delivered_at + timedelta(seconds=max(
                snapshot.remaining_seconds or 0, self.RECOVERED_CHALLENGE_MINIMUM_SECONDS
            )) if recovering
            else delivered_at + timedelta(minutes=self.secondary_verification_ttl_minutes)
        )
        if recovering:
            # Telegram displays whole seconds. Round upwards once so the shown
            # deadline exactly matches storage without shortening the minimum.
            if answer_deadline.microsecond:
                answer_deadline = (answer_deadline + timedelta(seconds=1)).replace(microsecond=0)
            try:
                # The first send is a non-interactive placeholder. Only after
                # Telegram returns its ID do we compute the one deadline used
                # by both the final visible card and its database registration.
                await self.gateway.update_group_vps_challenge(
                    chat_id, message_id, user_id, username, prompt, choices,
                    self.secondary_verification_ttl_minutes, max(0, MAX_GROUP_CHALLENGE_ATTEMPTS - snapshot.attempts),
                    display_name=display_name, expires_at=answer_deadline.isoformat(),
                )
            except Exception:
                recovered = self.repository.retry_failed_group_challenge_edit(
                    chat_id, user_id, self._token_hash(token), message_id,
                    datetime.now(timezone.utc).isoformat(),
                )
                logger.exception(
                    "onboarding.recovered_group_challenge_delivery_failed chat_id=%s user_id=%s",
                    chat_id, user_id,
                )
                if not recovered:
                    await self._handle_unregistered_group_challenge(chat_id, user_id, message_id)
                return PendingJoin(self.repository.onboarding_state(chat_id, user_id) or OnboardingState.DECLINED, None)
        registered = self.repository.set_group_challenge_message_id(
            chat_id,
            user_id,
            message_id,
            delivered_at.isoformat(),
            answer_deadline.isoformat(),
            token_hash=self._token_hash(token),
        )
        if not registered:
            await self._handle_unregistered_group_challenge(chat_id, user_id, message_id)
            return PendingJoin(self.repository.onboarding_state(chat_id, user_id) or OnboardingState.DECLINED, None)
        logger.info(
            "onboarding.group_challenge_sent chat_id=%s user_id=%s flow=%s ttl_minutes=%s expires_at=%s recovered_answer=%s",
            chat_id,
            user_id,
            verification_flow,
            self.secondary_verification_ttl_minutes,
            answer_deadline.isoformat(),
            recovering,
        )
        return PendingJoin(OnboardingState.SECONDARY_VERIFICATION_PENDING, token)

    def _open_challenge(self, chat_id: int, user_id: int, token_hash: str) -> GroupChallengeSnapshot | None:
        """The challenge as long as it is this one and still open: anything can happen while waiting."""
        snapshot = self.repository.group_challenge_snapshot(chat_id, user_id)
        if (
            snapshot is None or snapshot.token_hash != token_hash
            or snapshot.state is not OnboardingState.SECONDARY_VERIFICATION_PENDING
        ):
            return None
        return snapshot

    async def _hold_until_verified(
        self, lock: MemberLock, chat_id: int, user_id: int, token_hash: str, *, retry: bool,
    ) -> bool:
        """See that an unverified member cannot speak; False if there is nobody to ask any more.

        A mute that is already in force makes way for ours, which has no end, and is remembered so
        that passing the question puts it back. An answer from Telegram that a report of a change
        may have overtaken is not used; if that never ends, what was in force counts as unknown.

        A retry looks first: a restriction that was in force before is never set again, so whatever
        an administrator made of it stays. Raises, changing nothing, if Telegram cannot say.
        """
        give_up_at = asyncio.get_running_loop().time() + self.PRIOR_MUTE_LOOKUP_SECONDS
        for _ in range(self.HOLD_LOOKUPS):
            before = self._open_challenge(chat_id, user_id, token_hash)
            if before is None:
                return False
            looked_at = datetime.now(timezone.utc)
            restriction, until = None, None
            if retry:
                restriction, until = await self._lookup_restriction(chat_id, user_id, before, looked_at)
                prior = self._as_prior(until, before)
            else:
                try:
                    prior = await self._prior_mute(chat_id, user_id, before, give_up_at)
                except LookupError:
                    restriction, prior = "banned", None
            self._members.confirm(lock)
            current = self._open_challenge(chat_id, user_id, token_hash)
            if current is None or restriction == "banned":  # a restriction could undo the ban
                return False
            if current.changes != before.changes:
                continue
            if retry:
                kept = await self._kept_on_retry(chat_id, user_id, token_hash, current, restriction, until, prior)
                if kept is not None:
                    return kept
            elif current.changes and prior == FOREVER.isoformat():
                logger.warning("onboarding.other_restriction_used chat_id=%s user_id=%s", chat_id, user_id)
                return True  # set by somebody else since the member joined, and just as strict
            if self.repository.record_verification_hold(
                chat_id, user_id, token_hash, FOREVER.isoformat(), looked_at.isoformat(),
                prior_mute=prior, changes=current.changes,
            ):
                await self._set_hold(lock, chat_id, user_id, token_hash)
                return True
        last = self._open_challenge(chat_id, user_id, token_hash)
        if last is None:
            return False
        if last.was_held:
            return True
        if not self.repository.record_verification_hold(
            chat_id, user_id, token_hash, FOREVER.isoformat(), datetime.now(timezone.utc).isoformat(),
            prior_mute=PRIOR_MUTE_UNKNOWN,
        ):
            return False
        await self._set_hold(lock, chat_id, user_id, token_hash)
        return True

    async def _kept_on_retry(
        self, chat_id: int, user_id: int, token_hash: str, current: GroupChallengeSnapshot,
        restriction: str | None, until: datetime | None, prior: str | None,
    ) -> bool | None:
        """What a retry makes of the restriction it found; None if the member still has to be held."""
        if restriction == "verification":
            if current.held_until is None:  # from before the expiry was stored
                _ = self.repository.record_verification_hold(
                    chat_id, user_id, token_hash, until.isoformat() if until else None
                )
            self._members.end_write(chat_id, user_id, VERIFICATION_HOLD)
            self.repository.confirm_verification_hold(chat_id, user_id, token_hash)
            return True
        if current.was_held:
            logger.warning("onboarding.changed_hold_kept chat_id=%s user_id=%s", chat_id, user_id)
            return restriction != "none" or not await self._left_the_group(chat_id, user_id)
        # Ours never took effect, so the member must still be held, unless somebody else has since
        # set a restriction that already does that for longer than the question can stay open.
        known = current.prior_mute in {PRIOR_MUTE_UNKNOWN, prior}
        if restriction == "other" and until is not None and (current.hold_replaced or not known) and (
            until == FOREVER
            or until > datetime.now(timezone.utc)
            + timedelta(minutes=self.secondary_verification_ttl_minutes) + self.HOLD_SAFETY_MARGIN
        ):
            logger.warning("onboarding.other_restriction_used chat_id=%s user_id=%s", chat_id, user_id)
            return True
        return None

    async def _set_hold(self, lock: MemberLock, chat_id: int, user_id: int, token_hash: str) -> None:
        self._members.begin_write(lock, VERIFICATION_HOLD)
        try:
            await self.gateway.restrict_until_verified(chat_id, user_id)
        except Exception as error:
            if not is_unknown_outcome(error):
                self._members.end_write(chat_id, user_id, VERIFICATION_HOLD)
                self.repository.forget_refused_hold(chat_id, user_id, token_hash)
            raise
        self._members.end_write(chat_id, user_id, VERIFICATION_HOLD)
        self.repository.confirm_verification_hold(chat_id, user_id, token_hash)
        if self._open_challenge(chat_id, user_id, token_hash) is None:
            self.repository.remember_left_hold(chat_id, user_id)

    async def _prior_mute(
        self, chat_id: int, user_id: int, current: GroupChallengeSnapshot, give_up_at: float
    ) -> str | None:
        """The end of the mute that is about to be replaced. Raises LookupError for a banned member."""
        try:
            async with asyncio.timeout_at(give_up_at):
                until = await self.gateway.active_mute_until(chat_id, user_id)
        except LookupError:
            raise
        except Exception as error:
            if self._is_absent_member_lookup_error(error):
                return None
            logger.warning("onboarding.prior_mute_unknown chat_id=%s user_id=%s", chat_id, user_id, exc_info=True)
            return PRIOR_MUTE_UNKNOWN
        return self._as_prior(until, current)

    @staticmethod
    def _is_left_hold(until: datetime | None, current: GroupChallengeSnapshot) -> bool:
        return until is not None and current.left_hold is not None and same_expiry(
            until, datetime.fromisoformat(current.left_hold)
        )

    def _as_prior(self, until: datetime | None, current: GroupChallengeSnapshot) -> str | None:
        """Our own restriction from an earlier membership is no mute; what that one replaced is."""
        if self._is_left_hold(until, current):
            return current.prior_mute
        return None if until is None else until.astimezone(timezone.utc).isoformat()

    def note_restriction_changed(self, chat_id: int, user_id: int, changed_at: datetime) -> None:
        """Telegram reported that somebody else changed the restriction of this member."""
        if self.repository.mark_verification_hold_replaced(chat_id, user_id, changed_at):
            logger.warning("onboarding.hold_replaced chat_id=%s user_id=%s", chat_id, user_id)

    async def verify_token(self, token: str, telegram_user_id: int) -> JoinVerificationOutcome:
        consumed_at = datetime.now(timezone.utc)
        now = consumed_at.isoformat()
        token_hash = self._token_hash(token)
        joined = self.repository.consume_verification(token_hash, telegram_user_id, now)
        if joined is None and self.repository.is_user_blocked(telegram_user_id):
            closed = await self._close_application(token_hash, telegram_user_id)
            if closed == "failed":  # still open, and never approved: it is declined at its deadline
                return JoinVerificationOutcome(False, OnboardingState.VERIFICATION_PENDING, self.BLOCKED_APPLICATION_TEXT)
            if closed == "closed":
                return JoinVerificationOutcome(False, OnboardingState.BANNED, self.BLOCKED_APPLICATION_TEXT)
        if joined is None:
            logger.warning("onboarding.verification_rejected user_id=%s", telegram_user_id)
            return JoinVerificationOutcome(False, OnboardingState.DECLINED, self.STALE_INITIAL_VERIFICATION_TEXT)
        chat_id, user_id, verification_flow = joined
        try:
            if verification_flow == "join_request":
                await self.gateway.approve_join_request(chat_id, user_id)
            elif verification_flow == "direct_join":
                # Legacy callbacks cannot complete the post-join challenge.
                return JoinVerificationOutcome(
                    False, OnboardingState.SECONDARY_VERIFICATION_PENDING, "请完成群内二次验证"
                )
            else:
                raise ValueError(f"unknown verification flow: {verification_flow}")
        except Exception as error:
            already_joined = self._is_already_group_member_error(error)
            if already_joined:
                # An administrator approved the same request between Turnstile
                # completion and this API call.  Approval is idempotently complete;
                # continue with stage two instead of rolling the member backwards.
                logger.info(
                    "onboarding.approval_already_completed chat_id=%s user_id=%s",
                    chat_id,
                    user_id,
                )
            elif self._is_hide_requester_missing_error(error):
                # A retry after a dropped response can return HIDE_REQUESTER_MISSING even
                # though Telegram already approved the first attempt. Verify actual
                # membership once; a failed lookup must never be treated as joined.
                try:
                    already_joined = await self.gateway.is_group_member(chat_id, user_id)
                except Exception as lookup_error:
                    logger.warning(
                        "onboarding.approval_missing_requester_lookup_failed chat_id=%s user_id=%s reason=%s",
                        chat_id,
                        user_id,
                        lookup_error,
                    )
                    already_joined = False
                else:
                    if already_joined:
                        logger.info(
                            "onboarding.approval_already_completed_after_missing_requester chat_id=%s user_id=%s",
                            chat_id,
                            user_id,
                        )
                    else:
                        logger.info(
                            "onboarding.approval_missing_requester_not_member chat_id=%s user_id=%s",
                            chat_id,
                            user_id,
                        )
            if not already_joined:
                logger.exception("onboarding.approval_failed chat_id=%s user_id=%s", chat_id, user_id)
                retry_expiry = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
                if self.repository.reset_verification_after_approval_failure(
                    chat_id, user_id, token_hash, retry_expiry, now
                ):
                    return JoinVerificationOutcome(
                        False,
                        OnboardingState.VERIFICATION_PENDING,
                        "自动放行失败，请重新申请入群",
                    )
                # Only the answer was lost: the member has been seen joining since. Or the member
                # has applied again, which this answer says nothing about.
        admission = approving_admission(token_hash)
        if self.repository.is_user_blocked(user_id) and self.repository.owed_admission(chat_id, user_id) == admission:
            try:  # blocked while the approval was on its way
                removed = await self._remove_blocked(
                    chat_id, user_id, lambda: self.repository.owed_admission(chat_id, user_id) == admission
                )
                if removed:
                    _ = self.repository.drop_admission(chat_id, user_id, admission)
            except Exception:  # still owed, so the background removes them
                logger.exception("onboarding.blocked_member_ban_failed chat_id=%s user_id=%s", chat_id, user_id)
                removed = True
            if removed:
                return JoinVerificationOutcome(False, OnboardingState.BANNED, self.BLOCKED_APPLICATION_TEXT)
        try:
            pending = await self._start_group_challenge(
                chat_id=chat_id,
                user_id=user_id,
                username=self.repository.onboarding_username(chat_id, user_id),
                verification_flow=verification_flow,
                started_at=datetime.now(timezone.utc),
                joined_at=consumed_at.replace(microsecond=0),
                admission=admission,
            )
        except Exception:
            logger.exception("onboarding.group_challenge_start_failed chat_id=%s user_id=%s", chat_id, user_id)
            return JoinVerificationOutcome(
                False,
                OnboardingState.SECONDARY_VERIFICATION_PENDING,
                "已完成第一阶段验证，请在群内等待二次验证题目。",
            )
        if pending.callback_data is None and (
            self.repository.challenge_owed(chat_id, user_id)  # a newer admission's
            or pending.state not in {
                OnboardingState.SECONDARY_VERIFICATION_PENDING,
                OnboardingState.PENDING_FIRST_MESSAGE, OnboardingState.OBSERVING,
            }
        ):
            logger.info("onboarding.admission_superseded chat_id=%s user_id=%s", chat_id, user_id)
            return JoinVerificationOutcome(False, pending.state, self.STALE_INITIAL_VERIFICATION_TEXT)
        return JoinVerificationOutcome(
            True,
            OnboardingState.SECONDARY_VERIFICATION_PENDING,
            "第一阶段验证通过。请在群内完成二次验证。",
        )

    def has_current_initial_verification(self, token: str, telegram_user_id: int) -> bool:
        return self.repository.has_current_initial_verification(
            self._token_hash(token), telegram_user_id, datetime.now(timezone.utc).isoformat(),
        )

    async def fail_initial_verification(
        self, token: str, telegram_user_id: int
    ) -> JoinVerificationOutcome:
        """Reject a join request after its human-verification attempt fails."""
        token_hash = self._token_hash(token)
        pending = self.repository.pending_initial_verification(token_hash, telegram_user_id)
        if pending is None:
            return JoinVerificationOutcome(False, OnboardingState.DECLINED, "验证已过期或不属于当前账号")
        closed = await self._close_application(token_hash, telegram_user_id)
        if closed == "failed":
            return JoinVerificationOutcome(False, OnboardingState.VERIFICATION_PENDING, "验证失败，暂时无法处理申请")
        if closed == "superseded":
            state = self.repository.onboarding_state(*pending) or OnboardingState.DECLINED
            return JoinVerificationOutcome(False, state, self.STALE_INITIAL_VERIFICATION_TEXT)
        await self._send_initial_verification_result(*pending, self.INITIAL_VERIFICATION_FAILURE_TEXT)
        return JoinVerificationOutcome(False, OnboardingState.DECLINED, "人机验证失败，入群申请已拒绝")

    async def _close_application(
        self, token_hash: str, telegram_user_id: int
    ) -> Literal["closed", "superseded", "failed"]:
        """Decline the application with this token; "superseded" if it is not the current one (any more)."""
        pending = self.repository.pending_initial_verification(token_hash, telegram_user_id)
        if pending is None:
            return "superseded"
        chat_id, user_id = pending
        try:
            await self.gateway.decline_join_request(chat_id, user_id)
        except Exception as error:
            if not self._is_terminal_expiry_error(error):
                logger.exception(
                    "onboarding.initial_verification_decline_failed chat_id=%s user_id=%s", chat_id, user_id
                )
                return "failed"
        # A newer application may have come in before the answer, which says nothing about it.
        return "closed" if self.repository.mark_initial_verification_failed(
            chat_id, user_id, token_hash, datetime.now(timezone.utc).isoformat()
        ) else "superseded"

    def initial_verification_is_served(
        self, token: str, telegram_user_id: int, allowed_group_ids: frozenset[int]
    ) -> bool:
        """False if the application is for a group that is not served now: it is left as it is."""
        pending = self.repository.pending_initial_verification(self._token_hash(token), telegram_user_id)
        return pending is None or pending[0] in allowed_group_ids

    async def _send_initial_verification_result(
        self, chat_id: int, user_id: int, text: str, delete_after_seconds: int | None = None
    ) -> None:
        try:
            await self.gateway.send_initial_verification_result(
                chat_id,
                user_id,
                self.repository.onboarding_username(chat_id, user_id),
                text,
                delete_after_seconds,
            )
        except Exception:
            logger.exception(
                "onboarding.initial_verification_notice_failed chat_id=%s user_id=%s",
                chat_id,
                user_id,
            )

    async def _send_manual_join_welcome(self, chat_id: int, user_id: int) -> None:
        try:
            await self.gateway.send_manual_join_welcome(chat_id, user_id)
        except Exception:
            # A welcome notice must never stop the actual second-stage protection.
            logger.exception("onboarding.manual_join_welcome_failed chat_id=%s user_id=%s", chat_id, user_id)

    @staticmethod
    def _new_group_question() -> tuple[str, list[str], int, str]:
        """Pick a random question with shuffled options and a fresh one-time token."""
        question = secrets.choice(GLOSSARY_QUESTIONS)
        options = list(question.options)
        random.SystemRandom().shuffle(options)
        return (
            question.prompt,
            options,
            options.index(question.correct_option),
            secrets.token_urlsafe(12),
        )

    def _group_choices(self, options: list[str], token: str) -> tuple[tuple[str, str], ...]:
        return tuple(
            (option, f"{self.GROUP_CHALLENGE_PREFIX}{token}:{index}")
            for index, option in enumerate(options)
        )

    async def _restriction(
        self, chat_id: int, user_id: int, hold: GroupChallengeSnapshot | None, decided_at: datetime
    ) -> Literal["verification", "none", "other", "banned"]:
        return (await self._lookup_restriction(chat_id, user_id, hold, decided_at))[0]

    async def _lookup_restriction(
        self, chat_id: int, user_id: int, hold: GroupChallengeSnapshot | None, decided_at: datetime
    ) -> tuple[Literal["verification", "none", "other", "banned"], datetime | None]:
        """Whose restriction the member is under right now, and its end.

        Telegram does not say who set it. It is taken for ours if it ends as ours does (never, or on
        the stored date for older challenges) and nobody else was reported changing it.

        Raises if Telegram cannot say. An administrator acting between this answer and the
        request that follows cannot be detected; the Bot API has no conditional update.
        """
        try:
            until = await self.gateway.active_mute_until(chat_id, user_id)
        except LookupError:  # banned
            return "banned", None
        except Exception as error:
            if self._is_absent_member_lookup_error(error):
                return "none", None
            raise
        if until is None:
            return "none", None
        # Read after the lookup: the report may have come in meanwhile.
        latest_hold = self.repository.group_challenge_snapshot(chat_id, user_id)
        if latest_hold is not None and latest_hold.hold_replaced:
            return "other", until
        if hold is not None and hold.held_until is not None:
            ours = same_expiry(until, datetime.fromisoformat(hold.held_until))
            return "verification" if ours else "other", until
        # Challenges from before the expiry was stored: they were set shortly before the decision.
        latest = decided_at + timedelta(days=self.VERIFICATION_HOLD_DAYS)
        ours = latest - timedelta(hours=1) <= until <= latest or same_expiry(until, latest)
        return "verification" if ours else "other", until

    async def _release_verified(
        self, chat_id: int, user_id: int, token_hash: str, decided_at: datetime
    ) -> Literal["released", "kept", "unclear", "finished", "stale", "blocked"]:
        """Lift exactly the verification restriction; "kept" if something else governs the member.

        A mute it had replaced is put back with its own end. "unclear" if Telegram could not say
        then whether there was one: an administrator has to decide. "finished" if another caller
        already settled this pass and shows its result; "stale" if the membership is over; "blocked"
        if the account was put on the block list since, which passing does not override.

        ``decided_at`` is when the challenge was first passed, however often this is retried.
        Raises MemberBusyError while an outcome is not known yet. The pass itself stands
        whatever is raised, and the background tries again.
        """
        async with self._members.member_lock(
            chat_id, user_id, wait_seconds=self.MEMBER_LOCK_WAIT_SECONDS, own=VERIFICATION_RELEASE
        ) as lock:
            self._members.confirm(lock)
            current = self._passed_challenge(chat_id, user_id, token_hash)
            if isinstance(current, str):
                return current
            later = self._members.later_mute(chat_id, user_id, decided_at)
            if later is not None and later.status == "muted":
                return "kept"  # it already replaced this restriction and ends on its own
            if later is not None and self._members.may_still_land(later):
                raise MemberBusyError  # its outcome is not known yet
            restriction = await self._restriction(chat_id, user_id, current, decided_at)
            self._members.confirm(lock)
            latest = self._passed_challenge(chat_id, user_id, token_hash)
            if isinstance(latest, str):  # the member left or was removed during the lookup
                return latest
            if restriction == "none":
                self._members.end_write(chat_id, user_id, VERIFICATION_RELEASE)
                return "released"
            if restriction in {"other", "banned"}:
                logger.warning("onboarding.other_restriction_kept chat_id=%s user_id=%s", chat_id, user_id)
                return "kept"
            if self._members.is_pending(chat_id, user_id, VERIFICATION_RELEASE):
                raise MemberBusyError  # an earlier release may still arrive
            if current.prior_mute == PRIOR_MUTE_UNKNOWN:
                logger.warning("onboarding.unclear_hold_kept chat_id=%s user_id=%s", chat_id, user_id)
                return "unclear"
            prior = None if current.prior_mute is None else datetime.fromisoformat(current.prior_mute)
            if prior == FOREVER:
                return "kept"  # exactly what is in force now
            now = datetime.now(timezone.utc)
            if prior is not None and prior <= now:
                prior = None
            if prior is not None and prior < now + self.MIN_RESTORED_MUTE:
                raise MemberBusyError  # too short to be set again; lifted once it is over
            self._members.confirm(lock)
            self._members.begin_write(lock, VERIFICATION_RELEASE)
            try:
                if prior is None:
                    await self.gateway.release_member(chat_id, user_id)
                else:
                    await self.gateway.restore_mute(chat_id, user_id, prior)
            except Exception as error:
                if is_unknown_outcome(error) and not await self._release_landed(
                    chat_id, user_id, current, decided_at, "none" if prior is None else "other"
                ):
                    raise MemberBusyError from error
                self._members.end_write(chat_id, user_id, VERIFICATION_RELEASE)
                if not is_unknown_outcome(error):
                    raise
            else:
                self._members.end_write(chat_id, user_id, VERIFICATION_RELEASE)
            self.repository.forget_left_hold(chat_id, user_id)
        return "released" if prior is None else "kept"

    def _passed_challenge(
        self, chat_id: int, user_id: int, token_hash: str
    ) -> GroupChallengeSnapshot | Literal["finished", "stale", "blocked"]:
        """The passed challenge as long as it is this one and its member still waits for the release."""
        current = self.repository.group_challenge_snapshot(chat_id, user_id)
        if current is None or current.state not in {
            OnboardingState.PENDING_FIRST_MESSAGE, OnboardingState.OBSERVING
        }:
            return "stale"
        if current.token_hash is None:
            return "finished"
        if current.token_hash != token_hash:
            return "stale"
        return "blocked" if self.repository.is_user_blocked(user_id) else current

    async def _release_landed(
        self, chat_id: int, user_id: int, hold: GroupChallengeSnapshot | None, decided_at: datetime,
        expected: Literal["none", "other"],
    ) -> bool:
        try:
            return await self._restriction(chat_id, user_id, hold, decided_at) == expected
        except Exception:
            logger.warning("onboarding.release_lookup_failed chat_id=%s user_id=%s", chat_id, user_id, exc_info=True)
            return False

    async def _remove_rejected(
        self, chat_id: int, user_id: int, token_hash: str | None, decided_at: datetime
    ) -> Literal["removed", "kept", "stale", "resumed"]:
        """Remove a rejected member once; "kept" if their restriction was changed by somebody else.

        "resumed" if they were only rejected for being blocked and are not any more: the
        verification goes on where it was.

        Raises MemberBusyError while an outcome is not known yet. The rejection itself stands
        whatever is raised, the question never opens again, and the background tries again.
        """
        async with self._members.member_lock(
            chat_id, user_id, wait_seconds=self.MEMBER_LOCK_WAIT_SECONDS, own=VERIFICATION_BAN
        ) as lock:
            self._members.confirm(lock)
            current = self.repository.group_challenge_snapshot(chat_id, user_id)
            if (
                current is None or current.state is not OnboardingState.DECLINED
                or current.token_hash != token_hash
            ):
                return "stale"  # finished meanwhile, or the member is in a newer verification
            restriction, until = await self._lookup_restriction(chat_id, user_id, current, decided_at)
            if restriction == "banned":
                self._members.end_write(chat_id, user_id, VERIFICATION_BAN)
                return "removed"
            if self._members.is_pending(chat_id, user_id, VERIFICATION_BAN):
                raise MemberBusyError  # an earlier removal may still arrive
            if current.blocked_state is not None and not self.repository.is_user_blocked(user_id):
                return await self._resume_unblocked(chat_id, user_id, token_hash)
            if restriction != "verification" and not current.was_held:
                # The restriction never took effect, so its absence says nothing about an
                # administrator, and an unverified member must not stay. But if an earlier removal
                # may have worked and was undone since, being outside the group is enough.
                if self._members.was_sent(chat_id, user_id, VERIFICATION_BAN) and await self._left_the_group(
                    chat_id, user_id
                ):
                    self._members.end_write(chat_id, user_id, VERIFICATION_BAN)
                    return "kept"
            elif restriction != "verification" and not (
                # Not lifted or replaced by an administrator as far as we know: either Telegram has
                # already carried out our release, or put back the mute from before for us. So the
                # block list decides.
                (restriction == "none" or self._is_prior_mute(until, current))
                and not current.hold_replaced and self.repository.is_user_blocked(user_id)
            ):
                self._members.end_write(chat_id, user_id, VERIFICATION_BAN)
                logger.warning("onboarding.rejected_member_kept chat_id=%s user_id=%s", chat_id, user_id)
                return "kept"
            if current.blocked_state is not None and not self.repository.is_user_blocked(user_id):
                raise MemberBusyError  # unblocked just now: looked at anew
            self._members.confirm(lock)
            self._members.begin_write(lock, VERIFICATION_BAN)
            try:
                await self._ban_failed_verification(chat_id, user_id)
            except Exception as error:
                if is_unknown_outcome(error) and not await self._removal_landed(
                    chat_id, user_id, current, decided_at
                ):
                    raise MemberBusyError from error
                self._members.end_write(chat_id, user_id, VERIFICATION_BAN)
                # An account that no longer exists has nothing left to remove.
                if not is_unknown_outcome(error) and not self._is_terminal_expiry_error(error):
                    raise
            else:
                self._members.end_write(chat_id, user_id, VERIFICATION_BAN)
        return "removed"

    @staticmethod
    def _is_prior_mute(until: datetime | None, current: GroupChallengeSnapshot) -> bool:
        """Whether this is the mute from before the verification, as a passed challenge puts it back."""
        return until is not None and current.prior_mute not in {None, PRIOR_MUTE_UNKNOWN} and same_expiry(
            until, datetime.fromisoformat(str(current.prior_mute))
        )

    async def _resume_unblocked(
        self, chat_id: int, user_id: int, token_hash: str | None
    ) -> Literal["kept", "stale", "resumed"]:
        """Go on with a verification that only a block had ended, unless its member is gone by now."""
        sent = self._members.was_sent(chat_id, user_id, VERIFICATION_BAN)
        if await self._left_the_group(chat_id, user_id):
            if sent:
                self._members.end_write(chat_id, user_id, VERIFICATION_BAN)
            return "kept"
        now = datetime.now(timezone.utc)
        if not self.repository.resume_unblocked_challenge(
            chat_id, user_id, token_hash, now.isoformat(),
            (now + timedelta(minutes=self.secondary_verification_ttl_minutes)).isoformat(),
        ):
            if self.repository.is_user_blocked(user_id):
                raise MemberBusyError  # blocked once more meanwhile
            return "stale"
        if sent:
            self._members.end_write(chat_id, user_id, VERIFICATION_BAN)
        logger.info("onboarding.unblocked_challenge_resumed chat_id=%s user_id=%s", chat_id, user_id)
        return "resumed"

    async def _removal_landed(
        self, chat_id: int, user_id: int, hold: GroupChallengeSnapshot | None, decided_at: datetime
    ) -> bool:
        try:
            return await self._restriction(chat_id, user_id, hold, decided_at) == "banned"
        except Exception:
            logger.warning("onboarding.removal_lookup_failed chat_id=%s user_id=%s", chat_id, user_id, exc_info=True)
            return False

    async def _settle_rejection(
        self, decision: GroupChallengeDecision
    ) -> Literal["removed", "kept", "stale", "resumed"]:
        """Remove the member, then close the challenge and its card. Raises if that is not certain yet."""
        chat_id, user_id = decision.chat_id, decision.user_id
        outcome = await self._remove_rejected(
            chat_id, user_id, decision.token_hash, datetime.fromisoformat(decision.decided_at)
        )
        if outcome in {"stale", "resumed"}:
            return outcome
        if not self.repository.finalize_group_challenge(
            chat_id, user_id, datetime.now(timezone.utc).isoformat(), decision.token_hash
        ):
            return outcome  # its card is no longer ours
        removed_text = (
            self.GROUP_CHALLENGE_BLOCKED_TEXT if self.repository.is_user_blocked(user_id)
            else self.group_challenge_failure_text
        )
        await self._replace_group_challenge_message(
            chat_id, decision.message_id, user_id,
            removed_text if outcome == "removed" else self.GROUP_CHALLENGE_FAILURE_SKIPPED_TEXT,
            delete_after_seconds=self.TEMPORARY_NOTICE_DELETE_SECONDS,
        )
        return outcome

    async def _try_to_settle(
        self, decision: GroupChallengeDecision
    ) -> Literal["removed", "kept", "stale", "resumed", "unfinished"]:
        """Carry out a rejection that is already stored; whatever fails is left to the background."""
        try:
            return await self._settle_rejection(decision)
        except MemberBusyError:
            logger.warning(
                "onboarding.rejection_unconfirmed chat_id=%s user_id=%s", decision.chat_id, decision.user_id
            )
        except Exception:
            logger.exception(
                "onboarding.group_challenge_ban_failed chat_id=%s user_id=%s", decision.chat_id, decision.user_id
            )
        return "unfinished"

    async def _reject(
        self, decision: GroupChallengeDecision, removed_reason: str
    ) -> JoinVerificationOutcome:
        outcome = await self._try_to_settle(decision)
        if outcome == "stale":
            return self._stale_challenge(decision.chat_id, decision.user_id)
        if outcome == "resumed":
            state = self.repository.onboarding_state(decision.chat_id, decision.user_id) or OnboardingState.DECLINED
            passed = state in {OnboardingState.PENDING_FIRST_MESSAGE, OnboardingState.OBSERVING}
            return JoinVerificationOutcome(
                passed, state, self.ALREADY_PASSED_TEXT if passed else self.UNBLOCKED_MEMBER_TEXT
            )
        reason = {
            "removed": removed_reason, "kept": self.REJECTION_KEPT_TEXT, "unfinished": self.REJECTION_PENDING_TEXT,
        }[outcome]
        return JoinVerificationOutcome(False, OnboardingState.DECLINED, reason)

    async def _left_the_group(self, chat_id: int, user_id: int) -> bool:
        try:
            return not await self.gateway.is_group_member(chat_id, user_id)
        except Exception as error:
            if self._is_absent_member_lookup_error(error):
                return True
            raise

    async def _rejection_blocks_join(self, chat_id: int, user_id: int) -> bool:
        """Finish an open rejection first, so that joining again cannot replace it with a new question.

        Raises if it cannot be finished yet.
        """
        decision = self.repository.unfinished_rejection(chat_id=chat_id, user_id=user_id)
        # "kept" means the restriction is gone or was replaced, e.g. unbanned by an administrator.
        return decision is not None and await self._settle_rejection(decision) == "removed"

    async def resume_unfinished_group_decisions(self, allowed_group_ids: frozenset[int]) -> int:
        """Release or remove members whose settled challenge was cut off, e.g. by a restart."""
        finished = 0
        now = datetime.now(timezone.utc)
        before = now - timedelta(seconds=self.UNFINISHED_DECISION_SECONDS)
        for decision in self.repository.unfinished_group_decisions(
            before.isoformat(), now.isoformat(), allowed_group_ids
        ):
            try:
                finished += await self._finish_decision(decision)
            except MemberBusyError:
                logger.info(
                    "onboarding.group_decision_waiting chat_id=%s user_id=%s", decision.chat_id, decision.user_id
                )
                self.repository.defer_group_decision(decision, datetime.now(timezone.utc).isoformat(), None)
            except Exception:
                # Waiting as long again as it has already taken doubles the pause, up to an hour.
                failed_at = datetime.now(timezone.utc)
                pause = min(
                    max(failed_at - datetime.fromisoformat(decision.decided_at), timedelta(minutes=1)),
                    timedelta(hours=1),
                )
                logger.exception(
                    "onboarding.group_decision_resume_failed chat_id=%s user_id=%s retry_seconds=%s",
                    decision.chat_id, decision.user_id, int(pause.total_seconds()),
                )
                self.repository.defer_group_decision(
                    decision, failed_at.isoformat(), (failed_at + pause).isoformat()
                )
        for chat_id, user_id, due_at, attempts in self.repository.due_verification_reviews(
            datetime.now(timezone.utc).isoformat(), allowed_group_ids
        ):
            await self._deliver_review(chat_id, user_id, due_at, attempts, recheck=True)
        if finished:
            logger.info("onboarding.group_decisions_resumed count=%s", finished)
        return finished

    async def _reject_blocked(self, chat_id: int, user_id: int, token_hash: str) -> JoinVerificationOutcome:
        """End the challenge of an account that was blocked meanwhile, as a stored rejection."""
        decision = self.repository.reject_blocked_challenge(
            token_hash, user_id, datetime.now(timezone.utc).isoformat()
        )
        if decision is None:
            return self._stale_challenge(chat_id, user_id)
        logger.warning("onboarding.blocked_member_rejected chat_id=%s user_id=%s", chat_id, user_id)
        return await self._reject(decision, self.BLOCKED_MEMBER_TEXT)

    async def _finish_decision(self, decision: GroupChallengeDecision) -> bool:
        chat_id, user_id = decision.chat_id, decision.user_id
        decided_at = datetime.fromisoformat(decision.decided_at)
        if decision.approved:
            assert decision.token_hash is not None
            outcome = await self._release_verified(chat_id, user_id, decision.token_hash, decided_at)
            if outcome == "stale" or outcome == "finished":
                return False
            if outcome == "blocked":
                return (await self._reject_blocked(chat_id, user_id, decision.token_hash)).reason == self.BLOCKED_MEMBER_TEXT
        else:
            return await self._settle_rejection(decision) != "stale"
        if await self._complete_pass(chat_id, user_id, decision.message_id, decision.token_hash, outcome):
            return True
        if self._passed_challenge(chat_id, user_id, decision.token_hash) == "blocked":  # during the release
            return (await self._reject_blocked(chat_id, user_id, decision.token_hash)).reason == self.BLOCKED_MEMBER_TEXT
        return False

    async def _complete_pass(
        self, chat_id: int, user_id: int, message_id: int | None, token_hash: str,
        outcome: Literal["released", "kept", "unclear"],
    ) -> bool:
        """Close a passed challenge. An administrator's review is stored with that, then shown.

        False, leaving the card alone, if this is not the current decision any more, or if the
        account was blocked while the release was on its way: then the member has to be removed.
        """
        now = datetime.now(timezone.utc)
        if outcome == "unclear":
            due_at = (now + timedelta(seconds=self.UNFINISHED_DECISION_SECONDS)).isoformat()
            if not self.repository.finalize_group_challenge(
                chat_id, user_id, now.isoformat(), token_hash, review_at=due_at, passed=True
            ):
                return False
            await self._deliver_review(chat_id, user_id, due_at, 0, recheck=False)
            return True
        if not self.repository.finalize_group_challenge(chat_id, user_id, now.isoformat(), token_hash, passed=True):
            return False
        await self._replace_group_challenge_message(
            chat_id, message_id, user_id,
            self.GROUP_CHALLENGE_WELCOME_TEXT if outcome == "released" else self.GROUP_CHALLENGE_KEPT_TEXT,
            delete_after_seconds=self.TEMPORARY_NOTICE_DELETE_SECONDS,
        )
        return True

    async def _deliver_review(
        self, chat_id: int, user_id: int, due_at: str, attempts: int, *, recheck: bool
    ) -> None:
        """Ask the administrators to check a kept restriction; only the message is ever repeated.

        Tried again after 1, 2, 4… minutes, up to an hour, until it arrived or nobody needs it.
        """
        pause = min(self.UNFINISHED_DECISION_SECONDS * (1 << min(attempts, 10)), 3600)
        next_at = (datetime.now(timezone.utc) + timedelta(seconds=pause)).isoformat()
        if not self.repository.move_verification_review(chat_id, user_id, due_at, next_at):
            return
        snapshot = self.repository.group_challenge_snapshot(chat_id, user_id)
        message_id = snapshot.message_id if snapshot else None
        try:
            async with asyncio.timeout(self.REVIEW_TIMEOUT_SECONDS):
                if recheck and not await self._still_muted(chat_id, user_id):
                    if self.repository.move_verification_review(chat_id, user_id, next_at, None):
                        await self._close_review(chat_id, user_id, message_id)
                    return
                shown_in = await self._show_review(chat_id, user_id, message_id, next_at)
                if shown_in is None:
                    await self._close_review(chat_id, user_id, message_id)
                    return
                message_id = shown_in
        except Exception:
            logger.exception(
                "onboarding.review_notice_failed chat_id=%s user_id=%s retry_seconds=%s", chat_id, user_id, pause
            )
            return
        if self.repository.move_verification_review(chat_id, user_id, next_at, None, message_id):
            _ = self.repository.cancel_message_deletion(chat_id, message_id)
        else:  # settled while it was sent
            self.repository.schedule_message_deletion(
                chat_id, message_id,
                (datetime.now(timezone.utc) + timedelta(seconds=self.TEMPORARY_NOTICE_DELETE_SECONDS)).isoformat(),
            )

    async def _close_review(self, chat_id: int, user_id: int, message_id: int | None) -> None:
        """Nothing is left to check, so the card says only that the member passed.

        Unless the member left meanwhile, or is verified anew: then the card is not this one's.
        """
        current = self.repository.group_challenge_snapshot(chat_id, user_id)
        if (
            current is not None and current.token_hash is None and current.message_id == message_id
            and current.state in {OnboardingState.PENDING_FIRST_MESSAGE, OnboardingState.OBSERVING}
        ):
            await self._replace_group_challenge_message(
                chat_id, message_id, user_id, self.GROUP_CHALLENGE_WELCOME_TEXT,
                delete_after_seconds=self.TEMPORARY_NOTICE_DELETE_SECONDS,
            )

    async def _still_muted(self, chat_id: int, user_id: int) -> bool:
        try:
            return await self.gateway.active_mute_until(chat_id, user_id) is not None
        except LookupError:  # banned since
            return False
        except Exception:
            return True  # better one message too many

    async def _show_review(
        self, chat_id: int, user_id: int, message_id: int | None, claim: str
    ) -> int | None:
        """Turn the question into the review, or post it if that message is gone. Returns its message.

        None, showing nothing, once an administrator has dealt with it or the member is gone.
        """
        username = self.repository.onboarding_username(chat_id, user_id)
        if not self.repository.review_is_claimed(chat_id, user_id, claim):
            return None
        if message_id is not None:
            try:
                await self.gateway.replace_group_verification_message(
                    chat_id, message_id, user_id, username, self.GROUP_CHALLENGE_UNCLEAR_TEXT, None, None
                )
                return message_id
            except Exception as error:
                detail = str(error).lower()
                if "message is not modified" in detail:
                    return message_id  # an earlier attempt worked although its answer was lost
                if not any(gone in detail for gone in (
                    "message to edit not found", "message can't be edited", "message_id_invalid"
                )):
                    raise
            if not self.repository.review_is_claimed(chat_id, user_id, claim):
                return None
        return await self.gateway.send_verification_review(
            chat_id, user_id, username, self.GROUP_CHALLENGE_UNCLEAR_TEXT
        )

    async def verify_group_challenge(
        self,
        callback_data: str,
        telegram_user_id: int,
        *,
        username: str | None = None,
        display_name: str | None = None,
        chat_id: int | None = None,
    ) -> JoinVerificationOutcome:
        """Answer a second-stage question; with ``chat_id`` only one that belongs to that group."""
        try:
            prefix, token, index_text = callback_data.split(":", maxsplit=2)
            if prefix != self.GROUP_CHALLENGE_PREFIX.removesuffix(":"):
                raise ValueError
            selected_index = int(index_text)
        except ValueError:
            return JoinVerificationOutcome(False, OnboardingState.DECLINED, "验证请求无效")
        owner = self.repository.challenge_owner(self._token_hash(token))
        if owner is not None and chat_id is not None and owner[0] != chat_id:
            return JoinVerificationOutcome(False, OnboardingState.DECLINED, "验证请求无效")
        if owner is not None and owner[1] == telegram_user_id and self.repository.is_user_blocked(telegram_user_id):
            return await self._reject_blocked(*owner, self._token_hash(token))
        # A wrong answer switches to a new question, so eliminating options across
        # attempts does not help: random guessing passes 1 - (3/4)^3 ≈ 58%, not 75%.
        next_prompt, next_options, next_answer_index, next_token = self._new_group_question()
        decided_at = datetime.now(timezone.utc)
        result = self.repository.resolve_group_challenge(
            self._token_hash(token),
            telegram_user_id,
            selected_index,
            decided_at.isoformat(),
            next_token_hash=self._token_hash(next_token),
            next_answer_index=next_answer_index,
        )
        if result.chat_id is None:
            # Pressed again after a pass that was cut off: finish it instead of refusing.
            result = self.repository.passed_group_challenge(self._token_hash(token), telegram_user_id)
        if result.chat_id is None and self.repository.unfinished_rejection(
            token_hash=self._token_hash(token), user_id=telegram_user_id
        ) is not None:
            return JoinVerificationOutcome(False, OnboardingState.DECLINED, self.REJECTION_PENDING_TEXT)
        if result.chat_id is None:
            return JoinVerificationOutcome(False, OnboardingState.DECLINED, "验证已过期或不属于当前账号")
        if result.accepted:
            try:
                outcome = await self._release_verified(
                    result.chat_id, result.user_id or telegram_user_id, self._token_hash(token),
                    datetime.fromisoformat(result.decided_at or decided_at.isoformat()),
                )
            except MemberBusyError:
                # Already passed: the background finishes it, without another question or a deadline.
                return JoinVerificationOutcome(
                    True, OnboardingState.PENDING_FIRST_MESSAGE, "验证已通过，正在确认禁言状态，稍后会自动处理。"
                )
            except Exception:
                logger.exception(
                    "onboarding.group_challenge_release_failed chat_id=%s user_id=%s",
                    result.chat_id,
                    result.user_id,
                )
                # Never back to an open question: its deadline would remove a member who passed.
                return JoinVerificationOutcome(
                    True, OnboardingState.PENDING_FIRST_MESSAGE, "验证已通过，但暂时无法解除禁言，稍后会自动重试。"
                )
            if outcome == "finished":
                return JoinVerificationOutcome(
                    True, OnboardingState.PENDING_FIRST_MESSAGE, self.ALREADY_PASSED_TEXT
                )
            if outcome == "stale":
                return self._stale_challenge(result.chat_id, result.user_id or telegram_user_id)
            if outcome == "blocked":
                return await self._reject_blocked(
                    result.chat_id, result.user_id or telegram_user_id, self._token_hash(token)
                )
            member = (result.chat_id, result.user_id or telegram_user_id)
            if not await self._complete_pass(
                *member, result.message_id, self._token_hash(token), outcome
            ) and self._passed_challenge(*member, self._token_hash(token)) == "blocked":
                return await self._reject_blocked(*member, self._token_hash(token))
            return JoinVerificationOutcome(
                True, OnboardingState.PENDING_FIRST_MESSAGE,
                {
                    "released": "验证通过，已解除禁言。首次发言仍会经 AI 审核。",
                    "kept": "验证通过。你目前另有禁言，已保留，如有疑问请联系管理员。",
                    "unclear": "验证通过。暂不确定你入群前是否已有禁言，需由管理员核实后解除，请联系管理员。",
                }[outcome],
            )
        if result.terminal:
            return await self._reject(
                GroupChallengeDecision(
                    result.chat_id, result.user_id or telegram_user_id, result.message_id, False,
                    self._token_hash(token), result.decided_at or decided_at.isoformat(),
                ),
                f"三次回答错误，已{self.verification_ban_summary}",
            )
        if result.message_id is not None:
            try:
                await self.gateway.update_group_vps_challenge(
                    result.chat_id,
                    result.message_id,
                    result.user_id or telegram_user_id,
                    username,
                    next_prompt,
                    self._group_choices(next_options, next_token),
                    self.secondary_verification_ttl_minutes,
                    result.attempts_left,
                    display_name=display_name,
                    expires_at=result.expires_at,
                )
                if result.expires_at is None:
                    raise RuntimeError("rotated challenge is missing its deadline")
                registered = self.repository.set_group_challenge_message_id(
                    result.chat_id, result.user_id or telegram_user_id, result.message_id,
                    datetime.now(timezone.utc).isoformat(), result.expires_at,
                    token_hash=self._token_hash(next_token),
                )
                if not registered:
                    await self._handle_unregistered_group_challenge(
                        result.chat_id, result.user_id or telegram_user_id, result.message_id
                    )
            except Exception:
                # The member did not receive a usable new question. Recover through
                # the durable delivery queue; don't expire them on the old answer timer.
                recovered = self.repository.retry_failed_group_challenge_edit(
                    result.chat_id, result.user_id or telegram_user_id,
                    self._token_hash(next_token), result.message_id,
                    datetime.now(timezone.utc).isoformat(),
                )
                logger.exception(
                    "onboarding.group_challenge_rotate_failed chat_id=%s user_id=%s",
                    result.chat_id,
                    result.user_id,
                )
                if recovered:
                    return JoinVerificationOutcome(
                        False, OnboardingState.SECONDARY_VERIFICATION_PENDING,
                        "题目更新失败，正在重新发送，请稍候。剩余答题次数保留。",
                    )
                await self._handle_unregistered_group_challenge(
                    result.chat_id, result.user_id or telegram_user_id, result.message_id
                )
        return JoinVerificationOutcome(
            False,
            OnboardingState.SECONDARY_VERIFICATION_PENDING,
            f"回答错误，已换一道新题，还可尝试 {result.attempts_left} 次。",
        )

    def _stale_challenge(self, chat_id: int, user_id: int) -> JoinVerificationOutcome:
        """A newer verification session took over, so this decision must not change anything."""
        logger.info("onboarding.group_challenge_superseded chat_id=%s user_id=%s", chat_id, user_id)
        state = self.repository.onboarding_state(chat_id, user_id) or OnboardingState.DECLINED
        return JoinVerificationOutcome(False, state, "这次验证已失效，请以最新的验证消息为准。")

    async def resolve_group_challenge_by_admin(
        self, token: str, approved: bool, *, chat_id: int | None = None,
        callback_message_id: int | None = None,
    ) -> JoinVerificationOutcome:
        """A group administrator may settle an active second-stage verification."""
        decided_at = datetime.now(timezone.utc)
        owner = self.repository.challenge_owner(self._token_hash(token)) if approved else None
        if owner is not None and self.repository.is_user_blocked(owner[1]):
            # Nothing is settled: unblocking is a decision of its own, and has its own command.
            return JoinVerificationOutcome(
                False, self.repository.onboarding_state(*owner) or OnboardingState.DECLINED,
                "该账号在封禁名单中，请先解除封禁再通过验证。",
            )
        result = self.repository.resolve_group_challenge_by_admin(
            self._token_hash(token), decided_at.isoformat(), approved, chat_id,
            callback_message_id if chat_id is not None else None,
        )
        if result.chat_id is None and approved:
            result = self.repository.passed_group_challenge(self._token_hash(token), chat_id=chat_id)
        if result.chat_id is None and self.repository.unfinished_rejection(
            token_hash=self._token_hash(token), chat_id=chat_id
        ) is not None:
            return JoinVerificationOutcome(False, OnboardingState.DECLINED, self.REJECTION_PENDING_TEXT)
        if result.chat_id is None or result.user_id is None:
            return JoinVerificationOutcome(False, OnboardingState.DECLINED, "验证已过期或已处理")
        if not approved:
            return await self._reject(
                GroupChallengeDecision(
                    result.chat_id, result.user_id, result.message_id, False,
                    self._token_hash(token), result.decided_at or decided_at.isoformat(),
                ),
                f"管理员已拒绝验证，已{self.verification_ban_summary}",
            )
        try:
            outcome = await self._release_verified(
                result.chat_id, result.user_id, self._token_hash(token),
                datetime.fromisoformat(result.decided_at or decided_at.isoformat()),
            )
            if outcome == "finished":
                return JoinVerificationOutcome(
                    True, OnboardingState.PENDING_FIRST_MESSAGE, self.ALREADY_PASSED_TEXT
                )
            if outcome == "stale":
                return self._stale_challenge(result.chat_id, result.user_id)
            if outcome == "blocked":
                return await self._reject_blocked(result.chat_id, result.user_id, self._token_hash(token))
            reason = {
                "released": "管理员已通过验证并解除禁言。",
                "kept": "管理员已通过验证；该成员另有禁言，已保留，如需解除请在群成员管理中操作。",
                "unclear": "管理员已通过验证；入群时未能查到该成员是否已有禁言，限制已保留，请核实后手动解除。",
            }[outcome]
        except MemberBusyError:
            return JoinVerificationOutcome(
                True, OnboardingState.PENDING_FIRST_MESSAGE,
                "管理员已通过验证；该成员的禁言状态正在确认，稍后会自动处理。",
            )
        except Exception:
            logger.exception(
                "onboarding.group_challenge_admin_release_failed chat_id=%s user_id=%s",
                result.chat_id,
                result.user_id,
            )
            return JoinVerificationOutcome(
                True, OnboardingState.PENDING_FIRST_MESSAGE,
                "已记录通过，但暂时无法解除禁言，稍后会自动重试；也可在群成员管理中手动解除。",
            )
        if not await self._complete_pass(
            result.chat_id, result.user_id, result.message_id, self._token_hash(token), outcome
        ) and self._passed_challenge(result.chat_id, result.user_id, self._token_hash(token)) == "blocked":
            return await self._reject_blocked(result.chat_id, result.user_id, self._token_hash(token))
        return JoinVerificationOutcome(True, OnboardingState.PENDING_FIRST_MESSAGE, reason)

    async def _handle_unregistered_group_challenge(self, chat_id: int, user_id: int, message_id: int) -> None:
        """Retire a losing delivery, or finish the card after an administrator won."""
        logger.warning(
            "onboarding.group_challenge_registration_rejected chat_id=%s user_id=%s message_id=%s",
            chat_id, user_id, message_id,
        )
        try:
            snapshot = self.repository.group_challenge_snapshot(chat_id, user_id)
            if snapshot is not None and snapshot.message_id == message_id and snapshot.token_hash is not None:
                # The administrator adopted this exact card before awaiting
                # Telegram. They or the background will settle it.
                return
            # An administrator may already have cancelled the rotation guard
            # before a late edit overwrote their final card. Re-arm cleanup
            # before another Telegram call, including final-card replacement.
            self.repository.schedule_message_deletion(
                chat_id,
                message_id,
                (datetime.now(timezone.utc) + timedelta(seconds=self.TEMPORARY_NOTICE_DELETE_SECONDS)).isoformat(),
            )
            if snapshot is not None:
                if snapshot.state in {OnboardingState.VERIFICATION_DEPARTURE_PENDING, OnboardingState.VERIFICATION_DEPARTURE_BANNED}:
                    await self._replace_group_challenge_message(
                        chat_id, message_id, user_id,
                        self.group_challenge_failure_text if snapshot.state is OnboardingState.VERIFICATION_DEPARTURE_BANNED
                        else "❌ 入群二次验证未完成，用户已退出群组。封禁处理中。",
                        delete_after_seconds=self.TEMPORARY_NOTICE_DELETE_SECONDS,
                    )
                    return
                if snapshot.token_hash is None and snapshot.state in {
                    OnboardingState.PENDING_FIRST_MESSAGE, OnboardingState.OBSERVING, OnboardingState.DECLINED,
                }:
                    approved = snapshot.state is not OnboardingState.DECLINED
                    if approved and snapshot.prior_mute == PRIOR_MUTE_UNKNOWN and not snapshot.hold_replaced:
                        # A late edit covered the request for an administrator's review.
                        self.repository.request_verification_review(
                            chat_id, user_id, datetime.now(timezone.utc).isoformat()
                        )
                        return
                    text = (
                        self.GROUP_CHALLENGE_WELCOME_TEXT if approved
                        else self.group_challenge_failure_text
                    )
                    await self._replace_group_challenge_message(
                        chat_id,
                        message_id,
                        user_id,
                        text,
                        delete_after_seconds=self.TEMPORARY_NOTICE_DELETE_SECONDS,
                    )
                    return
            await self.gateway.delete_message(chat_id, message_id)
            _ = self.repository.cancel_message_deletion(chat_id, message_id)
        except Exception:
            # The gateway's durable orphan guard remains available for retry.
            logger.exception(
                "onboarding.unregistered_group_challenge_cleanup_failed chat_id=%s user_id=%s message_id=%s",
                chat_id, user_id, message_id,
            )

    async def _replace_group_challenge_message(
        self,
        chat_id: int,
        message_id: int | None,
        user_id: int,
        text: str,
        delete_after_seconds: int | None = None,
    ) -> None:
        if message_id is None:
            return
        try:
            await self.gateway.replace_group_verification_message(
                chat_id,
                message_id,
                user_id,
                self.repository.onboarding_username(chat_id, user_id),
                text,
                delete_after_seconds,
                self.welcome_channel_url_by_group.get(chat_id)
                if text == self.GROUP_CHALLENGE_WELCOME_TEXT
                else None,
            )
            if delete_after_seconds is None:
                _ = self.repository.cancel_message_deletion(chat_id, message_id)
        except Exception as error:
            # The Telegram action must not be considered failed only because an old challenge
            # message was removed by another moderator.
            if "message to edit not found" in str(error).lower():
                logger.info(
                    (
                        "onboarding.group_challenge_message_already_removed "
                        "chat_id=%s message_id=%s"
                    ),
                    chat_id,
                    message_id,
                )
                return
            logger.exception(
                "onboarding.group_challenge_message_replace_failed chat_id=%s message_id=%s",
                chat_id,
                message_id,
            )

    def mark_first_message(self, chat_id: int, user_id: int, timestamp: datetime) -> bool:
        """Advance the onboarding state for verified newcomers only."""
        is_first_message = self.repository.mark_first_message(chat_id, user_id, timestamp.isoformat())
        if is_first_message:
            logger.info("onboarding.first_message_started chat_id=%s user_id=%s", chat_id, user_id)
        return is_first_message

    def mark_first_observed_message(self, chat_id: int, user_id: int, timestamp: datetime) -> bool:
        """Return true for the first message this Bot sees from a member in this group.

        This deliberately works for existing members as well as members that joined after
        the Bot. The onboarding state update remains best-effort bookkeeping only.
        """
        _ = self.mark_first_message(chat_id, user_id, timestamp)
        first_observed = self.repository.mark_first_observed_message(
            chat_id, user_id, timestamp.isoformat()
        )
        if first_observed:
            logger.info("message.first_observed chat_id=%s user_id=%s", chat_id, user_id)
        return first_observed

    async def expire_pending_verifications(
        self, now: datetime | None = None, *, allowed_group_ids: frozenset[int] | None = None
    ) -> int:
        """Reject/ban unverified joins whose deadline passed, retrying Telegram failures later.

        ``allowed_group_ids`` limits this to the groups being served; an empty set does nothing.
        """
        current = now or datetime.now(timezone.utc)
        timestamp = current.isoformat()
        retry_before = (current - timedelta(minutes=2)).isoformat()
        departures = self.repository.pending_verification_departures(retry_before, allowed_group_ids)
        abandoned = self.repository.reopen_abandoned_expiries(retry_before, allowed_group_ids)
        if abandoned:
            logger.info("onboarding.abandoned_expiries_reopened count=%s", abandoned)
        expired = self.repository.expired_pending_verifications(
            timestamp, self._undelivered_challenge_deadline(current), allowed_group_ids
        )
        # A join-request flood can leave thousands of expired rows. Eight workers
        # reduce recovery from roughly an hour to minutes while staying below
        # Telegram's normal Bot API request budget.
        semaphore = asyncio.Semaphore(8)

        async def process(
            record: tuple[int, int, str, OnboardingState, str | None]
        ) -> int:
            async with semaphore:
                return await self._expire_pending_verification(record, current, timestamp)

        async def retry_departure(record: tuple[int, int]) -> int:
            async with semaphore:
                chat_id, user_id = record
                if self.repository.claim_verification_departure(chat_id, user_id, timestamp, retry_before=retry_before):
                    return int(await self._complete_verification_departure(
                        chat_id, user_id, timestamp, retry=True
                    ))
                return 0

        return sum(await asyncio.gather(
            *(process(record) for record in expired),
            *(retry_departure(record) for record in departures),
        ))

    async def _expire_pending_verification(
        self,
        record: tuple[int, int, str, OnboardingState, str | None],
        current: datetime,
        timestamp: str,
    ) -> int:
        chat_id, user_id, verification_flow, state, token_hash = record
        if state is OnboardingState.VERIFICATION_PENDING and verification_flow == "join_request":
            last_applied_at, last_left_at = self._last_seen(chat_id, user_id)
            try:
                already_joined = await self.gateway.is_group_member(chat_id, user_id)
            except Exception as error:
                if self._is_absent_member_lookup_error(error):
                    already_joined = False
                    logger.info(
                        "onboarding.expiry_requester_not_member chat_id=%s user_id=%s",
                        chat_id,
                        user_id,
                    )
                else:
                    # Membership is genuinely unknown. Never turn a failed read into a
                    # destructive decline: leave the row pending for the next cycle.
                    logger.warning(
                        (
                            "onboarding.expiry_member_status_lookup_deferred "
                            "chat_id=%s user_id=%s reason=%s"
                        ),
                        chat_id,
                        user_id,
                        error,
                    )
                    return 0
            if already_joined:
                # The new-member event can be delayed or missed during a deployment.
                # Do not reject an already approved member; convert them to the second
                # stage instead, which gets its own fresh timeout.
                # Only if the answer still holds: not for a newer application, nor after a departure.
                approved = self.repository.mark_join_request_manually_approved(
                    chat_id, user_id, timestamp, token_hash=token_hash or "", last_left_at=last_left_at,
                    last_applied_at=last_applied_at,
                )
                if approved is not None:
                    await self._begin_second_stage(chat_id, user_id, approved, current)
                return 0
            if self.repository.retire_superseded_application(chat_id, user_id, token_hash, timestamp):
                # A decline would hit the newer application, or nothing: the member has left since.
                logger.info("onboarding.superseded_application_retired chat_id=%s user_id=%s", chat_id, user_id)
                return 0
        # Claim the row before calling Telegram. This prevents a delayed timeout worker
        # from removing a member an administrator has just approved.
        if not self.repository.claim_expired_verification(
            chat_id, user_id, state, timestamp, self._undelivered_challenge_deadline(current), token_hash
        ):
            logger.info(
                "onboarding.expiry_skipped_already_resolved chat_id=%s user_id=%s flow=%s",
                chat_id,
                user_id,
                verification_flow,
            )
            return 0
        if state is OnboardingState.SECONDARY_VERIFICATION_PENDING:
            # Timing out is as final as a third wrong answer, and is carried out in the same way.
            decision = self.repository.unfinished_rejection(chat_id=chat_id, user_id=user_id)
            if decision is None or await self._try_to_settle(decision) not in {"removed", "kept"}:
                return 0
            logger.info(
                "onboarding.expired chat_id=%s user_id=%s flow=%s", chat_id, user_id, verification_flow
            )
            return 1
        try:
            if state is OnboardingState.VERIFICATION_PENDING and verification_flow == "join_request":
                await self.gateway.decline_join_request(chat_id, user_id)
            else:
                # A first-stage record from before direct joins got their question in the group.
                await self._ban_failed_verification(chat_id, user_id)
        except Exception as error:
            if self._is_terminal_expiry_error(error):
                finalized = self._finalize_expired_record(
                    chat_id, user_id, verification_flow, state, timestamp, token_hash
                )
                logger.info(
                    "onboarding.expiry_already_closed chat_id=%s user_id=%s flow=%s reason=%s",
                    chat_id,
                    user_id,
                    verification_flow,
                    error,
                )
                return int(finalized)
            self.repository.reopen_expired_verification(chat_id, user_id, state, timestamp, token_hash)
            logger.exception(
                "onboarding.expiry_action_failed chat_id=%s user_id=%s flow=%s",
                chat_id,
                user_id,
                verification_flow,
            )
            return 0
        finalized = self._finalize_expired_record(
            chat_id, user_id, verification_flow, state, timestamp, token_hash
        )
        if finalized:
            logger.info(
                "onboarding.expired chat_id=%s user_id=%s flow=%s",
                chat_id,
                user_id,
                verification_flow,
            )
        return int(finalized)

    def _finalize_expired_record(
        self,
        chat_id: int,
        user_id: int,
        verification_flow: str,
        state: OnboardingState,
        timestamp: str,
        token_hash: str | None,
    ) -> bool:
        if state is OnboardingState.VERIFICATION_PENDING and verification_flow == "join_request":
            return self.repository.delete_expired_application(chat_id, user_id, token_hash)
        return self.repository.finalize_expired_verification(chat_id, user_id, timestamp)

    @staticmethod
    def _token_hash(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()
