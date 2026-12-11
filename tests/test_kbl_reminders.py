from datetime import date, datetime, timedelta, timezone

import pytest

from app.kbl.reminders import reminder_text, reminder_windows, scheduled_start_utc


@pytest.mark.parametrize("wire,hour,minute", [("1400", 5, 0), ("1630", 7, 30), ("1900", 10, 0)])
def test_verified_kbl_hhmm_is_interpreted_in_kst(wire, hour, minute):
    assert scheduled_start_utc(date(2026, 12, 12), wire) == datetime(2026, 12, 12, hour, minute, tzinfo=timezone.utc)


@pytest.mark.parametrize("value", [None, "", "TBD", " 1400", "14", "140", "14:00", "2400", "1960", "１４００", 1400])
def test_missing_or_ambiguous_time_never_gets_a_default(value):
    assert scheduled_start_utc(date(2026, 12, 12), value) is None
    assert scheduled_start_utc(None, "1400") is None


def test_midnight_windows_and_late_detection():
    start = scheduled_start_utc(date(2026, 12, 12), "0003")
    assert start == datetime(2026, 12, 11, 15, 3, tzinfo=timezone.utc)
    ten = start - timedelta(minutes=10)
    five = start - timedelta(minutes=5)
    assert list(reminder_windows(start, ten)) == [
        ("GAME_REMINDER_10", ten, five), ("GAME_REMINDER_5", five, start),
    ]
    assert list(reminder_windows(start, ten + timedelta(seconds=1))) == [("GAME_REMINDER_5", five, start)]
    assert list(reminder_windows(start, five + timedelta(seconds=1))) == []


def test_reminder_text_uses_official_names_and_korean_local_time():
    start = scheduled_start_utc(date(2026, 12, 12), "1930")
    assert reminder_text("GAME_REMINDER_10", start, "서울 SK 나이츠", "부산 KCC 이지스") == (
        "응원팀 경기 10분 전",
        "서울 SK 나이츠 vs 부산 KCC 이지스\n오후 7시 30분 경기 시작 예정입니다. 약 10분 후 시작됩니다.",
    )
