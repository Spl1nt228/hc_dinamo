import logging
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

CALENDAR_URL = "https://hcdinamo.by/matches/"
LEAGUE_CALENDAR_URL = "https://www.sports.ru/hockey/tournament/khl/calendar/"
SPORTS_CLUB_PATH = "/hockey/club/dynamo-minsk/"
MINSK = ZoneInfo("Europe/Minsk")
MONTHS = "январь февраль март апрель май июнь июль август сентябрь октябрь ноябрь декабрь".split()
MONTH_DATES = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
DATE_PATTERN = re.compile(r"(\d{1,2}) ([а-яё]+),? (\d{4})(?:\s+(\d{1,2}:\d{2}))?", re.I)
MATCH_LINK = re.compile(r"^/matches/(\d+)/?(?:[?#].*)?$")
LOG = logging.getLogger(__name__)
KickoffKey = tuple[date, str, bool]

# Подтверждено организатором. Более новое время в сводном календаре имеет приоритет.
# https://tickets.dynamo.ru/game/1408
PUBLISHED_TIME_CORRECTIONS = {("1218966", date(2027, 1, 8)): (time(15), time(17))}


@dataclass(frozen=True)
class Match:
    id: str
    day: date
    starts_at: datetime | None
    arena: str
    home_team: str
    away_team: str
    dinamo_home: bool
    home_logo: str = ""
    away_logo: str = ""
    ticket_url: str = ""
    status: str = ""
    kickoff_confirmed: bool = True
    sports_id: str = ""

    @property
    def url(self) -> str:
        return urljoin(CALENDAR_URL, f"{self.id}/")

    @property
    def opponent(self) -> str:
        return self.away_team if self.dinamo_home else self.home_team

    @property
    def venue_type(self) -> str:
        return "Домашний матч" if self.dinamo_home else "Выездной матч"

    @property
    def clock(self) -> str:
        return self.starts_at.strftime("%H:%M") if self.starts_at else "Время уточняется"

    @property
    def clock_label(self) -> str:
        return "по Минску" if self.kickoff_confirmed else "по календарю клуба"


def now_minsk() -> datetime:
    return datetime.now(MINSK)


def month_key(day: date) -> str:
    return day.strftime("%Y-%m")


def season_months(day: date) -> list[date]:
    start_year = day.year if day.month >= 8 else day.year - 1
    return [date(start_year, month, 1) for month in range(8, 13)] + [
        date(start_year + 1, month, 1) for month in range(1, 8)
    ]


def parse_month(html: str, month: date) -> list[Match]:
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.select_one(".dates_nav.matches_n span")
    calendar = soup.select_one("#tab_cal .matches_tab")
    list_view = soup.select_one("#tab_list .matches_list")
    expected_heading = f"{MONTHS[month.month - 1]} {month.year}"
    if (
        heading is None or heading.get_text(" ", strip=True).lower() != expected_heading
        or calendar is None or list_view is None
    ):
        raise ValueError(f"Сайт не вернул календарь за {month_key(month)}")

    matches = []
    for card in calendar.select(".event"):
        teams = card.select("table.vs .club_name")
        if not teams:  # Анонсы клуба тоже могут находиться в ячейках календаря.
            continue
        matches.append(parse_match(card, teams, month))

    list_count = len(list_view.select("td .rival"))
    if len(matches) != list_count or len({match.id for match in matches}) != len(matches):
        raise ValueError(f"Неполные данные за {month_key(month)}: {len(matches)} из {list_count}")
    return matches


def parse_match(card, teams, month: date) -> Match:
    if len(teams) != 2:
        raise ValueError("В карточке матча должно быть две команды")
    names = [team.get_text(" ", strip=True) for team in teams]
    logos = [team.select_one("img[src]") for team in teams]
    club_positions = [
        i for i, name in enumerate(names)
        if re.sub(r"[^а-яё]", "", name.lower()) in {"динамоминск", "динамомн", "хкдинамоминск"}
    ]
    link = card.select_one("table.vs a.score_a[href]")
    ticket = card.select_one('a.btn[href*="/tickets/"]')
    href = link["href"] if link else ""
    match_id = MATCH_LINK.fullmatch(href)
    if len(club_positions) != 1 or not all(names) or not match_id:
        raise ValueError("В карточке матча отсутствует команда или ссылка на игру")

    time_tag = card.select_one("time.time")
    time_text = time_tag.get_text(" ", strip=True) if time_tag else ""
    date_match = DATE_PATTERN.search(time_text)
    if not date_match:
        raise ValueError(f"Не удалось прочитать дату матча {match_id[1]}")
    day_str, month_name, year_str, clock = date_match.groups()
    day = date(int(year_str), MONTH_DATES.index(month_name.lower()) + 1, int(day_str))
    if month_key(day) != month_key(month):
        raise ValueError("Дата матча находится вне запрошенного месяца")

    status = ""
    qualifiers = f"{time_text} {card.get_text(' ', strip=True)}".lower()
    if "отменён" in qualifiers or "отменен" in qualifiers:
        status = "Матч отменён"
    elif "перенесён" in qualifiers or "перенесен" in qualifiers:
        status = "Матч перенесён"

    starts_at = None
    if clock and clock not in {"00:00", "0:00"} and not status:
        hour, minute = map(int, clock.split(":"))
        starts_at = datetime(day.year, day.month, day.day, hour, minute, tzinfo=MINSK)

    arena = card.select_one(".place")
    return Match(
        id=match_id[1], day=day, starts_at=starts_at,
        arena=arena.get_text(" ", strip=True) if arena else "",
        home_team=names[0], away_team=names[1], dinamo_home=club_positions[0] == 0,
        home_logo=urljoin(CALENDAR_URL, logos[0]["src"]) if logos[0] else "",
        away_logo=urljoin(CALENDAR_URL, logos[1]["src"]) if logos[1] else "",
        ticket_url=urljoin(CALENDAR_URL, ticket["href"]) if ticket else "",
        status=status,
        kickoff_confirmed=club_positions[0] == 0,
    )


