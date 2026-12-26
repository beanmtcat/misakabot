"""Check-in handling for allowed Telegram groups: random short mute plus a taunting reply."""

from __future__ import annotations

import random
import re
from collections.abc import Callable
from dataclasses import dataclass

from .domain import MAX_MUTE_MINUTES, MIN_MUTE_MINUTES

_WAKE_PREFIX_RE = re.compile(r"^\s*猫猫\s*[，,：:！!?？~～\s]*")
_TRAILING_PUNCT = " \t\r\n!！?？.。~～,，·…、;；:："
_PLAIN_CHECKIN_WORDS = frozenset({"签到", "打卡"})
_SLASH_CHECKIN_COMMANDS = frozenset({"签到", "checkin"})

CHECKIN_MUTE_MIN_MINUTES: int = MIN_MUTE_MINUTES
CHECKIN_MUTE_MAX_MINUTES: int = MAX_MUTE_MINUTES

# Reaction put on the check-in message when the mute could not be applied
# (admins/owner, or missing rights). Telegram's bot reaction whitelist has no 🙄;
# 🤨 is the closest "eye-roll" it allows.
CHECKIN_MUTE_FAILED_REACTION: str = "🤨"

# Every template must contain ``{minutes}``.
CHECKIN_TAUNTS: tuple[str, ...] = (
    "签到成功，喜提禁言 {minutes} 分钟。",
    "签到成功！奖励：闭嘴 {minutes} 分钟。",
    "又来签到？行，赏你 {minutes} 分钟小黑屋。",
    "签到积分没有，禁言 {minutes} 分钟倒是管够。",
    "恭喜抽中「安静 {minutes} 分钟」体验卡，不用谢。",
    "签到这么积极，上班怎么没见你这么准时？禁言 {minutes} 分钟。",
    "本猫已阅，打卡无效，禁言 {minutes} 分钟生效。",
    "签到人数 +1，群聊噪音 -{minutes} 分钟。",
    "这里不发积分，只发禁言。你的那份：{minutes} 分钟。",
    "刷存在感失败，获得 {minutes} 分钟冷静期。",
    "签到成功～系统奖励：沉默是金 × {minutes} 分钟。",
    "打卡机已坏，改用禁言 {minutes} 分钟代替。",
)


@dataclass(frozen=True)
class CheckinOutcome:
    handled: bool
    mute_minutes: int | None = None
    reply_text: str | None = None


def strip_bot_address(text: str, bot_username: str | None) -> str:
    """Drop an ``@Bot`` mention and wake word, leaving what the member actually said."""
    if bot_username:
        text = re.sub(rf"@{re.escape(bot_username)}(?![A-Za-z0-9_])", " ", text, flags=re.IGNORECASE)
    return _WAKE_PREFIX_RE.sub("", text).strip()


def is_checkin_trigger(text: str, *, bot_username: str | None = None) -> bool:
    """Match exact check-in messages without false positives in normal chat."""
    candidate = text.strip()
    if not candidate:
        return False

    if bot_username:
        mention_re = re.compile(
            rf"(?:^|\s)@{re.escape(bot_username)}(?=$|[\s{re.escape(_TRAILING_PUNCT)}])",
            re.IGNORECASE,
        )
        if not candidate.startswith("/"):
            candidate = mention_re.sub(" ", candidate).strip()

    if candidate.startswith("/"):
        stripped = candidate.rstrip(_TRAILING_PUNCT).strip()
        if any(ch.isspace() for ch in stripped):
            return False
        body = stripped[1:]
        command, sep, mention = body.partition("@")
        if sep:
            if not bot_username or mention.casefold() != bot_username.casefold():
                return False
        return command.casefold() in _SLASH_CHECKIN_COMMANDS

    candidate = _WAKE_PREFIX_RE.sub("", candidate).strip()
    normalized = candidate.strip(_TRAILING_PUNCT)
    return normalized in _PLAIN_CHECKIN_WORDS


class ToxicCheckinService:
    """Respond to group check-in spam with a random 1-10 minute mute and a taunting reply."""

    def __init__(
        self,
        *,
        timezone_name: str = "Asia/Shanghai",
        mute_minutes_picker: Callable[[], int] | None = None,
        taunt_picker: Callable[[tuple[str, ...]], str] | None = None,
    ) -> None:
        self._timezone_name: str = timezone_name
        self._pick_taunt: Callable[[tuple[str, ...]], str] = taunt_picker or random.choice
        self._pick_mute_minutes: Callable[[], int] = mute_minutes_picker or (
            lambda: random.randint(CHECKIN_MUTE_MIN_MINUTES, CHECKIN_MUTE_MAX_MINUTES)
        )

    def handle_message(
        self,
        chat_id: int,
        user_id: int,
        text: str,
        *,
        bot_username: str | None = None,
    ) -> CheckinOutcome:
        _ = chat_id, user_id
        if not is_checkin_trigger(text, bot_username=bot_username):
            return CheckinOutcome(handled=False)
        minutes = max(CHECKIN_MUTE_MIN_MINUTES, min(CHECKIN_MUTE_MAX_MINUTES, self._pick_mute_minutes()))
        reply_text = self._pick_taunt(CHECKIN_TAUNTS).format(minutes=minutes)
        return CheckinOutcome(handled=True, mute_minutes=minutes, reply_text=reply_text)
