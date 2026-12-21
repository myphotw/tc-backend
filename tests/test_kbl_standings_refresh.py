from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.common.config import settings
from app.common.database import get_db
from app.kbl import routers, standings_refresh
from app.kbl.automation_runtime import Automation
from app.kbl.clients import KblProviderError
from app.kbl.mapping import map_game, map_season, map_standing, map_team
from app.kbl.models import KblGame, KblSeason, KblStanding, KblSyncRun, KblTeam
from app.kbl.repositories import KblRepository
from app.kbl.schemas import StandingResponse
from app.kbl.standings_refresh import RefreshResult, scheduled_day
from tests.test_kbl import game, season, sqlite_engine, standing


NOW = datetime(2026, 12, 6, 14, 0, tzinfo=timezone.utc)  # 23:00 KST


@pytest.mark.parametrize(("offset", "expected"), [
    (-1, None), (0, date(2026, 12, 6)), (59, date(2026, 12, 6)), (60, None),
    (1440, date(2026, 12, 7)),
])
def test_daily_window_uses_korean_calendar(offset, expected):
    assert scheduled_day(NOW + timedelta(minutes=offset)) == expected


@pytest.fixture
def owned_refresh(sqlite_engine, monkeypatch):
    # Only the transactional business logic is exercised here. Real session
    # locks and ownership checks are covered by the PostgreSQL tests.
    monkeypatch.setattr(standings_refresh, "_verify_lock", Mock())
    with Session(sqlite_engine) as db:
        with db.begin():
            repo = KblRepository(db)
            repo.upsert(KblSeason, [map_season(season())], fetched_at=NOW)
            repo.upsert(KblTeam, [
                map_team(dict(teamCode=code, teamCodeD=d_code, teamName=code, teamNameFull=code))
                for code, d_code in (("06", "18"), ("16", "28"))
            ], fetched_at=NOW)
        client = Mock()

        def run(now=NOW, trigger="scheduled"):
            assert not db.in_transaction()
            return standings_refresh._refresh_owned(db, None, None, client, trigger, lambda: now, None)

        yield db, client, run


def test_standings_only_preserves_official_rank_and_fences_a_day(owned_refresh):
    db, client, run = owned_refresh

    def fetch():
        assert not db.in_transaction()
        return [standing("06", rank=2), standing("16", rank=2, lastRecord="4-2")]

    client.standings.side_effect = fetch
    first = run()
    assert first.status == "SUCCESS"
    assert [(row.team_code, row.rank) for row in first.rows] == [("06", 2), ("16", 2)]
    assert first.rows[1].last_record == "4-2"
    assert run(NOW + timedelta(minutes=10)).status == "ALREADY_ATTEMPTED"
    client.standings.assert_called_once()
    client.seasons.assert_not_called()
    client.teams.assert_not_called()
    client.games.assert_not_called()
    with db.begin():
        assert KblRepository(db).sync_status() == (None, None)


@pytest.mark.parametrize("bad_response", [
    [], [standing("06"), standing("06")], [standing("06", rank=0)],
    [standing("06", glkey="OTHER")], KblProviderError("PROVIDER_RATE_LIMITED"),
    [standing("06", win=10)],  # Valid row, but another club is missing.
    [standing("06", win=10), standing("28")],  # Same count; D-league code is not a first-team ID.
    [standing("06", win=10), standing("16"), standing("99")],  # Extra club.
])
def test_failure_keeps_previous_standings_and_throttles_attempts(owned_refresh, bad_response):
    db, client, run = owned_refresh
    client.standings.return_value = [standing("06", win=9), standing("16", win=7)]
    assert run(trigger="manual").status == "SUCCESS"
    assert run(NOW + timedelta(minutes=1), "manual").status == "COOLDOWN"
    if isinstance(bad_response, Exception):
        client.standings.side_effect = bad_response
    else:
        client.standings.return_value = bad_response
    later = NOW + timedelta(minutes=6)
    assert run(later).status == "FAILED"
    assert run(later + timedelta(minutes=1)).status == "ALREADY_ATTEMPTED"
    assert run(later + timedelta(minutes=1), "manual").status == "COOLDOWN"
    with db.begin():
        assert db.get(KblStanding, ("REG-1", "06")).win == 9
        assert db.get(KblStanding, ("REG-1", "16")).win == 7
        assert len(db.scalars(select(KblStanding)).all()) == 2
        assert all(row.fetched_at.replace(tzinfo=timezone.utc) == NOW for row in db.scalars(select(KblStanding)))
        assert db.scalars(select(KblSyncRun.status).order_by(KblSyncRun.id)).all() == ["SUCCESS", "FAILED"]
    assert client.standings.call_count == 2


def test_incomplete_first_response_never_establishes_a_partial_snapshot(owned_refresh):
    db, client, run = owned_refresh
    client.standings.return_value = [standing("06")]
    assert run().reason == "STANDINGS_TEAM_SET_MISMATCH"
    with db.begin():
        assert db.scalars(select(KblStanding)).all() == []


def test_unavailable_team_master_fails_closed(sqlite_engine, monkeypatch):
    monkeypatch.setattr(standings_refresh, "_verify_lock", Mock())
    with Session(sqlite_engine) as db:
        with db.begin():
            KblRepository(db).upsert(KblSeason, [map_season(season())], fetched_at=NOW)
        client = Mock()
        client.standings.return_value = [standing("06"), standing("16")]
        assert standings_refresh._refresh_owned(
            db, None, None, client, "manual", lambda: NOW, None,
        ).reason == "STANDINGS_ROSTER_UNAVAILABLE"
        with db.begin():
            assert db.scalars(select(KblStanding)).all() == []


