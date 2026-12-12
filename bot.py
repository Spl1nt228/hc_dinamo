import logging
from dataclasses import replace
from datetime import timedelta
from html import escape
from math import ceil
from typing import TYPE_CHECKING, Awaitable, Callable

import httpx
from telegram import Bot, BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, InputFile, Message, ReplyKeyboardMarkup, Update
from telegram.error import BadRequest, Forbidden, RetryAfter, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from goals import POLL_SECONDS, LiveScores
from poster import PosterMaker
from schedule import Match, now_minsk, refresh_calendar
from storage import REMINDER_MINUTES, VENUE_MODES, Settings, StateUnavailable, Store

if TYPE_CHECKING:
    from hosted_state import HostedState

LOG = logging.getLogger(__name__)
MATCH_BUTTON = "🏒 Ближайший матч"
LIST_BUTTON = "📅 Расписание"
SETTINGS_BUTTON = "⚙️ Настройки"
MENU = ReplyKeyboardMarkup([[MATCH_BUTTON, LIST_BUTTON], [SETTINGS_BUTTON]], resize_keyboard=True)
PAGE_SIZE = 5
ALLOWED_UPDATES = ["message", "callback_query"]


def match_caption(match: Match, title: str) -> str:
    clock = f"{match.clock} · {match.clock_label}" if match.starts_at else match.status or match.clock
    return (
        f"<b>{escape(title)}</b>\n\n"
        f"{escape(match.home_team)} — {escape(match.away_team)}\n"
        f"📅 {match.day:%d.%m.%Y} · {clock}\n"
        f"📍 {escape(match.arena or 'Арена уточняется')}\n"
        f"{'🏠' if match.dinamo_home else '🚌'} {match.venue_type}"
    )


def match_links(match: Match) -> InlineKeyboardMarkup:
    links = [InlineKeyboardButton("Страница матча", url=match.url)]
    if match.ticket_url:
        links.append(InlineKeyboardButton("Билеты", url=match.ticket_url))
    return InlineKeyboardMarkup([links])


def settings_view(settings: Settings) -> tuple[str, InlineKeyboardMarkup]:
    def choice(label: str, data: str, selected: bool) -> InlineKeyboardButton:
        return InlineKeyboardButton(f"✓ {label}" if selected else label, callback_data=f"settings:{data}")

    minutes = [choice(f"{n} мин", f"minutes:{n}", n == settings.minutes) for n in REMINDER_MINUTES]
    venues = [choice(label, f"venue:{key}", key == settings.venue) for key, label in VENUE_MODES.items()]
    label = "Выключить напоминания" if settings.enabled else "Включить напоминания"
    goal_label = "🔕 Выключить уведомления о голах" if settings.goals else "🚨 Включить уведомления о голах"
    reminder = f"за {settings.minutes} мин." if settings.enabled else "выключено"
    text = (
        "⚙️ <b>Настройки уведомлений</b>\n\n"
        f"📅 Напоминание до матча — {reminder}\n"
        f"🚨 Голы обеих команд — {'включены' if settings.goals else 'выключены'}\n"
        "В сообщении будут автор, минута и счёт.\n\n"
        f"🏟 Для обоих уведомлений — {VENUE_MODES[settings.venue].lower()}"
    )
    return text, InlineKeyboardMarkup([
        minutes[:3], minutes[3:],
        [InlineKeyboardButton(label, callback_data=f"settings:enabled:{int(not settings.enabled)}")],
        [InlineKeyboardButton(goal_label, callback_data=f"settings:goals:{int(not settings.goals)}")],
        venues,
        [InlineKeyboardButton("Показать тестовую афишу", callback_data="preview")],
    ])


