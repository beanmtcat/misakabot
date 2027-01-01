from __future__ import annotations

import asyncio
import re
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from aiogram import Bot
from aiogram.client.session.base import BaseSession
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.methods import GetChatMember, SendMessage
from aiogram.types import Message, Update, User

from misakabot.domain import Action, DirectJoinInput, JoinRequestInput, MessageInput, ModerationOutcome, ReviewStatus
from misakabot.gateway import AiogramGateway
from misakabot.handlers import build_dispatcher
from misakabot.llm import RuleBasedModerationClient
from misakabot.lottery import LotteryError, LotteryPlan, LotteryService, is_lottery_chatter, parse_lottery_command
from misakabot.normalizer import normalize_message
from misakabot.onboarding import OnboardingService
from misakabot.repository import AuditRepository
from misakabot.service import ModerationService
from misakabot.signals import detect_suspicion
from misakabot.telegram_format import telegram_html_visible_length
from misakabot.workers import lottery_worker
from tests.isolated_postgres import isolated_repository, requires_postgres

CHAT, CREATOR = -100, 1
START = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
PLAN = LotteryPlan(2, timedelta(hours=2), "VPS <b>一台</b>")
FULL_AT_3 = LotteryPlan(1, None, "VPS", 3)


class ParsingTests(unittest.TestCase):
    def test_command(self) -> None:
        for raw, duration in (("2h", timedelta(hours=2)), ("30分钟", timedelta(minutes=30)), ("3天", timedelta(days=3))):
            self.assertEqual(parse_lottery_command(f"3 {raw} 搬瓦工  年付"), LotteryPlan(3, duration, "搬瓦工 年付"))
        for bad in ("", "3 2h", "0 2h 奖", "51 2h 奖", "x 2h 奖", "3 5m 奖", "3 31d 奖", "3 2x 奖", "3 2h " + "奖" * 101):
            with self.subTest(bad=bad), self.assertRaises(LotteryError):
                _ = parse_lottery_command(bad)

    def test_target_command(self) -> None:
        self.assertEqual(parse_lottery_command("3 100人 VPS 一台"), LotteryPlan(3, None, "VPS 一台", 100))
        self.assertEqual(parse_lottery_command("3 3人 奖").target_entries, 3)
        for bad in (
            "3 2人 奖", "1 0人 奖", "1 -5人 奖", "1 1.5人 奖", "1 100 奖", "1 100个人 奖", "1 人 奖",
            "1 200001人 奖", "1 " + "9" * 30 + "人 奖", "1 １０人 奖", "51 100人 奖", "3 100人",
        ):
            with self.subTest(bad=bad), self.assertRaises(LotteryError):
                _ = parse_lottery_command(bad)

    def test_multiline_prize_description(self) -> None:
        timed = parse_lottery_command(
            "3 2h DMIT  Pro 月付一台\r\n\r\n  - 配置：2C2G  \r\n\r\n\r\n\r\n  - 说明：不可折现 \n\n"
        )
        self.assertEqual(
            timed,
            LotteryPlan(3, timedelta(hours=2), "DMIT Pro 月付一台", None, "  - 配置：2C2G\n\n  - 说明：不可折现"),
        )
        target = parse_lottery_command("2 100人 礼品卡\n中奖后私聊发兑换码\n仅限本人使用")
        self.assertEqual(
            target,
            LotteryPlan(2, None, "礼品卡", 100, "中奖后私聊发兑换码\n仅限本人使用"),
        )
        self.assertEqual(parse_lottery_command("1 2h 奖品\n   \n  "), LotteryPlan(1, timedelta(hours=2), "奖品"))
        self.assertEqual(
            parse_lottery_command("1 2h 奖品\n" + "描" * 1000).description,
            "描" * 1000,
        )
        for bad in ("3 2h\n奖品", "3 100人\n奖品", "1 2h 奖品\n" + "描" * 1001):
            with self.subTest(bad=bad), self.assertRaises(LotteryError):
                _ = parse_lottery_command(bad)

    def test_chatter(self) -> None:
        for text in ("抽奖", "参加！", "我要抽奖", "参加抽奖", " 参与 "):
            self.assertTrue(is_lottery_chatter(text), text)
        for text in ("", "这个抽奖怎么参加？", "我参加过这个活动", "昨天抽奖了吗"):
            self.assertFalse(is_lottery_chatter(text), text)


