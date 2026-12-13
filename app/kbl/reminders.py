"""Verified KBL scheduled start parsing and non-overlapping reminder windows."""

from datetime import date, datetime, time, timedelta, timezone
from itertools import pairwise
import re

from app.kbl.services import KST


REMINDER_MINUTES = {f"GAME_REMINDER_{minutes}": minutes for minutes in (60, 30, 15, 10, 5)}
_HHMM = re.compile(r"(?:[01][0-9]|2[0-3])[0-5][0-9]")
_YYYYMMDD = re.compile(r"[0-9]{8}")


def valid_provider_game_date(value: str | None) -> bool:
    if not isinstance(value, str) or not _YYYYMMDD.fullmatch(value):
        return False
    try:
        date(int(value[:4]), int(value[4:6]), int(value[6:]))
    except ValueError:
        return False
    return True


def scheduled_start_utc(game_date: date, game_start: str | None) -> datetime | None:
    if type(game_date) is not date or not isinstance(game_start, str) or not _HHMM.fullmatch(game_start):
        return None
    start = time(int(game_start[:2]), int(game_start[2:]), tzinfo=KST)
    return datetime.combine(game_date, start).astimezone(timezone.utc)


def reminder_windows(start: datetime, observed_at: datetime):
    """Only schedule thresholds not yet passed; existing rows can send until expiry."""
    for minutes, next_minutes in pairwise((*REMINDER_MINUTES.values(), 0)):
        available_at = start - timedelta(minutes=minutes)
        if observed_at <= available_at:
            yield f"GAME_REMINDER_{minutes}", available_at, start - timedelta(minutes=next_minutes)


def reminder_text(event_type: str, start: datetime, home: str, away: str) -> tuple[str, str]:
    minutes = REMINDER_MINUTES[event_type]
    local = start.astimezone(KST)
    hour = f"{'오전' if local.hour < 12 else '오후'} {local.hour % 12 or 12}시"
    if local.minute:
        hour += f" {local.minute}분"
    return f"응원팀 경기 {minutes}분 전", f"{home} vs {away}\n{hour} 경기 시작 예정입니다. 약 {minutes}분 후 시작됩니다."