@pytest.mark.parametrize("source", ["prior_standings", "regular_game"])
def test_known_current_season_club_missing_from_master_blocks_refresh(owned_refresh, source):
    db, client, run = owned_refresh
    with db.begin():
        repo = KblRepository(db)
        if source == "prior_standings":
            repo.upsert(KblStanding, [map_standing(standing("99"), "REG-1")], fetched_at=NOW)
        else:
            repo.upsert(KblGame, [map_game(game(tcodeA="99"), "REG-1")], fetched_at=NOW)
    client.standings.return_value = [standing("06"), standing("16")]
    assert run().reason == "STANDINGS_ROSTER_INCONSISTENT"
    with db.begin():
        assert {row.team_code for row in db.scalars(select(KblStanding))} == (
            {"99"} if source == "prior_standings" else set()
        )


def test_other_seasons_and_non_regular_games_are_not_current_roster_evidence(owned_refresh):
    db, client, run = owned_refresh
    with db.begin():
        repo = KblRepository(db)
        repo.upsert(KblSeason, [
            map_season(season("OLD", gamedateStart="20251205", gamedateEnd="20260411")),
        ], fetched_at=NOW)
        repo.upsert(KblStanding, [map_standing(standing("99"), "OLD")], fetched_at=NOW)
        repo.upsert(KblGame, [
            map_game(game("REG-1", "NON-REGULAR", seasonCategory="D1", tcodeA="28"), "REG-1"),
            map_game(game("OLD", "HISTORICAL", tcodeA="99"), "OLD"),
        ], fetched_at=NOW)
    client.standings.return_value = [standing("06"), standing("16")]
    assert run().status == "SUCCESS"
    with db.begin():
        assert db.get(KblStanding, ("OLD", "99")).rank == 2


def test_stale_season_does_not_call_rank_api(owned_refresh):
    _, client, run = owned_refresh
    outcome = run(NOW + timedelta(days=2))
    assert outcome.reason == "ACTIVE_REGULAR_SEASON_UNAVAILABLE"
    client.standings.assert_not_called()


def test_ambiguous_season_does_not_call_rank_api(owned_refresh):
    db, client, run = owned_refresh
    with db.begin():
        KblRepository(db).upsert(KblSeason, [map_season(season("OVERLAP"))], fetched_at=NOW)
    assert run().reason == "ACTIVE_REGULAR_SEASON_UNAVAILABLE"
    client.standings.assert_not_called()


def test_automation_only_invokes_standings_at_nightly_window(monkeypatch):
    refresh = Mock(return_value=RefreshResult("SUCCESS"))
    monkeypatch.setattr("app.kbl.automation_runtime.refresh_standings", refresh)
    config = settings.model_copy(update={"KBL_AUTOMATION_MODE": "active"})
    automation = Automation(Mock(), Mock(), Mock(), config, clock=lambda: NOW)
    client = Mock()
    assert automation.standings_step(client, NOW - timedelta(seconds=1)) is None
    assert automation.standings_step(client, NOW).status == "SUCCESS"
    assert refresh.call_count == 1
    automation.compare = True
    assert automation.standings_step(client, NOW) is None
    assert refresh.call_count == 1


def test_standings_refresh_api_permissions_and_response_contract(sqlite_engine, monkeypatch):
    app = FastAPI()
    app.include_router(routers.router)

    def db_dependency():
        with Session(sqlite_engine) as db:
            yield db

    app.dependency_overrides[get_db] = db_dependency
    monkeypatch.setattr(settings, "TC_BACKEND_AUTH_TOKEN", "fixture-admin")
    monkeypatch.setattr(settings, "KBL_APP_READ_TOKEN", SecretStr("fixture-read"))
    monkeypatch.setattr(settings, "KBL_APP_DEVICE_TOKEN", SecretStr("fixture-device"))
    monkeypatch.setattr(settings, "KBL_AUTOMATION_MODE", "active")
    refresh = Mock()
    monkeypatch.setattr(routers, "refresh_standings", refresh)
    monkeypatch.setattr(routers, "KblClient", Mock())
    path = "/api/kbl/standings/refresh"
    headers = {"Authorization": "Bearer fixture-device"}
    response = StandingResponse(
        glkey="REG-1", team_code="06", rank=1, win=5, loss=2, draw=0,
        conti_win=None, conti_loss=None, win_diff=None, team_name=None,
        team_full_name=None, home_win=None, home_loss=None, away_win=None,
        away_loss=None, last_record=None, fetched_at=NOW,
    )
    with TestClient(app) as client:
        for rejected in ({}, {"Authorization": "Bearer fixture-read"},
                         {"Authorization": "Bearer fixture-admin"}):
            assert client.post(path, headers=rejected).status_code == 401
        monkeypatch.setattr(settings, "KBL_AUTOMATION_MODE", "compare")
        assert client.post(path, headers=headers).status_code == 503
        refresh.assert_not_called()
        monkeypatch.setattr(settings, "KBL_AUTOMATION_MODE", "active")
        refresh.return_value = RefreshResult("SUCCESS", rows=(response,))
        assert client.post(path, headers=headers).json()[0]["rank"] == 1
        refresh.return_value = RefreshResult("BUSY")
        assert client.post(path, headers=headers).status_code == 409
        refresh.return_value = RefreshResult("COOLDOWN", retry_after=123)
        limited = client.post(path, headers=headers)
        assert limited.status_code == 429 and limited.headers["Retry-After"] == "123"
        refresh.return_value = RefreshResult("FAILED", reason="PROVIDER_TIMEOUT")
        assert client.post(path, headers=headers).status_code == 502
