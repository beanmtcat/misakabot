from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import AnswerCallbackQuery, SendMessage
from fastapi.testclient import TestClient

from misakabot.config import Settings
from misakabot.group_reply import GroupReplyService
from misakabot.pydantic_chat import PydanticGroupReplyClient
from misakabot.webhook import build_webhook_app
from misakabot.repository import AuditRepository


class FakeSession:
    async def close(self) -> None:
        return None


class FakeBot:
    def __init__(self) -> None:
        self.session = FakeSession()
        self.webhooks: list[dict[str, object]] = []
        self.command_menus: list[dict[str, object]] = []
        self.deleted_command_scopes: list[dict[str, object]] = []

    async def set_webhook(self, url: str, **kwargs: object) -> None:
        self.webhooks.append({"url": url, **kwargs})

    async def set_my_commands(self, commands: object, **kwargs: object) -> None:
        self.command_menus.append({"commands": commands, **kwargs})

    async def delete_my_commands(self, **kwargs: object) -> None:
        self.deleted_command_scopes.append(kwargs)


class FakeDispatcher:
    def __init__(self) -> None:
        self.updates: list[int] = []

    def resolve_used_update_types(self) -> list[str]:
        return ["message"]

    async def feed_update(self, _: FakeBot, update: object) -> None:
        self.updates.append(update.update_id)  # type: ignore[attr-defined]


class FailingDispatcher(FakeDispatcher):
    async def feed_update(self, _: FakeBot, update: object) -> None:
        self.updates.append(update.update_id)  # type: ignore[attr-defined]
        raise RuntimeError("simulated handler failure")


class ExpiredCallbackDispatcher(FakeDispatcher):
    async def feed_update(self, _: FakeBot, update: object) -> None:
        self.updates.append(update.update_id)  # type: ignore[attr-defined]
        raise TelegramBadRequest(
            AnswerCallbackQuery(callback_query_id="expired"),
            "query is too old and response timeout expired or query ID is invalid",
        )


class WebhookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.repository = AuditRepository(Path(self.tempdir.name) / "audit.sqlite3")
        self.repository.initialize()
        self.settings = Settings(
            telegram_bot_token="123:token",
            admin_user_ids=frozenset({1}),
            telegram_transport="webhook",
            telegram_webhook_url="https://dashboard.example/telegram/webhook",
            telegram_webhook_secret="expected-secret",
            allowed_group_ids=frozenset({-100}),
        )
        self.bot = FakeBot()
        self.dispatcher = FakeDispatcher()

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_registers_webhook_and_accepts_valid_secret(self) -> None:
        app = build_webhook_app(self.settings, self.bot, self.dispatcher, self.repository)  # type: ignore[arg-type]
        with TestClient(app) as client:
            response = client.post(
                "/telegram/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "expected-secret"},
                json={"update_id": 99},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.dispatcher.updates, [99])
        self.assertEqual(self.bot.webhooks[0]["url"], self.settings.telegram_webhook_url)
        self.assertEqual(len(self.bot.command_menus), 2)
        deleted = {
            (item["scope"].type, item.get("language_code", ""))
            for item in self.bot.deleted_command_scopes
        }
        for language in ("", "zh", "en"):
            self.assertIn(("default", language), deleted)
            self.assertIn(("all_group_chats", language), deleted)
            self.assertIn(("chat", language), deleted)
        menu = self.bot.command_menus[1]
        self.assertEqual(menu["scope"].type, "chat_administrators")
        self.assertEqual(
            [command.command for command in menu["commands"]],
            ["audit", "unban", "join_guard", "memory", "lottery"],
        )

    def test_missing_reply_target_finishes_update_without_repeating_generation(self) -> None:
        model = Mock(spec=PydanticGroupReplyClient)
        model.reply_structured = AsyncMock(return_value=Mock(answer="ok", telegram_html="<b>ok</b>"))
        service = GroupReplyService(
            bot=Mock(send_chat_action=AsyncMock()), repository=self.repository, client=model,
            bot_user_id=999, bot_username="misaka_bot", knowledge_group_ids=frozenset(),
        )
        msg = Mock(message_id=12, text="猫猫，看看容器", caption=None, reply_to_message=None)
        msg.chat.id = -100
        msg.from_user = Mock(id=42, full_name="Alice", username="alice")
        msg.reply = AsyncMock(side_effect=TelegramBadRequest(
            SendMessage(chat_id=-100, text="ok"), "Bad Request: message to be replied not found"
        ))

        class Dispatcher(FakeDispatcher):
            async def feed_update(self, _: FakeBot, update: object) -> None:
                await service.handle(msg)

        app = build_webhook_app(self.settings, self.bot, Dispatcher(), self.repository)  # type: ignore[arg-type]
        with TestClient(app) as client:
            for _ in range(2):
                response = client.post("/telegram/webhook", json={"update_id": 1234},
                                       headers={"X-Telegram-Bot-Api-Secret-Token": "expected-secret"})
                self.assertEqual(response.status_code, 200)
        model.reply_structured.assert_awaited_once()
        msg.reply.assert_awaited_once()
        self.assertFalse(self.repository.assistant_context(-100, 42))

    def test_rejects_an_invalid_secret(self) -> None:
        app = build_webhook_app(self.settings, self.bot, self.dispatcher, self.repository)  # type: ignore[arg-type]
        with TestClient(app) as client:
            response = client.post("/telegram/webhook", json={"update_id": 100})
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.dispatcher.updates, [])

    def test_handler_failure_returns_500_so_telegram_retries(self) -> None:
        dispatcher = FailingDispatcher()
        app = build_webhook_app(self.settings, self.bot, dispatcher, self.repository)  # type: ignore[arg-type]
        with TestClient(app) as client:
            response = client.post(
                "/telegram/webhook",
                headers={"X-Telegram-Bot-Api-Secret-Token": "expected-secret"},
                json={"update_id": 101},
            )
        self.assertEqual(response.status_code, 500)
        self.assertEqual(dispatcher.updates, [101])

    def test_expired_callback_is_acknowledged_without_webhook_retry(self) -> None:
        dispatcher = ExpiredCallbackDispatcher()
        app = build_webhook_app(
            self.settings, self.bot, dispatcher, self.repository  # type: ignore[arg-type]
        )
        callback_update = {
            "update_id": 103,
            "callback_query": {
                "id": "expired",
                "from": {"id": 1, "is_bot": False, "first_name": "Admin"},
                "chat_instance": "instance",
                "data": "vps_verify:old:0",
            },
        }
        headers = {"X-Telegram-Bot-Api-Secret-Token": "expected-secret"}
        with TestClient(app) as client:
            first = client.post("/telegram/webhook", headers=headers, json=callback_update)
            second = client.post("/telegram/webhook", headers=headers, json=callback_update)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(dispatcher.updates, [103])

    def test_processed_update_is_not_dispatched_twice(self) -> None:
        app = build_webhook_app(self.settings, self.bot, self.dispatcher, self.repository)  # type: ignore[arg-type]
        with TestClient(app) as client:
            headers = {"X-Telegram-Bot-Api-Secret-Token": "expected-secret"}
            first = client.post("/telegram/webhook", headers=headers, json={"update_id": 102})
            second = client.post("/telegram/webhook", headers=headers, json={"update_id": 102})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(self.dispatcher.updates, [102])

    def test_long_running_update_detaches_without_duplicate_reply(self) -> None:
        import asyncio
        import time

        started_ids: list[int] = []
        finished_ids: list[int] = []

        class SlowDispatcher(FakeDispatcher):
            async def feed_update(self, _: FakeBot, update: object) -> None:
                uid = update.update_id  # type: ignore[attr-defined]
                started_ids.append(uid)
                await asyncio.sleep(0.15)
                finished_ids.append(uid)

        slow_settings = Settings(
            telegram_bot_token="123:token",
            admin_user_ids=frozenset({1}),
            telegram_transport="webhook",
            telegram_webhook_url="https://dashboard.example/telegram/webhook",
            telegram_webhook_secret="expected-secret",
            allowed_group_ids=frozenset({-100}),
            webhook_inline_timeout_seconds=0.04,
        )
        dispatcher = SlowDispatcher()
        app = build_webhook_app(slow_settings, self.bot, dispatcher, self.repository)  # type: ignore[arg-type]
        headers = {"X-Telegram-Bot-Api-Secret-Token": "expected-secret"}
        with TestClient(app) as client:
            t0 = time.monotonic()
            first = client.post("/telegram/webhook", headers=headers, json={"update_id": 200})
            elapsed = time.monotonic() - t0
            # Returned 200 promptly before the slow handler finished (avoiding 60s Telegram timeout)
            self.assertEqual(first.status_code, 200)
            self.assertLess(elapsed, 0.14)
            # Duplicate delivery while still running in background is ignored
            second = client.post("/telegram/webhook", headers=headers, json={"update_id": 200})
            self.assertEqual(second.status_code, 200)
            # Wait for background task to finish (lifespan exit also drains it cleanly)
            time.sleep(0.20)
            # Replay after completion is also ignored
            third = client.post("/telegram/webhook", headers=headers, json={"update_id": 200})
            self.assertEqual(third.status_code, 200)
        self.assertEqual(started_ids, [200])
        self.assertEqual(finished_ids, [200])

    def test_pruning_keeps_recent_webhook_deduplication_records(self) -> None:
        self.assertEqual(
            self.repository.claim_webhook_update(201, "2026-09-01T00:00:00+00:00", "2026-08-31T23:58:00+00:00"),
            "claimed",
        )
        self.repository.complete_webhook_update(201, "2026-09-01T00:00:01+00:00")
        self.assertEqual(
            self.repository.claim_webhook_update(202, "2026-09-08T00:00:00+00:00", "2026-09-07T23:58:00+00:00"),
            "claimed",
        )
        self.repository.complete_webhook_update(202, "2026-09-08T00:00:01+00:00")
        self.assertEqual(
            self.repository.claim_webhook_update(203, "2026-09-01T00:00:00+00:00", "2026-08-31T23:58:00+00:00"),
            "claimed",
        )
        # Durable detached / retry_pending updates must NOT be pruned prematurely
        self.assertEqual(
            self.repository.claim_webhook_update(204, "2026-09-01T00:00:00+00:00", "2026-08-31T23:58:00+00:00"),
            "claimed",
        )
        self.assertTrue(
            self.repository.mark_webhook_update_detached(204, '{"update_id": 204}', "2026-09-01T00:00:01+00:00")
        )
        self.assertEqual(
            self.repository.mark_webhook_update_retry_pending(
                204,
                now="2026-09-01T00:00:02+00:00",
                next_retry_at="2026-09-01T00:00:10+00:00",
                error_name="RuntimeError",
            ),
            "retry_pending",
        )

        self.assertEqual(
            self.repository.prune_webhook_updates(
                "2026-09-07T00:00:00+00:00", "2026-09-07T00:00:00+00:00"
            ),
            2,
        )
        self.assertEqual(
            self.repository.claim_webhook_update(201, "2026-09-08T00:00:02+00:00", "2026-09-08T00:00:00+00:00"),
            "claimed",
        )
        self.assertEqual(
            self.repository.claim_webhook_update(202, "2026-09-08T00:00:02+00:00", "2026-09-08T00:00:00+00:00"),
            "processed",
        )
        self.assertEqual(
            self.repository.claim_webhook_update(203, "2026-09-08T00:00:02+00:00", "2026-09-08T00:00:00+00:00"),
            "claimed",
        )
        row_204 = self.repository.query_one("SELECT status, payload_json FROM webhook_updates WHERE update_id=%s", (204,))
        assert row_204 is not None
        self.assertEqual(row_204["status"], "retry_pending")
        self.assertEqual(row_204["payload_json"], '{"update_id": 204}')


class DetachedWebhookRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """Real SQLite + real FastAPI lifespan + httpx.ASGITransport tests for durable detached updates."""

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.repository = AuditRepository(Path(self.tempdir.name) / "detached.sqlite3")
        self.repository.initialize()
        self.headers = {"X-Telegram-Bot-Api-Secret-Token": "expected-secret"}

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _settings(self, *, inline_timeout: float = 0.02) -> Settings:
        return Settings(
            telegram_bot_token="123:token",
            admin_user_ids=frozenset({1}),
            telegram_transport="webhook",
            telegram_webhook_url="https://dashboard.example/telegram/webhook",
            telegram_webhook_secret="expected-secret",
            allowed_group_ids=frozenset({-100}),
            webhook_inline_timeout_seconds=inline_timeout,
        )

    async def test_1_detached_status_not_processed_while_running_and_auto_recovers_after_failure(self) -> None:
        import asyncio
        import httpx

        release = asyncio.Event()
        first_failed = asyncio.Event()
        recovered_ok = asyncio.Event()

        class FlakyDispatcher(FakeDispatcher):
            def __init__(self) -> None:
                super().__init__()
                self.attempts = 0
                self.successes = 0

            async def feed_update(self, _: FakeBot, update: object) -> None:
                self.attempts += 1
                if self.attempts == 1:
                    await release.wait()
                    first_failed.set()
                    raise RuntimeError("transient network error before sending reply")
                self.successes += 1
                recovered_ok.set()

        dispatcher = FlakyDispatcher()
        app = build_webhook_app(
            self._settings(inline_timeout=0.01),
            FakeBot(),  # type: ignore[arg-type]
            dispatcher,  # type: ignore[arg-type]
            self.repository,
            detached_retry_delay_seconds=0.02,
            detached_recovery_interval_seconds=0.02,
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                first = await client.post("/telegram/webhook", headers=self.headers, json={"update_id": 910})
                self.assertEqual(first.status_code, 200)
                # While unfinished, DB status MUST NOT be 'processed'
                row_mid = self.repository.query_one("SELECT status FROM webhook_updates WHERE update_id=%s", (910,))
                assert row_mid is not None
                self.assertNotEqual(row_mid["status"], "processed")

                # Duplicate POST while actively running in background must NOT trigger parallel dispatch
                dup_while_running = await client.post("/telegram/webhook", headers=self.headers, json={"update_id": 910})
                self.assertEqual(dup_while_running.status_code, 200)
                self.assertEqual(dispatcher.attempts, 1)

                # Trigger temporary failure on attempt #1; NO second Telegram POST is sent!
                release.set()
                await first_failed.wait()
                # Background recovery worker must automatically retry and deliver attempt #2
                await asyncio.wait_for(recovered_ok.wait(), timeout=2.0)
                await asyncio.sleep(0.05)

                row_done = self.repository.query_one(
                    "SELECT status, payload_json FROM webhook_updates WHERE update_id=%s", (910,)
                )
                assert row_done is not None
                self.assertEqual(row_done["status"], "processed")
                self.assertIsNone(row_done["payload_json"])

                # Replay after true completion must NOT duplicate delivery
                replay_after = await client.post("/telegram/webhook", headers=self.headers, json={"update_id": 910})
                self.assertEqual(replay_after.status_code, 200)
                self.assertEqual(dispatcher.successes, 1)

    async def test_2_shutdown_cancelled_detached_update_recovers_on_new_app_restart(self) -> None:
        import asyncio
        import httpx

        started_first = asyncio.Event()
        never_finishes = asyncio.Event()

        class BlockingDispatcher(FakeDispatcher):
            async def feed_update(self, _: FakeBot, update: object) -> None:
                started_first.set()
                await never_finishes.wait()

        # Process 1: accepts update, detaches at 0.01s, then shuts down cleanly & cancels unfinished task
        app1 = build_webhook_app(
            self._settings(inline_timeout=0.01),
            FakeBot(),  # type: ignore[arg-type]
            BlockingDispatcher(),  # type: ignore[arg-type]
            self.repository,
            detached_shutdown_drain_seconds=0.02,
            detached_recovery_interval_seconds=0.5,
        )
        async with app1.router.lifespan_context(app1):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app1), base_url="http://test") as client:
                resp = await client.post("/telegram/webhook", headers=self.headers, json={"update_id": 911})
                self.assertEqual(resp.status_code, 200)
                await started_first.wait()

        # After Process 1 shutdown cancellation, update MUST NOT be 'processed'
        row_after_shutdown = self.repository.query_one(
            "SELECT status, payload_json FROM webhook_updates WHERE update_id=%s", (911,)
        )
        assert row_after_shutdown is not None
        self.assertEqual(row_after_shutdown["status"], "retry_pending")
        self.assertIsNotNone(row_after_shutdown["payload_json"])

        # Process 2: brand new app on same DB recovers update 911 with ZERO Telegram POSTs!
        recovered_event = asyncio.Event()
        recovered_ids: list[int] = []

        class RecoveryDispatcher(FakeDispatcher):
            async def feed_update(self, _: FakeBot, update: object) -> None:
                recovered_ids.append(update.update_id)  # type: ignore[attr-defined]
                recovered_event.set()

        app2 = build_webhook_app(
            self._settings(inline_timeout=0.05),
            FakeBot(),  # type: ignore[arg-type]
            RecoveryDispatcher(),  # type: ignore[arg-type]
            self.repository,
            detached_recovery_interval_seconds=0.02,
        )
        async with app2.router.lifespan_context(app2):
            await asyncio.wait_for(recovered_event.wait(), timeout=2.0)
            await asyncio.sleep(0.05)

        self.assertEqual(recovered_ids, [911])
        row_final = self.repository.query_one(
            "SELECT status, payload_json FROM webhook_updates WHERE update_id=%s", (911,)
        )
        assert row_final is not None
        self.assertEqual(row_final["status"], "processed")
        self.assertIsNone(row_final["payload_json"])

    async def test_3_stale_detached_lease_recovers_after_hard_crash_without_replay(self) -> None:
        import asyncio

        # Simulate a process killed abruptly (SIGKILL) while a detached update was running:
        # row stayed in 'detached_processing' with an expired leased_at timestamp.
        self.assertEqual(
            self.repository.claim_webhook_update(
                912, "2026-09-01T00:00:00+00:00", "2026-08-31T23:58:00+00:00"
            ),
            "claimed",
        )
        self.assertTrue(
            self.repository.mark_webhook_update_detached(
                912, '{"update_id": 912}', "2026-09-01T00:00:01+00:00"
            )
        )

        recovered_event = asyncio.Event()
        recovered_ids: list[int] = []

        class CrashRecoveryDispatcher(FakeDispatcher):
            async def feed_update(self, _: FakeBot, update: object) -> None:
                recovered_ids.append(update.update_id)  # type: ignore[attr-defined]
                recovered_event.set()

        app = build_webhook_app(
            self._settings(inline_timeout=0.05),
            FakeBot(),  # type: ignore[arg-type]
            CrashRecoveryDispatcher(),  # type: ignore[arg-type]
            self.repository,
            detached_recovery_interval_seconds=0.02,
            detached_lease_ttl_seconds=60.0,
        )
        async with app.router.lifespan_context(app):
            await asyncio.wait_for(recovered_event.wait(), timeout=2.0)
            await asyncio.sleep(0.05)

        self.assertEqual(recovered_ids, [912])
        row_final = self.repository.query_one(
            "SELECT status, payload_json FROM webhook_updates WHERE update_id=%s", (912,)
        )
        assert row_final is not None
        self.assertEqual(row_final["status"], "processed")
        self.assertIsNone(row_final["payload_json"])