class DinamoBot:
    def __init__(self, store: Store, hosted_state: "HostedState | None" = None):
        self.store = store
        self.hosted_state = hosted_state
        self.client = httpx.AsyncClient(timeout=10, follow_redirects=True)
        self.posters = PosterMaker(self.client)
        self.scores = LiveScores(self.client)
        self.watching: dict[str, set[int]] = {}
        self.finished: set[str] = set()
        self.retry_after = None

    def build(self, token: str, *, webhook: bool = False) -> Application:
        builder = Application.builder().token(token).post_init(self.initialize).post_shutdown(self.shutdown)
        if webhook:
            builder.updater(None)
        app = builder.build()
        private = filters.ChatType.PRIVATE
        app.add_handler(CommandHandler("start", self.start, filters=private))
        app.add_handler(CommandHandler("next", self.next_match, filters=private))
        app.add_handler(CommandHandler("matches", self.schedule, filters=private))
        app.add_handler(CommandHandler("settings", self.show_settings, filters=private))
        app.add_handler(MessageHandler(private & filters.Text([MATCH_BUTTON]), self.next_match))
        app.add_handler(MessageHandler(private & filters.Text([LIST_BUTTON]), self.schedule))
        app.add_handler(MessageHandler(private & filters.Text([SETTINGS_BUTTON]), self.show_settings))
        app.add_handler(CallbackQueryHandler(self.on_button))
        app.add_error_handler(self.on_error)
        return app

    async def initialize(self, app: Application) -> None:
        await app.bot.set_my_commands([
            BotCommand("start", "Открыть меню"),
            BotCommand("next", "Ближайший матч с афишей"),
            BotCommand("matches", "Расписание матчей"),
            BotCommand("settings", "Напоминания и голы"),
        ])
        app.job_queue.run_repeating(self.refresh, interval=900, first=1)
        app.job_queue.run_repeating(self.send_reminders, interval=10, first=5, job_kwargs={"coalesce": True})
        app.job_queue.run_repeating(self.send_goals, interval=POLL_SECONDS, first=7,
                                    job_kwargs={"coalesce": True, "max_instances": 1})
        LOG.info("Бот запущен. Откройте @%s в Telegram и нажмите «Старт».", app.bot.username)

    async def shutdown(self, app: Application) -> None:
        await self.client.aclose()

    async def refresh(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        done, total = await refresh_calendar(self.client, self.store, now_minsk().date())
        LOG.info("Календарь обновлён: %s из %s месяцев", done, total)

    async def subscribe(self, chat_id: int) -> Settings:
        if self.hosted_state:
            return await self.hosted_state.subscribe(chat_id)
        self.store.subscribe(chat_id)
        return self.store.settings(chat_id)

    async def save_settings(self, chat_id: int, settings: Settings) -> None:
        if self.hosted_state:
            await self.hosted_state.save_settings(chat_id, settings)
        else:
            self.store.save_settings(chat_id, settings)
        if not settings.goals:
            for watchers in self.watching.values():
                watchers.discard(chat_id)

    async def start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        settings = await self.subscribe(chat_id)
        status = (
            f"Напоминания за {settings.minutes} мин. до начала. {VENUE_MODES[settings.venue]}."
            if settings.enabled else "Напоминания выключены. Их можно включить в настройках."
        )
        goals = "Уведомления о голах включены." if settings.goals else "Уведомления о голах можно включить в настройках."
        await update.effective_message.reply_text(f"🏒 Матчи «Динамо-Минск»\n\n{status}\n{goals}", reply_markup=MENU)

    def no_matches(self) -> str:
        if not self.store.updated_at(now_minsk().date()):
            return "Календарь ещё загружается. Попробуйте открыть расписание чуть позже."
        return "В календаре пока нет опубликованных ближайших матчей."

    async def next_match(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        matches = self.store.upcoming(now_minsk())
        if matches:
            await self.send_match(context.bot, update.effective_chat.id, matches[0], "Ближайший матч")
        else:
            await update.effective_message.reply_text(self.no_matches())

    def schedule_view(self, requested_page: int) -> tuple[str, InlineKeyboardMarkup | None]:
        now = now_minsk()
        matches = self.store.upcoming(now)
        if not matches:
            return self.no_matches(), None

        last_page = ceil(len(matches) / PAGE_SIZE) - 1
        page = min(requested_page, last_page)
        visible = matches[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
        lines = [f"📅 <b>Расписание</b> · {page + 1}/{last_page + 1}", "Время по Минску"]
        updated_at = self.store.updated_at(now.date())
        if not updated_at or now - updated_at > timedelta(minutes=45):
            lines.append("Данные из последнего сохранённого календаря.")
        for match in visible:
            icon = "🏠" if match.dinamo_home else "🚌"
            unconfirmed = " (по календарю клуба)" if match.starts_at and not match.kickoff_confirmed else ""
            lines.append(
                f"\n{icon} <b>{match.day:%d.%m} · {match.status or match.clock}</b>{unconfirmed}\n"
                f"{escape(match.home_team)} — {escape(match.away_team)}\n{escape(match.arena or 'Арена уточняется')}"
            )

        rows = [[InlineKeyboardButton(f"{m.day:%d.%m} · {m.opponent}", callback_data=f"match:{m.id}")] for m in visible]
        navigation = []
        if page > 0:
            navigation.append(InlineKeyboardButton("← Назад", callback_data=f"page:{page - 1}"))
        if page < last_page:
            navigation.append(InlineKeyboardButton("Дальше →", callback_data=f"page:{page + 1}"))
        if navigation:
            rows.append(navigation)
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    async def schedule(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        text, buttons = self.schedule_view(0)
        await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=buttons)

    async def show_settings(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        chat_id = update.effective_chat.id
        text, buttons = settings_view(await self.subscribe(chat_id))
        await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=buttons)

    async def on_button(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        query = update.callback_query
        await query.answer()
        if not isinstance(query.message, Message) or query.message.chat.type != "private" or not isinstance(query.data, str):
            return
        chat_id = update.effective_chat.id
        action, _, value = query.data.partition(":")
        if action == "page" and value.isascii() and value.isdigit():
            text, buttons = self.schedule_view(int(value))
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=buttons)
        elif action == "settings":
            key, _, setting = value.partition(":")
            current = self.store.settings(chat_id)
            updated = current
            if key == "minutes" and setting in {str(n) for n in REMINDER_MINUTES}:
                updated = replace(current, minutes=int(setting))
            elif key == "venue" and setting in VENUE_MODES:
                updated = replace(current, venue=setting)
            elif key == "enabled" and setting in {"0", "1"}:
                updated = replace(current, enabled=setting == "1")
            elif key == "goals" and setting in {"0", "1"}:
                updated = replace(current, goals=setting == "1")
            if updated != current:
                await self.save_settings(chat_id, updated)
            text, buttons = settings_view(updated)
            if query.message.reply_markup != buttons:
                await query.edit_message_text(text, parse_mode="HTML", reply_markup=buttons)
        elif action in {"match", "preview"}:
            matches = self.store.upcoming(now_minsk())
            match = next((m for m in matches if m.id == value or action == "preview"), None)
            if match:
                title = "Тестовая афиша" if action == "preview" else "Афиша матча"
                await self.send_match(context.bot, chat_id, match, title)
            else:
                await query.message.reply_text(self.no_matches() if not matches else "Матч уже начался или был снят с расписания.")

    async def send_match(self, bot: Bot, chat_id: int, match: Match, title: str, poster: bytes | None = None) -> None:
        if poster is None:
            poster = await self.render(match)
        fields = {"chat_id": chat_id, "parse_mode": "HTML", "reply_markup": match_links(match)}
        caption = match_caption(match, title)
        if poster:
            try:
                await bot.send_photo(photo=InputFile(poster, filename="match.jpg"), caption=caption, **fields)
                return
            except BadRequest:
                LOG.warning("Telegram отклонил фото матча %s. Отправляю текст.", match.id)
        await bot.send_message(text=caption, **fields)

    async def render(self, match: Match) -> bytes:
        try:
            return await self.posters.make(match)
        except (OSError, ValueError):
            LOG.exception("Ошибка создания афиши матча %s", match.id)
            return b""

    async def send_reminders(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        if self.retry_after and now_minsk() < self.retry_after:
            return
        posters: dict[Match, bytes] = {}
        for chat_id, match in self.store.due_reminders(now_minsk()):
            if match not in posters:
                posters[match] = await self.render(match)
            now = now_minsk()
            if (chat_id, match) not in self.store.due_reminders(now):
                continue

            async def deliver() -> None:
                remaining = ceil((match.starts_at - now_minsk()).total_seconds() / 60)
                await self.send_match(context.bot, chat_id, match, f"До матча {remaining} мин.", posters[match])

            await self.deliver_once(chat_id, match, deliver)
            if self.retry_after and now_minsk() < self.retry_after:
                return

    async def deliver_once(self, chat_id: int, match: Match, deliver: Callable[[], Awaitable[None]],
                           *, goal_key: str | None = None) -> bool:
        try:
            if self.hosted_state:
                await self.hosted_state.send_once(chat_id, match, deliver, goal_key=goal_key)
            else:
                await deliver()
                if goal_key is None:
                    self.store.mark_delivered(chat_id, match)
                else:
                    self.store.mark_goal(chat_id, match, goal_key)
            return True
        except RetryAfter as error:
            wait = error.retry_after
            self.retry_after = now_minsk() + (wait if isinstance(wait, timedelta) else timedelta(seconds=wait))
        except Forbidden:
            await self.save_settings(chat_id, replace(self.store.settings(chat_id), enabled=False, goals=False))
        except (TelegramError, StateUnavailable) as error:
            LOG.warning("Уведомление для матча %s не доставлено: %s", match.id, type(error).__name__)
        return False

    async def send_goals(self, context: ContextTypes.DEFAULT_TYPE) -> None:
        now = now_minsk()
        if self.retry_after and now < self.retry_after:
            return
        matches = self.store.live_matches(now)
        active = {m.id for m in matches}
        self.finished.intersection_update(active)
        self.watching = {mid: viewers for mid, viewers in self.watching.items() if mid in active}
        for match in matches:
            if match.id in self.finished:
                continue
            subscribers = self.store.goal_subscribers(match)
            watching = self.watching.setdefault(match.id, set())
            watching.intersection_update(subscribers)
            if not subscribers:
                continue
            if now <= match.starts_at:
                watching.update(subscribers)
            board = await self.scores.fetch(match, now)
            if board is None:
                continue
            messages = board.messages(match)
            complete = True
            for chat_id in subscribers:
                if not self.store.settings(chat_id).watches_goals(match):
                    continue
                # При подключении посреди игры пропускаем уже опубликованные шайбы.
                if chat_id not in watching:
                    for key in messages:
                        self.store.mark_goal(chat_id, match, key)
                    watching.add(chat_id)
                    continue
                for key, text in messages.items():
                    if self.store.goal_delivered(chat_id, match, key):
                        continue
                    if not self.store.settings(chat_id).watches_goals(match):
                        break

                    async def deliver() -> None:
                        await context.bot.send_message(chat_id=chat_id, text=text, parse_mode="HTML")

                    if not await self.deliver_once(chat_id, match, deliver, goal_key=key):
                        if self.retry_after and now_minsk() < self.retry_after:
                            return
                        complete = False
                        break
            if board.finished and complete:
                self.finished.add(match.id)

    async def on_error(self, update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
        error = context.error
        if isinstance(error, StateUnavailable):
            LOG.warning("%s", error)
            if isinstance(update, Update) and update.effective_message:
                try:
                    await update.effective_message.reply_text("Настройки временно недоступны. Попробуй чуть позже.")
                except TelegramError:
                    LOG.warning("Не удалось отправить сообщение о сбое хранилища")
        elif isinstance(error, TelegramError):
            LOG.warning("Telegram: %s", type(error).__name__)
        else:
            LOG.error("Ошибка обработки события", exc_info=error)
