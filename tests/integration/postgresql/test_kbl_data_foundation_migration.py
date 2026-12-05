from datetime import date, datetime, timezone

from alembic import command
import pytest
from sqlalchemy import inspect, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.kbl.mapping import map_game, map_season
from app.kbl.models import KblGame, KblSeason
from app.kbl.repositories import KblRepository
from scripts.db_migrate import build_alembic_config, run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch
from tests.test_kbl import game, season


pytestmark = pytest.mark.postgresql_integration
PREVIOUS = "20261203_0016"
REVISION = "20261205_0017"
TABLES = {"kbl_seasons", "kbl_teams", "kbl_games", "kbl_standings", "kbl_sync_runs"}


def _downgrade(engine):
    with engine.connect() as connection:
        config = build_alembic_config()
        config.attributes["connection"] = connection
        command.downgrade(config, PREVIOUS)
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
        rows = db.scalars(select(KblGame).order_by(KblGame.glkey.desc())).all()
        assert {(row.glkey, row.gmkey) for row in rows} == {("REG-1", "G1"), ("OTHER", "G1")}
        selected = db.get(KblGame, ("REG-1", "G1"))
        assert (selected.game_date, selected.home_score) == (date(2026, 12, 5), 25)
        assert selected.raw["scoreA"] == "" and selected.away_score is None

    with pytest.raises(DBAPIError, match="KBL data exists"):
        _downgrade(engine)
    with Session(engine) as db:
        assert db.get(KblGame, ("REG-1", "G1")).home_score == 25
