from datetime import datetime, timezone
from uuid import uuid4

from alembic import command
import pytest
from sqlalchemy import inspect, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.astrojournal.schemas.observation_record import ObservationRecordUpdate
from app.astrojournal.services.observation_record_service import ObservationRecordService
from scripts.db_migrate import build_alembic_config, run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch


pytestmark = pytest.mark.postgresql_integration
PREVIOUS = "20261203_0015"
REVISION = "20261203_0016"
TABLE = "astro_observation_records"


def _downgrade(engine):
    with engine.connect() as connection:
        config = build_alembic_config()
        config.attributes["connection"] = connection
        command.downgrade(config, PREVIOUS)
        connection.commit()


def _stored_shape(db, record_id):
    return tuple(db.execute(text("""
        SELECT capture_filters IS NULL, jsonb_typeof(capture_filters)
        FROM astro_observation_records
        WHERE id = :id
    """), {"id": record_id}).one())


def test_migration_and_api_preserve_sql_null_not_json_null(
    postgresql_engine, migration_engine_factory,
):
    create_legacy_schema(postgresql_engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(PREVIOUS))
    assert "capture_filters" not in {
        column["name"] for column in inspect(postgresql_engine).get_columns(TABLE)
    }

    legacy_id = str(uuid4())
    captured_at = datetime(2026, 12, 3, tzinfo=timezone.utc)
    with postgresql_engine.begin() as connection:
        file_id = connection.execute(text("""
            INSERT INTO common_files (file_id, original_name)
            VALUES (:sha, 'legacy.jpg') RETURNING id
        """), {"sha": "b" * 64}).scalar_one()
        connection.execute(text("""
            INSERT INTO astro_observation_records (id, file_id, captured_at, memo)
            VALUES (:id, :file_id, :captured_at, 'legacy')
        """), {"id": legacy_id, "file_id": file_id, "captured_at": captured_at})

    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))
    column = next(
        col for col in inspect(postgresql_engine).get_columns(TABLE)
        if col["name"] == "capture_filters"
    )
    assert isinstance(column["type"], JSONB)
    assert column["nullable"] and column["default"] is None

    with Session(postgresql_engine) as db:
        records = ObservationRecordService(db)
        assert _stored_shape(db, legacy_id) == (True, None)
        assert records.get_detail(legacy_id).revision == 1
        recorded = records.update(legacy_id, ObservationRecordUpdate(revision=1, capture_filters=[
            {
                "source": "external",
                "filterId": str(uuid4()),
                "filterType": "SII/OIII",
                "productNameSnapshot": "촬영 당시 필터",
            },
        ]))
        assert recorded.capture_filters[0]["filterType"] == "SII/OIII"
        assert _stored_shape(db, legacy_id) == (False, "array")
        records.update(legacy_id, ObservationRecordUpdate(revision=2, capture_filters=None))
        assert _stored_shape(db, legacy_id) == (True, None)
        records.update(legacy_id, ObservationRecordUpdate(revision=3, capture_filters=[]))
        assert _stored_shape(db, legacy_id) == (False, "array")

    with pytest.raises(DBAPIError, match="Capture filter data exists"):
        _downgrade(postgresql_engine)
    with Session(postgresql_engine) as db:
        assert _stored_shape(db, legacy_id) == (False, "array")
        ObservationRecordService(db).update(
            legacy_id, ObservationRecordUpdate(revision=4, capture_filters=None),
        )
    _downgrade(postgresql_engine)
    with postgresql_engine.connect() as connection:
        assert connection.execute(text("SELECT memo FROM astro_observation_records WHERE id = :id"), {"id": legacy_id}).scalar_one() == "legacy"