class LotteryTests(unittest.IsolatedAsyncioTestCase):
    def make_repository(self) -> AuditRepository:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return AuditRepository(Path(directory.name) / "lottery.sqlite3")

    async def asyncSetUp(self) -> None:
        self.repo = self.make_repository()
        self.pools: list[ThreadPoolExecutor] = []
        self.addAsyncCleanup(self._finish_database_work)  # runs before the database is removed

        def pool(*args: Any, **kwargs: Any) -> ThreadPoolExecutor:
            self.pools.append(ThreadPoolExecutor(*args, **kwargs))
            return self.pools[-1]

        patcher = patch("misakabot.lottery.ThreadPoolExecutor", pool)
        _ = patcher.start()
        self.addCleanup(patcher.stop)
        self.repo.initialize()
        self.repo.initialize()  # upgrades must be repeatable
        self.now = START
        self.next_message_id = 500
        self.message_id = 0
        self.bot = Mock(
            send_message=AsyncMock(side_effect=self._sent),
            edit_message_text=AsyncMock(), edit_message_reply_markup=AsyncMock(),
            delete_message=AsyncMock(),
        )
        self.gateway = Mock(is_member_in_good_standing=AsyncMock(return_value=True))
        self.service = LotteryService(
            self.bot, self.repo, self.gateway, clock=lambda: self.now, refresh_seconds=0.05,
            bot_username="TestBot",
        )

    async def _finish_database_work(self) -> None:
        """Dropping a PostgreSQL schema deadlocks with statements that are still running."""
        tasks = asyncio.all_tasks() - {asyncio.current_task()}
        for task in tasks:
            _ = task.cancel()
        _ = await asyncio.gather(*tasks, return_exceptions=True)
        for pool in self.pools:
            pool.shutdown(wait=True)

    async def _sent(self, *_: object, **__: object) -> Mock:
        self.next_message_id += 1
        return Mock(message_id=self.next_message_id)

    def _speak(
        self, user_id: int, when: datetime, action: Action = Action.ALLOW, raw: str = "你好"
    ) -> None:
        self.message_id += 1
        text = normalize_message(raw)
        event = self.repo.record(
            MessageInput(CHAT, self.message_id, user_id, None, raw),
            text, detect_suspicion(text), None, action, ReviewStatus.NOT_REQUIRED,
        )
        _ = self.repo.execute_write(
            "UPDATE moderation_events SET created_at=%s WHERE id=%s", (when.isoformat(), event)
        )

    def _regular(self, *user_ids: int) -> None:
        for user_id in user_ids:
            for days in (10, 5, 2):
                self._speak(user_id, START - timedelta(days=days))

    async def _open(self, plan: LotteryPlan = PLAN) -> int:
        await self.service.create(CHAT, CREATOR, plan)
        lottery = self.service.open_lottery(CHAT)
        assert lottery is not None
        return lottery.id

    async def _join(self, lottery_id: int, user_id: int) -> str:
        return await self._join_on(self.service, lottery_id, user_id)

    def _card(self, lottery_id: int, column: str = "message_id") -> int:
        row = self.repo.query_one("SELECT * FROM lotteries WHERE id=%s", (lottery_id,))
        assert row is not None
        return int(str(row[column] or 0))

    async def _join_on(self, service: LotteryService, lottery_id: int, user_id: int) -> str:
        return await service.join(lottery_id, CHAT, user_id, f"User{user_id}", None, self._card(lottery_id))

    def _status(self, lottery_id: int) -> str:
        row = self.repo.query_one("SELECT status FROM lotteries WHERE id=%s", (lottery_id,))
        assert row is not None
        return str(row["status"])

    def _another_service(self) -> LotteryService:
        return LotteryService(self.bot, self.repo, self.gateway, clock=lambda: self.now, refresh_seconds=0.05)

    def _texts(self) -> list[str]:
        return [str(call.args[1]) for call in self.bot.send_message.await_args_list]

    async def _claim(self, lottery_id: int, user_id: int) -> str:
        text, newly_claimed = await self.service.claim(
            lottery_id, CHAT, user_id, self._card(lottery_id, "result_message_id")
        )
        if newly_claimed:
            await self.service.publish_claim(lottery_id)
        return text

    def _statuses(self) -> dict[int, str]:
        return {
            int(str(row["user_id"])): str(row["status"])
            for row in self.repo.query_all("SELECT user_id, status FROM lottery_entries")
        }

    async def test_eligibility_uses_only_history_before_announcement(self) -> None:
        self._regular(10, CREATOR, 15)
        for minutes in range(20):  # many messages on one day, long-standing member
            self._speak(11, START - timedelta(days=9, minutes=minutes))
        for days in (6, 5, 4, 3):  # active, but arrived too recently
            self._speak(12, START - timedelta(days=days))
        for days in (60, 50, 40):  # active only outside the window
            self._speak(13, START - timedelta(days=days))
        self._speak(14, START - timedelta(days=10))
        for days in (3, 2, 1):  # flagged posts are not activity
            self._speak(14, START - timedelta(days=days), Action.NEEDS_REVIEW)
        self.repo.block_user(15, "ad", START.isoformat())
        lottery_id = await self._open()
        for offset in range(3):
            self._speak(11, START + timedelta(minutes=offset + 1))
        self.now = START + timedelta(minutes=30)
        self.assertIn("参加成功", await self._join(lottery_id, 10))
        self.assertIn("已经参加过", await self._join(lottery_id, 10))
        self.assertIn("你目前是 1 天", await self._join(lottery_id, 11))
        self.assertIn("入群满", await self._join(lottery_id, 12))
        self.assertIn("你目前是 0 天", await self._join(lottery_id, 13))
        self.assertIn("你目前是 1 天", await self._join(lottery_id, 14))
        self.assertIn("不符合", await self._join(lottery_id, 15))
        self.assertIn("入群满", await self._join(lottery_id, 16))
        self.assertIn("参加成功", await self._join(lottery_id, CREATOR))
        self.assertIn("已经参加过", await self._join(lottery_id, CREATOR))
        self.assertEqual(await self.service.join(lottery_id, -999, 10, "x", None, self._card(lottery_id)), "抽奖不存在。")
        self.now = START + timedelta(hours=2)
        self.assertIn("已经结束", await self._join(lottery_id, 17))
        self.assertEqual(self._statuses(), {10: "entered", CREATOR: "entered"})

    async def test_checkins_commands_and_stickers_are_not_activity(self) -> None:
        self._speak(20, START - timedelta(days=10), raw="大家好")
        for days, raw in ((6, "签到"), (5, "打卡！"), (4, "/checkin"), (3, ""), (2, "抽奖"), (1, "/checkin@TestBot"),
                          (7, "@TestBot 签到"), (8, "猫猫 打卡"), (9, "@testbot 我要抽奖"), (11, "@TestBot"), (12, "@TestBot /help")):
            self._speak(20, START - timedelta(days=days), raw=raw)
        lottery_id = await self._open()
        self.assertIn("你目前是 1 天", await self._join(lottery_id, 20))

    async def test_claim_window_starts_when_the_result_is_posted(self) -> None:
        self._regular(10)
        lottery_id = await self._open()
        _ = await self._join(lottery_id, 10)
        self.now += timedelta(hours=3)
        self.bot.send_message.side_effect = RuntimeError("outage")
        with self.assertLogs("misakabot.lottery", level="ERROR"):
            _ = await self.service.run_due()
        self.now += timedelta(hours=49)
        self.bot.send_message.side_effect = self._sent
        _ = await self.service.run_due()
        _ = await self.service.run_due()
        self.assertEqual(self._statuses(), {10: "won"})
        self.assertIn("领奖成功", await self._claim(lottery_id, 10))

    async def test_result_stays_within_telegram_limit_after_many_redraws(self) -> None:
        lottery_id = await self._open(LotteryPlan(50, timedelta(hours=2), "奖" * 100))
        for user_id in range(1000, 1300):
            _ = self.repo.execute_write(
                """
                INSERT INTO lottery_entries(lottery_id, user_id, display_name, username, status, entered_at)
                VALUES (%s, %s, %s, NULL, 'entered', %s)
                """,
                (lottery_id, user_id, "名" * 40, START.isoformat()),
            )
        self.now += timedelta(hours=3)
        for _ in range(6):
            _ = await self.service.run_due()
            text = self.bot.send_message.await_args.args[1]
            self.assertLessEqual(telegram_html_visible_length(text), 4096)
            self.now += timedelta(hours=49)

    async def test_repeated_rejected_clicks_do_not_hammer_the_database(self) -> None:
        lottery_id = await self._open()
        first = await self._join(lottery_id, 77)
        with patch.object(self.repo, "query_all", wraps=self.repo.query_all) as heavy, patch.object(
            self.repo, "query_one", wraps=self.repo.query_one
        ) as light:
            for _ in range(20):
                self.assertEqual(await self._join(lottery_id, 77), first)
        self.assertLessEqual(heavy.call_count + light.call_count, 40)

    async def test_only_one_open_lottery_and_cancel(self) -> None:
        lottery_id = await self._open()
        with self.assertRaises(LotteryError):
            await self.service.create(CHAT, CREATOR, PLAN)
        await self.service.cancel(CHAT, CREATOR)
        self.assertIn("已取消", self.bot.edit_message_text.await_args.args[0])
        self.assertIsNone(self.bot.edit_message_text.await_args.kwargs["reply_markup"])
        self.assertIn("已经结束", await self._join(lottery_id, 10))
        with self.assertRaises(LotteryError):
            await self.service.cancel(CHAT, CREATOR)
        self.now += timedelta(days=1)
        self.assertEqual(await self.service.run_due(), 0)
        _ = await self._open()

    async def test_failed_card_does_not_block_the_group(self) -> None:
        self.bot.send_message.side_effect = RuntimeError("down")
        with self.assertRaises(RuntimeError):
            await self.service.create(CHAT, CREATOR, PLAN)
        self.assertIsNone(self.service.open_lottery(CHAT))

    async def test_burst_of_entries_is_coalesced_into_few_edits(self) -> None:
        users = range(10, 30)
        self._regular(*users)
        self.service._refresh_seconds = 0.5
        lottery_id = await self._open()
        started = asyncio.get_running_loop().time()
        for user_id in users:
            _ = await self._join(lottery_id, user_id)
            await asyncio.sleep(0)
        await asyncio.sleep(0.7)
        elapsed = asyncio.get_running_loop().time() - started
        self.assertLessEqual(self.bot.edit_message_text.await_count, 1 + elapsed / 0.5)
        self.assertIn("已参加：20 人", self.bot.edit_message_text.await_args.args[0])
        self.assertEqual(self.bot.send_message.await_count, 1)

    async def test_draw_rechecks_then_claim_and_redraw(self) -> None:
        self._regular(10, 11, 12, 13)
        lottery_id = await self._open()
        for user_id in (10, 11, 12, 13):
            _ = await self._join(lottery_id, user_id)
        self.assertEqual(await self.service.run_due(), 0)

        async def except_13(_chat_id: int, user_id: int) -> bool:
            return user_id != 13

        self.gateway.is_member_in_good_standing.side_effect = except_13
        self.now = START + timedelta(hours=2)
        _ = await self.service.run_due()
        statuses = self._statuses()
        winners = [user for user, status in statuses.items() if status == "won"]
        self.assertEqual(len(winners), 2)
        self.assertNotIn(13, winners)
        result = self.bot.send_message.await_args
        self.assertIn("VPS &lt;b&gt;", result.args[1])
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertEqual(await self.service.run_due(), 0)  # announced exactly once

        claimed, silent = winners
        self.assertIn("领奖成功", await self._claim(lottery_id, claimed))
        _ = await self.service.run_due()
        self.assertEqual(self.bot.send_message.await_args.args[0], CREATOR)
        self.assertIn(f"抽奖 #{lottery_id}", self.bot.send_message.await_args.args[1])
        self.assertIn("已经领过", await self._claim(lottery_id, claimed))
        loser = next(user for user in (10, 11, 12) if user not in winners)
        self.assertIn("只有中奖者", await self._claim(lottery_id, loser))

        self.now += timedelta(hours=48)
        self.assertIn("已过", await self._claim(lottery_id, silent))
        _ = await self.service.run_due()
        statuses = self._statuses()
        self.assertEqual((statuses[claimed], statuses[silent], statuses[loser]), ("claimed", "expired", "won"))
        self.assertIn("1 人逾期未领", self.bot.send_message.await_args.args[1])
        self.now += timedelta(hours=48)  # nobody left to replace the second no-show
        _ = await self.service.run_due()
        self.assertEqual(self._statuses()[loser], "expired")
        self.assertIsNone(self.bot.send_message.await_args.kwargs["reply_markup"])
        self.assertEqual(await self.service.run_due(), 0)

    async def test_lookup_or_announcement_failure_is_retried_without_redrawing(self) -> None:
        self._regular(10)
        lottery_id = await self._open()
        _ = await self._join(lottery_id, 10)
        self.now += timedelta(hours=3)
        self.gateway.is_member_in_good_standing.side_effect = RuntimeError("network")
        with self.assertLogs("misakabot.lottery", level="ERROR"):
            _ = await self.service.run_due()
        self.assertEqual(self._statuses(), {10: "entered"})
        self.gateway.is_member_in_good_standing.side_effect = None
        self.bot.send_message.side_effect = RuntimeError("send failed")
        with self.assertLogs("misakabot.lottery", level="ERROR"):
            _ = await self.service.run_due()
        self.assertEqual(self._statuses(), {10: "won"})
        await self._announced_once_without_redrawing(lottery_id)

    async def _announced_once_without_redrawing(self, lottery_id: int) -> None:
        """How many jobs that takes is no promise: a late card refresh asks for one more closing."""
        self.bot.send_message.side_effect = self._sent
        self.bot.send_message.reset_mock()
        _ = await self.service.run_due()
        self.assertEqual(self._statuses(), {10: "won"})
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(
            {name: self._card(lottery_id, name) for name in ("round", "announced", "card_closed")},
            {"round": 1, "announced": 1, "card_closed": 1},
        )
        self.assertEqual(await self.service.run_due(), 0)
        self.bot.send_message.assert_awaited_once()

    async def test_card_refresh_that_lands_after_closing_is_closed_again(self) -> None:
        self._regular(10)
        lottery_id = await self._open()
        entered, finish = asyncio.Event(), asyncio.Event()
        refreshes: list[Any] = []
        shown: list[bool] = []

        async def edit(*_: object, **kwargs: Any) -> None:
            is_open = kwargs.get("reply_markup") is not None
            if is_open and not refreshes:
                refreshes.append(asyncio.current_task())
                entered.set()
                _ = await finish.wait()
            shown.append(is_open)

        self.bot.edit_message_text.side_effect = edit
        _ = await self._join(lottery_id, 10)
        _ = await asyncio.wait_for(entered.wait(), 2)
        self.now += timedelta(hours=3)
        self.bot.send_message.side_effect = RuntimeError("send failed")
        with self.assertLogs("misakabot.lottery", level="ERROR"):
            _ = await self.service.run_due()
        self.assertEqual((self._statuses(), self._card(lottery_id, "card_closed")), ({10: "won"}, 1))
        finish.set()
        await refreshes[0]
        self.assertEqual((shown[-1], self._card(lottery_id, "card_closed")), (True, 0))  # open again by mistake
        await self._announced_once_without_redrawing(lottery_id)
        self.assertFalse(shown[-1])

    async def test_late_refresh_answered_before_the_close_is_closed_again(self) -> None:
        for before in (True, False):
            with self.subTest(before=before):
                self._regular(10)
                lottery_id = await self._open()
                closer = self._another_service()  # another instance: only the database is shared
                entered, finish = asyncio.Event(), asyncio.Event()
                refreshes: list[Any] = []
                shown: list[bool] = []

                async def edit(*_: object, **kwargs: Any) -> None:
                    is_open = kwargs.get("reply_markup") is not None
                    if is_open:
                        refreshes.append(asyncio.current_task())
                        entered.set()
                        _ = await finish.wait()
                    shown.append(is_open)
                    if before and not is_open and not finish.is_set():
                        finish.set()  # Telegram has closed the card, but its answer takes longer
                        _ = await asyncio.wait({refreshes[0]}, timeout=2)

                self.bot.edit_message_text.side_effect = edit
                _ = await self._join(lottery_id, 10)
                _ = await asyncio.wait_for(entered.wait(), 2)
                self.now += timedelta(hours=3)
                self.bot.send_message.reset_mock()
                _ = await closer.run_due()
                finish.set()
                await refreshes[0]
                self.assertEqual((shown, self._card(lottery_id, "card_closed")), ([False, True], 0))
                _ = await closer.run_due()
                self.assertEqual((shown, self._card(lottery_id, "card_closed")), ([False, True, False], 1))
                self.assertEqual((await self.service.run_due(), await closer.run_due()), (0, 0))
                self.bot.send_message.assert_awaited_once()
                self.assertEqual((self._statuses(), self._card(lottery_id, "round")), ({10: "won"}, 1))

    def _departed(self, user_id: int, ago: timedelta, chat_id: int = CHAT) -> datetime:
        left_at = (self.now - ago).replace(microsecond=0)
        self.repo.record_member_departure(chat_id, user_id, left_at.isoformat())
        return left_at

    def _back_since(self, case: str) -> bool:
        """Record a departure of member 12 and what came after it; returns whether they may take part."""
        day = timedelta(days=1)
        if case == "other group":
            _ = self._departed(12, day, chat_id=CHAT - 1)
            return True
        if case in {"gone", "gone long ago"}:
            _ = self._departed(12, day if case == "gone" else 13 * day)
            return False
        left_at = self._departed(12, day if case == "back too late" else 13 * day)
        if case == "report of the join lost":  # but the second stage was passed since
            for state in ("declined", "observing"):
                self.assertEqual(self.repo.execute_write(
                    """
                    INSERT INTO member_onboarding(chat_id, user_id, user_chat_id, state, joined_at, created_at, updated_at)
                    VALUES (%s, 12, 12, %s, %s, %s, %s)
                    ON CONFLICT(chat_id, user_id) DO UPDATE SET state=excluded.state
                    """,
                    (CHAT, state, *[(left_at + day).isoformat()] * 3),
                ), 1)
            return True
        joined_at = left_at + (timedelta() if case.startswith("same second") else timedelta(hours=1))
        self.repo.record_member_join(CHAT, 12, joined_at)
        if case == "same second, found back":
            self.assertTrue(self.repo.confirm_same_second_rejoin(CHAT, 12, joined_at))
        return case in {"back in time", "same second, found back"}

    async def test_departures_count_wherever_eligibility_does(self) -> None:
        for case in ("other group", "gone", "gone long ago", "back in time", "back too late",
                     "same second", "same second, found back", "report of the join lost"):
            for step in ("target", "click", "entry"):
                with self.subTest(case=case, step=step):
                    for table in ("lotteries", "lottery_entries", "lottery_activity", "member_departures",
                                  "member_joins", "member_onboarding", "moderation_events"):
                        _ = self.repo.execute_write(f"DELETE FROM {table}", ())  # type: ignore[arg-type]
                    self.now += timedelta(minutes=1)
                    self._regular(10, 11, 12, 13)
                    if step == "target":
                        plan = LotteryPlan(1, None, "Prize", 4)
                        if self._back_since(case):
                            _ = await self._open(plan)
                        else:
                            with self.assertRaisesRegex(LotteryError, "最多 3 人"):
                                _ = await self._open(plan)
                        continue
                    lottery_id = await self._open(FULL_AT_3)
                    for user_id in (10, 11):
                        _ = await self._join(lottery_id, user_id)
                    if step == "click":
                        allowed = self._back_since(case)
                        answer = await self._join(lottery_id, 12)
                    else:  # recorded after the first check, before the write
                        check, results = self.service.ineligible_reason, []

                        def checked(lottery: Any, user_id: int) -> str | None:
                            reason = check(lottery, user_id)
                            if not results:
                                self.assertIsNone(reason)
                                results.append(self._back_since(case))
                            return reason

                        with patch.object(self.service, "ineligible_reason", side_effect=checked):
                            answer = await self._join(lottery_id, 12)
                        allowed = results[0]
                    if case != "back too late":
                        self.assertIn("报名成功" if allowed else "已离开本群", answer)
                    self.assertEqual(self._status(lottery_id), "sealed" if allowed else "open")
                    self.assertEqual(self._card(lottery_id, "entry_count"), 3 if allowed else 2)
                    if not allowed:
                        _ = await self._join(lottery_id, 13)
                        self.assertEqual(self._status(lottery_id), "sealed")
                        self.assertNotIn(12, self._statuses())

    async def test_departure_while_others_are_checked_never_wins(self) -> None:
        for redraw in (False, True):
            for case in ("gone", "gone elsewhere"):
                with self.subTest(redraw=redraw, case=case):
                    users = range(10, 16)
                    self._regular(*users)
                    lottery_id = await self._open(LotteryPlan(2, None, "Prize", len(users)))
                    for user_id in users:
                        _ = await self._join(lottery_id, user_id)
                    if redraw:
                        _ = await self.service.run_due()
                        self.now += timedelta(hours=49)
                    checked: list[int] = []

                    async def standing(_chat_id: int, user_id: int) -> bool:
                        checked.append(user_id)
                        if len(checked) == 2:
                            _ = self._departed(checked[0], timedelta(), CHAT - (case != "gone"))
                        return True  # what Telegram said may be older than the report

                    self.gateway.is_member_in_good_standing.side_effect = standing
                    _ = await self.service.run_due()
                    self.gateway.is_member_in_good_standing.side_effect = None
                    winners = [user_id for user_id, status in self._statuses().items() if status == "won"]
                    self.assertEqual(len(winners), 2)
                    self.assertEqual(checked[0] in winners, case != "gone")
                    self.assertEqual(self._card(lottery_id, "round"), 1 + redraw)
                    for table in ("lotteries", "lottery_entries", "member_departures"):
                        _ = self.repo.execute_write(f"DELETE FROM {table}", ())  # type: ignore[arg-type]

    async def test_empty_lottery_announces_no_winner(self) -> None:
        _ = await self._open()
        self.now += timedelta(hours=3)
        _ = await self.service.run_due()
        self.assertIn("无人中奖", self.bot.send_message.await_args.args[1])

    async def test_transaction_rolls_back_when_any_row_is_missing(self) -> None:
        lottery_id = await self._open()
        self.assertFalse(self.repo.execute_all_or_nothing([
            ("UPDATE lotteries SET status='drawn' WHERE id=%s", (lottery_id,)),
            ("UPDATE lottery_entries SET status='won' WHERE lottery_id=%s AND user_id=%s", (lottery_id, 404)),
        ]))
        self.assertIsNotNone(self.service.open_lottery(CHAT))

    async def test_good_standing(self) -> None:
        gateway = AiogramGateway(Mock(), self.repo)
        now = datetime.now(timezone.utc)

        def restricted(until: datetime, is_member: bool = True) -> Mock:
            return Mock(status="restricted", is_member=is_member, can_send_messages=False, until_date=until)

        for member, expected in (
            (Mock(status="member", spec=["status"]), True),
            (Mock(status="kicked", spec=["status"]), False),
            (restricted(now + timedelta(minutes=10)), True),
            (restricted(now + timedelta(days=3)), False),
            (restricted(datetime.fromtimestamp(0, timezone.utc)), False),
            (restricted(now + timedelta(minutes=10), is_member=False), False),
        ):
            with patch.object(gateway, "_get_chat_member", AsyncMock(return_value=member)):
                self.assertEqual(await gateway.is_member_in_good_standing(CHAT, 5), expected)
        method = GetChatMember(chat_id=CHAT, user_id=5)
        with patch.object(gateway, "_get_chat_member", AsyncMock(
            side_effect=TelegramBadRequest(method, "Bad Request: user not found")
        )):
            self.assertFalse(await gateway.is_member_in_good_standing(CHAT, 5))
        with patch.object(gateway, "_get_chat_member", AsyncMock(
            side_effect=TelegramBadRequest(method, "Bad Request: chat not found")
        )), self.assertRaises(TelegramBadRequest):
            _ = await gateway.is_member_in_good_standing(CHAT, 5)


    # --- full-house lotteries -------------------------------------------------------------

    async def test_last_entry_draws_at_once_without_waiting_for_the_poll(self) -> None:
        self._regular(10, 11, 12, 13)
        worker = asyncio.create_task(lottery_worker(self.service, interval_seconds=3600))
        self.assertFalse(worker.done())  # cancelled and awaited by the common cleanup
        await asyncio.sleep(0.05)
        lottery_id = await self._open(FULL_AT_3)
        self.assertIn("已参加 0/3 人，还差 3 人，满员立即抽 1 人", self._texts()[-1])
        self.assertIn("已参加 1/3 人", await self._join(lottery_id, 10))
        self.assertIn("已经参加过", await self._join(lottery_id, 10))
        self.assertIn("已参加 2/3 人", await self._join(lottery_id, 11))
        await asyncio.sleep(0.2)
        self.assertEqual(self._status(lottery_id), "open")
        self.assertEqual(await self._join(lottery_id, 12), "报名成功，已满员，正在开奖")
        self.assertIn("正在开奖", await self._join(lottery_id, 12))
        self.assertIn("已经结束", await self._join(lottery_id, 13))
        for _ in range(100):
            await asyncio.sleep(0.02)
            if self._card(lottery_id, "announced") and self._card(lottery_id, "card_closed"):
                break
        statuses = self._statuses()
        self.assertEqual(sorted(statuses), [10, 11, 12])
        self.assertEqual(sorted(statuses.values()), ["entered", "entered", "won"])
        self.assertEqual(sum("开奖：" in text for text in self._texts()), 1)
        self.assertIsNone(self.bot.edit_message_text.await_args.kwargs["reply_markup"])
        self.assertIn("已参加 3/3 人，已满员", self.bot.edit_message_text.await_args.args[0])

    async def test_too_few_eligible_entrants_draw_the_actual_number(self) -> None:
        self._regular(10, 11)
        lottery_id = await self._open(LotteryPlan(2, None, "VPS", 2))
        _ = await self._join(lottery_id, 10), await self._join(lottery_id, 11)

        async def only_10(_chat_id: int, user_id: int) -> bool:
            return user_id == 10

        self.gateway.is_member_in_good_standing.side_effect = only_10
        _ = await self.service.run_due()
        self.assertEqual(self._statuses(), {10: "won", 11: "disqualified"})
        self.assertIn("按实际人数开奖", self._texts()[-1])

    async def test_target_lottery_waits_indefinitely_and_can_be_reopened(self) -> None:
        self._regular(10, 11, 12)
        lottery_id = await self._open(FULL_AT_3)
        _ = await self._join(lottery_id, 10)
        self.now += timedelta(days=400)
        self.assertEqual(await self.service.run_due(), 0)
        self.assertTrue(self.service.is_accepting(CHAT))
        await self.service.cancel(CHAT, CREATOR)
        second = await self._open()
        self.assertNotEqual(second, lottery_id)
        self.assertEqual(self._status(lottery_id), "cancelled")

    async def test_racing_services_never_overfill_or_disagree_with_the_database(self) -> None:
        users = list(range(10, 22))
        self._regular(*users)
        services = [self._another_service(), self._another_service()]
        for service in services:  # worker threads have no event loop for card refreshes
            service._schedule_refresh = Mock()  # type: ignore[method-assign]
            service.wake = Mock()  # type: ignore[method-assign]
        for _ in range(3):
            lottery_id = await self._open(FULL_AT_3)
            clicks = [(service, user) for user in users for service in services]
            answers = await asyncio.gather(*(
                self._join_on(service, lottery_id, user) for service, user in clicks
            ))
            entered = {
                int(str(row["user_id"])) for row in self.repo.query_all(
                    "SELECT user_id FROM lottery_entries WHERE lottery_id=%s", (lottery_id,)
                )
            }
            confirmed = [user for (_, user), text in zip(clicks, answers, strict=True)
                         if text.startswith(("参加成功", "报名成功"))]
            self.assertEqual(len(entered), 3)
            self.assertEqual(sorted(confirmed), sorted(entered))
            self.assertEqual(sum("已满员" in text for text in answers), 1)
            with self.assertRaises(LotteryError):
                await self.service.cancel(CHAT, CREATOR)
            _ = await asyncio.gather(*(service.run_due() for service in services))
            winners = self.repo.query_all(
                "SELECT user_id FROM lottery_entries WHERE lottery_id=%s AND status='won'", (lottery_id,)
            )
            self.assertEqual(len(winners), 1)
        self.assertEqual(sum("开奖：" in text for text in self._texts()), 3)

    async def test_cancel_and_last_entry_have_one_outcome(self) -> None:
        self._regular(10, 11, 12)
        other = self._another_service()
        other.wake = Mock()  # type: ignore[method-assign]
        other._schedule_refresh = Mock()  # type: ignore[method-assign]
        for _ in range(6):
            lottery_id = await self._open(FULL_AT_3)
            _ = await self._join(lottery_id, 10), await self._join(lottery_id, 11)
            joined, cancelled = await asyncio.gather(
                self._join_on(other, lottery_id, 12),
                self.service.cancel(CHAT, CREATOR), return_exceptions=True,
            )
            if cancelled is None:
                self.assertEqual(self._status(lottery_id), "cancelled")
                self.assertIn("结束", str(joined))
            else:
                self.assertIsInstance(cancelled, LotteryError)
                self.assertEqual(joined, "报名成功，已满员，正在开奖")
                self.assertEqual(self._status(lottery_id), "sealed")
                _ = await self.service.run_due()

    # --- recovery ---------------------------------------------------------------------------

    async def _sealed_with_three(self) -> int:
        self._regular(10, 11, 12)
        lottery_id = await self._open(FULL_AT_3)
        for user_id in (10, 11, 12):
            _ = await self._join(lottery_id, user_id)
        return lottery_id

    async def test_restart_finishes_a_sealed_lottery_and_keeps_its_winners(self) -> None:
        lottery_id = await self._sealed_with_three()
        self.bot.send_message.side_effect = RuntimeError("outage")
        with self.assertLogs("misakabot.lottery", level="ERROR"):
            _ = await self._another_service().run_due()  # "restarted" process, then an outage
        drawn = self._statuses()
        winner = next(user for user, status in drawn.items() if status == "won")
        text, claimed = await self.service.claim(lottery_id, CHAT, winner, 0)
        self.assertFalse(claimed)
        self.assertIn("正在发布", text)
        self.bot.send_message.side_effect = self._sent
        self.bot.send_message.reset_mock()
        _ = await asyncio.gather(self._another_service().run_due(), self._another_service().run_due())
        self.assertEqual(self._statuses(), drawn)
        self.assertEqual(len(self._texts()), 1)

    async def _never_published(self, plan: LotteryPlan = PLAN) -> int:
        """The process dies while the very first entry card is being sent."""
        self.bot.send_message.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.service.create(CHAT, CREATOR, plan, command_id=70)
        self.bot.send_message.side_effect = self._sent
        self.bot.send_message.reset_mock()
        row = self.repo.query_one("SELECT MAX(id) AS id FROM lotteries")
        assert row is not None
        return int(str(row["id"]))

    async def test_unpublished_lottery_is_cancelled_with_a_notice_instead_of_drawn(self) -> None:
        for sealed_by_old_version in (False, True):
            with self.subTest(sealed_by_old_version=sealed_by_old_version):
                lottery_id = await self._never_published()
                if sealed_by_old_version:
                    _ = self.repo.execute_write("UPDATE lotteries SET status='sealed' WHERE id=%s", (lottery_id,))
                self.now += timedelta(hours=3)
                service = self._another_service()
                self.bot.send_message.side_effect = TimeoutError
                _ = await service.run_due()
                self.assertEqual(self._status(lottery_id), "cancelled")
                self.bot.send_message.side_effect = self._sent
                self.now += timedelta(minutes=5)
                _ = await self._another_service().run_due()  # still owed after another restart
                self.assertIn("没有开奖", self._texts()[-1])
                self.assertIn("重新发送 /lottery", self._texts()[-1])
                told = self.bot.send_message.await_count
                self.now += timedelta(hours=2)
                _ = await service.run_due()
                self.assertEqual(self.bot.send_message.await_count, told)
                self.assertIn("没有成功开放", await service.join(lottery_id, CHAT, 10, "U", None, 999))
                # The old command stays done, a new one opens the next lottery.
                await service.create(CHAT, CREATOR, PLAN, command_id=70)
                self.assertIsNone(service.open_lottery(CHAT))
                _ = await self._open()
                await service.cancel(CHAT, CREATOR)
                _ = self.repo.execute_write("DELETE FROM lottery_commands", ())

    async def test_new_lottery_is_not_blocked_by_an_overdue_unpublished_one(self) -> None:
        old = await self._never_published()
        self.now += timedelta(hours=3)
        new = await self._open()
        self.assertNotEqual(old, new)
        self.assertEqual((self._status(old), self._status(new)), ("cancelled", "open"))

    async def test_unpublished_lottery_is_still_posted_before_its_deadline(self) -> None:
        self._regular(10)
        for plan in (PLAN, LotteryPlan(1, None, "奖", 1)):
            with self.subTest(plan=plan):
                lottery_id = await self._never_published(plan)
                self.now += timedelta(minutes=5) if plan.duration else timedelta(days=30)
                _ = await self._another_service().run_due()
                self.assertEqual(self._status(lottery_id), "open")
                self.assertGreater(self._card(lottery_id), 0)
                self.now += timedelta(hours=3) if plan.duration else timedelta()
                if plan.duration is None:
                    self.assertIn("已满员", await self._join(lottery_id, 10))
                _ = await self._another_service().run_due()
                self.assertEqual(self._status(lottery_id), "drawn")
                _ = self.repo.execute_write("DELETE FROM lottery_commands", ())

    async def test_first_card_confirmed_after_the_deadline_opens_nothing(self) -> None:
        lottery_id = await self._never_published()

        async def slow(*_: object, **__: object) -> Mock:
            self.now += timedelta(hours=2)
            return await self._sent()

        self.now += timedelta(minutes=5)
        self.bot.send_message.side_effect = slow
        service = self._another_service()
        _ = await service.run_due()
        self.bot.send_message.side_effect = self._sent
        self.assertEqual(self._status(lottery_id), "cancelled")
        self.assertIn("抽奖已取消", str(self.bot.edit_message_text.await_args.args[0]))
        _ = await service.run_due()
        self.assertIn("没有开奖", self._texts()[-1])

    async def test_posted_timed_lottery_is_drawn_after_a_restart_even_if_its_card_is_lost(self) -> None:
        for lost in (False, True):
            with self.subTest(lost=lost):
                self._regular(10)
                lottery_id = await self._open()
                self.assertIn("参加成功", await self._join(lottery_id, 10))
                if lost:
                    _ = self.repo.execute_write(
                        "UPDATE lotteries SET card_lost_id=message_id, card_retry_at=%s WHERE id=%s",
                        ((self.now + timedelta(hours=9)).isoformat(), lottery_id),
                    )
                self.now += timedelta(hours=3)
                _ = await self._another_service().run_due()
                self.assertEqual(self._status(lottery_id), "drawn")
                self.assertEqual(self._statuses(), {10: "won"})
                _ = self.repo.execute_write("DELETE FROM lottery_entries", ())

    async def test_crash_after_sending_reposts_only_after_the_lease(self) -> None:
        lottery_id = await self._sealed_with_three()
        with patch.object(self.service, "_announce", AsyncMock()):
            _ = await self.service.run_due()
        _ = self.repo.execute_write(
            "UPDATE lotteries SET announce_token='dead', announce_lease_until=%s WHERE id=%s",
            ((self.now + timedelta(minutes=2)).isoformat(), lottery_id),
        )
        self.bot.send_message.reset_mock()
        _ = await self.service.run_due()
        self.assertEqual(self._texts(), [])
        self.now += timedelta(minutes=2)
        _ = await self.service.run_due()
        self.assertEqual(len(self._texts()), 1)

    async def test_lost_card_is_posted_again(self) -> None:
        self._regular(10, 11, 12)
        lottery_id = await self._open(FULL_AT_3)
        _ = self.repo.execute_write("UPDATE lotteries SET message_id=NULL WHERE id=%s", (lottery_id,))
        self.assertIn("准备", await self._join(lottery_id, 10))
        _ = await self.service.run_due()
        self.assertEqual(self._card(lottery_id), 0)
        self.now += timedelta(minutes=2)
        _ = await self.service.run_due()
        self.assertGreater(self._card(lottery_id), 0)

    async def test_late_refresh_cannot_leave_the_join_button(self) -> None:
        self._regular(10, 11, 12)
        lottery_id = await self._open(FULL_AT_3)
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow_edit(*_: object, **__: object) -> None:
            started.set()
            await release.wait()

        self.bot.edit_message_text.side_effect = slow_edit
        _ = await self._join(lottery_id, 10)
        await started.wait()
        self.bot.edit_message_text.side_effect = None
        await self.service.cancel(CHAT, CREATOR)
        self.service.wake = finished.set  # type: ignore[method-assign]
        release.set()
        _ = await asyncio.wait_for(finished.wait(), 5)
        self.bot.edit_message_text.reset_mock()
        _ = await self.service.run_due()
        self.assertIsNone(self.bot.edit_message_text.await_args.kwargs["reply_markup"])
        self.bot.edit_message_text.reset_mock()
        _ = await self.service.run_due()
        self.bot.edit_message_text.assert_not_awaited()

    # --- eligibility, claims and notices ----------------------------------------------------

    async def test_rejoining_restarts_seniority_and_replays_do_not(self) -> None:
        self._regular(10, 11, 12)
        self.repo.record_member_join(CHAT, 10, START - timedelta(days=1))
        self.repo.record_member_join(CHAT, 10, START - timedelta(days=90))  # late replay
        for _ in range(2):
            self.repo.record_member_join(CHAT, 11, START - timedelta(days=90))
        lottery_id = await self._open()
        self.assertIn("入群满", await self._join(lottery_id, 10))
        self.assertIn("参加成功", await self._join(lottery_id, 11))
        self.assertIn("参加成功", await self._join(lottery_id, 12))  # joined before joins were tracked

    async def test_both_join_paths_record_the_join(self) -> None:
        onboarding = OnboardingService(self.repo, Mock(send_group_challenge=AsyncMock(return_value=1)))
        for user_id in (30, 31):
            when = START - timedelta(days=user_id)
            if user_id == 31:  # approved request: a verification row already exists
                _ = self.repo.create_pending_verification(
                    JoinRequestInput(chat_id=CHAT, user_id=31, user_chat_id=31, group_title="g", username=None,
                                     display_name="x", invite_link=None, requested_at=when), "h", when.isoformat()
                )
            try:
                _ = await onboarding.start_direct_join(DirectJoinInput(chat_id=CHAT, user_id=user_id, joined_at=when))
            except Exception:  # noqa: BLE001 - only the durable join record matters here
                pass
            joined = [row["joined_at"] for table in ("member_joins", "member_onboarding") if (row := self.repo.query_one(
                f"SELECT joined_at FROM {table} WHERE chat_id=%s AND user_id=%s", (CHAT, user_id)
            ))]
            self.assertEqual({datetime.fromisoformat(str(value)) for value in joined if value}, {when})

    async def test_edits_after_publication_change_nothing(self) -> None:
        self._regular(10)
        self._speak(11, START - timedelta(days=10))
        for days in (6, 5, 4):
            self._speak(11, START - timedelta(days=days), raw="签到")
        ids = {
            user: [int(str(row["message_id"])) for row in self.repo.query_all(
                "SELECT message_id FROM moderation_events WHERE user_id=%s", (user,)
            )] for user in (10, 11)
        }
        lottery_id = await self._open()
        for user, raw in ((10, "签到"), (11, "其实我说了很多话")):
            for message_id in ids[user]:
                text = normalize_message(raw)
                _ = self.repo.record(
                    MessageInput(CHAT, message_id, user, None, raw), text, detect_suspicion(text), None,
                    Action.ALLOW, ReviewStatus.NOT_REQUIRED,
                )
        self.assertIn("参加成功", await self._join(lottery_id, 10))
        self.assertIn("你目前是 1 天", await self._join(lottery_id, 11))

    async def test_buttons_only_work_on_the_current_card_and_result(self) -> None:
        self._regular(10)
        lottery_id = await self._open(LotteryPlan(1, None, "VPS", 1))
        for card in (1, self._card(lottery_id) + 1):
            self.assertIn("不是本期", await self.service.join(lottery_id, CHAT, 10, "x", None, card))
        self.assertEqual(self._statuses(), {})
        _ = await self._join(lottery_id, 10)
        _ = await self.service.run_due()
        result = self._card(lottery_id, "result_message_id")
        self.assertIn("最新", (await self.service.claim(lottery_id, CHAT, 10, result + 1))[0])
        self.assertEqual(await self.service.claim(lottery_id, -999, 10, result), ("抽奖不存在。", False))
        self.assertTrue((await self.service.claim(lottery_id, CHAT, 10, result))[1])
        self.assertFalse((await self.service.claim(lottery_id, CHAT, 10, result))[1])

    async def test_creator_can_win_without_being_told_to_message_themselves(self) -> None:
        self._regular(CREATOR)
        lottery_id = await self._open(LotteryPlan(1, None, "VPS", 1))
        self.assertIn("已满员", await self._join(lottery_id, CREATOR))
        _ = await self.service.run_due()
        self.bot.send_message.reset_mock()
        self.bot.send_message.side_effect = TelegramForbiddenError(
            SendMessage(chat_id=CREATOR, text="x"), "Forbidden: bot can't initiate conversation"
        )
        self.assertIn("奖品归你自己", await self._claim(lottery_id, CREATOR))
        _ = await self.service.run_due()
        self.bot.send_message.assert_not_awaited()
        self.assertEqual(await self.service.retry_failed_notices(CHAT), "没有未送达的领奖通知。")
        result_text = self.bot.edit_message_text.await_args.args[0]
        self.assertIn("已领奖", result_text)
        self.assertNotIn("/lottery notify", result_text)

    async def test_creator_without_history_is_rejected_like_anyone(self) -> None:
        lottery_id = await self._open()
        self.assertIn("入群满", await self._join(lottery_id, CREATOR))

    async def _claimed(self) -> int:
        self._regular(10)
        lottery_id = await self._open(LotteryPlan(1, None, "VPS", 1))
        _ = await self._join(lottery_id, 10)
        _ = await self.service.run_due()
        self.assertIn("领奖成功", await self._claim(lottery_id, 10))
        self.bot.send_message.reset_mock()
        return lottery_id

    async def test_claim_notice_retries_after_a_temporary_failure_and_restart(self) -> None:
        _ = await self._claimed()
        self.bot.send_message.side_effect = RuntimeError("timeout")
        _ = await self.service.run_due()
        self.bot.send_message.side_effect = self._sent
        self.now += timedelta(minutes=5)
        self.bot.send_message.reset_mock()
        _ = await asyncio.gather(self._another_service().run_due(), self._another_service().run_due())
        self.assertEqual(len(self._texts()), 1)
        self.now += timedelta(days=1)
        _ = await self.service.run_due()
        self.assertEqual(len(self._texts()), 1)

    async def test_undeliverable_notice_is_visible_and_can_be_resent(self) -> None:
        lottery_id = await self._claimed()
        self.bot.send_message.side_effect = TelegramForbiddenError(
            SendMessage(chat_id=CREATOR, text="x"), "Forbidden: bot can't initiate conversation"
        )
        _ = await self.service.run_due()
        self.assertIn("/lottery notify", self.bot.edit_message_text.await_args.args[0])
        self.now += timedelta(days=1)
        _ = await self.service.run_due()
        self.assertEqual(self.bot.send_message.await_count, 1)
        listing = await self.service.retry_failed_notices(CHAT)
        self.assertIn(f"抽奖 #{lottery_id}", listing)
        self.assertIn("ID：10", listing)
        self.bot.send_message.side_effect = self._sent
        _ = await self.service.run_due()
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertNotIn("/lottery notify", self.bot.edit_message_text.await_args.args[0])
        self.assertEqual(await self.service.retry_failed_notices(CHAT), "没有未送达的领奖通知。")

    # --- second review ------------------------------------------------------------------------

    async def _drawn(self, users: range, winners: int) -> int:
        self._regular(*users)
        lottery_id = await self._open(LotteryPlan(winners, None, "VPS", len(users)))
        for user_id in users:
            _ = await self._join(lottery_id, user_id)
        _ = await self.service.run_due()
        return lottery_id

    async def test_slow_notice_batch_is_sent_once_each_by_two_instances(self) -> None:
        lottery_id = await self._drawn(range(10, 16), 6)
        for user_id in range(10, 16):
            _ = await self.service.claim(lottery_id, CHAT, user_id, self._card(lottery_id, "result_message_id"))
        other, notices, busy = self._another_service(), [], False

        async def slow_send(chat_id: int, text: str, **_: object) -> Mock:
            nonlocal busy
            notices.append(re.findall(r"<code>(\d+)</code>", text)[0])
            self.now += timedelta(seconds=25)
            if not busy:  # the other instance polls while this one is still sending
                busy = True
                await other._send_claim_notices()
                busy = False
            return Mock(message_id=1)

        self.bot.send_message.side_effect = slow_send
        await self.service._send_claim_notices()
        self.assertEqual(sorted(notices), [str(user) for user in range(10, 16)])

    async def test_late_notice_answer_cannot_overwrite_a_newer_attempt(self) -> None:
        lottery_id = await self._drawn(range(10, 11), 1)
        _ = await self.service.claim(lottery_id, CHAT, 10, self._card(lottery_id, "result_message_id"))
        other = self._another_service()

        async def stuck(*_: object, **__: object) -> Mock:
            self.bot.send_message.side_effect = self._sent
            self.now += timedelta(minutes=5)  # far beyond the lease
            await other._send_claim_notices()
            raise RuntimeError("late failure")

        self.bot.send_message.side_effect = stuck
        await self.service._send_claim_notices()
        row = self.repo.query_one("SELECT notice_status, notice_attempts FROM lottery_entries")
        self.assertEqual(row, {"notice_status": "sent", "notice_attempts": 2})

    async def test_simultaneous_claims_always_end_with_the_current_result(self) -> None:
        lottery_id = await self._drawn(range(10, 12), 2)
        shown: list[tuple[str, object]] = []
        first_started, release_first = asyncio.Event(), asyncio.Event()

        async def edit(text: str, *, reply_markup: object = None, **_: object) -> None:
            if not first_started.is_set():
                first_started.set()
                await release_first.wait()
            shown.append((text, reply_markup))

        self.bot.edit_message_text.side_effect = edit
        first = asyncio.create_task(self._claim(lottery_id, 10))
        await first_started.wait()
        # The second claim is on another instance and must not edit in parallel.
        other = self._another_service()
        _ = await other.claim(lottery_id, CHAT, 11, self._card(lottery_id, "result_message_id"))
        await other.publish_claim(lottery_id)
        self.assertEqual(shown, [])
        release_first.set()
        _ = await first
        self.assertEqual(shown[-1][0].count("已领奖"), 2)
        self.assertIsNone(shown[-1][1])
        self.assertEqual(self._card(lottery_id, "result_version"), self._card(lottery_id, "result_rendered"))

    async def test_failed_result_edit_is_repeated_after_a_restart(self) -> None:
        lottery_id = await self._drawn(range(10, 11), 1)
        self.bot.edit_message_text.reset_mock()
        self.bot.edit_message_text.side_effect = RuntimeError("telegram down")
        _ = await self._claim(lottery_id, 10)
        self.bot.edit_message_text.side_effect = None
        restarted = self._another_service()
        _ = await restarted.run_due()
        self.assertEqual(self.bot.edit_message_text.await_count, 1)  # not hammered straight away
        self.now += timedelta(seconds=31)
        _ = await restarted.run_due()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)
        self.assertIn("已领奖", self.bot.edit_message_text.await_args.args[0])
        _ = await restarted.run_due()
        self.assertEqual(self.bot.edit_message_text.await_count, 2)

    async def test_edit_that_outlived_its_lease_is_shown_again(self) -> None:
        lottery_id = await self._drawn(range(10, 12), 2)
        other = self._another_service()
        shown: list[str] = []

        async def slow_first(text: str, **_: object) -> None:
            if not shown:
                self.bot.edit_message_text.side_effect = record
                self.now += timedelta(minutes=5)
                _ = await other.claim(lottery_id, CHAT, 11, self._card(lottery_id, "result_message_id"))
                await other.publish_claim(lottery_id)
            shown.append(text)

        async def record(text: str, **_: object) -> None:
            shown.append(text)

        self.bot.edit_message_text.side_effect = slow_first
        _ = await self._claim(lottery_id, 10)
        self.assertEqual(shown[-1].count("已领奖"), 1)  # the stale edit landed last ...
        _ = await self.service.run_due()
        self.assertEqual(shown[-1].count("已领奖"), 2)  # ... and was corrected

    async def test_edit_of_an_old_round_never_touches_the_new_result(self) -> None:
        lottery_id = await self._drawn(range(10, 13), 2)
        won = [user for user, status in self._statuses().items() if status == "won"]
        old_result = self._card(lottery_id, "result_message_id")

        async def redraw_meanwhile(*_: object, **__: object) -> None:
            self.bot.edit_message_text.side_effect = None
            self.now += timedelta(hours=49)
            _ = await self._another_service().run_due()

        self.bot.edit_message_text.side_effect = redraw_meanwhile
        _ = await self._claim(lottery_id, won[0])
        new_result = self._card(lottery_id, "result_message_id")
        self.assertNotEqual(new_result, old_result)
        self.assertEqual(self.bot.edit_message_reply_markup.await_args.kwargs["message_id"], old_result)
        _ = await self.service.run_due()
        edited = [call.kwargs["message_id"] for call in self.bot.edit_message_text.await_args_list]
        self.assertEqual([item for item in edited if item == new_result][1:], [])

    async def test_leaving_and_rejoining_after_entering_forfeits_draw_and_redraw(self) -> None:
        self._regular(10, 11, 12, 13)
        lottery_id = await self._open(LotteryPlan(1, None, "VPS", 4))
        for user_id in (10, 11, 12):
            _ = await self._join(lottery_id, user_id)
        self.repo.record_member_join(CHAT, 10, self.now + timedelta(minutes=1))
        _ = await self._join(lottery_id, 13)
        _ = await self.service.run_due()
        winner = next(user for user, status in self._statuses().items() if status == "won")
        self.assertNotEqual(winner, 10)
        rest = {11, 12, 13} - {winner}
        gone = min(rest)
        self.repo.record_member_join(CHAT, gone, self.now + timedelta(hours=1))
        self.now += timedelta(hours=49)
        _ = await self.service.run_due()
        statuses = self._statuses()
        self.assertEqual([user for user, status in statuses.items() if status == "won"], [max(rest)])
        self.assertEqual(len(statuses), 4)  # entry was not reopened

    async def test_target_beyond_the_snapshot_is_refused_with_the_limit(self) -> None:
        self._regular(10, 11, 12, 13)
        self._speak(14, START - timedelta(days=2))  # not active enough
        self.repo.record_member_join(CHAT, 12, START - timedelta(days=1))
        self.repo.block_user(13, "spam", START.isoformat())
        with self.assertRaisesRegex(LotteryError, "最多 2 人.*调到 2 或更少"):
            await self.service.create(CHAT, CREATOR, FULL_AT_3)
        self.assertIsNone(self.service.open_lottery(CHAT))
        self.bot.send_message.assert_not_awaited()
        lottery_id = await self._open(LotteryPlan(1, None, "VPS", 2))
        _ = await self._join(lottery_id, 10)
        self.assertIn("已满员", await self._join(lottery_id, 11))  # the limit really is reachable

    async def test_burst_of_clicks_does_not_hold_up_other_messages(self) -> None:
        users = list(range(1000, 1200))
        self._regular(users[0])
        lottery_id = await self._open()
        with self.repo.write_transaction(CHAT) as connection:
            connection.execute_many(
                "INSERT INTO lottery_activity(lottery_id, user_id, active_days) VALUES (%s, %s, 5)",
                [(lottery_id, user) for user in users[1:]],
            )
            connection.execute_many(
                "INSERT INTO member_joins(chat_id, user_id, joined_at) VALUES (%s, %s, %s)",
                [(CHAT, user, (START - timedelta(days=60)).isoformat()) for user in users[1:]],
            )
        original = self.repo._connect

        def slow_connect() -> object:
            time.sleep(0.01)  # a database one network hop away
            return original()

        delays: list[float] = []

        async def other_messages() -> None:
            while True:
                started = time.perf_counter()
                await asyncio.sleep(0.005)
                delays.append(time.perf_counter() - started - 0.005)

        probe = asyncio.create_task(other_messages())
        card = self._card(lottery_id)
        with patch.object(self.repo, "_connect", slow_connect):
            answers = await asyncio.gather(*(
                self.service.join(lottery_id, CHAT, user, "x", None, card) for user in users
            ))
        _ = probe.cancel()
        self.assertTrue(all(text.startswith("参加成功") for text in answers))
        self.assertGreater(len(delays), 50)
        # On the event loop this burst would block for 200 clicks x 4 connections x 10 ms.
        self.assertLess(sorted(delays)[int(len(delays) * 0.95)], 0.05)

    async def test_large_group_uses_batches_and_single_entry_lookups(self) -> None:
        self._regular(10)
        with patch.object(self.service, "_count_active_days", return_value={user: 5 for user in range(1, 20_001)}):
            started = time.perf_counter()
            lottery_id = await self._open()
        self.assertLess(time.perf_counter() - started, 10)
        row = self.repo.query_one("SELECT COUNT(*) AS total FROM lottery_activity")
        assert row is not None
        self.assertEqual(int(str(row["total"])), 20_000)
        _ = await self._join(lottery_id, 10)
        self.now += timedelta(hours=3)
        _ = await self.service.run_due()
        with patch.object(self.service, "_entries", side_effect=AssertionError("reads every entrant")):
            _ = await self.service.claim(lottery_id, CHAT, 10, self._card(lottery_id, "result_message_id"))
            _ = await self.service.claim(lottery_id, CHAT, 10, self._card(lottery_id, "result_message_id"))
            await self.service._send_claim_notices()
        self.assertIn("已确认领奖", self._texts()[-1])

    # --- third review -------------------------------------------------------------------------

    @staticmethod
    def _gone(text: str = "Bad Request: message to edit not found") -> TelegramBadRequest:
        return TelegramBadRequest(SendMessage(chat_id=CHAT, text="x"), text)

    async def test_unreachable_creator_is_shown_even_if_the_finished_result_was_deleted(self) -> None:
        for repost_fails in (False, True):
            with self.subTest(repost_fails=repost_fails):
                lottery_id = await self._claimed()
                self.bot.edit_message_text.side_effect = self._gone()
                group_down = repost_fails

                async def send(chat_id: int, *_: object, **__: object) -> Mock:
                    if chat_id == CREATOR:
                        raise TelegramForbiddenError(SendMessage(chat_id=CREATOR, text="x"), "Forbidden: blocked")
                    if group_down:
                        raise TimeoutError
                    return await self._sent()

                self.bot.send_message.side_effect = send
                service = self._another_service()
                _ = await service.run_due()
                if repost_fails:
                    self.assertEqual(self._card(lottery_id, "announced"), 0)  # still owed, also after a restart
                    group_down = False
                    service = self._another_service()
                    _ = await service.run_due()
                sent = [call for call in self.bot.send_message.await_args_list if call.args[0] == CHAT]
                self.assertEqual(len(sent), 2 if repost_fails else 1)
                self.assertIn("/lottery notify", sent[-1].args[1])
                self.assertIn("已领奖", sent[-1].args[1])
                self.assertIsNone(sent[-1].kwargs["reply_markup"])
                self.assertEqual(self._card(lottery_id, "result_message_id"), self.next_message_id)
                self.bot.edit_message_text.side_effect = None
                for _ in range(3):
                    self.now += timedelta(hours=60)
                    _ = await service.run_due()
                self.assertEqual(
                    len([call for call in self.bot.send_message.await_args_list if call.args[0] == CHAT]), len(sent)
                )
                self.assertEqual(self._statuses(), {10: "claimed"})
                self.assertEqual(self._card(lottery_id, "round"), 1)
                # Once the creator can be reached, the new message drops the warning.
                self.bot.send_message.side_effect = self._sent
                _ = await service.retry_failed_notices(CHAT)
                _ = await service.run_due()
                self.assertNotIn("/lottery notify", self.bot.edit_message_text.await_args.args[0])
                _ = self.repo.execute_write("DELETE FROM lottery_entries", ())

    async def test_finished_result_without_anything_to_say_stays_deleted(self) -> None:
        lottery_id = await self._claimed()
        self.bot.edit_message_text.side_effect = self._gone()
        _ = self.repo.execute_write("UPDATE lotteries SET result_version=result_version+1", ())
        for _ in range(3):
            _ = await self.service.run_due()
            self.now += timedelta(hours=1)
        self.assertEqual([call.args[0] for call in self.bot.send_message.await_args_list], [CREATOR])
        self.assertEqual(self._card(lottery_id, "result_rendered"), self._card(lottery_id, "result_version"))

    async def _two_winners_near_the_deadline(self) -> int:
        self._regular(10, 11, 12)
        lottery_id = await self._open(LotteryPlan(2, None, "VPS", 3))
        for user_id in (10, 11, 12):
            _ = await self._join(lottery_id, user_id)
        _ = await self.service.run_due()
        self.now += timedelta(hours=48, seconds=-1)
        self.bot.send_message.reset_mock()
        return lottery_id

    async def _no_dead_offer(self, lottery_id: int) -> None:
        """Whoever the newest result shows as waiting can really claim on it."""
        text = [str(call.args[1]) for call in self.bot.send_message.await_args_list if call.args[0] == CHAT][-1]
        for user_id, status in self._statuses().items():
            if status == "won":
                self.assertIn(f"id={user_id}", text)
                self.assertTrue((await self.service.claim(
                    lottery_id, CHAT, user_id, int(str(self._card(lottery_id, "result_message_id")))
                ))[1])

    async def test_lost_result_never_offers_a_claim_that_has_run_out(self) -> None:
        for workers in (1, 2):
            with self.subTest(workers=workers):
                lottery_id = await self._two_winners_near_the_deadline()
                first, second = (user_id for user_id, status in self._statuses().items() if status == "won")
                third = ({10, 11, 12} - {first, second}).pop()

                async def slowly_gone(*_: object, **__: object) -> None:
                    self.now += timedelta(seconds=2)
                    raise self._gone()

                self.bot.edit_message_text.side_effect = slowly_gone
                self.assertIn("领奖成功", await self._claim(lottery_id, first))
                self.assertEqual([call for call in self.bot.send_message.await_args_list if call.args[0] == CHAT], [])
                self.bot.edit_message_text.side_effect = None
                services = [self.service, *(self._another_service() for _ in range(workers - 1))]
                _ = await asyncio.gather(*(service.run_due() for service in services))
                _ = await self.service.run_due()
                posted = [call for call in self.bot.send_message.await_args_list if call.args[0] == CHAT]
                self.assertEqual(len(posted), 1)
                self.assertEqual(self._statuses(), {first: "claimed", second: "expired", third: "won"})
                self.assertEqual(self._card(lottery_id, "round"), 2)
                self.assertIn("另有 1 人逾期未领", posted[0].args[1])
                await self._no_dead_offer(lottery_id)
                for table in ("lottery_entries", "lotteries"):
                    _ = self.repo.execute_write(f"DELETE FROM {table}", ())  # type: ignore[arg-type]

    async def test_edit_after_the_deadline_shows_the_claim_as_run_out(self) -> None:
        lottery_id = await self._two_winners_near_the_deadline()
        first = next(user_id for user_id, status in self._statuses().items() if status == "won")
        _, claimed = await self.service.claim(lottery_id, CHAT, first, int(str(self._card(lottery_id, "result_message_id"))))
        self.assertTrue(claimed)
        self.now += timedelta(seconds=2)
        self.bot.edit_message_text.reset_mock()
        await self.service.publish_claim(lottery_id)
        shown = self.bot.edit_message_text.await_args
        self.assertNotIn("待领奖", shown.args[0])
        self.assertIsNone(shown.kwargs["reply_markup"])

    async def test_result_that_is_posted_late_only_offers_open_claims(self) -> None:
        """One claim has run out, the other one does while the new result is on its way."""
        for delay in (timedelta(seconds=1), timedelta(seconds=30), timedelta(hours=60)):
            with self.subTest(delay=delay):
                lottery_id = await self._two_winners_near_the_deadline()
                first, second = (user_id for user_id, status in self._statuses().items() if status == "won")
                _ = self.repo.execute_write(
                    "UPDATE lottery_entries SET claim_expires_at=%s WHERE user_id=%s",
                    ((self.now + timedelta(seconds=10)).isoformat(), second),
                )
                self.now += timedelta(seconds=2)
                self.bot.send_message.side_effect = TimeoutError
                _ = await self.service.run_due()
                self.now += delay
                self.bot.send_message.side_effect = self._sent
                _ = await self.service.run_due()
                self.assertEqual(self._statuses()[first], "expired")
                self.assertEqual(self._statuses()[second], "won")  # had no button in the meantime
                self.now += timedelta(minutes=2)  # nor is the new one gone right away
                await self._no_dead_offer(lottery_id)
                for table in ("lottery_entries", "lotteries"):
                    _ = self.repo.execute_write(f"DELETE FROM {table}", ())  # type: ignore[arg-type]

    async def test_claims_running_out_during_the_check_are_redrawn_together(self) -> None:
        lottery_id = await self._two_winners_near_the_deadline()
        first, second = (user_id for user_id, status in self._statuses().items() if status == "won")
        _ = self.repo.execute_write(
            "UPDATE lottery_entries SET claim_expires_at=%s WHERE user_id=%s",
            ((self.now + timedelta(seconds=10)).isoformat(), second),
        )
        self.now += timedelta(seconds=2)
        pick = self.service._pick

        async def slow(*args: Any) -> Any:
            self.now += timedelta(seconds=20)
            return await pick(*args)

        with patch.object(self.service, "_pick", side_effect=slow):
            _ = await self.service.run_due()
        self.assertEqual([self._statuses()[user_id] for user_id in (first, second)], ["expired", "expired"])
        self.assertEqual(self._card(lottery_id, "round"), 2)

    async def test_kept_deadline_is_shown_next_to_new_winners(self) -> None:
        lottery_id = await self._two_winners_near_the_deadline()
        first, second = (user_id for user_id, status in self._statuses().items() if status == "won")
        _ = self.repo.execute_write(
            "UPDATE lottery_entries SET claim_expires_at=%s WHERE user_id=%s",
            ((self.now + timedelta(hours=5)).isoformat(), second),
        )
        self.now += timedelta(seconds=2)
        _ = await self.service.run_due()
        lines = {line for line in self._texts()[-1].splitlines() if "待领奖" in line}
        self.assertEqual(len(lines), 2)
        self.assertEqual([f"id={second}" in line for line in lines if "截止" in line], [True])
        self.assertEqual(self._statuses()[first], "expired")
        self.assertEqual(self._card(lottery_id, "round"), 2)

    async def test_repost_at_the_boundary_leaves_the_expired_claim_to_the_redraw(self) -> None:
        lottery_id = await self._two_winners_near_the_deadline()
        first, second = (user_id for user_id, status in self._statuses().items() if status == "won")
        _ = self.repo.execute_write(
            "UPDATE lottery_entries SET claim_expires_at=%s WHERE user_id=%s",
            ((self.now + timedelta(hours=5)).isoformat(), second),
        )
        self.now += timedelta(seconds=2)
        await self.service.repost(CHAT)
        _ = await self.service.run_due()
        self.assertEqual([self._statuses()[user_id] for user_id in (first, second)], ["expired", "won"])
        self.assertEqual(len([call for call in self.bot.send_message.await_args_list if call.args[0] == CHAT]), 1)
        self.now += timedelta(hours=47)
        await self._no_dead_offer(lottery_id)

    async def test_notify_lists_every_undelivered_notice(self) -> None:
        users = list(range(10, 35))
        self._regular(*users)
        lottery_id = await self._open(LotteryPlan(25, None, "VPS", 25))
        for user_id in users:
            _ = await self._join(lottery_id, user_id)
        _ = await self.service.run_due()
        for user_id in users:
            _ = await self._claim(lottery_id, user_id)
            self.now += timedelta(seconds=user_id % 2)  # some at the very same moment
        self.bot.send_message.side_effect = TelegramForbiddenError(
            SendMessage(chat_id=CREATOR, text="x"), "Forbidden: blocked"
        )
        _ = await self.service.run_due()
        pages = [await self.service.retry_failed_notices(CHAT)]
        self.assertIn("共 25 条", pages[0])
        states = "SELECT DISTINCT notice_status FROM lottery_entries"
        self.assertEqual(self.repo.query_all(states), [{"notice_status": "pending"}])  # all of them, not only a page
        _ = await self.service.run_due()
        while (more := re.search(r"/lottery notify (\d+)-(\d+)$", pages[-1])) is not None:
            if len(pages) == 1:  # delivered in between: nobody else may be skipped because of it
                _ = self.repo.execute_write(
                    "UPDATE lottery_entries SET notice_status='sent' WHERE user_id IN (%s, %s)", (34, int(more[2]))
                )
            pages.append(await self.service.retry_failed_notices(CHAT, (int(more[1]), int(more[2]))))
            self.assertLess(len(pages), 5)
        listed = [int(user_id) for page in pages for user_id in re.findall(r"ID：(\d+)", page)]
        self.assertEqual(sorted(listed), users)
        self.assertEqual([page.count("ID：") for page in pages], [10, 10, 5])
        self.assertTrue(all(len(page) < 4096 for page in pages))
        self.assertEqual(self.repo.query_all(states + " WHERE notice_status='pending'"), [])  # paging sends nothing
        self.assertIn("没有这条", await self.service.retry_failed_notices(CHAT, (lottery_id, 999)))
        self.assertIn("没有这条", await self.service.retry_failed_notices(-999, (lottery_id, 10)))

    async def test_notify_survives_deliveries_while_it_lists(self) -> None:
        self._regular(*range(10, 22))
        lottery_id = await self._open(LotteryPlan(12, None, "VPS", 12))
        for user_id in range(10, 22):
            _ = await self._join(lottery_id, user_id)
        _ = await self.service.run_due()
        for user_id in range(10, 22):
            _ = await self._claim(lottery_id, user_id)
            self.now += timedelta(seconds=1)
        real = self.repo.query_all
        for after, delivered, expected in (
            (None, 0, "共 12 条"), (None, 1, "共 11 条"), ((lottery_id, 12), 0, "还有 1 条"),
            ((lottery_id, 12), 99, "后面没有"), (None, 99, "没有未送达"),
        ):
            for moment in ("before", "after"):
                with self.subTest(after=after, delivered=delivered, moment=moment):
                    _ = self.repo.execute_write("UPDATE lottery_entries SET notice_status='failed'", ())
                    _ = self.repo.execute_write(
                        "UPDATE lottery_entries SET notice_status='sent' WHERE user_id=%s", (11 if after else 0,)
                    )

                    def read(statement: Any, parameters: Any = ()) -> Any:
                        def deliver() -> None:
                            _ = self.repo.execute_write(
                                "UPDATE lottery_entries SET notice_status='sent' WHERE user_id > %s",
                                (21 - delivered,),
                            )

                        if "OVER ()" not in statement:
                            return real(statement, parameters)
                        if moment == "before":
                            deliver()
                        rows = real(statement, parameters)
                        if moment == "after":
                            deliver()
                        return rows

                    with patch.object(self.repo, "query_all", side_effect=read):
                        text = await self.service.retry_failed_notices(CHAT, after)
                    if moment == "before":
                        self.assertIn(expected, text)
                    shown = text.count("ID：")
                    more = re.search(r"还有 (\d+) 条没有列出", text)
                    total = re.search(r"(?:共|接上条，还有) (\d+) 条", text)
                    self.assertEqual(shown + (int(more[1]) if more else 0), int(total[1]) if total else 0)
                    waiting = self.repo.query_one(
                        "SELECT COUNT(*) AS n FROM lottery_entries WHERE notice_status='pending'"
                    )
                    assert waiting is not None
                    if after is not None:
                        self.assertEqual(waiting["n"], 0)  # further pages only read

    async def test_deleted_result_is_posted_again_for_the_remaining_winner(self) -> None:
        lottery_id = await self._drawn(range(10, 12), 2)
        old = self._card(lottery_id, "result_message_id")
        self.now += timedelta(hours=40)
        self.bot.edit_message_text.side_effect = self._gone()
        _ = await asyncio.gather(self._claim(lottery_id, 10), self._another_service().run_due())
        new = self._card(lottery_id, "result_message_id")
        self.assertNotEqual(new, old)
        self.bot.edit_message_text.side_effect = None
        _ = await self.service.run_due()
        results = [text for text in self._texts() if "开奖：" in text]
        self.assertEqual(len(results), 2)  # the first one and exactly one replacement
        self.assertEqual((results[-1].count("待领奖"), results[-1].count("已领奖")), (1, 1))
        self.assertEqual(sum("已确认领奖" in text for text in self._texts()), 1)
        self.assertEqual(self._card(lottery_id, "round"), 1)
        self.now += timedelta(hours=40)  # beyond the first deadline: the lost time was given back
        _ = await self.service.run_due()
        self.assertIn("领奖成功", await self._claim(lottery_id, 11))

    async def test_other_refused_edits_are_not_taken_for_success(self) -> None:
        lottery_id = await self._drawn(range(10, 12), 2)
        self.bot.edit_message_text.side_effect = self._gone("Bad Request: not enough rights")
        _ = await self._claim(lottery_id, 10)
        self.assertLess(self._card(lottery_id, "result_rendered"), self._card(lottery_id, "result_version"))
        self.bot.edit_message_text.side_effect = self._gone("Bad Request: message is not modified")
        self.now += timedelta(minutes=11)
        _ = await self.service.run_due()
        self.assertEqual(self._card(lottery_id, "result_rendered"), self._card(lottery_id, "result_version"))

    async def test_repost_restores_deleted_cards_without_a_new_draw(self) -> None:
        with self.assertRaises(LotteryError):
            await self.service.repost(CHAT)
        lottery_id = await self._drawn(range(10, 13), 1)
        winner = next(user for user, status in self._statuses().items() if status == "won")
        second = await self._open()  # the next lottery is already open
        old_card, old_result = self._card(second), self._card(lottery_id, "result_message_id")
        await self.service.repost(CHAT)
        _ = await self.service.run_due()
        self.assertNotEqual(self._card(second), old_card)
        self.assertNotEqual(self._card(lottery_id, "result_message_id"), old_result)
        self.assertIn("领奖成功", await self._claim(lottery_id, winner))
        self.assertIn("参加成功", await self._join(second, 10))
        self.assertIn("不是本期", await self.service.join(second, CHAT, 11, "x", None, old_card))

    async def test_deleted_entry_card_is_replaced_at_the_next_refresh(self) -> None:
        self._regular(10, 11)
        lottery_id = await self._open()
        old = self._card(lottery_id)
        self.bot.edit_message_text.side_effect = self._gone()
        _ = await self._join(lottery_id, 10)
        for _ in range(100):
            if self._card(lottery_id) != old:
                break
            await asyncio.sleep(0.02)
        self.bot.edit_message_text.side_effect = None
        self.assertNotEqual(self._card(lottery_id), old)
        self.assertIn("参加成功", await self._join(lottery_id, 11))

    async def test_card_cancelled_while_being_sent_loses_its_button(self) -> None:
        for edit_fails in (False, True):
            with self.subTest(edit_fails=edit_fails):
                async def cancel_meanwhile(*_: object, **__: object) -> Mock:
                    await self.service.cancel(CHAT, CREATOR)
                    self.bot.edit_message_text.reset_mock()
                    self.bot.edit_message_text.side_effect = RuntimeError("down") if edit_fails else None
                    return Mock(message_id=9000 + edit_fails)

                self.bot.send_message.side_effect = cancel_meanwhile
                await self.service.create(CHAT, CREATOR, PLAN)
                call = self.bot.edit_message_text.await_args  # tried at once
                self.assertEqual(call.kwargs["message_id"], 9000 + edit_fails)
                self.bot.edit_message_text.side_effect = None
                if edit_fails:  # and then repeated until it works
                    self.bot.edit_message_text.reset_mock()
                    _ = await self.service.run_due()
                    call = self.bot.edit_message_text.await_args
                self.assertEqual(call.kwargs["message_id"], 9000 + edit_fails)
                self.assertIsNone(call.kwargs["reply_markup"])
                row = self.repo.query_one("SELECT status, card_closed FROM lotteries ORDER BY id DESC LIMIT 1")
                self.assertEqual(row, {"status": "cancelled", "card_closed": 1})

    async def test_rejoin_while_others_are_checked_is_replaced_from_the_pool(self) -> None:
        for redraw in (False, True):
            with self.subTest(redraw=redraw):
                _ = self.repo.execute_write("DELETE FROM lottery_entries", ())
                users = range(10, 16) if redraw else range(20, 24)
                self._regular(*users)
                await self.service.create(CHAT, CREATOR, LotteryPlan(2, None, "VPS", len(users)))
                lottery = self.service.open_lottery(CHAT)
                assert lottery is not None
                for user_id in users:
                    _ = await self._join(lottery.id, user_id)
                if redraw:
                    _ = await self.service.run_due()
                    self.now += timedelta(hours=49)
                seen: list[int] = []

                async def standing(_chat_id: int, user_id: int, seen: list[int] = seen) -> bool:
                    if len(seen) == 1:  # the first one passed; now they leave and join again
                        self.repo.record_member_join(CHAT, seen[0], self.now)
                    seen.append(user_id)
                    return True

                self.gateway.is_member_in_good_standing.side_effect = standing
                _ = await self.service.run_due()
                self.gateway.is_member_in_good_standing.side_effect = None
                won = [user for user, status in self._statuses().items() if status == "won"]
                self.assertEqual(len(won), 2)
                self.assertNotIn(seen[0], won)
                self.assertEqual(self._card(lottery.id, "round"), 1 + redraw)

    async def test_groups_no_longer_served_are_paused_with_their_claim_time(self) -> None:
        other = -200
        lottery_id = await self._drawn(range(10, 13), 1)
        winner = next(user for user, status in self._statuses().items() if status == "won")
        _ = self.repo.execute_write(
            "UPDATE lottery_entries SET notice_status='pending', status='claimed', notice_next_at=%s, claimed_at=%s "
            "WHERE user_id<>%s AND user_id=(SELECT MAX(user_id) FROM lottery_entries WHERE user_id<>%s)",
            (self.now.isoformat(), self.now.isoformat(), winner, winner),
        )
        self.bot.send_message.reset_mock()

        def restarted(*groups: int) -> LotteryService:
            return LotteryService(
                self.bot, self.repo, self.gateway, clock=lambda: self.now, allowed_group_ids=frozenset(groups)
            )

        only_other = restarted(other)
        await only_other.create(other, CREATOR, PLAN)
        self.bot.send_message.reset_mock()
        _ = await only_other.run_due()
        self.now += timedelta(hours=100)
        _ = await restarted(other).run_due()  # a second restart must not restart the pause
        self.assertEqual({call.args[0] for call in self.bot.send_message.await_args_list}, {other})
        self.assertEqual(self._statuses()[winner], "won")
        both = restarted(CHAT, other)
        _ = await both.run_due()
        self.assertEqual(self._statuses()[winner], "won")
        self.now += timedelta(hours=47)
        text, claimed = await both.claim(lottery_id, CHAT, winner, self._card(lottery_id, "result_message_id"))
        self.assertTrue(claimed, text)

    async def test_full_target_lottery_from_real_history_stays_cheap(self) -> None:
        users = list(range(1000, 1120))
        self._regular(*users)
        for table in ("member_first_observations", "group_members"):  # nobody was observed early
            _ = self.repo.execute_write(f"DELETE FROM {table}", ())
        original, connections = self.repo._connect, 0

        def counted() -> object:
            nonlocal connections
            connections += 1
            return original()

        with patch.object(self.repo, "_connect", counted):
            with self.assertRaisesRegex(LotteryError, "最多 120 人"):
                await self.service.create(CHAT, CREATOR, LotteryPlan(1, None, "VPS", 121))
            lottery_id = await self._open(LotteryPlan(1, None, "VPS", 120))
        self.assertLess(connections, 40)  # not one query per member
        answers = await asyncio.gather(*(self._join(lottery_id, user) for user in users))
        self.assertEqual(sum("已满员" in text for text in answers), 1)
        self.assertEqual(self._card(lottery_id, "entry_count"), 120)
        _ = await self.service.run_due()
        self.assertIn("共 120 人参加", next(text for text in self._texts() if "开奖：" in text))
        self.assertEqual(len(self.service._entries(lottery_id)), 1)  # only winners are loaded

    # --- fourth review ------------------------------------------------------------------------

    async def test_repeated_commands_never_reach_the_next_lottery(self) -> None:
        self._regular(10)
        await self.service.create(CHAT, CREATOR, PLAN, command_id=1)
        first = self.service.open_lottery(CHAT)
        assert first is not None
        await self.service.cancel(CHAT, CREATOR, command_id=2)
        await self.service.create(CHAT, CREATOR, PLAN, command_id=3)
        second = self.service.open_lottery(CHAT)
        assert second is not None
        restarted = self._another_service()
        await asyncio.gather(
            restarted.cancel(CHAT, CREATOR, command_id=2), self.service.cancel(CHAT, CREATOR, command_id=2),
            restarted.create(CHAT, CREATOR, PLAN, command_id=1),
        )
        self.assertEqual((self._status(first.id), self._status(second.id)), ("cancelled", "open"))
        await self.service.cancel(CHAT, CREATOR, command_id=4)
        await restarted.create(CHAT, CREATOR, PLAN, command_id=1)  # nothing is open, still not repeated
        self.assertIsNone(self.service.open_lottery(CHAT))

    async def test_refused_commands_stay_refused(self) -> None:
        with self.assertRaises(LotteryError):
            await self.service.cancel(CHAT, CREATOR, command_id=1)
        await self.service.create(CHAT, CREATOR, PLAN, command_id=2)
        with self.assertRaises(LotteryError):
            await self.service.create(CHAT, CREATOR, PLAN, command_id=3)
        with self.assertRaises(LotteryError):
            await self.service.cancel(CHAT, CREATOR, command_id=1)
        self.assertIsNotNone(self.service.open_lottery(CHAT))
        await self.service.cancel(CHAT, CREATOR, command_id=4)
        with self.assertRaises(LotteryError):
            await self.service.create(CHAT, CREATOR, PLAN, command_id=3)
        self.assertIsNone(self.service.open_lottery(CHAT))

    async def test_create_whose_card_failed_may_be_retried_by_the_same_command(self) -> None:
        self.bot.send_message.side_effect = RuntimeError("telegram down")
        with self.assertRaises(RuntimeError):
            await self.service.create(CHAT, CREATOR, PLAN, command_id=1)
        self.assertIsNone(self.service.open_lottery(CHAT))
        self.bot.send_message.side_effect = self._sent
        await self.service.create(CHAT, CREATOR, PLAN, command_id=1)
        self.assertIsNotNone(self.service.open_lottery(CHAT))

    async def test_repeated_repost_does_not_extend_claims_again(self) -> None:
        lottery_id = await self._drawn(range(10, 12), 1)
        await self.service.repost(CHAT, command_id=1)
        _ = await self.service.run_due()
        message_id = self._card(lottery_id, "result_message_id")
        self.now += timedelta(hours=20)
        await self._another_service().repost(CHAT, command_id=1)
        _ = await self.service.run_due()
        self.assertEqual(self._card(lottery_id, "result_message_id"), message_id)
        self.now += timedelta(hours=29)
        _ = await self.service.run_due()
        self.assertIn("expired", self._statuses().values())

    async def test_member_who_rejoined_cannot_take_the_last_place(self) -> None:
        self._regular(CREATOR, 11, 12)
        lottery_id = await self._open(LotteryPlan(2, None, "VPS", 2))
        _ = await self._join(lottery_id, CREATOR)
        original = self.service._enter

        def rejoined(*args: object) -> object:
            self.repo.record_member_join(CHAT, 11, self.now)  # after every check, before the entry
            return original(*args)

        with patch.object(self.service, "_enter", rejoined):
            self.assertIn("入群满", await self._join(lottery_id, 11))
        self.assertEqual((self._status(lottery_id), self._card(lottery_id, "entry_count")), ("open", 1))
        self.assertIn("已满员", await self._join(lottery_id, 12))
        _ = await self.service.run_due()
        self.assertEqual(self._statuses(), {CREATOR: "won", 12: "won"})

    async def test_entry_through_a_replaced_card_does_not_count(self) -> None:
        self._regular(10)
        lottery_id = await self._open()
        original = self.service._enter

        def replaced(*args: object) -> object:
            _ = self.repo.execute_write("UPDATE lotteries SET message_id=999 WHERE id=%s", (lottery_id,))
            return original(*args)

        with patch.object(self.service, "_enter", replaced):
            self.assertIn("不是本期", await self._join(lottery_id, 10))
        self.assertEqual(self._statuses(), {})

    async def test_lost_card_is_owed_until_it_is_posted(self) -> None:
        for ending in ("posted", "cancelled"):
            with self.subTest(ending=ending):
                _ = self.repo.execute_write("DELETE FROM lottery_entries", ())
                self._regular(10, 11, 12)
                lottery_id = await self._open(LotteryPlan(1, None, "VPS", 3))
                old = self._card(lottery_id)
                self.bot.edit_message_text.side_effect = self._gone()
                self.bot.send_message.side_effect = TimeoutError
                _ = await self._join(lottery_id, 10)
                for _ in range(100):
                    if self._card(lottery_id, "card_attempts") == 1:
                        break
                    await asyncio.sleep(0.02)
                await asyncio.sleep(0.05)
                self.bot.edit_message_text.side_effect = None
                self.bot.send_message.reset_mock()
                self.bot.send_message.side_effect = self._sent
                restarted = self._another_service()
                _ = await restarted.run_due()
                self.bot.send_message.assert_not_awaited()  # not before the retry time
                if ending == "cancelled":
                    await restarted.cancel(CHAT, CREATOR)
                self.now += timedelta(minutes=5)
                _ = await asyncio.gather(restarted.run_due(), self._another_service().run_due())
                if ending == "cancelled":
                    self.bot.send_message.assert_not_awaited()
                    continue
                self.bot.send_message.assert_awaited_once()
                self.assertNotEqual(self._card(lottery_id), old)
                self.now += timedelta(hours=5)
                _ = await restarted.run_due()
                self.bot.send_message.assert_awaited_once()
                self.assertIn("参加成功", await self._join(lottery_id, 11))
                await self.service.cancel(CHAT, CREATOR)

    async def test_entries_of_a_paused_group_keep_their_remaining_time(self) -> None:
        self._regular(10, 11)
        lottery_id = await self._open()  # two hours
        _ = await self._join(lottery_id, 10)
        self.now += timedelta(hours=1)

        def restarted(*groups: int) -> LotteryService:
            return LotteryService(
                self.bot, self.repo, self.gateway, clock=lambda: self.now, refresh_seconds=0.05,
                allowed_group_ids=frozenset(groups),
            )

        paused = restarted(-200)
        _ = await paused.run_due()
        self.now += timedelta(hours=30)
        _ = await paused.run_due()
        self.assertEqual(self._status(lottery_id), "open")
        self.bot.edit_message_text.reset_mock()
        resumed = restarted(CHAT)
        _ = await resumed.run_due()
        self.assertEqual(self._status(lottery_id), "open")
        await asyncio.sleep(0.3)
        self.bot.edit_message_text.assert_awaited()  # the card shows the new time
        self.assertIn("参加成功", await self._join_on(resumed, lottery_id, 11))
        self.now += timedelta(minutes=61)
        _ = await resumed.run_due()
        self.assertEqual(self._status(lottery_id), "drawn")

    async def test_claim_notice_uses_the_name_at_claim_time(self) -> None:
        lottery_id = await self._drawn(range(10, 11), 1)
        _ = self.repo.execute_write("UPDATE lottery_entries SET username='sold_name'", ())
        _ = await self.service.claim(
            lottery_id, CHAT, 10, self._card(lottery_id, "result_message_id"), ("新名字", None)
        )
        _ = await self.service.run_due()
        notice = next(text for text in self._texts() if "已确认领奖" in text)
        self.assertNotIn("sold_name", notice)
        self.assertIn("新名字", notice)
        self.assertIn("核对对方的用户 ID", notice)

    # --- fifth review -------------------------------------------------------------------------

    async def test_two_deliveries_of_one_create_command_open_one_lottery(self) -> None:
        self._regular(CREATOR)
        for target in (1, 2):  # the slower delivery is accepted, or refused by the head count
            with self.subTest(target=target):
                command = 100 + target
                slower = self._another_service()
                entered, resume = threading.Event(), threading.Event()
                count = slower._count_active_days

                def pause(*args: Any) -> Any:
                    entered.set()
                    self.assertTrue(resume.wait(10))
                    return count(*args) if target == 1 else {}

                with patch.object(slower, "_count_active_days", pause):
                    task = asyncio.create_task(
                        slower.create(CHAT, CREATOR, LotteryPlan(1, None, "VPS", 1), command_id=command)
                    )
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, 5))
                        await self.service.create(
                            CHAT, CREATOR, LotteryPlan(1, None, "VPS", 1), command_id=command
                        )
                        lottery = self.service.open_lottery(CHAT)
                        assert lottery is not None
                        _ = await self._join(lottery.id, CREATOR)
                    finally:
                        resume.set()
                        await task
                _ = await self.service.run_due()
                self.assertIsNone(self.service.open_lottery(CHAT))
                self.assertEqual(len(self.repo.query_all("SELECT id FROM lotteries")), target)

    async def test_create_is_not_repeated_after_cancel_during_a_failed_send(self) -> None:
        async def cancel_then_time_out(*_: object, **__: object) -> None:
            await self._another_service().cancel(CHAT, CREATOR, command_id=102)
            raise TimeoutError

        self.bot.send_message.side_effect = cancel_then_time_out
        with self.assertRaises(TimeoutError):
            await self.service.create(CHAT, CREATOR, PLAN, command_id=101)
        self.bot.send_message.side_effect = self._sent
        await self._another_service().create(CHAT, CREATOR, PLAN, command_id=101)
        self.assertIsNone(self.service.open_lottery(CHAT))

    async def test_failed_send_keeps_a_lottery_whose_card_was_posted_meanwhile(self) -> None:
        async def posted_by_the_worker(*_: object, **__: object) -> None:
            self.bot.send_message.side_effect = self._sent
            self.now += timedelta(minutes=5)  # by now the first attempt counts as lost
            _ = await self._another_service().run_due()
            raise TimeoutError

        self.bot.send_message.side_effect = posted_by_the_worker
        with self.assertRaises(TimeoutError):
            await self.service.create(CHAT, CREATOR, PLAN, command_id=101)
        lottery = self.service.open_lottery(CHAT)
        assert lottery is not None
        await self.service.create(CHAT, CREATOR, PLAN, command_id=101)
        self.assertEqual(self.service.open_lottery(CHAT), lottery)

    async def test_timed_lottery_cannot_be_cancelled_after_its_deadline(self) -> None:
        self._regular(10)
        lottery_id = await self._open()
        _ = await self._join(lottery_id, 10)
        self.now += timedelta(hours=2, milliseconds=-5)
        original = self.service._cancel_open

        def delayed(*args: Any) -> Any:
            self.now += timedelta(milliseconds=10)
            return original(*args)

        with patch.object(self.service, "_cancel_open", delayed), self.assertRaisesRegex(LotteryError, "到点"):
            await self.service.cancel(CHAT, CREATOR, command_id=102)
        _ = await self.service.run_due()
        self.assertEqual(self._status(lottery_id), "drawn")
        self.assertEqual(self._statuses(), {10: "won"})

    async def test_missing_initial_card_recovery_is_leased_across_instances(self) -> None:
        lottery_id = self.service._insert(CHAT, CREATOR, PLAN, self.now, command_id=201)
        assert lottery_id is not None
        self.now += timedelta(minutes=3)
        self.bot.send_message.reset_mock()
        _ = await asyncio.gather(self._another_service().run_due(), self._another_service().run_due())
        self.bot.send_message.assert_awaited_once()
        self.assertIsNotNone(self._card(lottery_id, "message_id"))

    async def test_prize_description_is_shown_on_card_only_and_preserved(self) -> None:
        self._regular(10)
        description = "配置：<b>2C2G</b> & 1T 流量\n说明：私聊提供邮箱发放"
        plan = LotteryPlan(1, timedelta(hours=2), "DMIT Pro", description=description)
        lottery_id = await self._open(plan)

        initial_card = str(self.bot.send_message.await_args.args[1])
        self.assertIn("🎁 <b>抽奖：DMIT Pro</b>\n\n配置：&lt;b&gt;2C2G&lt;/b&gt; &amp; 1T 流量\n说明：私聊提供邮箱发放\n\n中奖名额：", initial_card)

        _ = await self._join(lottery_id, 10)
        await asyncio.sleep(0.1)
        refreshed_card = str(self.bot.edit_message_text.await_args.args[0])
        self.assertIn("配置：&lt;b&gt;2C2G&lt;/b&gt; &amp; 1T 流量\n说明：私聊提供邮箱发放", refreshed_card)

        await self.service.repost(CHAT)
        reposted_card = str(self.bot.send_message.await_args.args[1])
        self.assertIn("配置：&lt;b&gt;2C2G&lt;/b&gt; &amp; 1T 流量\n说明：私聊提供邮箱发放", reposted_card)

        self.now += timedelta(hours=3)
        self.bot.send_message.reset_mock()
        self.bot.edit_message_text.reset_mock()
        _ = await self.service.run_due()
        result_text = str(self.bot.send_message.await_args.args[1])
        self.assertIn("🎉 <b>开奖：DMIT Pro</b>", result_text)
        self.assertNotIn("2C2G", result_text)
        closed_card = str(self.bot.edit_message_text.await_args.args[0])
        self.assertIn("配置：&lt;b&gt;2C2G&lt;/b&gt; &amp; 1T 流量", closed_card)

        self.bot.send_message.reset_mock()
        self.assertIn("领奖成功", await self._claim(lottery_id, 10))
        _ = await self.service.run_due()
        notice_text = str(self.bot.send_message.await_args.args[1])
        self.assertIn("奖品：DMIT Pro", notice_text)
        self.assertNotIn("2C2G", notice_text)

    async def test_max_length_prize_and_description_stay_within_telegram_limit(self) -> None:
        plan = LotteryPlan(50, timedelta(hours=2), "奖" * 100, description="说" * 1000)
        _ = await self._open(plan)
        open_card = str(self.bot.send_message.await_args.args[1])
        self.assertLessEqual(telegram_html_visible_length(open_card), 4096)
        await self.service.cancel(CHAT, CREATOR)
        closed_card = str(self.bot.edit_message_text.await_args.args[0])
        self.assertLessEqual(telegram_html_visible_length(closed_card), 4096)


