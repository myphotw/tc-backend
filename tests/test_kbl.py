from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.common.config import Settings, settings
from app.common.database import get_db
from app.common.model_registry import Base
from app.common.schema_sync import bootstrap_metadata_projection, is_migration_managed
from app.kbl.clients import KblClient, KblProviderError
from app.kbl.mapping import KblMappingError, active_regular_season, map_game, map_season, map_standing, map_team
from app.kbl.models import KblGame, KblSeason, KblStanding, KblSyncRun, KblTeam
from app.kbl.repositories import KblRepository
from app.kbl.routers import router
from app.kbl.services import KblSyncService
from tests.test_backend_auth import request_app


NOW = datetime(2026, 12, 4, 16, tzinfo=timezone.utc)
TABLES = [model.__table__ for model in (KblSeason, KblTeam, KblGame, KblStanding, KblSyncRun)]


def season(glkey="REG-1", **changes):
    return dict(
        glkey=glkey, seasonCode=49, seasonName="2026-2027", seasonGrade=1,
        seasonCategory="R", gameCode="01", gamedateStart="20261205", gamedateEnd="20270411",
    ) | changes


def game(glkey="REG-1", gmkey="G1", **changes):
    return dict(
        glkey=glkey, gmkey=gmkey, seasonGrade=1, seasonCategory="R", gameCode="01",
        gameDate="20261205", gameStart="1400", gameEnd="", gameTime=None,
        tcodeH="06", tcodeA="16", scoreH=None, scoreA="", isStarted=0, isEnded=0,
        playingQuarter="X", stadiumname="Fixture Hall",
    ) | changes


def standing(code, **changes):
    return dict(
        tcode=code, rank=2, win=4, loss=2, draw=1, contiWin=1, contiLoss=0,
        winDiff=1.5, tname="Fixture", tnameF="Fixture Team", hwin=3, hloss=0,
        awin=1, aloss=2, lastRecord=[1, 2, 3, 4, 5],
    ) | changes


@pytest.fixture
def sqlite_engine():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine, tables=TABLES)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def provider():
    client = Mock(spec=KblClient)
    client.seasons.return_value = [
        season(), season("D", seasonGrade=2, seasonCategory="D1"),
        season("E", seasonCategory="EA", gameCode="07"),
    ]
    client.teams.return_value = [
        dict(teamCode="06", teamCodeD="18", teamName="KT", teamNameFull="Fixture KT"),
        dict(teamCode="16", teamCodeD="28", teamName="DB", teamNameFull="Fixture DB"),
    ]
    client.games.return_value = [
        game(), game(gmkey="G2", gameDate="20261206"),
        game("D", seasonGrade=2, seasonCategory="D1"),
        game("E", seasonCategory="EA", gameCode="07"),
        game("UNKNOWN-SEASON", seasonCategory="UNVERIFIED"),
    ]
    client.standings.return_value = [
        standing("06"), standing("16", win=0, loss=0, draw=1, lastRecord="4-2"),
    ]
    return client


def test_map_season_uses_kst_date_and_verified_regular_competition(provider):
    seasons = [map_season(row) for row in provider.seasons.return_value]
    active = active_regular_season(seasons, date(2026, 12, 5))
    assert active["glkey"] == "REG-1"
    assert active["season_code"] == "49"
    assert active["ends_on"] == date(2027, 4, 11)
    with pytest.raises(KblMappingError, match="no active"):
        active_regular_season(seasons, date(2026, 12, 4))
    with pytest.raises(KblMappingError, match="ambiguous"):
        active_regular_season(seasons + [map_season(season("OVERLAP"))], date(2026, 12, 5))


def test_team_codes_are_distinct_strings(provider):
    raw = provider.teams.return_value[0]
    row = map_team(raw)
    assert (row["team_code"], row["team_code_d"], row["full_name"]) == ("06", "18", "Fixture KT")
    with pytest.raises(KblMappingError, match="teamCode"):
        map_team(raw | {"teamCode": 6})


@pytest.mark.parametrize("last_record", [[1, 2, 3, 4, 5], [], None, "4-2"])
def test_standing_last_record_preserves_value_and_raw_json(last_record):
    raw = standing("06", lastRecord=last_record, extra={"provider_value": [None, ""]})
    original = deepcopy(raw)
    mapped = map_standing(raw, "REG-1")
    assert mapped["last_record"] == last_record
    assert type(mapped["last_record"]) is type(last_record)
    assert mapped["raw"] == raw == original


@pytest.mark.parametrize("last_record", [[1, "2"], [True, 2], [1, False], [1.0], {"result": 1}])
def test_standing_last_record_rejects_non_integer_elements_and_invalid_shapes(last_record):
    with pytest.raises(KblMappingError, match="^invalid lastRecord$"):
        map_standing(standing("06", lastRecord=last_record), "REG-1")


