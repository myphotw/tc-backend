from datetime import datetime, timezone
from uuid import uuid4

from alembic import command
import pytest
from sqlalchemy import Uuid, inspect, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.kbl.models import KblDeviceInstallation, KblTeam
from app.kbl.repositories import KblInstallationIdConflict, KblRepository
from scripts.db_migrate import build_alembic_config, run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch


pytestmark = pytest.mark.postgresql_integration
PREVIOUS = "20261205_0018"
REVISION = "20261206_0019"
TABLE = "kbl_device_installations"


def _downgrade(engine):
    with engine.begin() as connection:
        config = build_alembic_config()
        config.attributes["connection"] = connection
        command.downgrade(config, PREVIOUS)


def test_device_migration_upgrade_upsert_and_guarded_downgrade(postgresql_engine, migration_engine_factory):
    engine = postgresql_engine
    create_legacy_schema(engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(PREVIOUS))
    tables_before = set(inspect(engine).get_table_names())
    assert TABLE not in tables_before
    with Session(engine) as db, db.begin():
        db.add(KblTeam(team_code="06", name="Fixture", full_name="Fixture team", raw={"existing": True},
                       fetched_at=datetime.now(timezone.utc)))

    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))
    schema = inspect(engine)
    assert set(schema.get_table_names()) == tables_before | {TABLE}
    columns = {column["name"]: column for column in schema.get_columns(TABLE)}
    assert set(columns) == {
        "device_id", "installation_id", "favorite_team_codes", "notifications_enabled", "app_version",
        "created_at", "updated_at", "last_seen_at",
    }
    assert all(not column["nullable"] for column in columns.values())
    assert isinstance(columns["device_id"]["type"], Uuid)
    assert isinstance(columns["favorite_team_codes"]["type"], JSONB)
    assert all(columns[field]["type"].timezone for field in ("created_at", "updated_at", "last_seen_at"))
    assert schema.get_pk_constraint(TABLE)["constrained_columns"] == ["device_id"]
    assert any(
        constraint["name"] == "uq_kbl_device_installations_installation_id"
        and constraint["column_names"] == ["installation_id"]
        for constraint in schema.get_unique_constraints(TABLE)
    )

    _downgrade(engine)
    assert set(inspect(engine).get_table_names()) == tables_before
    with engine.connect() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == PREVIOUS
    with Session(engine) as db:
        assert db.get(KblTeam, "06").raw == {"existing": True}

    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))
    first_device, second_device = uuid4(), uuid4()
    initial_fid = "c0123456789abcdefghijk"
    rotated_fid = "d0123456789abcdefghijk"
    values = {"favorite_team_codes": ["06"], "notifications_enabled": False, "app_version": "1.0.0"}
    with Session(engine) as db, db.begin():
        created_at = KblRepository(db).upsert_device_installation(
            device_id=first_device, installation_id=initial_fid, **values,
        )
    with Session(engine) as db, db.begin():
        updated_at = KblRepository(db).upsert_device_installation(
            device_id=first_device, installation_id=rotated_fid, **values,
        )
    with pytest.raises(KblInstallationIdConflict), Session(engine) as db, db.begin():
        KblRepository(db).upsert_device_installation(
            device_id=second_device, installation_id=rotated_fid, **values,
        )
    with pytest.raises(DBAPIError, match="KBL device installation data exists"):
        _downgrade(engine)
    with Session(engine) as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == REVISION
        row = db.get(KblDeviceInstallation, first_device)
        assert row.installation_id == rotated_fid
        assert row.favorite_team_codes == ["06"] and row.notifications_enabled is False
        assert row.created_at == created_at
        assert row.updated_at == row.last_seen_at == updated_at
        assert db.get(KblDeviceInstallation, second_device) is None
        assert db.get(KblTeam, "06").raw == {"existing": True}
