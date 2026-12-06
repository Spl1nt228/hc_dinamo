import hashlib
import hmac
import json
import logging
import os

from aiohttp import web
from telegram import Update
from telegram.error import InvalidToken
from telegram.ext import Application

from bot import ALLOWED_UPDATES, DinamoBot
from hosted_state import HostedState
from storage import StateUnavailable, Store

TELEGRAM_APPLICATION = web.AppKey("telegram", Application)


def create_app(token: str, public_url: str, webhook_key: str, dsn: str = "") -> web.Application:
    # Render generates a Base64 secret. The SHA-256 hex digest fits Telegram's allowed alphabet.
    secret = hashlib.sha256(webhook_key.encode()).hexdigest()

    async def run_bot(server: web.Application):
        store = Store(":memory:" if dsn else "dinamo.sqlite3")
        state = HostedState(dsn, store) if dsn else None
        bot = DinamoBot(store, state)
        application = bot.build(token, webhook=True)
        server[TELEGRAM_APPLICATION] = application
        try:
            if state:
                await state.load()
            async with application:
                await bot.initialize(application)
                await application.start()
                try:
                    await application.bot.set_webhook(
                        f"{public_url.rstrip('/')}/telegram", secret_token=secret,
                        allowed_updates=ALLOWED_UPDATES, drop_pending_updates=False,
                    )
                    yield
                finally:
                    await application.stop()
        finally:
            await bot.shutdown(application)
            store.close()

    async def health(request: web.Request) -> web.Response:
        running = request.app[TELEGRAM_APPLICATION].running
        return web.Response(text="ok\n" if running else "starting\n", status=200 if running else 503,
                            headers={"Cache-Control": "no-store"})

    async def receive_update(request: web.Request) -> web.Response:
        header = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(header.encode(), secret.encode()):
            raise web.HTTPForbidden()
        try:
            payload = await request.json()
        except (json.JSONDecodeError, UnicodeError):
            raise web.HTTPBadRequest() from None
        if not isinstance(payload, dict) or not isinstance(payload.get("update_id"), int):
            raise web.HTTPBadRequest()
        application = request.app[TELEGRAM_APPLICATION]
        await application.update_queue.put(Update.de_json(payload, application.bot))
        return web.Response()

    server = web.Application(client_max_size=1024 * 1024)
    server.cleanup_ctx.append(run_bot)
    server.router.add_get("/health", health)
    server.router.add_post("/telegram", receive_update)
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("apscheduler").setLevel(logging.WARNING)
    keys = ("TELEGRAM_BOT_TOKEN", "RENDER_EXTERNAL_URL", "TELEGRAM_WEBHOOK_KEY")
    values = {key: os.environ.get(key, "").strip() for key in keys}
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise SystemExit(f"Укажите переменные окружения: {', '.join(missing)}")

    app = create_app(*(values[key] for key in keys), dsn=os.environ.get("DATABASE_URL", "").strip())
    try:
        web.run_app(app, host="0.0.0.0", port=int(os.environ.get("PORT", "10000")), access_log=None)
    except InvalidToken:
        raise SystemExit("Telegram не принял TELEGRAM_BOT_TOKEN.") from None
    except StateUnavailable:
        raise SystemExit("Не удалось подключиться к PostgreSQL. Проверьте DATABASE_URL.") from None


if __name__ == "__main__":
    main()
