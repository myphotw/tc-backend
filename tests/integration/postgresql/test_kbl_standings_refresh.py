from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.kbl.clients import KblProviderError
from app.kbl.mapping import map_season, map_team
from app.kbl.models import KblGame, KblPushEvent, KblSeason, KblStanding, KblSyncRun, KblTeam
from app.kbl.repositories import KblRepository
from app.kbl.standings_refresh import refresh_standings
from app.kbl.sync_lock import KBL_STANDINGS_LOCK, try_kbl_standings_xact_lock, try_kbl_sync_lock
from scripts.db_migrate import run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch
from tests.test_kbl import season, standing


pytestmark = pytest.mark.postgresql_integration
NOW = datetime(2026, 12, 6, 14, tzinfo=timezone.utc)


@pytest.fixture
def standings_db(postgresql_engine, migration_engine_factory):
    create_legacy_schema(postgresql_engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade("20261213_0021"))
    with Session(postgresql_engine) as db, db.begin():
        repo = KblRepository(db)
        fetched_at = NOW - timedelta(hours=1)
        repo.upsert(KblSeason, [map_season(season())], fetched_at=fetched_at)
        repo.upsert(KblTeam, [
            map_team(dict(teamCode=code, teamCodeD=d_code, teamName=code, teamNameFull=code))
            for code, d_code in (("06", "18"), ("16", "28"))
        ], fetched_at=fetched_at)
    return postgresql_engine


def test_standings_session_lock_covers_http_without_open_transaction(standings_db):
    engine = standings_db
    client, contender = Mock(), Mock()

    def provider():
        with engine.begin() as connection:
            state, transaction_start = connection.execute(text("""
                SELECT a.state, a.xact_start FROM pg_locks l
                JOIN pg_stat_activity a ON a.pid = l.pid
                WHERE l.locktype = 'advisory' AND l.granted AND l.objsubid = 1
                  AND l.classid::bigint = :upper AND l.objid::bigint = :lower
            """), {"upper": KBL_STANDINGS_LOCK >> 32, "lower": KBL_STANDINGS_LOCK & 0xFFFFFFFF}).one()
            assert state == "idle" and transaction_start is None
            assert try_kbl_sync_lock(connection)
            assert not try_kbl_standings_xact_lock(connection)
        assert refresh_standings(
            engine, contender, trigger="manual", clock=lambda: NOW,
        ).status == "BUSY"
        contender.standings.assert_not_called()
        with Session(engine) as db:
            assert db.scalar(select(KblSyncRun.status)) == "RUNNING"
            assert db.scalars(select(KblStanding)).all() == []
        return [standing("06"), standing("16", lastRecord=[1, 2])]

    client.standings.side_effect = provider
    result = refresh_standings(engine, client, trigger="scheduled", clock=lambda: NOW)
    assert result.status == "SUCCESS"
    assert [row.rank for row in result.rows] == [2, 2]
    with engine.begin() as connection:
        assert try_kbl_standings_xact_lock(connection)
    assert refresh_standings(
        engine, contender, trigger="scheduled", clock=lambda: NOW + timedelta(minutes=10),
    ).status == "ALREADY_ATTEMPTED"
    contender.standings.assert_not_called()
    with Session(engine) as db:
        assert len(db.scalars(select(KblStanding)).all()) == 2
        assert db.scalars(select(KblGame)).all() == []
        assert db.scalars(select(KblPushEvent)).all() == []


def test_failed_scheduled_attempt_preserves_snapshot_and_survives_restart(standings_db):
    engine = standings_db
    client = Mock()
    client.standings.return_value = [standing("06", win=8), standing("16", win=7)]
    assert refresh_standings(
        engine, client, trigger="manual", clock=lambda: NOW - timedelta(minutes=10),
    ).status == "SUCCESS"
    client.standings.side_effect = KblProviderError("PROVIDER_TIMEOUT")
    assert refresh_standings(engine, client, trigger="scheduled", clock=lambda: NOW).status == "FAILED"
    assert refresh_standings(
        engine, client, trigger="scheduled", clock=lambda: NOW + timedelta(minutes=10),
    ).status == "ALREADY_ATTEMPTED"
    assert refresh_standings(
        engine, client, trigger="manual", clock=lambda: NOW + timedelta(minutes=1),
    ).status == "COOLDOWN"
    assert client.standings.call_count == 2
    with Session(engine) as db:
        assert db.get(KblStanding, ("REG-1", "06")).win == 8
        assert db.scalars(select(KblSyncRun.status).order_by(KblSyncRun.id)).all() == ["SUCCESS", "FAILED"]
        assert KblRepository(db).sync_status() == (None, None)


def test_abandoned_attempt_still_fences_same_scheduled_day(standings_db):
    engine = standings_db
    client = Mock()
    client.standings.side_effect = KeyboardInterrupt
    with pytest.raises(KeyboardInterrupt):
        refresh_standings(engine, client, trigger="scheduled", clock=lambda: NOW)
    assert refresh_standings(
        engine, client, trigger="scheduled", clock=lambda: NOW + timedelta(minutes=20),
    ).status == "ALREADY_ATTEMPTED"
    assert client.standings.call_count == 1
    with Session(engine) as db:
        assert db.scalar(select(KblSyncRun.status)) == "RUNNING"
        assert db.scalars(select(KblStanding)).all() == []


def test_standings_db_write_failure_rolls_back_before_recording_failure(standings_db, monkeypatch):
    engine = standings_db
    client = Mock()
    client.standings.return_value = [standing("06", win=8), standing("16", win=7)]
    assert refresh_standings(
        engine, client, trigger="manual", clock=lambda: NOW - timedelta(minutes=10),
    ).status == "SUCCESS"
    upsert = KblRepository.upsert

    def fail_after_write(repo, model, rows, **kwargs):
        upsert(repo, model, rows, **kwargs)
        if model is KblStanding:
            raise SQLAlchemyError("simulated write failure")

    client.standings.return_value = [standing("06", win=10), standing("16", win=11)]
    monkeypatch.setattr(KblRepository, "upsert", fail_after_write)
    result = refresh_standings(engine, client, trigger="scheduled", clock=lambda: NOW)
    assert result.reason == "DATABASE_WRITE_FAILED"
    with Session(engine) as db:
        assert db.get(KblStanding, ("REG-1", "06")).win == 8
        assert db.scalars(select(KblSyncRun.status).order_by(KblSyncRun.id)).all() == ["SUCCESS", "FAILED"]


@pytest.mark.parametrize("partial", [
    [standing("06", win=10)],
    [standing("06", win=10), standing("28", win=11)],
])
def test_incomplete_club_set_does_not_change_any_committed_rank(standings_db, partial):
    engine = standings_db
    client = Mock()
    first_time = NOW - timedelta(minutes=10)
    client.standings.return_value = [standing("06", win=8), standing("16", win=7)]
    assert refresh_standings(engine, client, trigger="manual", clock=lambda: first_time).status == "SUCCESS"
    with Session(engine) as db:
        before = [(row.team_code, row.rank, row.win, row.raw, row.fetched_at)
                  for row in KblRepository(db).standings("REG-1")]

    client.standings.return_value = partial
    result = refresh_standings(engine, client, trigger="scheduled", clock=lambda: NOW)
    assert (result.status, result.reason) == ("FAILED", "STANDINGS_TEAM_SET_MISMATCH")
    with Session(engine) as db:
        after = [(row.team_code, row.rank, row.win, row.raw, row.fetched_at)
                 for row in KblRepository(db).standings("REG-1")]
        assert after == before
