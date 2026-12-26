import hashlib
import asyncio
import hmac
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from misakabot.audit_api import _build_group_admin_checker, create_app
from misakabot.config import Settings
from misakabot.domain import Action, MessageInput, ReviewStatus
from misakabot.mute_ledger import MemberBusyError
from misakabot.normalizer import normalize_message
from misakabot.repository import AuditRepository
from misakabot.signals import detect_suspicion


def signed_init_data(token: str, user_id: int) -> str:
    values = {
        "auth_date": str(int(time.time())),
        "query_id": "test-query",
        "user": json.dumps({"id": user_id, "username": "admin"}, separators=(",", ":")),
    }
    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(values.items()))
    secret_key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    values["hash"] = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(values)


class AuditApiTests(unittest.TestCase):
    def test_admin_lookup_fails_closed_on_malformed_telegram_json(self) -> None:
        for response_body, expected in (
            ({"ok": True, "result": {"status": "administrator"}}, True),
            ({"ok": True, "result": {"status": "member"}}, False),
            ({"ok": True, "result": []}, False),
            ({"ok": True, "result": {"status": ["administrator"]}}, False),
            ([], False),
        ):
            with self.subTest(response=response_body):
                client = httpx.AsyncClient(transport=httpx.MockTransport(
                    lambda _: httpx.Response(200, json=response_body)
                ))
                with patch("misakabot.audit_api.httpx.AsyncClient", return_value=client):
                    checker = _build_group_admin_checker(self._settings(Path("unused")))
                    self.assertIs(asyncio.run(checker(2, -1)), expected)

    def test_annotated_query_constraints_and_required_headers_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository = AuditRepository(Path(directory) / "audit.sqlite3")
            repository.initialize()
            with TestClient(create_app(self._settings(Path(repository.database_path)), repository)) as client:
                self.assertEqual(client.get("/healthz").json(), {"status": "ok"})
                self.assertEqual(client.get("/v1/audit/events?chat_id=-1").status_code, 422)
                headers = {"X-Telegram-Init-Data": signed_init_data("123:token", 1)}
                for suffix in ("limit=0", "limit=101", "before_id=0", "query=" + "a" * 101):
                    with self.subTest(query=suffix):
                        self.assertEqual(client.get(
                            "/v1/audit/events?chat_id=-1&" + suffix, headers=headers
                        ).status_code, 422)

    def _settings(self, database_path: Path) -> Settings:
        return Settings(
            telegram_bot_token="123:token",
            admin_user_ids=frozenset({1}),
            allowed_group_ids=frozenset({-1}),
        )

    def test_admin_can_read_events_and_others_cannot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository = AuditRepository(Path(directory) / "audit.sqlite3")
            repository.initialize()
            incoming = MessageInput(
                chat_id=-1,
                message_id=99,
                user_id=88,
                text="出微信号 可加好友",
                sent_at=datetime.now(timezone.utc),
            )
            normalized = normalize_message(incoming.text)
            repository.record(
                incoming,
                normalized,
                detect_suspicion(normalized),
                None,
                Action.NEEDS_REVIEW,
                ReviewStatus.PENDING,
            )
            repository.record(
                MessageInput(
                    chat_id=-1,
                    message_id=100,
                    user_id=89,
                    text="低价出号，联系我",
                    sent_at=datetime.now(timezone.utc),
                ),
                normalize_message("低价出号，联系我"),
                detect_suspicion(normalize_message("低价出号，联系我")),
                None,
                Action.NEEDS_REVIEW,
                ReviewStatus.PENDING,
            )
            settings = Settings(
                telegram_bot_token="123:token",
                admin_user_ids=frozenset({1}),
                allowed_group_ids=frozenset({-1}),
            )
            async def is_group_admin(user_id: int, chat_id: int) -> bool:
                return user_id == 2 and chat_id == -1

            client = TestClient(create_app(settings, repository, is_group_admin))
            self.assertEqual(client.get("/v1/audit/events").status_code, 422)
            headers = {"X-Telegram-Init-Data": signed_init_data("123:token", 2)}
            self.assertEqual(client.get("/v1/audit/events?chat_id=-1", headers=headers).status_code, 200)
            self.assertEqual(client.get("/v1/audit/events?chat_id=-2", headers=headers).status_code, 403)
            headers = {"X-Telegram-Init-Data": signed_init_data("123:token", 3)}
            self.assertEqual(client.get("/v1/audit/events?chat_id=-1", headers=headers).status_code, 403)
            headers = {"X-Telegram-Init-Data": signed_init_data("123:token", 1)}
            response = client.get("/v1/audit/events?chat_id=-1", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {item["raw_text"] for item in response.json()["items"]},
            {"出微信号 可加好友", "低价出号，联系我"},
        )

    def test_events_support_cursor_pagination(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository = AuditRepository(Path(directory) / "audit.sqlite3")
            repository.initialize()
            for message_id in range(1, 3):
                incoming = MessageInput(
                    chat_id=-1,
                    message_id=message_id,
                    user_id=message_id,
                    text=f"低价出售 {message_id}",
                    sent_at=datetime.now(timezone.utc),
                )
                normalized = normalize_message(incoming.text)
                repository.record(incoming, normalized, detect_suspicion(normalized), None, Action.NEEDS_REVIEW, ReviewStatus.PENDING)
            settings = Settings(
                telegram_bot_token="123:token",
                admin_user_ids=frozenset({1}),
                allowed_group_ids=frozenset({-1}),
            )
            client = TestClient(create_app(settings, repository))
            headers = {"X-Telegram-Init-Data": signed_init_data("123:token", 1)}
            first = client.get("/v1/audit/events?chat_id=-1&limit=1", headers=headers).json()
            second = client.get(
                f"/v1/audit/events?chat_id=-1&limit=1&before_id={first['next_before_id']}",
                headers=headers,
            ).json()
        self.assertEqual(len(first["items"]), 1)
        self.assertIsNotNone(first["next_before_id"])
        self.assertEqual(len(second["items"]), 1)
        self.assertIsNone(second["next_before_id"])
        self.assertLess(second["items"][0]["id"], first["items"][0]["id"])

    def test_events_can_be_filtered_by_action_in_sql(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository = AuditRepository(Path(directory) / "audit.sqlite3")
            repository.initialize()
            for message_id, action, review in (
                (1, Action.PERMANENT_BAN, ReviewStatus.CONFIRMED),
                (2, Action.NEEDS_REVIEW, ReviewStatus.PENDING),
            ):
                incoming = MessageInput(chat_id=-1, message_id=message_id, user_id=message_id, text="低价出售")
                normalized = normalize_message(incoming.text)
                repository.record(incoming, normalized, detect_suspicion(normalized), None, action, review)
            settings = Settings(
                telegram_bot_token="123:token",
                admin_user_ids=frozenset({1}),
                allowed_group_ids=frozenset({-1}),
            )
            client = TestClient(create_app(settings, repository))
            headers = {"X-Telegram-Init-Data": signed_init_data("123:token", 1)}
            response = client.get("/v1/audit/events?chat_id=-1&filter=banned", headers=headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item["action"] for item in response.json()["items"]], ["permanent_ban"])

    def test_review_actions_apply_telegram_change_before_updating_audit_row(self) -> None:
        class FakeModerationGateway:
            def __init__(self) -> None:
                self.calls: list[tuple[str, int, int, int | None]] = []

            async def ban_member(self, chat_id: int, user_id: int) -> None:
                self.calls.append(("ban", chat_id, user_id, None))

            async def delete_message(self, chat_id: int, message_id: int) -> None:
                self.calls.append(("delete", chat_id, 0, message_id))

            async def unban_member(self, chat_id: int, user_id: int) -> None:
                self.calls.append(("unban", chat_id, user_id, None))

            async def restore_permissions(self, chat_id: int, user_id: int) -> None:
                self.calls.append(("restore", chat_id, user_id, None))

        with tempfile.TemporaryDirectory() as directory:
            repository = AuditRepository(Path(directory) / "audit.sqlite3")
            repository.initialize()
            incoming = MessageInput(chat_id=-1, message_id=9, user_id=8, text="疑似推广")
            normalized = normalize_message(incoming.text)
            event_id = repository.record(
                incoming, normalized, detect_suspicion(normalized), None,
                Action.NEEDS_REVIEW, ReviewStatus.PENDING,
            )
            gateway = FakeModerationGateway()
            client = TestClient(create_app(self._settings(Path(repository.database_path)), repository, moderation_gateway=gateway))
            headers = {"X-Telegram-Init-Data": signed_init_data("123:token", 1)}
            response = client.post(
                f"/v1/audit/events/{event_id}/confirm-ban?chat_id=-1",
                headers=headers,
                json={"content_version": 1},
            )
            stored = client.get(f"/v1/audit/events/{event_id}?chat_id=-1", headers=headers).json()
            is_blocked = repository.is_user_blocked(8)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(gateway.calls, [("ban", -1, 8, None), ("delete", -1, 0, 9)])
        self.assertEqual(stored["action"], "permanent_ban")
        self.assertEqual(stored["reviewed_by_user_id"], 1)
        self.assertIsNotNone(stored["reviewed_at"])
        self.assertTrue(is_blocked)

    def test_restore_takes_its_turn_with_the_bots_own_removals(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            repository = AuditRepository(Path(directory) / "audit.sqlite3")
            repository.initialize()
            incoming = MessageInput(chat_id=-1, message_id=9, user_id=8, text="疑似推广")
            normalized = normalize_message(incoming.text)
            event_id = repository.record(
                incoming, normalized, detect_suspicion(normalized), None,
                Action.NEEDS_REVIEW, ReviewStatus.PENDING,
            )
            repository.block_user(8, "test", "2026-12-26T00:00:00+00:00")
            seen: list[tuple[int, bool]] = []

            class Gateway:
                async def ban_member(self, chat_id: int, user_id: int) -> None:
                    raise AssertionError

                async def delete_message(self, chat_id: int, message_id: int) -> None:
                    raise AssertionError

                async def unban_member(self, chat_id: int, user_id: int) -> None:
                    leases = repository.query_all(
                        "SELECT 1 AS found FROM member_action_leases WHERE chat_id=%s AND user_id=%s", (chat_id, user_id))
                    seen.append((len(leases), repository.is_user_blocked(user_id)))

                async def restore_permissions(self, chat_id: int, user_id: int) -> None:
                    pass

            client = TestClient(create_app(
                self._settings(Path(repository.database_path)), repository, moderation_gateway=Gateway()))
            url = f"/v1/audit/events/{event_id}/restore?chat_id=-1"
            headers = {"X-Telegram-Init-Data": signed_init_data("123:token", 1)}
            with patch("misakabot.audit_api.MuteLedger.member_lock", side_effect=MemberBusyError):
                self.assertEqual(client.post(url, headers=headers, json={"content_version": 1}).status_code, 409)
            self.assertEqual((seen, repository.is_user_blocked(8)), ([], True))
            self.assertEqual(client.post(url, headers=headers, json={"content_version": 1}).status_code, 200)
            self.assertEqual((seen, repository.is_user_blocked(8)), ([(1, True)], False))

    def test_review_action_does_not_update_audit_when_telegram_fails(self) -> None:
        class FailingModerationGateway:
            async def ban_member(self, chat_id: int, user_id: int) -> None:
                raise RuntimeError("telegram unavailable")

            async def delete_message(self, chat_id: int, message_id: int) -> None:
                raise AssertionError

            async def unban_member(self, chat_id: int, user_id: int) -> None:
                raise RuntimeError("telegram unavailable")

            async def restore_permissions(self, chat_id: int, user_id: int) -> None:
                raise AssertionError

        with tempfile.TemporaryDirectory() as directory:
            repository = AuditRepository(Path(directory) / "audit.sqlite3")
            repository.initialize()
            incoming = MessageInput(chat_id=-1, message_id=9, user_id=8, text="疑似推广")
            normalized = normalize_message(incoming.text)
            event_id = repository.record(
                incoming, normalized, detect_suspicion(normalized), None,
                Action.NEEDS_REVIEW, ReviewStatus.PENDING,
            )
            client = TestClient(create_app(
                self._settings(Path(repository.database_path)), repository,
                moderation_gateway=FailingModerationGateway(),
            ))
            headers = {"X-Telegram-Init-Data": signed_init_data("123:token", 1)}
            response = client.post(
                f"/v1/audit/events/{event_id}/confirm-ban?chat_id=-1",
                headers=headers,
                json={"content_version": 1},
            )
            stored = client.get(f"/v1/audit/events/{event_id}?chat_id=-1", headers=headers).json()

        self.assertEqual(response.status_code, 502)
        self.assertEqual(stored["action"], "needs_review")


if __name__ == "__main__":
    unittest.main()
