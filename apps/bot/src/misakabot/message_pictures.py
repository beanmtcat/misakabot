"""The pictures of a message, for its review and for conversations with the bot."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from typing import cast

from aiogram.types import (
    Animation, Document, ExternalReplyInfo, Message, PhotoSize, TelegramObject, Video, VideoNote,
)

from .domain import MAX_PICTURE_BYTES

_PICTURE_TYPES = frozenset({"image/jpeg", "image/png", "image/webp"})
MOST_PICTURES = 10  # for one review
_PICTURE_SIDE = 1280  # enough to read text, and a tenth of the largest photos


def visible_pictures(message: Message) -> list[PhotoSize | Document]:
    """What can be looked at: photos and image files, and the previews of videos and other files."""
    found: list[PhotoSize | Document] = []

    def photo(sizes: list[PhotoSize]) -> None:
        if sizes:
            small = [size for size in sizes if max(size.width, size.height) <= _PICTURE_SIDE]
            found.append(max(small or sizes[:1], key=lambda size: size.width * size.height))

    def look(content: object) -> None:
        if isinstance(content, Document) and content.mime_type in _PICTURE_TYPES and (
            content.file_size or 0
        ) <= MAX_PICTURE_BYTES:
            found.append(content)
        elif isinstance(content, (Document, Video, Animation, VideoNote)):
            if content.thumbnail is not None:
                found.append(content.thumbnail)
        elif isinstance(content, list):
            items = cast("list[object]", content)
            if items and isinstance(items[0], PhotoSize):
                photo(cast("list[PhotoSize]", content))
            else:
                for item in items:
                    look(item)
        elif isinstance(content, TelegramObject):
            for name in type(content).model_fields:
                look(cast(object, getattr(content, name)))

    # A forwarded animation comes as a document as well.
    for name in ("photo", "animation", "video", "video_note", "document", "rich_message"):
        if found and name == "document":
            continue
        look(cast(object, getattr(message, name, None)))
    quoted: ExternalReplyInfo | None = getattr(message, "external_reply", None)
    if quoted is not None:
        look(quoted.photo)
    return list({picture.file_unique_id: picture for picture in found}.values())


def shows_a_picture(message: Message) -> bool:
    """It is a picture itself, unlike the animations and videos that people answer with."""
    document: Document | None = getattr(message, "document", None)
    return bool(getattr(message, "photo", None)) or (
        document is not None and document.mime_type in _PICTURE_TYPES and getattr(message, "animation", None) is None
    )


class Albums:
    """Telegram sends an album as one message for each picture. They get one answer together."""

    wait_seconds: float = 4.0  # each one is reviewed first, which takes a different time
    _most: int = 100

    def __init__(self) -> None:
        self._messages: OrderedDict[tuple[int, str], dict[int, Message]] = OrderedDict()
        self._answered: dict[tuple[int, str], int] = {}

    def add(self, message: Message) -> None:
        album: str | None = getattr(message, "media_group_id", None)
        if not album:
            return
        key = (message.chat.id, album)
        self._messages.setdefault(key, {})[message.message_id] = message
        while len(self._messages) > self._most:
            oldest, _ = self._messages.popitem(last=False)
            _ = self._answered.pop(oldest, None)

    async def gather(self, message: Message) -> list[Message] | None:
        """The whole album, or None if another of its messages is the one to answer."""
        album: str | None = getattr(message, "media_group_id", None)
        if not album:
            return [message]
        key = (message.chat.id, album)
        await asyncio.sleep(self.wait_seconds)
        found = self._messages.get(key, {message.message_id: message})
        with_words = [number for number, item in found.items() if item.caption]
        chosen = self._answered.get(key, min(with_words or found))
        if message.message_id != chosen and not message.caption:
            return None
        _ = self._answered.setdefault(key, message.message_id)
        return [found[number] for number in sorted(found)]
