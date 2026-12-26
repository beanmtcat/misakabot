"""Members show the bot pictures: which ones the model gets to see, and that they are answered once."""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from collections.abc import AsyncGenerator
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.methods import SendMessage, TelegramMethod
from aiogram.types import Message
from pydantic_ai import BinaryContent
from pydantic_ai.exceptions import ContentFilterError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from misakabot.domain import Picture
from misakabot.group_reply import GroupReplyService
from misakabot.repository import AuditRepository
from tests.test_chat_mute import _make_client

BOT, MEMBER, OTHER, CHAT = 1, 2, 3, -100


def photo(name: str) -> dict[str, Any]:
    return {"photo": [{"file_id": name, "file_unique_id": name, "width": 90, "height": 90}]}


class _Session(BaseSession):
    def __init__(self) -> None:
        super().__init__()
        self.answers: list[str] = []

    async def make_request(self, bot: Bot, method: TelegramMethod[Any], timeout: int | None = None) -> Any:
        if not isinstance(method, SendMessage):
            return True
        self.answers.append(method.text)
        return Message.model_validate({
            "message_id": 500 + len(self.answers), "date": 1, "chat": {"id": CHAT, "type": "supergroup"},
        })

    async def close(self) -> None: ...

    async def stream_content(self, *args: Any, **kwargs: Any) -> AsyncGenerator[bytes, None]:
        yield b""


class ChatPictureTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = AuditRepository(Path(directory.name) / "pictures.sqlite3")
        self.repo.initialize()
        self.session = _Session()
        self.bot = Bot("123456:offline-test-token", session=self.session)
        self.seen: list[list[str]] = []  # pictures of each run
        self.prompts: list[str] = []
        self.filtered = False
        self.service = GroupReplyService(
            self.bot, self.repo, _make_client(self.repo, FunctionModel(self._model)), BOT, "TestBot", frozenset(),
            download_picture=self._download,
        )
        self.service.albums.wait_seconds = 0.05

    async def _download(self, file_id: str) -> Picture | None:
        if file_id == "gone":
            raise RuntimeError("simulated download failure")
        return None if file_id == "huge" else Picture("image/png", file_id.encode())

    def _model(self, messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        part = messages[-1].parts[-1]
        assert isinstance(part, UserPromptPart)
        content = [part.content] if isinstance(part.content, str) else list(part.content)
        pictures = [item.data.decode() for item in content if isinstance(item, BinaryContent)]
        self.seen.append(pictures)
        self.prompts.append("\n".join(item for item in content if isinstance(item, str)))
        if self.filtered and pictures:
            raise ContentFilterError("simulated")
        return ModelResponse(parts=[ToolCallPart("deliver_reply", {"answer": f"答{len(self.seen)}"})])

    def _message(self, number: int, *, reply: dict[str, Any] | None = None, by: int = MEMBER, **extra: Any) -> dict[str, Any]:
        return {
            "message_id": number, "date": int(datetime.now(timezone.utc).timestamp()),
            "chat": {"id": CHAT, "type": "supergroup"},
            "from": {"id": by, "is_bot": by == BOT, "first_name": f"M{by}"},
            **({"reply_to_message": reply} if reply else {}), **extra,
        }

    async def _say(self, number: int, **extra: Any) -> None:
        message = Message.model_validate(self._message(number, **extra)).as_(self.bot)
        await self.service.handle(message)

    async def test_which_pictures_are_looked_at(self) -> None:
        bot = self._message(1, by=BOT, text="在呢")
        other = self._message(2, by=OTHER, **photo("theirs"))
        file = {"file_id": "clip", "file_unique_id": "clip"}
        moving = {**file, "width": 1, "height": 1, "duration": 1, "thumbnail": photo("still")["photo"][0]}
        cases: tuple[tuple[str, dict[str, Any], list[str] | None], ...] = (
            ("only a picture, to the bot", {"reply": bot, **photo("mine")}, ["mine"]),
            ("with words", {"reply": bot, "caption": "这是什么", **photo("mine")}, ["mine"]),
            ("image file", {"reply": bot, "document": {**file, "mime_type": "image/png"}}, ["clip"]),
            ("mentioned in the caption", {"caption": "@TestBot 看看", **photo("mine")}, ["mine"]),
            ("asked about another's", {"reply": other, "text": "猫猫 图里写了什么"}, ["theirs"]),
            ("only called to another's", {"reply": other, "text": "猫猫"}, ["theirs"]),
            ("both", {"reply": other, "caption": "猫猫 对比一下", **photo("mine")}, ["mine", "theirs"]),
            ("preview, with words", {"reply": bot, "caption": "如何", "video": moving}, ["still"]),
            ("animation as an answer", {"reply": bot, "animation": moving, "document": {**file, "mime_type": "image/png"}}, None),
            ("video as an answer", {"reply": bot, "video": moving}, None),
            ("to nobody", photo("mine"), None),
            ("to somebody else", {"reply": other, **photo("mine")}, None),
            ("no picture", {"reply": bot, "text": "你好"}, []),
        )
        for number, (name, extra, expected) in enumerate(cases, start=10):
            with self.subTest(name=name):
                self.seen.clear()
                self.session.answers.clear()
                await self._say(number, **extra)
                self.assertEqual(self.seen, [] if expected is None else [expected])
                self.assertEqual(len(self.session.answers), 0 if expected is None else 1)
        both = next(prompt for prompt in self.prompts if "对比一下" in prompt)
        self.assertIn("【图片 1：当前提问者发来】", both)
        self.assertIn("【图片 2：被回复的消息，作者：M3】", both)

    async def test_album_is_answered_once(self) -> None:
        bot = self._message(1, by=BOT, text="在呢")
        for caption_at in (None, 0, 2):
            with self.subTest(caption_at=caption_at):
                self.seen.clear()
                start = 100 + 10 * (caption_at or 5)
                await asyncio.gather(*(
                    self._say(start + index, reply=bot, media_group_id=f"a{caption_at}", **photo(f"p{index}"),
                              **({"caption": "哪张好看"} if index == caption_at else {}))
                    for index in (1, 0, 2)
                ))
                self.assertEqual(self.seen, [["p0", "p1", "p2"]])
        # One that takes longer to be reviewed is not answered again; a retried one is.
        await self._say(151, reply=bot, media_group_id="aNone", **photo("late"))
        self.assertEqual(len(self.seen), 1)
        await self._say(150, reply=bot, media_group_id="aNone", **photo("p0"))
        self.assertEqual(len(self.seen), 2)

    async def test_conversation_about_a_picture_goes_on(self) -> None:
        await self._say(10, caption="猫猫 这是什么", **photo("mine"))
        for number in (501, 502):  # the answer, and the answer to that
            await self._say(number + 100, by=OTHER, text="左边呢", reply=self._message(number, by=BOT, text="答"))
        self.assertEqual(self.seen, [["mine"]] * 3)
        self.assertIn("之前聊到的图片", self.prompts[-1])
        self.assertIn("[图片] 这是什么", str(self.repo.assistant_context(CHAT, MEMBER)))

    async def test_pictures_that_cannot_be_seen(self) -> None:
        bot = self._message(1, by=BOT, text="在呢")
        for name in ("gone", "huge"):
            with self.subTest(name=name):
                self.seen.clear()
                await self._say(10, reply=bot, **photo(name))
                self.assertEqual(self.seen, [])
                self.assertIn("没能打开", self.session.answers[-1])
                await self._say(11, reply=bot, caption="这是什么", **photo(name))
                self.assertEqual(self.seen, [[]])
                self.assertIn("1 张图片没能打开", self.prompts[-1])
        self.filtered = True
        self.seen.clear()
        await self._say(12, reply=bot, caption="这是什么", **photo("mine"))
        self.assertEqual(self.seen, [["mine"], []])
        self.assertIn("未通过安全策略", self.prompts[-1])

    async def test_without_the_backend_nothing_changes(self) -> None:
        client = SimpleNamespace(reply=AsyncMock())
        service = GroupReplyService(
            self.bot, self.repo, cast(Any, client), BOT, "TestBot", frozenset(), download_picture=self._download)
        message = self._message(10, reply=self._message(1, by=BOT, text="在呢"), **photo("mine"))
        await service.handle(Message.model_validate(message).as_(self.bot))
        client.reply.assert_not_awaited()
        self.assertEqual(self.session.answers, [])


if __name__ == "__main__":
    _ = unittest.main()
