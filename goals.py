"""Read the scoreboard for a single match and reconstruct goals in game-clock order."""

import asyncio
import logging
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta
from html import escape

import httpx
from bs4 import BeautifulSoup, SoupStrainer

from schedule import MONTH_DATES, Match, opponent_key

LOG = logging.getLogger(__name__)
POLL_SECONDS = 15


@dataclass(frozen=True)
class Goal:
    home: bool
    scorer: str
    seconds: int
    precise: bool = True
    shootout: bool = False

    @property
    def minute(self) -> int:
        return self.seconds // 60 + 1

    @property
    def when(self) -> str:
        if self.shootout:
            return "Победный буллит"
        clock = f" · {self.seconds // 60:02d}:{self.seconds % 60:02d}" if self.precise else ""
        return f"{self.minute}-я минута{clock}"


@dataclass(frozen=True)
class Scoreboard:
    goals: tuple[Goal, ...]
    finished: bool = False

    def messages(self, match: Match) -> dict[str, str]:
        score = [0, 0]
        messages = {}
        occurrences = Counter()
        for goal in self.goals:
            team = match.home_team if goal.home else match.away_team
            side = 0 if goal.home else 1
            score[side] += 1
            # Источники по-разному пишут фамилию и иногда указывают только минуту.
            slot = f"{side}:{'SO' if goal.shootout else goal.minute}"
            occurrences[slot] += 1
            key = f"{slot}:{occurrences[slot]}"
            messages[key] = (
                f"🚨 <b>Гол! {escape(team)}</b>\n"
                f"🏒 {escape(goal.scorer)}\n"
                f"⏱ {goal.when}\n\n"
                f"{escape(match.home_team)} <b>{score[0]}:{score[1]}</b> {escape(match.away_team)}"
            )
        return messages


def _check_teams(match: Match, names: list[str]) -> None:
    if len(names) != 2 or [opponent_key(n) for n in names] != [
        opponent_key(match.home_team), opponent_key(match.away_team)
    ]:
        raise ValueError("Команды не совпадают с календарём")


def _scoreboard(goals: list[Goal], score: list[int], finished: bool = False) -> Scoreboard:
    counts = [sum(g.home for g in goals), sum(not g.home for g in goals)]
    if counts != score:
        # Нередко счёт меняется чуть раньше появления автора шайбы.
        raise ValueError("Протокол голов пока не соответствует счёту")
    return Scoreboard(tuple(sorted(goals, key=lambda g: g.seconds)), finished)


def _goal(home: bool, clock: str, scorer: str, shootout: bool = False) -> Goal:
    scorer = " ".join(scorer.split())
    if not re.fullmatch(r"\d{1,3}:[0-5]\d", clock) or not any(c.isalpha() for c in scorer):
        raise ValueError("Нет времени или автора гола")
    minute, second = map(int, clock.split(":"))
    return Goal(home, scorer, minute * 60 + second, shootout=shootout)


def parse_club_goals(html: str, match: Match) -> Scoreboard:
    soup = BeautifulSoup(html, "html.parser", parse_only=SoupStrainer("div", class_="match_wrap"))
    teams = soup.select("table.vs .club_name")
    _check_teams(match, [name.get_text(strip=True) for name in soup.select("table.vs .club_name .name")])
    date_text = soup.select_one("p")
    expected = f"{match.day.day} {MONTH_DATES[match.day.month - 1]} {match.day.year}"
    if not date_text or not re.search(rf"\b0?{expected}\b", date_text.get_text(" ", strip=True)):
        raise ValueError("Дата матча не совпадает с календарём")
    board = soup.select_one(".score .num")
    result = re.fullmatch(r"(\d+):(\d+)", board.get_text(strip=True)) if board else None
    if not result:
        raise ValueError("Не найден счёт матча")

    shootout = len(soup.select(".inline_score span")) == 5 and len(soup.select(".inline_score span.act")) >= 4
    goals = []
    for i, team in enumerate(teams):
        for player in team.select(".player"):
            text = " ".join(player.get_text(" ", strip=True).split())
            full = re.fullmatch(r"(\d{1,3}:\d\d)\s+([^,(]+).*", text)
            if full:
                goals.append(_goal(i == 0, full[1], full[2], shootout and full[1] == "65:00"))
                continue
            # В части протоколов клуб публикует «Имя Фамилия (34')».
            short = re.fullmatch(r"(.+?)\s*\(([1-9]\d{0,2})['’′]\)", text)
            if not short or not any(c.isalpha() for c in short[1]):
                raise ValueError("Неизвестный формат записи гола")
            minute = int(short[2])
            goals.append(Goal(i == 0, short[1], (minute - 1) * 60, False, shootout and minute == 65))
    return _scoreboard(goals, [int(result[1]), int(result[2])])


