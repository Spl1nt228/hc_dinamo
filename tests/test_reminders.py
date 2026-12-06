import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image
from telegram.error import NetworkError

from bot import DinamoBot
from schedule import MINSK, Match, confirm_kickoff, parse_league_times, parse_month
from storage import Settings, Store

KICKOFF = datetime(2027, 1, 4, 17, tzinfo=MINSK)
AWAY = Match("1218961", KICKOFF.date(), KICKOFF, "ЛА «Трактор»", "Трактор", "Динамо-Минск", False)


class ClubCalendarTests(unittest.TestCase):
    def test_away_date_and_arena(self):
        html = """
            <div class="dates_nav matches_n"><span>Январь 2027</span></div>
            <div id="tab_cal"><table class="matches_tab"><tr><td>
              <div class="event">
                <span class="place">ЛА «Трактор»</span>
                <time class="time">4 января, 2027 17:00</time>
                <table class="vs"><tr>
                  <td class="club_name">Трактор</td>
                  <td><a class="score_a" href="/matches/1218961/">0:0</a></td>
                  <td class="club_name">Динамо-Минск</td>
                </tr></table>
              </div>
            </td></tr></table></div>
            <div id="tab_list"><table class="matches_list">
              <tr><td><span class="rival">Трактор</span></td></tr>
            </table></div>
        """
        self.assertEqual(parse_month(html, KICKOFF.date()), [replace(AWAY, kickoff_confirmed=False)])
        self.assertIsNone(parse_month(html.replace("17:00", "00:00"), KICKOFF.date())[0].starts_at)
        with self.assertRaises(ValueError):
            parse_month(html.replace('class="event"', 'class="changed"'), KICKOFF.date())

    def test_away_utc_time_takes_precedence_over_club_clock(self):
        html = """
            <article class="calendar-card">
                <a class="calendar-card__home" href="/hockey/club/traktor/">Трактор</a>
                <a class="calendar-card__away" href="/hockey/club/dynamo-minsk/">Динамо Минск</a>
                <time datetime="2027-01-04T11:00:00Z">14:00</time>
            </article>
        """
        club_card = replace(AWAY, kickoff_confirmed=False)
        confirmed = confirm_kickoff(club_card, parse_league_times(html), None)
        self.assertEqual(confirmed.starts_at, KICKOFF.replace(hour=14))
        self.assertTrue(confirmed.kickoff_confirmed)
        self.assertEqual(confirm_kickoff(club_card, {}, confirmed), confirmed)


class ReminderTests(unittest.IsolatedAsyncioTestCase):
    async def test_delivery_retries_and_survives_restarts_and_rescheduling(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.sqlite3"
            store = Store(path)
            before = KICKOFF - timedelta(minutes=30)
            store.replace_month(AWAY.day, [AWAY], before)
            store.subscribe(1)
            store.save_settings(2, Settings(venue="home"))
            bot = DinamoBot(store)
            telegram = AsyncMock()
            context = SimpleNamespace(bot=telegram)
            try:
                self.assertEqual(store.due_reminders(before - timedelta(seconds=1)), [])
                self.assertEqual(store.due_reminders(before), [(1, AWAY)])
                self.assertEqual(store.due_reminders(KICKOFF), [])

                telegram.send_photo.side_effect = [NetworkError("offline"), None]
                with patch("bot.now_minsk", return_value=before):
                    await bot.send_reminders(context)
                    self.assertEqual(store.due_reminders(before), [(1, AWAY)])
                    await bot.send_reminders(context)
                self.assertEqual(telegram.send_photo.await_count, 2)
                sent = telegram.send_photo.call_args.kwargs
                self.assertIn("До матча 30 мин.", sent["caption"])
                self.assertIn("Выездной матч", sent["caption"])
                with Image.open(BytesIO(sent["photo"].input_file_content)) as image:
                    self.assertEqual(image.format, "JPEG")
                    self.assertEqual(image.size, (1080, 760))
            finally:
                await bot.client.aclose()
                store.close()

            restarted = Store(path)
            try:
                self.assertEqual(restarted.due_reminders(before), [])
                self.assertEqual(restarted.settings(2).venue, "home")
                moved = replace(AWAY, starts_at=KICKOFF + timedelta(hours=1))
                restarted.replace_month(AWAY.day, [moved], before)
                self.assertEqual(restarted.due_reminders(before + timedelta(hours=1)), [(1, moved)])
            finally:
                restarted.close()