@pytest.mark.parametrize("started,ended,status", [
    (0, 0, "SCHEDULED"), (1, 0, "LIVE"), (0, 1, "ENDED"), (None, 1, "ENDED"),
    (1, 1, "ENDED"), (0, None, "UNKNOWN"), (2, 0, "UNKNOWN"), ("1", 0, "UNKNOWN"),
])
def test_game_state_and_raw_nullable_fields(started, ended, status):
    raw = game(isStarted=started, isEnded=ended)
    mapped = map_game(raw, "REG-1")
    assert mapped["status"] == status
    assert (mapped["home_team_code"], mapped["away_team_code"]) == ("06", "16")
    assert mapped["home_score"] is None and mapped["away_score"] is None
    assert mapped["raw"]["scoreH"] is None and mapped["raw"]["scoreA"] == ""
    assert (mapped["game_end"], mapped["game_time"], mapped["playing_quarter"]) == ("", None, "X")


@pytest.mark.parametrize("raw,first_team,phase", [
    (game(), True, "REGULAR"),
    (game("OTHER"), True, "UNKNOWN"),
    (game("D", seasonGrade=2, seasonCategory="D1"), False, "UNKNOWN"),
    (game("E", seasonCategory="EA", gameCode="07"), False, "UNKNOWN"),
    (game(gameCode="07"), None, "UNKNOWN"),
    (game(seasonCategory="UNVERIFIED"), None, "UNKNOWN"),
])
def test_game_classification_requires_all_regular_keys(raw, first_team, phase):
    row = map_game(raw, "REG-1")
    assert (row["is_first_team"], row["phase"]) == (first_team, phase)


def test_repeat_sync_upserts_without_collapsing_gmkey_across_seasons(sqlite_engine, provider):
    with Session(sqlite_engine) as db:
        first = KblSyncService(db, provider, clock=lambda: NOW).sync()
        assert first.status == "SUCCESS" and first.glkey == "REG-1"
        provider.games.assert_called_once_with(date(2026, 12, 5), date(2027, 4, 11))
        snapshot = db.get(KblGame, ("REG-1", "G1")).updated_at
        next_time = NOW + timedelta(minutes=1)
        assert KblSyncService(db, provider, clock=lambda: next_time).sync().status == "SUCCESS"
        row = db.get(KblGame, ("REG-1", "G1"))
        assert row.updated_at == snapshot
        assert row.fetched_at > snapshot

        provider.games.return_value[0] = game(isStarted=1, scoreH=12, scoreA=10, playingQuarter="Q1")
        assert KblSyncService(db, provider, clock=lambda: next_time).sync().status == "SUCCESS"
        row = db.get(KblGame, ("REG-1", "G1"))
        assert (row.home_score, row.away_score, row.status) == (12, 10, "LIVE")
        assert row.updated_at > snapshot
        assert db.get(KblGame, ("E", "G1")).phase == "UNKNOWN"
        assert db.scalar(select(func.count()).select_from(KblGame)) == 5
        assert db.scalar(select(func.count()).select_from(KblStanding)) == 2


@pytest.mark.parametrize("bad_games", [[], [game(), game()], [game(scoreH="bad")]])
def test_failed_or_invalid_area_keeps_previous_snapshot(sqlite_engine, provider, bad_games):
    with Session(sqlite_engine) as db:
        first = KblSyncService(db, provider, clock=lambda: NOW).sync()
        old_run_id = first.id
        provider.games.return_value = bad_games
        provider.standings.side_effect = KblProviderError("PROVIDER_RATE_LIMITED")
        provider.teams.return_value[0]["teamName"] = "changed team"
        new = KblSyncService(db, provider, clock=lambda: NOW + timedelta(minutes=1)).sync()
        assert new.status == "PARTIAL"
        assert new.areas["games"]["status"] == "FAILED"
        assert new.areas["standings"]["error"] == "PROVIDER_RATE_LIMITED"
        assert new.areas["teams"]["status"] == "SUCCESS"
        assert db.get(KblTeam, "06").name == "changed team"
        assert db.get(KblGame, ("REG-1", "G1")).status == "SCHEDULED"
        assert db.get(KblStanding, ("REG-1", "06")).win == 4
        assert db.get(KblSyncRun, old_run_id).status == "SUCCESS"


def test_no_fresh_active_season_never_requests_unscoped_standings(sqlite_engine, provider):
    with Session(sqlite_engine) as db:
        provider.seasons.side_effect = KblProviderError("PROVIDER_TIMEOUT")
        run = KblSyncService(db, provider, clock=lambda: NOW).sync()
        assert run.glkey is None and run.areas["standings"]["status"] == "SKIPPED"
        provider.games.assert_not_called()
        provider.standings.assert_not_called()


