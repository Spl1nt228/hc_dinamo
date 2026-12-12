import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from telegram import Chat, Message
from telegram.error import NetworkError, RetryAfter

from bot import DinamoBot, settings_view
from goals import Goal, LiveScores, Scoreboard, parse_club_goals, parse_sports_goals
from schedule import MINSK, Match, parse_league_times
from storage import Settings, Store

START = datetime(2026, 12, 6, 17, tzinfo=MINSK)
MATCH = Match("1218925", START.date(), START, "Минск-Арена", "Динамо-Минск", "ХК Сочи", True,
              sports_id="1947484")
FIRST = Goal(True, "Сергей Калинин", 23 * 60 + 22)
SECOND = Goal(False, "Игрок соперника", 30 * 60 + 15)
CLUB = """
<div class="match_wrap">
  <p>17:00, 06 декабря 2026</p>
  <table class="vs"><tr>
    <td class="club_name l"><span class="name">Динамо-Минск</span>
      <span class="player">23:22 Сергей Калинин (Кузнецов, Уэлле)</span>
      <span class="player">58:48 Сэм Энас (Лимож, Тирни), ГБ</span></td>
    <td class="score"><div class="num">2<span>:</span>1</div></td>
    <td class="club_name r"><span class="name">ХК Сочи</span>
      <span class="player">30:15 Игрок соперника</span></td>
  </tr></table>
</div>
"""
SPORTS = """
<script type="application/ld+json">{"startDate":"2026-12-06T17:10:00+03:00"}</script>
<div data-testid="match-summary">
  <a class="opponent-name__title">Динамо Минск</a><a class="opponent-name__title">Сочи</a>
  <div class="matchboard-score">1</div><div class="matchboard-score">1</div>
  <li class="goal-wrapper goal-wrapper--home">
    <span class="goal-time">23:22</span><span class="goal-scorer"><a>Калинин</a></span>
  </li>
  <li class="goal-wrapper goal-wrapper--away">
    <span class="goal-time">30:15</span><span class="goal-scorer">Соперник</span>
  </li>
  <span class="match-status">Завершен</span>
</div>
"""