@requires_postgres
class PostgresLotteryTests(LotteryTests):
    """Runs every case above on PostgreSQL, each in its own temporary schema."""

    def make_repository(self) -> AuditRepository:
        return isolated_repository(self)

    async def test_upgrade_from_the_deadline_only_schema(self) -> None:
        for sql in (
            "DROP TABLE lotteries", "DROP TABLE lottery_entries",
            """CREATE TABLE lotteries (
                id BIGINT GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY, chat_id BIGINT NOT NULL,
                message_id BIGINT, result_message_id BIGINT, prize TEXT NOT NULL, winner_count INTEGER NOT NULL,
                created_by BIGINT NOT NULL, status TEXT NOT NULL, announced INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMPTZ NOT NULL, ends_at TIMESTAMPTZ NOT NULL)""",
            """CREATE TABLE lottery_entries (
                lottery_id BIGINT NOT NULL, user_id BIGINT NOT NULL, display_name TEXT NOT NULL DEFAULT '',
                username TEXT, status TEXT NOT NULL, entered_at TIMESTAMPTZ NOT NULL, won_at TIMESTAMPTZ,
                claim_expires_at TIMESTAMPTZ, claimed_at TIMESTAMPTZ, PRIMARY KEY(lottery_id, user_id))""",
        ):
            _ = self.repo.execute_write(sql)
        await _check_upgrade(self)


