from datetime import date, datetime, timezone
import json

from alembic import command
import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.kbl.mapping import map_game, map_season, map_standing
from app.kbl.models import KblGame, KblSeason, KblStanding
from app.kbl.repositories import KblRepository
from scripts.db_migrate import build_alembic_config, run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch
from tests.test_kbl import game, season, standing


pytestmark = pytest.mark.postgresql_integration
PREVIOUS = "20261203_0016"
FOUNDATION = "20261205_0017"
REVISION = "20261205_0018"
TABLES = {"kbl_seasons", "kbl_teams", "kbl_games", "kbl_standings", "kbl_sync_runs"}


def _downgrade(engine, target=PREVIOUS):
    with engine.connect() as connection:
        config = build_alembic_config()
        config.attributes["connection"] = connection
        command.downgrade(config, target)
        connection.commit()


def test_kbl_upgrade_jsonb_composite_upsert_and_guarded_downgrade(postgresql_engine, migration_engine_factory):
    engine = postgresql_engine
    create_legacy_schema(engine)
    assert not TABLES.intersection(inspect(engine).get_table_names())
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))
    assert TABLES.issubset(inspect(engine).get_table_names())
    assert inspect(engine).get_pk_constraint("kbl_games")["constrained_columns"] == ["glkey", "gmkey"]
    raw_col = next(column for column in inspect(engine).get_columns("kbl_games") if column["name"] == "raw")
    assert isinstance(raw_col["type"], JSONB)
    standings_columns = {column["name"]: column for column in inspect(engine).get_columns("kbl_standings")}
    assert isinstance(standings_columns["raw"]["type"], JSONB)
    assert isinstance(standings_columns["last_record"]["type"], JSONB)

    _downgrade(engine)
    assert not TABLES.intersection(inspect(engine).get_table_names())
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))

    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    with Session(engine) as db:
        repo = KblRepository(db)
        repo.upsert(KblSeason, [map_season(season())], fetched_at=now)
        repo.upsert(KblGame, [map_game(game(), "REG-1"), map_game(game("OTHER"), "REG-1")], fetched_at=now)
        db.commit()
        repo.upsert(KblGame, [map_game(game(scoreH=25, isStarted=1), "REG-1")], fetched_at=now)
        db.commit()
        # Keep this test pinned to 0018; the live ORM also maps 0020 columns.
        projection = select(KblGame.glkey, KblGame.gmkey, KblGame.game_date,
                            KblGame.home_score, KblGame.away_score, KblGame.raw)
        rows = db.execute(projection.order_by(KblGame.glkey.desc())).all()
        assert {(row.glkey, row.gmkey) for row in rows} == {("REG-1", "G1"), ("OTHER", "G1")}
        selected = db.execute(projection.where(KblGame.glkey == "REG-1", KblGame.gmkey == "G1")).one()
        assert (selected.game_date, selected.home_score) == (date(2026, 12, 5), 25)
        assert selected.raw["scoreA"] == "" and selected.away_score is None

    with pytest.raises(DBAPIError, match="KBL data exists"):
        _downgrade(engine)
    with Session(engine) as db:
        assert db.scalar(select(KblGame.home_score).where(KblGame.glkey == "REG-1", KblGame.gmkey == "G1")) == 25


def test_kbl_last_record_migrates_legacy_text_and_round_trips_jsonb_array(postgresql_engine, migration_engine_factory):
    engine = postgresql_engine
    create_legacy_schema(engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(FOUNDATION))
    now = datetime(2026, 12, 5, tzinfo=timezone.utc)
    legacy = {"06": '이전 "문자열" \\ 기록', "16": "[9, 8]", "18": None}

    with Session(engine) as db:
        KblRepository(db).upsert(KblSeason, [map_season(season())], fetched_at=now)
        db.execute(text("""
            INSERT INTO kbl_standings (glkey, team_code, rank, win, loss, draw, last_record, raw, fetched_at)
            VALUES ('REG-1', :code, 1, 0, 0, 0, :record, CAST('{}' AS jsonb), :now)
        """), [{"code": code, "record": value, "now": now} for code, value in legacy.items()])
        db.commit()

    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))
    array = [1, 2, 3, 4, 5]
    raw = standing("28", lastRecord=array)
    with Session(engine) as db:
        KblRepository(db).upsert(KblStanding, [map_standing(raw, "REG-1")], fetched_at=now)
        db.commit()
        saved = db.get(KblStanding, ("REG-1", "28"))
        assert saved.last_record == array
        assert saved.raw == raw
        for code, value in legacy.items():
            assert db.get(KblStanding, ("REG-1", code)).last_record == value
        kinds = dict(db.execute(text(
            "SELECT team_code, jsonb_typeof(last_record) FROM kbl_standings"
        )).all())
        assert kinds == {"06": "string", "16": "string", "18": None, "28": "array"}

    _downgrade(engine, FOUNDATION)
    with engine.connect() as connection:
        restored = dict(connection.execute(text("SELECT team_code, last_record FROM kbl_standings")).all())
    assert {code: restored[code] for code in legacy} == legacy
    assert json.loads(restored["28"]) == array