class ScoreTests(unittest.TestCase):
    def test_club_order_assists_and_score(self):
        board = parse_club_goals(CLUB, MATCH)
        self.assertEqual(board.goals[:2], (FIRST, SECOND))
        texts = list(board.messages(MATCH).values())
        self.assertIn("24-я минута · 23:22", texts[0])
        self.assertIn("1:0", texts[0])
        self.assertIn("Гол! ХК Сочи", texts[1])
        self.assertIn("1:1", texts[1])
        self.assertIn("2:1", texts[2])
        self.assertNotIn("Лимож", texts[2])

    def test_sources_agree_even_with_rounded_minutes_and_short_names(self):
        club = parse_club_goals(CLUB.replace("30:15 Игрок соперника", "Игрок соперника (31')"), MATCH)
        other = parse_sports_goals(SPORTS, MATCH)
        self.assertTrue(other.finished)
        self.assertEqual(list(club.messages(MATCH))[:2], list(other.messages(MATCH)))
        twice = Scoreboard((FIRST, replace(FIRST, seconds=FIRST.seconds + 5)))
        self.assertEqual(len(twice.messages(MATCH)), 2)

    def test_ignore_stale_or_incomplete_pages(self):
        for html in (CLUB.replace("ХК Сочи", "ЦСКА"), CLUB.replace("06 декабря", "16 декабря"),
                     CLUB.replace("2<span>", "3<span>"), CLUB.replace("30:15", "30:70")):
            with self.assertRaises(ValueError):
                parse_club_goals(html, MATCH)
        with self.assertRaises(ValueError):
            parse_sports_goals(SPORTS.replace("2026-12-06", "2026-12-23"), MATCH)

    def test_extract_id_from_schedule(self):
        ids = {}
        parse_league_times("""
            <article class="calendar-card" data-match-sports-id="1947484">
            <a class="calendar-card__home" href="/hockey/club/dynamo-minsk/">Динамо Минск</a>
            <a class="calendar-card__away">Сочи</a>
            <time datetime="2026-12-06T14:10:00Z"></time></article>
        """, match_ids=ids)
        self.assertEqual(ids, {(START.date(), "сочи", True): "1947484"})

    def test_existing_database_is_upgraded(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "old.db"
            db = sqlite3.connect(path)
            db.executescript("""
                CREATE TABLE settings (chat_id INTEGER PRIMARY KEY, minutes INTEGER, venue TEXT, enabled INTEGER);
                INSERT INTO settings VALUES (123, 45, 'away', 0);
            """)
            db.close()
            store = Store(path)
            try:
                self.assertEqual(store.settings(123), Settings(45, "away", False, False))
                store.save_settings(123, Settings(goals=True))
                store.mark_goal(123, MATCH, "first")
            finally:
                store.close()
            store = Store(path)
            try:
                self.assertTrue(store.settings(123).goals)
                self.assertTrue(store.goal_delivered(123, MATCH, "first"))
            finally:
                store.close()


class GoalNotificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.close)
        self.store.replace_month(MATCH.day, [MATCH], START)
        self.bot = DinamoBot(self.store)
        self.addAsyncCleanup(self.bot.client.aclose)
        self.bot.scores.fetch = AsyncMock()
        self.tg = AsyncMock()
        self.context = SimpleNamespace(bot=self.tg)
        self.store.subscribe(1)

    async def poll(self, *goals, seconds=300, finished=False):
        self.bot.scores.fetch.return_value = Scoreboard(goals, finished)
        with patch("bot.now_minsk", return_value=START + timedelta(seconds=seconds)):
            await self.bot.send_goals(self.context)

    async def test_toggle_and_delivery_without_prematch_reminder(self):
        self.store.save_settings(1, Settings(enabled=False))
        await self.poll(seconds=0)
        self.bot.scores.fetch.assert_not_awaited()
        message = Message(1, START, Chat(1, "private"), reply_markup=settings_view(Settings(enabled=False))[1])
        query = AsyncMock(message=message, data="settings:goals:1")
        update = SimpleNamespace(callback_query=query, effective_chat=message.chat)
        await self.bot.on_button(update, self.context)
        self.assertEqual(self.store.settings(1), Settings(enabled=False, goals=True))
        query.edit_message_text.assert_awaited_once()
        self.store.save_settings(2, Settings(goals=True, venue="away"))
        await self.poll(seconds=-200)
        self.bot.scores.fetch.assert_not_awaited()
        await self.poll(seconds=-10)
        await self.poll(FIRST)
        await self.poll(replace(FIRST, scorer="Калинин"))
        self.tg.send_message.assert_awaited_once()
        self.assertEqual(self.tg.send_message.call_args.kwargs["chat_id"], 1)
        query.data = "settings:goals:0"
        await self.bot.on_button(update, self.context)
        await self.poll(FIRST, SECOND)
        self.assertFalse(self.store.settings(1).goals)
        self.tg.send_message.assert_awaited_once()

    async def test_join_midgame_skip_history_finish_and_stop(self):
        self.store.save_settings(1, Settings(goals=True))
        await self.poll(FIRST)
        self.tg.send_message.assert_not_awaited()
        await self.poll(FIRST, SECOND, finished=True)
        await self.poll(FIRST, SECOND, finished=True)
        self.assertEqual(self.bot.scores.fetch.await_count, 2)
        self.tg.send_message.assert_awaited_once()
        self.assertIn("1:1", self.tg.send_message.call_args.kwargs["text"])

    async def test_two_subscribers_use_one_fetch_and_retries_are_ordered(self):
        self.store.save_settings(1, Settings(goals=True))
        self.store.save_settings(2, Settings(goals=True))
        await self.poll()
        self.tg.send_message.side_effect = [NetworkError("offline"), None, None, None, None]
        await self.poll(FIRST, SECOND, finished=True)
        self.assertEqual(self.tg.send_message.await_count, 3)
        await self.poll(FIRST, SECOND, finished=True)
        self.assertEqual(self.tg.send_message.await_count, 5)
        self.assertEqual(self.bot.scores.fetch.await_count, 3)
        texts = [c.kwargs["text"] for c in self.tg.send_message.await_args_list[-2:]]
        self.assertIn("1:0", texts[0])
        self.assertIn("1:1", texts[1])

    async def test_rate_limit_does_not_lose_goal(self):
        self.store.save_settings(1, Settings(goals=True))
        await self.poll()
        self.tg.send_message.side_effect = [RetryAfter(30), None]
        await self.poll(FIRST)
        await self.poll(FIRST, seconds=315)
        self.tg.send_message.assert_awaited_once()
        await self.poll(FIRST, seconds=331)
        self.assertEqual(self.tg.send_message.await_count, 2)

    async def test_club_down_use_sports_and_back_off(self):
        urls = []

        def response(request):
            urls.append(request.url.host)
            if request.url.host == "hcdinamo.by":
                return httpx.Response(429)
            return httpx.Response(200, text=SPORTS)

        async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
            scores = LiveScores(client)
            for seconds in (0, 15):
                board = await scores.fetch(MATCH, START + timedelta(seconds=seconds))
                self.assertTrue(board.finished)
                self.assertEqual(len(board.goals), 2)
            self.assertEqual(urls.count("hcdinamo.by"), 1)
            self.assertEqual(urls.count("www.sports.ru"), 2)