def test_full_sync_with_missing_standings_team_keeps_entire_previous_rank_snapshot(sqlite_engine, provider):
    with Session(sqlite_engine) as db:
        assert KblSyncService(db, provider, clock=lambda: NOW).sync().status == "SUCCESS"
        before = [(row.team_code, row.rank, row.win, row.raw, row.fetched_at)
                  for row in KblRepository(db).standings("REG-1")]
        provider.standings.return_value = [standing("06", rank=1, win=9)]
        run = KblSyncService(db, provider, clock=lambda: NOW + timedelta(minutes=1)).sync()
        assert run.areas["standings"] == {"status": "FAILED", "error": "STANDINGS_TEAM_SET_MISMATCH"}
        assert run.areas["games"]["status"] == "SUCCESS"
        after = [(row.team_code, row.rank, row.win, row.raw, row.fetched_at)
                 for row in KblRepository(db).standings("REG-1")]
        assert after == before


def test_admin_query_api_filters_classification_dates_and_sync_status(sqlite_engine, provider, monkeypatch):
    with Session(sqlite_engine) as db:
        run_id = KblSyncService(db, provider, clock=lambda: NOW).sync().id

    app = FastAPI()
    app.include_router(router)

    def db_dependency():
        with Session(sqlite_engine) as db:
            yield db

    app.dependency_overrides[get_db] = db_dependency
    with TestClient(app) as client:
        monkeypatch.setattr(settings, "TC_BACKEND_AUTH_TOKEN", "")
        assert client.get("/api/kbl/games").status_code == 503
        monkeypatch.setattr(settings, "TC_BACKEND_AUTH_TOKEN", "fixture-admin")
        assert client.get("/api/kbl/games").status_code == 401
        headers = {"Authorization": "Bearer fixture-admin"}
        path = "/api/kbl"
        response = client.get(f"{path}/games", headers=headers, params={
            "from_date": "2026-12-05", "to_date": "2026-12-05", "glkey": "REG-1",
        })
        assert response.status_code == 200
        game_row, = response.json()
        assert (game_row["gmkey"], game_row["home_team_code"], game_row["status"]) == ("G1", "06", "SCHEDULED")
        assert "raw" not in game_row
        assert len(client.get(f"{path}/games", headers=headers).json()) == 2
        assert len(client.get(f"{path}/games?include_non_regular=true", headers=headers).json()) == 5
        assert client.get(f"{path}/games?from_date=2026-12-06&to_date=2026-12-05", headers=headers).status_code == 422
        assert client.get(f"{path}/games?limit=1&offset=1", headers=headers).json()[0]["gmkey"] == "G2"
        assert client.get(f"{path}/teams", headers=headers).json()[0]["team_code"] == "06"
        assert {item["glkey"] for item in client.get(f"{path}/seasons", headers=headers).json()} == {"REG-1", "E", "D"}
        first, second = client.get(f"{path}/standings", headers=headers).json()
        assert first["rank"] == second["rank"] == 2
        assert first["games_played"] == 7 and first["win_rate"] == pytest.approx(4 / 6)
        assert second["games_played"] == 1 and second["win_rate"] is None
        assert first["last_record"] == [1, 2, 3, 4, 5]
        assert second["last_record"] == "4-2"
        assert client.get(f"{path}/standings?glkey=other", headers=headers).json() == []
        statuses = client.get(f"{path}/sync-status", headers=headers).json()
        assert statuses["last_success"]["id"] == statuses["latest_run"]["id"] == run_id


def test_kbl_app_read_token_only_grants_the_four_data_reads(sqlite_engine, monkeypatch):
    from app.main import app

    def db_dependency():
        with Session(sqlite_engine) as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, db_dependency)
    monkeypatch.setattr(settings, "TC_BACKEND_AUTH_TOKEN", "fixture-admin")
    monkeypatch.setattr(settings, "KBL_APP_READ_TOKEN", SecretStr("fixture-kbl-app"))
    app_headers = {"Authorization": "Bearer fixture-kbl-app"}
    admin_headers = {"Authorization": "Bearer fixture-admin"}

    for resource in ("seasons", "teams", "games", "standings"):
        path = f"/api/kbl/{resource}"
        response = request_app("GET", path, headers=app_headers)
        assert response.status_code == 200, path
        assert response.json() == []
        assert request_app("GET", path, headers=admin_headers).status_code == 200, path
        for rejected in ({}, {"Authorization": "Bearer wrong-fixture"}, {"Authorization": "Basic fixture-kbl-app"}):
            unauthorized = request_app("GET", path, headers=rejected)
            assert unauthorized.status_code == 401, path
            assert unauthorized.json()["detail"]["code"] == "UNAUTHORIZED"
            assert unauthorized.headers["www-authenticate"] == "Bearer"

    for path in (
        "/api/kbl/sync-status",
        "/api/common/capabilities",
        "/api/common/gallery",
        "/api/memorykeeper/gallery/photos",
        "/api/astro/gallery",
    ):
        assert request_app("GET", path, headers=app_headers).status_code == 401, path

    sync_status = request_app("GET", "/api/kbl/sync-status", headers=admin_headers)
    assert sync_status.status_code == 200
    assert sync_status.json() == {"latest_run": None, "last_success": None}
    assert request_app("GET", "/api/common/capabilities", headers=admin_headers).status_code == 200


