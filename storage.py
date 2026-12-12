import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from schedule import MINSK, Match, month_key

REMINDER_MINUTES = (15, 30, 45, 60, 120)
VENUE_MODES = {"all": "Все матчи", "home": "Только дома", "away": "Только на выезде"}


class StateUnavailable(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    minutes: int = 30
    venue: str = "all"
    enabled: bool = True
    goals: bool = False

    def watches_goals(self, match: Match) -> bool:
        return self.goals and (self.venue == "all" or match.dinamo_home == (self.venue == "home"))


class Store:
    def __init__(self, path: Path | str):
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
            CREATE TABLE IF NOT EXISTS matches (
                id TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                starts_at INTEGER,
                arena TEXT NOT NULL,
                home_team TEXT NOT NULL,
                away_team TEXT NOT NULL,
                dinamo_home INTEGER NOT NULL,
                home_logo TEXT NOT NULL,
                away_logo TEXT NOT NULL,
                ticket_url TEXT NOT NULL,
                status TEXT NOT NULL,
                kickoff_confirmed INTEGER NOT NULL,
                sports_id TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS calendar_months (
                month TEXT PRIMARY KEY,
                updated_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                chat_id INTEGER PRIMARY KEY,
                minutes INTEGER NOT NULL,
                venue TEXT NOT NULL,
                enabled INTEGER NOT NULL,
                goals INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS delivered (
                chat_id INTEGER NOT NULL,
                match_id TEXT NOT NULL,
                starts_at INTEGER NOT NULL,
                PRIMARY KEY (chat_id, match_id, starts_at)
            );
            CREATE TABLE IF NOT EXISTS goal_deliveries (
                chat_id INTEGER NOT NULL,
                match_id TEXT NOT NULL,
                goal_key TEXT NOT NULL,
                PRIMARY KEY (chat_id, match_id, goal_key)
            );
        """)
        columns = {row["name"] for row in self.connection.execute("PRAGMA table_info(matches)")}
        if "kickoff_confirmed" not in columns:
            with self.connection as db:
                db.execute("ALTER TABLE matches ADD COLUMN kickoff_confirmed INTEGER NOT NULL DEFAULT 0")
                db.execute("UPDATE matches SET kickoff_confirmed = 1 WHERE dinamo_home = 1")
        if "sports_id" not in columns:
            self.connection.execute("ALTER TABLE matches ADD COLUMN sports_id TEXT NOT NULL DEFAULT ''")
        if "goals" not in {row["name"] for row in self.connection.execute("PRAGMA table_info(settings)")}:
            self.connection.execute("ALTER TABLE settings ADD COLUMN goals INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        self.connection.close()

    def replace_month(self, month: date, matches: list[Match], updated_at: datetime) -> None:
        key = month_key(month)
        with self.connection as db:
            db.execute("DELETE FROM matches WHERE substr(day, 1, 7) = ?", (key,))
            db.executemany("""
                INSERT OR REPLACE INTO matches (
                    id, day, starts_at, arena, home_team, away_team, dinamo_home,
                    home_logo, away_logo, ticket_url, status, kickoff_confirmed, sports_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, [
                (m.id, m.day.isoformat(), int(m.starts_at.timestamp()) if m.starts_at else None,
                 m.arena, m.home_team, m.away_team, m.dinamo_home, m.home_logo, m.away_logo, m.ticket_url,
                 m.status, m.kickoff_confirmed, m.sports_id)
                for m in matches
            ])
            db.execute("INSERT OR REPLACE INTO calendar_months VALUES (?, ?)", (key, int(updated_at.timestamp())))

    def updated_at(self, month: date) -> datetime | None:
        row = self.connection.execute(
            "SELECT updated_at FROM calendar_months WHERE month = ?", (month_key(month),)
        ).fetchone()
        return datetime.fromtimestamp(row[0], MINSK) if row else None

    def match(self, match_id: str) -> Match | None:
        row = self.connection.execute("SELECT * FROM matches WHERE id = ?", (match_id,)).fetchone()
        return match_from_row(row) if row else None

    def settings(self, chat_id: int) -> Settings:
        row = self.connection.execute(
            "SELECT minutes, venue, enabled, goals FROM settings WHERE chat_id = ?", (chat_id,)
        ).fetchone()
        return Settings(row[0], row[1], bool(row[2]), bool(row[3])) if row else Settings()

    def subscribe(self, chat_id: int) -> None:
        defaults = Settings()
        with self.connection as db:
            db.execute("INSERT OR IGNORE INTO settings VALUES (?, ?, ?, ?, ?)",
                       (chat_id, defaults.minutes, defaults.venue, defaults.enabled, defaults.goals))

    def save_settings(self, chat_id: int, settings: Settings) -> None:
        with self.connection as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?, ?, ?, ?)",
                       (chat_id, settings.minutes, settings.venue, settings.enabled, settings.goals))

    def live_matches(self, now: datetime) -> list[Match]:
        # Начинаем до вбрасывания. Запас в конце нужен для овертаймов плей-офф.
        rows = self.connection.execute("""
            SELECT * FROM matches WHERE status = '' AND starts_at BETWEEN ? AND ?
        """, ((now - timedelta(hours=6)).timestamp(), (now + timedelta(minutes=2)).timestamp()))
        return [match_from_row(row) for row in rows]

    def goal_subscribers(self, match: Match) -> set[int]:
        rows = self.connection.execute("""
            SELECT chat_id FROM settings WHERE goals = 1 AND (venue = 'all' OR venue = ?)
        """, ("home" if match.dinamo_home else "away",))
        return {row[0] for row in rows}

    def goal_delivered(self, chat_id: int, match: Match, key: str) -> bool:
        return self.connection.execute("""
            SELECT 1 FROM goal_deliveries WHERE chat_id = ? AND match_id = ? AND goal_key = ?
        """, (chat_id, match.id, key)).fetchone() is not None

    def mark_goal(self, chat_id: int, match: Match, key: str) -> None:
        with self.connection as db:
            db.execute("INSERT OR IGNORE INTO goal_deliveries VALUES (?, ?, ?)", (chat_id, match.id, key))

    def season(self, start: date, end: date) -> list[Match]:
        rows = self.connection.execute("""
            SELECT * FROM matches WHERE day >= ? AND day <= ? ORDER BY day, starts_at IS NULL, starts_at
        """, (start.isoformat(), end.isoformat()))
        return [match_from_row(row) for row in rows]

    def upcoming(self, now: datetime) -> list[Match]:
        rows = self.connection.execute("""
            SELECT * FROM matches
            WHERE starts_at > ? OR (starts_at IS NULL AND day >= ? AND status != 'Матч отменён')
            ORDER BY day, starts_at IS NULL, starts_at
        """, (int(now.timestamp()), now.date().isoformat()))
        return [match_from_row(row) for row in rows]

    def due_reminders(self, now: datetime) -> list[tuple[int, Match]]:
        stamp = now.timestamp()
        rows = self.connection.execute("""
            SELECT s.chat_id, m.* FROM matches m
            JOIN settings s ON s.enabled = 1 AND (s.venue = 'all' OR m.dinamo_home = (s.venue = 'home'))
            WHERE m.starts_at > ? AND m.starts_at <= ? + s.minutes * 60
            AND NOT EXISTS (
                SELECT 1 FROM delivered d
                WHERE d.chat_id = s.chat_id AND d.match_id = m.id AND d.starts_at = m.starts_at
            )
            ORDER BY m.starts_at, s.chat_id
        """, (stamp, stamp))
        return [(row["chat_id"], match_from_row(row)) for row in rows]

    def mark_delivered(self, chat_id: int, match: Match) -> None:
        with self.connection as db:
            db.execute("INSERT OR IGNORE INTO delivered VALUES (?, ?, ?)",
                       (chat_id, match.id, int(match.starts_at.timestamp())))


def match_from_row(row: sqlite3.Row) -> Match:
    return Match(
        id=row["id"], day=date.fromisoformat(row["day"]),
        starts_at=datetime.fromtimestamp(row["starts_at"], MINSK) if row["starts_at"] else None,
        arena=row["arena"], home_team=row["home_team"], away_team=row["away_team"],
        dinamo_home=bool(row["dinamo_home"]), home_logo=row["home_logo"], away_logo=row["away_logo"],
        ticket_url=row["ticket_url"], status=row["status"], kickoff_confirmed=bool(row["kickoff_confirmed"]),
        sports_id=row["sports_id"],
    )
