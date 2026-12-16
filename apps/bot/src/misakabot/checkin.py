"""Minimalist reaction-only check-in handling for allowed Telegram groups."""

from __future__ import annotations

import re
from dataclasses import dataclass

_WAKE_PREFIX_RE = re.compile(r"^\s*猫猫\s*[，,：:！!?？~～\s]*")
_TRAILING_PUNCT = " \t\r\n!！?？.。~～,，·…、;；:："
_PLAIN_CHECKIN_WORDS = frozenset({"签到", "打卡"})
_SLASH_CHECKIN_COMMANDS = frozenset({"签到", "checkin"})

CHECKIN_REACTION_EMOJI: str = "🥱"


@dataclass(frozen=True)
class CheckinOutcome:
    handled: bool
    reaction_emoji: str | None = None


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
    """Respond to group check-in spam with a silent reaction emoji only."""

    def __init__(
        self,
        *,
        timezone_name: str = "Asia/Shanghai",
        reaction_emoji: str = CHECKIN_REACTION_EMOJI,
    ) -> None:
        self._timezone_name: str = timezone_name
        self._reaction_emoji: str = reaction_emoji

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
        return CheckinOutcome(handled=True, reaction_emoji=self._reaction_emoji)