async def _check_upgrade(case: LotteryTests) -> None:
    """Old rows survive two upgrades, the old lottery still runs, and new modes work."""
    deadline = START + timedelta(hours=2)
    for lottery in (
        (1, CHAT, 100, 101, "旧奖", 1, CREATOR, "drawn", 1, (START - timedelta(days=3)).isoformat(), START.isoformat()),
        (2, CHAT, 102, None, "进行中", 1, CREATOR, "open", 0, START.isoformat(), deadline.isoformat()),
    ):
        _ = case.repo.execute_write(
            """INSERT INTO lotteries(id, chat_id, message_id, result_message_id, prize, winner_count, created_by,
               status, announced, created_at, ends_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", lottery,
        )
    for entry in (
        (1, 50, "claimed", START.isoformat(), None), (1, 51, "won", None, (START + timedelta(hours=40)).isoformat()),
        (2, 52, "entered", None, None),
    ):
        _ = case.repo.execute_write(
            """INSERT INTO lottery_entries(lottery_id, user_id, status, claimed_at, claim_expires_at, entered_at)
               VALUES (%s,%s,%s,%s,%s,'2026-12-20T00:00:00+00:00')""", entry,
        )
    case._regular(60)
    case.repo.initialize()
    case.repo.initialize()
    case.assertEqual(case._statuses(), {50: "claimed", 51: "won", 52: "entered"})
    lottery = case.service._get(2)
    assert lottery is not None
    case.assertEqual((lottery.ends_at, lottery.target_entries, lottery.description), (deadline, None, ""))
    case.assertEqual([case._card(item, "entry_count") for item in (1, 2)], [2, 1])
    case.assertTrue((await case.service.claim(1, CHAT, 51, 101))[1])
    case.assertIn("参加成功", await case.service.join(2, CHAT, 60, "x", None, 102))
    _ = await case.service.run_due()
    case.assertEqual(case._status(2), "open")
    case.now = deadline
    _ = await case.service.run_due()
    case.assertEqual(case._status(2), "drawn")
    if case.repo.is_postgres:  # rows above used explicit ids, which do not advance an identity
        _ = case.repo.query_one("SELECT setval(pg_get_serial_sequence('lotteries', 'id'), 2) AS value")
    case._regular(61, 62)
    case.assertGreater(await case._open(FULL_AT_3), 2)


class SqliteLotteryUpgradeTests(LotteryTests):
    async def test_upgrade_from_the_deadline_only_schema(self) -> None:
        connection = sqlite3.connect(self.repo.database_path)
        connection.executescript("""
            DROP TABLE lotteries; DROP TABLE lottery_entries;
            CREATE TABLE lotteries (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, message_id INTEGER,
                result_message_id INTEGER, prize TEXT NOT NULL, winner_count INTEGER NOT NULL,
                created_by INTEGER NOT NULL, status TEXT NOT NULL, announced INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, ends_at TEXT NOT NULL);
            CREATE TABLE lottery_entries (
                lottery_id INTEGER NOT NULL, user_id INTEGER NOT NULL, display_name TEXT NOT NULL DEFAULT '',
                username TEXT, status TEXT NOT NULL, entered_at TEXT NOT NULL, won_at TEXT,
                claim_expires_at TEXT, claimed_at TEXT, PRIMARY KEY(lottery_id, user_id));
        """)
        connection.close()
        await _check_upgrade(self)

    async def test_upgrade_from_post_target_schema_without_prize_description(self) -> None:
        connection = sqlite3.connect(self.repo.database_path)
        connection.executescript("""
            DROP TABLE lotteries;
            CREATE TABLE lotteries (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, message_id INTEGER,
                result_message_id INTEGER, prize TEXT NOT NULL, winner_count INTEGER NOT NULL,
                created_by INTEGER NOT NULL, status TEXT NOT NULL, announced INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL, ends_at TEXT, target_entries INTEGER,
                round INTEGER NOT NULL DEFAULT 0, activity_frozen INTEGER NOT NULL DEFAULT 0,
                card_closed INTEGER NOT NULL DEFAULT 0, announce_token TEXT, announce_lease_until TEXT);
            INSERT INTO lotteries(id, chat_id, message_id, prize, winner_count, created_by, status, created_at, ends_at)
                VALUES (1, -100, 100, '旧奖品', 1, 1, 'open', '2026-12-24T12:00:00+00:00', '2026-12-24T14:00:00+00:00');
        """)
        connection.close()
        self.repo.initialize()
        self.repo.initialize()
        lottery = self.service._get(1)
        assert lottery is not None
        self.assertEqual(lottery.prize, "旧奖品")
        self.assertEqual(lottery.description, "")


# The upgrade classes only add one case; do not repeat the inherited SQLite ones.
for _name in [name for name in dir(LotteryTests) if name.startswith("test_")]:
    setattr(SqliteLotteryUpgradeTests, _name, None)


class LotteryRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = AuditRepository(Path(directory.name) / "routing.sqlite3")
        self.repo.initialize()
        self.session = AsyncMock(spec=BaseSession)
        self.session.return_value = Message(
            message_id=100, date=datetime.now(timezone.utc), chat={"id": CHAT, "type": "supergroup"}, text="x",
        )
        self.bot = Bot("123456:offline-test-token", session=self.session)
        self.bot._me = User(id=self.bot.id, is_bot=True, first_name="Test", username="TestBot")
        gateway = AiogramGateway(self.bot, self.repo)

        async def only_creator(_chat_id: int, user_id: int) -> bool:
            return user_id == CREATOR

        gateway.is_group_administrator = AsyncMock(side_effect=only_creator)
        self.gateway = gateway
        service = ModerationService(self.repo, gateway, RuleBasedModerationClient())
        service.moderate = AsyncMock(return_value=ModerationOutcome(
            Action.ALLOW, None, detect_suspicion(normalize_message("你好")), 1,
        ))
        self.lottery = LotteryService(self.bot, self.repo, gateway)
        self.dispatcher = build_dispatcher(
            self.bot, service, OnboardingService(self.repo, gateway), frozenset({CHAT}), frozenset(),
            bot_user_id=self.bot.id, bot_username="TestBot", lottery=self.lottery,
        )

    async def asyncTearDown(self) -> None:
        self.lottery.close()
        for task in list(self.gateway._background_tasks):
            _ = task.cancel()

    async def _message(self, text: str, user_id: int, message_id: int = 7) -> list[str]:
        self.session.reset_mock()
        await self.dispatcher.feed_update(self.bot, Update.model_validate({"update_id": 1, "message": {
            "message_id": message_id, "date": int(datetime.now(timezone.utc).timestamp()),
            "chat": {"id": CHAT, "type": "supergroup"},
            "from": {"id": user_id, "is_bot": False, "first_name": "M"}, "text": text,
        }}))
        return [type(call.args[1]).__name__ for call in self.session.await_args_list]

    async def test_redelivered_cancel_spares_the_next_lottery(self) -> None:
        _ = await self._message("/lottery 1 2h A", CREATOR, 21)
        with patch.object(self.gateway, "delete_message", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                _ = await self._message("/lottery cancel", CREATOR, 22)
        _ = await self._message("/lottery 1 2h B", CREATOR, 23)
        _ = await self._message("/lottery cancel", CREATOR, 22)
        lottery = self.lottery.open_lottery(CHAT)
        assert lottery is not None
        self.assertEqual(lottery.prize, "B")

    async def test_multiline_command_routes_prize_description(self) -> None:
        actions = await self._message(
            "/lottery 1 2h DMIT Pro 月付一台\n配置：2C2G / 1T 流量\n说明：不可折现", CREATOR, 31
        )
        self.assertEqual(actions, ["SendMessage", "DeleteMessage"])
        lottery = self.lottery.open_lottery(CHAT)
        assert lottery is not None
        self.assertEqual(lottery.prize, "DMIT Pro 月付一台")
        self.assertEqual(lottery.description, "配置：2C2G / 1T 流量\n说明：不可折现")
        sent = self.session.await_args_list[0].args[1]
        self.assertIsInstance(sent, SendMessage)
        self.assertIn("配置：2C2G / 1T 流量\n说明：不可折现", sent.text)

    async def test_command_chatter_and_button(self) -> None:
        self.assertEqual(await self._message("抽奖", 42), [])
        self.assertEqual(await self._message("/lottery 1 2h 奖品", 42), ["DeleteMessage"])
        self.assertIsNone(self.lottery.open_lottery(CHAT))
        self.assertEqual(await self._message("/lottery", CREATOR), ["SendMessage"])
        self.assertEqual(await self._message("/lottery 1 2h 奖品", CREATOR), ["SendMessage", "DeleteMessage"])
        lottery = self.lottery.open_lottery(CHAT)
        assert lottery is not None
        self.assertEqual(await self._message("参加", 42), ["DeleteMessage"])
        self.assertEqual(await self._message("这个抽奖怎么参加？", 42), [])

        self.session.reset_mock()
        for index, (data, expected) in enumerate((
            (f"lottery_join:{lottery.id}", "入群满"), (f"lottery_claim:{lottery.id}", "只有中奖者"),
            ("lottery_join:abc", "无效"), ("lottery_join:" + "9" * 40, "无效"),
        )):
            await self.dispatcher.feed_update(self.bot, Update.model_validate({"update_id": 10 + index, "callback_query": {
                "id": "c", "chat_instance": "i", "data": data,
                "from": {"id": 42, "is_bot": False, "first_name": "M"},
                "message": {"message_id": 100, "date": int(datetime.now(timezone.utc).timestamp()),
                            "chat": {"id": CHAT, "type": "supergroup"}, "text": "card"},
            }}))
            answer = self.session.await_args.args[1]
            self.assertEqual(type(answer).__name__, "AnswerCallbackQuery")
            self.assertIn(expected, answer.text)
            self.assertTrue(answer.show_alert)
            self.assertLessEqual(len(answer.text), 200)