def parse_sports_goals(html: str, match: Match) -> Scoreboard:
    if not re.search(rf'"startDate"\s*:\s*"{match.day.isoformat()}T', html):
        raise ValueError("Неверная дата трансляции")
    soup = BeautifulSoup(html, "html.parser", parse_only=SoupStrainer(attrs={"data-testid": "match-summary"}))
    names = [n.get_text(strip=True) for n in soup.select(".opponent-name__title")[:2]]
    _check_teams(match, names)
    score = [s.get_text(strip=True) for s in soup.select(".matchboard-score")]
    if score == ["--", "--"]:
        return Scoreboard(())
    if len(score) != 2 or not all(s.isdecimal() for s in score):
        raise ValueError("Не найден счёт трансляции")
    goals = []
    for row in soup.select(".goal-wrapper"):
        clock = row.select_one(".goal-time")
        scorer = row.select_one(".goal-scorer")
        home = "goal-wrapper--home" in row["class"]
        if not clock or not scorer or not (home or "goal-wrapper--away" in row["class"]):
            raise ValueError("Неполная запись гола")
        goals.append(_goal(home, clock.get_text(strip=True), scorer.get_text(" ", strip=True)))
    status = soup.select_one(".match-status")
    finished = bool(status and "заверш" in status.get_text(strip=True).lower())
    return _scoreboard(goals, list(map(int, score)), finished)


class LiveScores:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        self.retry_at: dict[str, datetime] = {}

    async def _read(self, match: Match, now: datetime, url: str, parser) -> Scoreboard | None:
        if url in self.retry_at and now < self.retry_at[url]:
            return None
        try:
            response = await self.client.get(url, headers={"Cache-Control": "no-cache"}, timeout=6)
            response.raise_for_status()
            return await asyncio.to_thread(parser, response.text, match)
        except httpx.HTTPError as error:
            delay = 60
            if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in {403, 429}:
                delay = 300
                retry = error.response.headers.get("Retry-After", "")
                if retry.isdecimal() and len(retry) <= 8:
                    delay = max(delay, int(retry))
            self.retry_at[url] = now + timedelta(seconds=delay)
            LOG.warning("Трансляция %s: %s", url, type(error).__name__)
        except ValueError as error:
            LOG.info("Трансляция %s: %s", url, error)
        return None

    async def fetch(self, match: Match, now: datetime) -> Scoreboard | None:
        requests = [self._read(match, now, match.url, parse_club_goals)]
        if re.fullmatch(r"[0-9]+", match.sports_id):
            url = f"https://www.sports.ru/hockey/match/{match.sports_id}/"
            requests.append(self._read(match, now, url, parse_sports_goals))
        boards = [b for b in await asyncio.gather(*requests) if b is not None]
        if not boards:
            return None
        # Не смешиваем два списка. При равном счёте в протоколе клуба полные имена.
        best = max(boards, key=lambda b: len(b.goals))
        finished = any(b.finished and len(b.goals) == len(best.goals) for b in boards)
        return Scoreboard(best.goals, finished)
