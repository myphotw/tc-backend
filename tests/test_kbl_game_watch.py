from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from app.kbl import game_watch
from app.kbl.clients import KblProviderError
from scripts import dispatch_kbl_push, watch_kbl_games
from tests.test_kbl import game, season


NOW = datetime(2026, 12, 5, 16, tzinfo=timezone.utc)
GAP = timedelta(minutes=5)
TTL = timedelta(minutes=10)


@pytest.mark.parametrize("started,ended,state", [
    (0, 0, "SCHEDULED"), (1, 0, "LIVE"), (1, 1, "ENDED"), (0, 1, "UNKNOWN"),
    (None, 1, "UNKNOWN"), (1, None, "UNKNOWN"), (True, 0, "UNKNOWN"), ("1", 1, "UNKNOWN"),
])
def test_strict_auto_state(started, ended, state):
    assert game_watch.observed_status(started, ended) == state


@pytest.mark.parametrize("previous,current,seconds,state,event", [
    (None, "LIVE", None, "LIVE", None),
    (None, "ENDED", None, "ENDED", None),
    ("SCHEDULED", "LIVE", 60, "LIVE", "GAME_STARTED"),
    ("LIVE", "ENDED", 60, "ENDED", "GAME_ENDED"),
    ("SCHEDULED", "ENDED", 300, "ENDED", "GAME_ENDED"),
    ("SCHEDULED", "ENDED", 301, "ENDED", None),
    ("SCHEDULED", "LIVE", 301, "LIVE", None),
    ("LIVE", "ENDED", 301, "ENDED", None),
    ("UNKNOWN", "LIVE", 60, "LIVE", None),
    ("UNKNOWN", "ENDED", 60, "ENDED", None),
    ("LIVE", "UNKNOWN", 60, "UNKNOWN", None),
    ("LIVE", "SCHEDULED", 60, "LIVE", None),
    ("LIVE", "LIVE", 60, "LIVE", None),
    ("ENDED", "LIVE", 60, "ENDED", None),
    ("ENDED", "UNKNOWN", 60, "ENDED", None),
    ("SCHEDULED", "LIVE", -1, "SCHEDULED", None),
])
def test_transition_policy(previous, current, seconds, state, event):
    previous_at = NOW - timedelta(seconds=seconds) if seconds is not None else None
    observed, _, detected = game_watch.decide_observation(previous, previous_at, current, NOW, GAP)
    assert (observed, detected) == (state, event)


@pytest.mark.parametrize("sequence,expected", [
    (["SCHEDULED", "UNKNOWN", "LIVE"], []),
    (["LIVE", "UNKNOWN", "LIVE"], []),
    (["LIVE", "UNKNOWN", "ENDED", "ENDED"], []),
    (["LIVE", "UNKNOWN", "LIVE", "ENDED", "ENDED"], ["GAME_ENDED"]),
    (["LIVE", "UNKNOWN", "SCHEDULED", "LIVE"], []),
    (["ENDED", "UNKNOWN", "LIVE", "ENDED"], []),
])
def test_unknown_breaks_continuity_without_forgetting_live_history(sequence, expected):
    state, observed_at, seen_live = None, None, False
    events = []
    for index, status in enumerate(sequence):
        state, observed_at, detected = game_watch.decide_observation(
            state, observed_at, status, NOW + timedelta(seconds=60 * index), GAP, seen_live=seen_live,
        )
        seen_live |= state in ("LIVE", "ENDED")
        if status == "UNKNOWN" and state != "ENDED":
            assert state == "UNKNOWN"
        if detected is not None:
            events.append(detected)
    assert events == expected


@pytest.mark.parametrize("reminders_enabled,last_day", [(False, 6), (True, 7)])
def test_polls_kst_window_keeps_raw_and_excludes_other_competitions(monkeypatch, reminders_enabled, last_day):
    client, db = Mock(), Mock()
    db.begin.return_value = nullcontext()
    client.seasons.return_value = [season(gamedateStart="20261201")]
    missing_flag = game(gmkey="G2", gameDate="20261206", isEnded=1)
    del missing_flag["isStarted"]
    client.games.return_value = [
        game(), missing_flag, game(gmkey="SECOND", seasonCategory="D1"), game(gmkey="BAD_DATE", gameDate="20260230"),
    ]
    persist = Mock(return_value=1)
    monkeypatch.setattr(game_watch, "persist_observations", persist)
    assert game_watch.poll_games(
        db, client, max_gap=GAP, event_ttl=TTL, clock=lambda: NOW, reminders_enabled=reminders_enabled,
    ) == {
        "status": "OK", "observed": 2, "queued": 1,
    }
    client.games.assert_called_once_with(date(2026, 12, 5), date(2026, 12, last_day))
    first, second = persist.call_args.kwargs["rows"]
    assert first["gmkey"] == "G1" and second["raw"] == missing_flag
    assert second["status"] == "ENDED"  # Existing display semantics are unchanged.
    assert game_watch.observed_status(second["is_started"], second["is_ended"]) == "UNKNOWN"
    db.begin.assert_called_once()


def test_poll_does_not_write_response_that_straddles_kst_midnight(monkeypatch):
    db, client = Mock(), Mock()
    client.seasons.return_value = [season()]
    client.games.return_value = [game()]
    # 14:59:59 UTC is 23:59:59 KST; 15:00:00 is the following date.
    clock = Mock(side_effect=[NOW.replace(hour=14, minute=59, second=59), NOW.replace(hour=15)])
    assert game_watch.poll_games(db, client, max_gap=GAP, event_ttl=TTL, clock=clock)["status"] == "DATE_ROLLOVER"
    db.begin.assert_not_called()


@pytest.mark.parametrize("code", ["PROVIDER_RATE_LIMITED", "PROVIDER_TIMEOUT"])
def test_provider_failure_does_not_open_game_transaction(code):
    db, client = Mock(), Mock()
    client.seasons.return_value = [season()]
    client.games.side_effect = KblProviderError(code)
    with pytest.raises(KblProviderError, match=f"^{code}$"):
        game_watch.poll_games(db, client, max_gap=GAP, event_ttl=TTL, clock=lambda: NOW)
    db.begin.assert_not_called()


def test_clis_are_off_by_default_without_external_work(monkeypatch):
    monkeypatch.setattr(watch_kbl_games.settings, "KBL_GAME_WATCH_ENABLED", False)
    monkeypatch.setattr(dispatch_kbl_push.settings, "KBL_PUSH_DISPATCH_ENABLED", False)
    client = Mock()
    dispatch = Mock()
    monkeypatch.setattr(watch_kbl_games, "KblClient", client)
    monkeypatch.setattr(dispatch_kbl_push, "dispatch_next", dispatch)
    assert watch_kbl_games.main([]) == dispatch_kbl_push.main([]) == 0
    client.assert_not_called()
    dispatch.assert_not_called()
