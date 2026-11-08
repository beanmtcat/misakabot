import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiogram.client.session.aiohttp import AiohttpSession

from misakabot.config import Settings
from misakabot.main import build_bot, run_bot, telegram_proxy_url

TOKEN = "123456:offline-test-token"


class TelegramProxyTests(unittest.IsolatedAsyncioTestCase):
    def test_no_proxy_environment_keeps_direct_session(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(telegram_proxy_url())
        with patch.dict(os.environ, {"HTTPS_PROXY": "   "}, clear=True):
            self.assertIsNone(telegram_proxy_url())

    def test_https_proxy_is_used_in_either_case(self) -> None:
        for name in ("HTTPS_PROXY", "https_proxy"):
            with self.subTest(name=name), patch.dict(os.environ, {name: " http://clash:7890 "}, clear=True):
                self.assertEqual(telegram_proxy_url(), "http://clash:7890")

    def test_no_proxy_can_exclude_telegram(self) -> None:
        for no_proxy in (
            "api.telegram.org",
            "api.telegram.org:443",
            ".telegram.org",
            ".telegram.org:443",
            "telegram.org",
            " postgres, API.Telegram.org ",
            "*",
        ):
            with self.subTest(no_proxy=no_proxy), patch.dict(os.environ, {
                "HTTPS_PROXY": "http://clash:7890", "NO_PROXY": no_proxy,
            }, clear=True):
                self.assertIsNone(telegram_proxy_url())

    def test_internal_no_proxy_hosts_do_not_disable_telegram_proxy(self) -> None:
        with patch.dict(os.environ, {
            "HTTPS_PROXY": "http://clash:7890",
            "NO_PROXY": "localhost,127.0.0.1,postgres,legram.org,api.telegram.org:8080",
        }, clear=True):
            self.assertEqual(telegram_proxy_url(), "http://clash:7890")

    async def test_bot_session_carries_the_proxy(self) -> None:
        with patch.dict(os.environ, {"HTTPS_PROXY": "http://clash:7890"}, clear=True):
            bot = build_bot(TOKEN)
        try:
            self.assertIsInstance(bot.session, AiohttpSession)
            self.assertEqual(bot.session.proxy, "http://clash:7890")
        finally:
            await bot.session.close()

    async def test_bot_without_proxy_has_no_session_proxy(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            bot = build_bot(TOKEN)
        try:
            self.assertIsNone(bot.session.proxy)
        finally:
            await bot.session.close()

    async def test_run_bot_closes_session_when_startup_fails(self) -> None:
        bot = Mock()
        bot.get_me = AsyncMock(side_effect=RuntimeError("Telegram unreachable"))
        bot.session = Mock(close=AsyncMock())
        repository = Mock()
        settings = Settings(
            telegram_bot_token=TOKEN,
            admin_user_ids=frozenset(),
            database_url="postgresql://unused/test",
        )
        with (
            patch("misakabot.main.build_runtime_repository", return_value=repository),
            patch("misakabot.main.build_bot", return_value=bot),
            self.assertRaisesRegex(RuntimeError, "Telegram unreachable"),
        ):
            await run_bot(settings)
        bot.session.close.assert_awaited_once()
