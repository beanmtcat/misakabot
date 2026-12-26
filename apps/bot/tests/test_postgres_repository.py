from __future__ import annotations

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from misakabot.domain import Action, MessageInput, ReviewStatus
from misakabot.normalizer import normalize_message
from misakabot.repository import PostgresAuditRepository
from misakabot.signals import detect_suspicion


class _Jsonb:
    def __init__(self, value: object) -> None:
        self.value = value


class _Cursor:
    description = [SimpleNamespace(name="id")]

    def __init__(self, row: tuple[object, ...] | None = None) -> None:
        self._row = row
        self.rowcount = 1

    def fetchone(self) -> tuple[object, ...] | None:
        return self._row

    def fetchall(self) -> list[tuple[object, ...]]:
        return []


class _Connection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, object]] = []
        self.committed = False

    def execute(self, sql: str, parameters: object = ()) -> _Cursor:
        self.executed.append((sql, parameters))
        return _Cursor((42, 1)) if "SELECT id, content_version FROM moderation_events" in sql else _Cursor()

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass


class PostgresRepositoryTests(unittest.TestCase):
    def test_recovery_schema_and_upgrade_are_both_applied_under_initialization_lock(self) -> None:
        connections = [_Connection(), _Connection()]
        with patch("psycopg.connect", side_effect=connections):
            repository = PostgresAuditRepository("postgresql://unused/test")
            repository.initialize()
            repository.initialize()
        for connection in connections:
            statements = [sql.strip() for sql, _ in connection.executed]
            self.assertEqual(statements[0], "SELECT pg_advisory_xact_lock(619420431)")
            create = next(sql for sql in statements if sql.startswith("CREATE TABLE IF NOT EXISTS member_onboarding"))
            self.assertIn("verification_remaining_seconds INTEGER", create)
            self.assertIn(
                "ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_remaining_seconds INTEGER",
                statements,
            )
            self.assertIn("verification_ban_until TIMESTAMPTZ", create)
            self.assertIn("ALTER TABLE member_onboarding ADD COLUMN IF NOT EXISTS verification_ban_until TIMESTAMPTZ", statements)
            self.assertIn("ALTER TABLE scheduled_message_deletions ADD COLUMN IF NOT EXISTS verification_user_id BIGINT", statements)
            self.assertTrue(connection.committed)

    def test_uses_native_postgres_placeholders_and_jsonb(self) -> None:
        connections: list[_Connection] = []

        def connect(_: str, **kwargs: object) -> _Connection:
            connection = _Connection()
            connections.append(connection)
            return connection

        with patch("psycopg.connect", side_effect=connect), patch("psycopg.types.json.Jsonb", _Jsonb):
            repository = PostgresAuditRepository("postgresql://user:pass@postgres:5432/misakabot")
            repository.initialize()
            incoming = MessageInput(
                chat_id=-100,
                message_id=1,
                user_id=2,
                text="测试消息",
                sent_at=datetime.now(timezone.utc),
            )
            normalized = normalize_message(incoming.text)
            event_id = repository.record(
                incoming,
                normalized,
                detect_suspicion(normalized),
                None,
                Action.ALLOW,
                ReviewStatus.NOT_REQUIRED,
            )

        self.assertEqual(event_id, 42)
        self.assertTrue(
            any(
                "pg_advisory_xact_lock(619420431)" in sql
                for connection in connections
                for sql, _ in connection.executed
            )
        )
        record_sql, record_parameters = next(
            item for connection in connections for item in connection.executed
            if "INSERT INTO moderation_events" in item[0]
        )
        self.assertIn("%s", record_sql)
        self.assertNotIn("?", record_sql)
        self.assertIsInstance(record_parameters[6], _Jsonb)
        self.assertIsInstance(record_parameters[7], _Jsonb)
