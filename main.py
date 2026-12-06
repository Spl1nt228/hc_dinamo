import argparse
import asyncio
import logging
import os
from calendar import monthrange
from pathlib import Path

import httpx
from telegram.error import InvalidToken, TelegramError

from bot import ALLOWED_UPDATES, DinamoBot
from poster import PosterMaker
from schedule import now_minsk, refresh_calendar, season_months
from storage import Store

ROOT = Path(__file__).resolve().parent
LOG = logging.getLogger(__name__)


def bot_token() -> str:
    value = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if value:
        return value
    config = ROOT / ".env"
    if config.is_file():
        for line in config.read_text(encoding="utf-8-sig").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "TELEGRAM_BOT_TOKEN":
                return value.strip().strip('"\'')
    return ""


async def check_calendar(store: Store, preview: Path | None) -> None:
    now = now_minsk()
    async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
        updated, requested = await refresh_calendar(client, store, now.date())
        if preview:
            upcoming = store.upcoming(now)
            if not upcoming:
                raise SystemExit("Ближайших матчей для афиши пока нет.")
            match = upcoming[0]
            preview.write_bytes(await PosterMaker(client).make(match))
            print(f"Афиша матча {match.day:%d.%m.%Y} сохранена — {preview.resolve()}")
            return

    first, *_, last = season_months(now.date())
    end = last.replace(day=monthrange(last.year, last.month)[1])
    matches = store.season(first, end)
    print(f"Сезон {first.year}/{end.year}. Матчей в календаре — {len(matches)}.")
    print(f"Обновлено месяцев — {updated}/{requested}.\n")
    for match in matches:
        clock = f"{match.clock} ({match.clock_label})" if match.starts_at else match.status or match.clock
        print(f"{match.day:%d.%m.%Y} {clock} | {match.home_team} — {match.away_team}"
              f" | {match.venue_type} | {match.arena or 'Арена уточняется'}")
    if updated == 0:
        raise SystemExit("Сайт клуба недоступен. Выше показаны сохранённые данные, если они есть.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Напоминания о матчах «Динамо-Минск»")
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--schedule", action="store_true", help="вывести календарь сезона")
    options.add_argument("--preview", metavar="ФАЙЛ.jpg", type=Path, help="сохранить афишу ближайшего матча")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    checking = args.schedule or args.preview is not None
    token = "" if checking else bot_token()
    if not checking and not token:
        raise SystemExit("Добавьте токен от @BotFather в файл .env: TELEGRAM_BOT_TOKEN=ваш_токен")

    data = ROOT / "data"
    data.mkdir(exist_ok=True)
    store = Store(data / "dinamo.sqlite3")
    try:
        if checking:
            asyncio.run(check_calendar(store, args.preview))
        else:
            DinamoBot(store).build(token).run_polling(allowed_updates=ALLOWED_UPDATES, bootstrap_retries=3)
    except InvalidToken:
        raise SystemExit("Telegram не принял токен. Проверьте TELEGRAM_BOT_TOKEN в файле .env.") from None
    except TelegramError as error:
        LOG.error("Связь с Telegram прервана: %s", type(error).__name__)
        raise SystemExit(1) from None
    finally:
        store.close()


if __name__ == "__main__":
    main()
