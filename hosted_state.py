from contextlib import asynccontextmanager
from typing import Awaitable, Callable

import psycopg

from schedule import Match, now_minsk
from storage import Settings, StateUnavailable, Store


class HostedState:
    """Store subscriptions and delivery receipts separately from the calendar cache."""

    def __init__(self, dsn: str, store: Store):
        self.dsn = dsn
        self.store = store

    @asynccontextmanager
    async def transaction(self):
        try:
            async with await psycopg.AsyncConnection.connect(self.dsn, connect_timeout=8) as connection:
                yield connection
        except psycopg.Error:
            raise StateUnavailable("Хранилище настроек временно недоступно.") from None

    async def load(self) -> None:
        async with self.transaction() as db:
            await db.execute("""
                CREATE TABLE IF NOT EXISTS dinamo_settings (
                    chat_id BIGINT PRIMARY KEY,
                    minutes INTEGER NOT NULL,
                    venue TEXT NOT NULL,
                    enabled BOOLEAN NOT NULL
                )
            """)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS dinamo_delivered (
                    chat_id BIGINT NOT NULL,
                    match_id TEXT NOT NULL,
                    starts_at BIGINT NOT NULL,
                    PRIMARY KEY (chat_id, match_id, starts_at)
                )
            """)
            cursor = await db.execute("SELECT chat_id, minutes, venue, enabled FROM dinamo_settings")
            rows = await cursor.fetchall()
        for chat_id, minutes, venue, enabled in rows:
            self.store.save_settings(chat_id, Settings(minutes, venue, enabled))

    async def subscribe(self, chat_id: int) -> Settings:
        defaults = Settings()
        async with self.transaction() as db:
            await db.execute("""
                INSERT INTO dinamo_settings VALUES (%s, %s, %s, %s)
                ON CONFLICT (chat_id) DO NOTHING
            """, (chat_id, defaults.minutes, defaults.venue, defaults.enabled))
            cursor = await db.execute("SELECT minutes, venue, enabled FROM dinamo_settings WHERE chat_id = %s", (chat_id,))
            settings = Settings(*(await cursor.fetchone()))
        self.store.save_settings(chat_id, settings)
        return settings

    async def save_settings(self, chat_id: int, settings: Settings) -> None:
        async with self.transaction() as db:
            await db.execute("""
                INSERT INTO dinamo_settings VALUES (%s, %s, %s, %s)
                ON CONFLICT (chat_id) DO UPDATE SET
                    minutes = EXCLUDED.minutes, venue = EXCLUDED.venue, enabled = EXCLUDED.enabled
            """, (chat_id, settings.minutes, settings.venue, settings.enabled))
        self.store.save_settings(chat_id, settings)

    async def send_once(self, chat_id: int, match: Match, send: Callable[[], Awaitable[None]]) -> None:
        async with self.transaction() as db:
            await db.execute("SET LOCAL lock_timeout = '5s'")
            cursor = await db.execute("""
                SELECT minutes, venue, enabled FROM dinamo_settings WHERE chat_id = %s FOR UPDATE
            """, (chat_id,))
            row = await cursor.fetchone()
            if not row:
                return
            self.store.save_settings(chat_id, Settings(*row))
            if (chat_id, match) not in self.store.due_reminders(now_minsk()):
                return

            cursor = await db.execute("""
                INSERT INTO dinamo_delivered VALUES (%s, %s, %s)
                ON CONFLICT (chat_id, match_id, starts_at) DO NOTHING
                RETURNING match_id
            """, (chat_id, match.id, int(match.starts_at.timestamp())))
            if await cursor.fetchone():
                await send()
        self.store.mark_delivered(chat_id, match)
