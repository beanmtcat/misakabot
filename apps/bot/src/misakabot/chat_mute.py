"""Self-mute action exposed to the chat model as a tool.

*Whether* the self-mute tool exists at all is decided by ``mute_intent`` from the sender's
current message. *Who* is muted and for *how long* are bound here from Telegram metadata and
server-side duration parsing. ``mute_ledger`` makes each mute happen at most once.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .domain import DEFAULT_MUTE_MINUTES, MAX_MUTE_MINUTES, MIN_MUTE_MINUTES, OnboardingState, is_mute_length
from .mute_ledger import (
    MemberBusyError,
    MemberLock,
    MemberRestrictor,
    MuteLedger,
    MuteRecord,
    VerificationPendingError,
)
from .owner_moderation import (
    AdminChecker,
    format_duration_zh,
)
from .repository import AuditRepository

logger = logging.getLogger(__name__)
logger.addHandler(logging.NullHandler())

MUTE_RELEASE_CALLBACK_PREFIX = "mute_release:"

MemberCheck = Callable[[int, int], Awaitable[bool]]


def mute_notice(record: MuteRecord, now: datetime) -> str:
    """The factual outcome shown to the group, independent of whatever the model wrote."""
    if record.kind == "unmute":
        return {
            "released": f"🔓 已帮 {record.target_name or '群友'}（ID：{record.target_id}）解除禁言。",
            "failed": "🔓 解除禁言没有成功，请检查我的权限或稍后再试。",
        }.get(record.status, "🔓 暂时无法确认是否已经解除禁言，请查看一下对方的状态。")
    if record.kind == "checkin" and record.status != "failed":
        return record.reason
    duration = format_duration_zh(record.minutes)
    if record.status == "failed":
        return "🤐 这次禁言没有生效，可能是我缺少权限。"
    if record.status == "released":
        return f"🔓 {record.target_name or '群友'}（ID：{record.target_id}）的这次禁言已经解除。"
    if record.status == "unknown":
        return "🤐 没能确认这次禁言是否生效过，现在已不再处理，请管理员留意一下。"
    if record.status != "muted":
        return "🤐 暂时无法确认这次禁言是否生效，请管理员查看一下。"
    if record.kind == "self":
        return f"🤐 已按你的要求将你禁言 {duration}。"
    text = f"🤐 已将 {record.target_name or '群友'}（ID：{record.target_id}）禁言 {duration}"
    if record.reason:
        text += f"\n理由：{record.reason}"
    if mute_release_keyboard(record, now) is None:
        return f"{text}（已到期）"
    return f"{text}\n如有误判，管理员可点下方按钮解除。"


def mute_release_keyboard(record: MuteRecord, now: datetime) -> InlineKeyboardMarkup | None:
    if record.status != "muted" or record.kind != "owner" or now >= record.muted_until:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(
            text="🔓 解除禁言", callback_data=f"{MUTE_RELEASE_CALLBACK_PREFIX}{record.id}"
        )
    ]])


class SelfMuteAction:
    """One-shot mute of the sender for the time they asked for; the model cannot change it."""

    minutes: int = DEFAULT_MUTE_MINUTES

    def __init__(
        self,
        *,
        chat_id: int,
        actor_id: int,
        target_id: int,
        trigger_message_id: int,
        repository: AuditRepository,
        ledger: MuteLedger,
        is_authorized_admin: AdminChecker,
        restrict_member: MemberRestrictor,
        is_member_unrestricted: MemberCheck,
        owner_user_id: int | None = None,
    ) -> None:
        self._owner_user_id: int | None = owner_user_id
        self._chat_id: int = chat_id
        self._actor_id: int = actor_id
        self._target_id: int = target_id
        self._trigger_message_id: int = trigger_message_id
        self._repository: AuditRepository = repository
        self._ledger: MuteLedger = ledger
        self._is_authorized_admin: AdminChecker = is_authorized_admin
        self._restrict_member: MemberRestrictor = restrict_member
        self._is_member_unrestricted: MemberCheck = is_member_unrestricted
        self._attempted: bool = False
        self.record: MuteRecord | None = None

    async def _refusal(self) -> str | None:
        who = "提问者本人"
        if self._target_id == self._owner_user_id:
            return f"未执行：{who}是 Bot 主人，不会被禁言。"
        if await self._is_authorized_admin(self._chat_id, self._target_id):
            return f"未执行：{who}是本群管理员，不能禁言。"
        state = self._repository.onboarding_state(self._chat_id, self._target_id)
        if state is OnboardingState.SECONDARY_VERIFICATION_PENDING:
            # A timed mute would replace the open-ended verification restriction.
            return f"未执行：{who}还在入群验证中。"
        # Telegram replaces an existing restriction, so a short mute would cut a longer one.
        if not await self._is_member_unrestricted(self._chat_id, self._target_id):
            return f"未执行：{who}目前已被禁言、受到其他限制或不在群里。"
        return None

    async def _run_locked(self, lock: MemberLock) -> str:
        # Checked while holding the lock, so a mute that landed a moment ago is always seen.
        try:
            refusal = await self._refusal()
        except Exception:
            logger.exception("chat_mute.check_failed chat_id=%s target_user_id=%s", self._chat_id, self._target_id)
            return "执行失败：暂时无法确认提问者本人的状态，没有禁言。"
        if refusal is not None:
            return refusal
        claimed = self._ledger.claim(
            kind="self", chat_id=self._chat_id, trigger_message_id=self._trigger_message_id,
            actor_id=self._actor_id, target_id=self._target_id, minutes=self.minutes,
        )
        if isinstance(claimed, str):
            return claimed
        self.record = claimed
        self.record, error = await self._ledger.execute(lock, claimed, self._restrict_member)
        logger.warning(
            "chat_mute.finished kind=self status=%s chat_id=%s actor_user_id=%s target_user_id=%s minutes=%s",
            self.record.status, self._chat_id, self._actor_id, self._target_id, self.minutes, exc_info=error,
        )
        if isinstance(error, VerificationPendingError):
            return "未执行：提问者本人还在入群验证中。"
        if self.record.status == "failed":
            return "执行失败：禁言没有生效，可能是 Bot 缺少禁言权限。"
        if self.record.status != "muted":
            return "结果未知：暂时无法确认禁言是否生效，不要声称已经禁言。"
        return (
            f"已成功将提问者本人禁言 {format_duration_zh(self.minutes)}。"
            "系统会在你的回复后自动附上处理结果，你只需简短回应。"
        )

    async def __call__(self) -> str:
        if not is_mute_length(self.minutes):
            return f"未执行：时长必须在 {MIN_MUTE_MINUTES} 到 {MAX_MUTE_MINUTES} 分钟之间。"
        # Set before the first await so parallel or repeated tool calls cannot mute twice.
        if self._attempted:
            return "本次请求已经处理过禁言，不会重复执行，请以第一次的结果为准。"
        self._attempted = True
        try:
            async with self._ledger.member_lock(self._chat_id, self._target_id) as lock:
                return await self._run_locked(lock)
        except MemberBusyError:
            return "未执行：提问者本人正在被另一个禁言操作处理，请稍后再试。"
