from __future__ import annotations

import os
import unittest
from unittest.mock import patch

from misakabot.config import Settings


class SettingsTests(unittest.TestCase):
    def test_parses_allowed_group_ids(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123:token",
                "ALLOWED_GROUP_IDS": "-100123, -200456",
            },
            clear=True,
        ):
            settings = Settings.from_environment()
        self.assertEqual(settings.allowed_group_ids, frozenset({-100123, -200456}))

    def test_parses_dmit_knowledge_group_ids(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123:token",
                "DMIT_KNOWLEDGE_GROUP_IDS": "-100123, -200456",
            },
            clear=True,
        ):
            settings = Settings.from_environment()
        self.assertEqual(settings.dmit_knowledge_group_ids, frozenset({-100123, -200456}))

    def test_parses_dmit_channel_group_ids(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123:token",
                "DMIT_CHANNEL_GROUP_IDS": "-100123",
            },
            clear=True,
        ):
            settings = Settings.from_environment()
        self.assertEqual(settings.dmit_channel_group_ids, frozenset({-100123}))

    def test_no_allowed_group_keeps_bot_inactive(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123:token"}, clear=True):
            settings = Settings.from_environment()
        self.assertEqual(settings.allowed_group_ids, frozenset())

    def test_bot_reply_can_be_disabled(self) -> None:
        with patch.dict(
            os.environ,
            {"TELEGRAM_BOT_TOKEN": "123:token", "BOT_REPLY_ENABLED": "false"},
            clear=True,
        ):
            settings = Settings.from_environment()
        self.assertFalse(settings.bot_reply_enabled)

    def test_join_verification_default_timeout_is_ten_minutes(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123:token"}, clear=True):
            settings = Settings.from_environment()
        self.assertEqual(settings.verification_ttl_minutes, 5)
        self.assertEqual(settings.secondary_verification_ttl_minutes, 2)
        self.assertEqual(settings.secondary_verification_ban_hours, 1)
        self.assertTrue(settings.secondary_verification_show_username)

    def test_secondary_verification_ban_duration_configuration(self) -> None:
        for hours in (0, 3, 8784):
            with self.subTest(hours=hours), patch.dict(os.environ, {
                "TELEGRAM_BOT_TOKEN": "123:token",
                "SECONDARY_VERIFICATION_BAN_HOURS": str(hours),
            }, clear=True):
                self.assertEqual(Settings.from_environment().secondary_verification_ban_hours, hours)
        for value in ("-1", "8785", "invalid"):
            with self.subTest(value=value), patch.dict(os.environ, {
                "TELEGRAM_BOT_TOKEN": "123:token",
                "SECONDARY_VERIFICATION_BAN_HOURS": value,
            }, clear=True):
                with self.assertRaises(ValueError):
                    Settings.from_environment()

    def test_secondary_verification_username_can_be_hidden(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123:token",
                "SECONDARY_VERIFICATION_SHOW_USERNAME": "false",
            },
            clear=True,
        ):
            settings = Settings.from_environment()
        self.assertFalse(settings.secondary_verification_show_username)

    def test_join_guard_defaults_keep_defense_until_two_quiet_hours(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123:token"}, clear=True):
            settings = Settings.from_environment()
        self.assertEqual(settings.join_guard_burst_per_minute, 30)
        self.assertEqual(settings.join_guard_burst_per_five_minutes, 100)
        self.assertEqual(settings.join_guard_lockdown_per_five_minutes, 300)
        self.assertEqual(settings.join_guard_quiet_minutes, 120)
        self.assertEqual(settings.join_guard_repeat_cooldown_hours, 24)

    def test_parses_postgres_database_url(self) -> None:
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123:token",
                "DATABASE_URL": "postgresql://misakabot:password@postgres:5432/misakabot",
            },
            clear=True,
        ):
            settings = Settings.from_environment()
        self.assertEqual(settings.database_url, "postgresql://misakabot:password@postgres:5432/misakabot")

    def test_bot_owner_identity_configuration_and_validation(self) -> None:
        # Unset by default and never inferred from ADMIN_USER_IDS
        with patch.dict(
            os.environ,
            {"TELEGRAM_BOT_TOKEN": "123:token", "ADMIN_USER_IDS": "1001,1002"},
            clear=True,
        ):
            default_settings = Settings.from_environment()
        self.assertIsNone(default_settings.bot_owner_user_id)
        self.assertEqual(default_settings.bot_owner_display_name, "猫子")

        # Valid positive integer & custom display name
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123:token",
                "BOT_OWNER_USER_ID": "77001",
                "BOT_OWNER_DISPLAY_NAME": "  猫子  ",
            },
            clear=True,
        ):
            configured = Settings.from_environment()
        self.assertEqual(configured.bot_owner_user_id, 77001)
        self.assertEqual(configured.bot_owner_display_name, "猫子")

        # Blank display name falls back to default
        with patch.dict(
            os.environ,
            {
                "TELEGRAM_BOT_TOKEN": "123:token",
                "BOT_OWNER_USER_ID": "77001",
                "BOT_OWNER_DISPLAY_NAME": "   ",
            },
            clear=True,
        ):
            fallback = Settings.from_environment()
        self.assertEqual(fallback.bot_owner_display_name, "猫子")

        # Invalid owner IDs must be rejected
        for bad_id in ("0", "-1", "-100123", "not-a-number"):
            with self.subTest(bad_id=bad_id), patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "123:token", "BOT_OWNER_USER_ID": bad_id},
                clear=True,
            ):
                with self.assertRaises(ValueError):
                    Settings.from_environment()
        with self.assertRaises(ValueError):
            Settings(telegram_bot_token="123:token", admin_user_ids=frozenset(), bot_owner_user_id=0)
        with self.assertRaises(ValueError):
            Settings(telegram_bot_token="123:token", admin_user_ids=frozenset(), bot_owner_user_id=-42)

    def test_checkin_configuration_defaults_and_validation(self) -> None:
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123:token"}, clear=True):
            defaults = Settings.from_environment()
        self.assertTrue(defaults.checkin_enabled)
        self.assertEqual(defaults.checkin_delete_after_seconds, 300)

        for raw, expected in (("true", True), ("1", True), ("yes", True), ("on", True), ("false", False), ("0", False)):
            with self.subTest(checkin_enabled=raw), patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "123:token", "CHECKIN_ENABLED": raw},
                clear=True,
            ):
                self.assertEqual(Settings.from_environment().checkin_enabled, expected)

        for seconds in (0, 60, 300, 86400):
            with self.subTest(seconds=seconds), patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "123:token", "CHECKIN_DELETE_AFTER_SECONDS": str(seconds)},
                clear=True,
            ):
                self.assertEqual(Settings.from_environment().checkin_delete_after_seconds, seconds)

        for invalid in ("-1", "-300", "86401", "not-a-number"):
            with self.subTest(invalid=invalid), patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "123:token", "CHECKIN_DELETE_AFTER_SECONDS": invalid},
                clear=True,
            ):
                with self.assertRaises(ValueError):
                    Settings.from_environment()

        with self.assertRaises(ValueError):
            Settings(telegram_bot_token="123:token", admin_user_ids=frozenset(), checkin_delete_after_seconds=-1)
        with self.assertRaises(ValueError):
            Settings(telegram_bot_token="123:token", admin_user_ids=frozenset(), checkin_delete_after_seconds=86401)