@pytest.mark.parametrize("app_token", [None, "", "  "])
def test_unconfigured_kbl_app_token_preserves_admin_only_reads(monkeypatch, app_token):
    configured = Settings(_env_file=None, TC_BACKEND_AUTH_TOKEN="fixture-admin", KBL_APP_READ_TOKEN=app_token)
    assert configured.KBL_APP_READ_TOKEN is None
    monkeypatch.setattr(settings, "TC_BACKEND_AUTH_TOKEN", configured.TC_BACKEND_AUTH_TOKEN)
    monkeypatch.setattr(settings, "KBL_APP_READ_TOKEN", configured.KBL_APP_READ_TOKEN)
    headers = {"Authorization": "Bearer fixture-kbl-app"}
    assert request_app("GET", "/api/kbl/seasons", headers=headers).status_code == 401


@pytest.mark.parametrize("admin_token,error", [
    (None, "KBL_APP_READ_TOKEN requires TC_BACKEND_AUTH_TOKEN"),
    (" ", "KBL_APP_READ_TOKEN requires TC_BACKEND_AUTH_TOKEN"),
    ("fixture-kbl-app", "KBL_APP_READ_TOKEN must differ from TC_BACKEND_AUTH_TOKEN"),
])
def test_kbl_app_token_rejects_unsafe_settings_without_revealing_secret(admin_token, error):
    with pytest.raises(RuntimeError, match=error) as exc:
        Settings(_env_file=None, TC_BACKEND_AUTH_TOKEN=admin_token, KBL_APP_READ_TOKEN="fixture-kbl-app")
    assert "fixture-kbl-app" not in str(exc.value)


def test_kbl_tables_are_excluded_from_startup_bootstrap():
    projection = bootstrap_metadata_projection(Base.metadata)
    for table in TABLES:
        assert is_migration_managed(table)
        assert table.name not in projection.tables


@pytest.mark.parametrize("status,code,calls", [
    (429, "PROVIDER_RATE_LIMITED", 1), (503, "PROVIDER_UNAVAILABLE", 2),
    (404, "PROVIDER_HTTP_404", 1), (302, "PROVIDER_HTTP_302", 1),
])
def test_http_distinguishes_rate_limit_transient_and_permanent_error(monkeypatch, status, code, calls):
    monkeypatch.setattr("app.kbl.clients.sleep", lambda _: None)
    transport = Mock()
    transport.get.return_value.status_code = status
    with pytest.raises(KblProviderError, match=code):
        KblClient(transport).seasons()
    assert transport.get.call_count == calls


def test_http_match_request_contract_and_json_validation():
    transport = Mock()
    transport.get.return_value.status_code = 200
    transport.get.return_value.json.return_value = [game()]
    client = KblClient(transport)
    assert client.games(date(2026, 12, 5), date(2027, 4, 11)) == [game()]
    transport.get.assert_called_once_with(
        "https://api.kbl.or.kr/match/list", params={"fromDate": "20261205", "toDate": "20270411"},
        headers=KblClient.HEADERS, timeout=(5, 30), allow_redirects=False,
    )
    transport.get.return_value.json.return_value = {"data": [game()]}
    with pytest.raises(KblProviderError, match="PROVIDER_INVALID_SHAPE"):
        client.games(date(2026, 12, 5), date(2027, 4, 11))
    transport.get.return_value.json.side_effect = ValueError
    with pytest.raises(KblProviderError, match="PROVIDER_INVALID_JSON"):
        client.teams()


def test_http_timeout_retries_once(monkeypatch):
    monkeypatch.setattr("app.kbl.clients.sleep", lambda _: None)
    transport = Mock()
    transport.get.side_effect = requests.Timeout
    with pytest.raises(KblProviderError, match="PROVIDER_TIMEOUT"):
        KblClient(transport).standings()
    assert transport.get.call_count == 2