async def fetch_month(client: httpx.AsyncClient, month: date) -> list[Match]:
    # Это тот же публичный запрос, который отправляют стрелки календаря в браузере.
    stamp = int(datetime(month.year, month.month, 15, 12, tzinfo=MINSK).timestamp())
    response = await client.post(
        CALENDAR_URL,
        data={"ajax": "Y", "data_calendar": str(stamp), "type": "cal"},
        headers={"X-Requested-With": "XMLHttpRequest", "Referer": CALENDAR_URL},
    )
    response.raise_for_status()
    return parse_month(response.text, month)


def opponent_key(name: str) -> str:
    name = name.lower().removeprefix("хк ").replace("шанхай дрэгонс", "шанхайские драконы")
    return "".join(letter for letter in name if letter.isalnum())


def parse_league_times(html: str, *, match_ids: dict[KickoffKey, str] | None = None) -> dict[KickoffKey, datetime]:
    times = {}
    soup = BeautifulSoup(html, "html.parser")
    for card in soup.select("article.calendar-card:has(a[href='/hockey/club/dynamo-minsk/'])"):
        home, away = (card.select_one(f".calendar-card__{side}") for side in ("home", "away"))
        kickoff = card.select_one("time[datetime]")
        if not (home and away and kickoff):
            continue
        if card.get("data-match-status") in {"CANCELED", "CANCELLED", "POSTPONED"}:
            continue
        starts_at = datetime.fromisoformat(kickoff["datetime"])
        if starts_at.tzinfo is None:
            continue
        starts_at = starts_at.astimezone(MINSK)
        dinamo_home = home.get("href") == SPORTS_CLUB_PATH
        opponent = (away if dinamo_home else home).get_text(" ", strip=True)
        key = (starts_at.date(), opponent_key(opponent), dinamo_home)
        times[key] = starts_at
        sports_id = card.get("data-match-sports-id", "")
        if match_ids is not None and re.fullmatch(r"[0-9]+", sports_id):
            match_ids[key] = sports_id
    return times


def confirm_kickoff(match: Match, times: dict[KickoffKey, datetime], previous: Match | None) -> Match:
    if match.status or (match.dinamo_home and match.starts_at):
        return match
    starts_at = times.get((match.day, opponent_key(match.opponent), match.dinamo_home))
    correction = PUBLISHED_TIME_CORRECTIONS.get((match.id, match.day))
    if correction and (starts_at is None or starts_at.time() == correction[0]):
        starts_at = datetime.combine(match.day, correction[1], tzinfo=MINSK)
    if starts_at:
        return replace(match, starts_at=starts_at, kickoff_confirmed=True)
    if previous and previous.day == match.day and previous.kickoff_confirmed and previous.starts_at:
        return replace(match, starts_at=previous.starts_at, kickoff_confirmed=True)
    return match


async def refresh_calendar(client: httpx.AsyncClient, store, day: date) -> tuple[int, int]:
    match_ids = {}
    try:
        reference = await client.get(LEAGUE_CALENDAR_URL, timeout=7)
        reference.raise_for_status()
        times = parse_league_times(reference.text, match_ids=match_ids)
    except (httpx.HTTPError, ValueError) as error:
        LOG.info("Дополнительный календарь недоступен: %s", type(error).__name__)
        times = {}

    months = season_months(day)
    current = day.replace(day=1)
    upcoming = [month for month in months if month >= current]
    missing_history = [month for month in months if month < current and not store.updated_at(month)]
    success = 0
    for month in upcoming + missing_history:
        try:
            matches = await fetch_month(client, month)
        except (httpx.HTTPError, ValueError) as error:
            LOG.warning("Календарь %s: %s", month_key(month), error)
            continue
        confirmed = []
        for match in matches:
            previous = store.match(match.id)
            key = (match.day, opponent_key(match.opponent), match.dinamo_home)
            # После стартового вбрасывания игра может исчезнуть из списка предстоящих.
            cached_id = previous.sports_id if previous and previous.day == match.day else ""
            match = replace(match, sports_id=match_ids.get(key, cached_id))
            confirmed.append(confirm_kickoff(match, times, previous))
        store.replace_month(month, confirmed, now_minsk())
        success += 1
    return success, len(upcoming) + len(missing_history)
