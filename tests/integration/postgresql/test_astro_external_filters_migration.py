from datetime import datetime, timezone

from alembic import command
import pytest
from sqlalchemy import inspect, Text, text
from sqlalchemy.exc import DBAPIError

from scripts.db_migrate import build_alembic_config, run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch


pytestmark = pytest.mark.postgresql_integration

TABLE = "astro_external_filters"
PREVIOUS_HEAD = "20261125_0013"
REVISION = "20261203_0014"


def _upgrade(postgresql_engine, migration_engine_factory):
    create_legacy_schema(postgresql_engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(PREVIOUS_HEAD))
    assert not inspect(postgresql_engine).has_table(TABLE)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))


def _downgrade(postgresql_engine):
    with postgresql_engine.connect() as connection:
        config = build_alembic_config()
        config.attributes["connection"] = connection
        command.downgrade(config, PREVIOUS_HEAD)
        connection.commit()


def test_external_filter_migration_adds_text_and_reverts_empty_table(postgresql_engine, migration_engine_factory):
    _upgrade(postgresql_engine, migration_engine_factory)
    inspector = inspect(postgresql_engine)
    columns = {column["name"]: column for column in inspector.get_columns(TABLE)}
    assert set(columns) == {"id", "filter_type", "product_name", "revision", "created_at", "updated_at", "deleted_at"}
    assert isinstance(columns["filter_type"]["type"], Text)
    assert not columns["filter_type"]["nullable"]
    assert columns["deleted_at"]["nullable"]
    assert inspector.get_check_constraints(TABLE) == []
    assert inspector.get_pk_constraint(TABLE)["constrained_columns"] == ["id"]
    assert "ix_astro_external_filters_active_order" in {index["name"] for index in inspector.get_indexes(TABLE)}
    _downgrade(postgresql_engine)
    assert not inspect(postgresql_engine).has_table(TABLE)
    assert inspect(postgresql_engine).has_table("astro_incoming_cleanup_requests")


def test_downgrade_preserves_deleted_external_filter_rows(postgresql_engine, migration_engine_factory):
    _upgrade(postgresql_engine, migration_engine_factory)
    filter_id = "00000000-0000-0000-0000-000000000001"
    created_at = datetime(2026, 12, 3, tzinfo=timezone.utc)
    deleted_at = datetime(2026, 12, 3, 1, tzinfo=timezone.utc)
    # Seed the tombstone using only the schema available at revision 0014.
    with postgresql_engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO astro_external_filters
                (id, filter_type, product_name, revision, created_at, updated_at, deleted_at)
            VALUES (:id, :filter_type, :product_name, 2, :created_at, :deleted_at, :deleted_at)
        """), {
            "id": filter_id,
            "filter_type": "Hα/OIII",
            "product_name": "제품명",
            "created_at": created_at,
            "deleted_at": deleted_at,
        })

    with pytest.raises(DBAPIError, match="External filter data exists"):
        _downgrade(postgresql_engine)

    with postgresql_engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == REVISION
        assert tuple(connection.execute(text("""
            SELECT id, filter_type, product_name, revision, created_at, updated_at, deleted_at
            FROM astro_external_filters WHERE deleted_at IS NOT NULL
        """)).one()) == (filter_id, "Hα/OIII", "제품명", 2, created_at, deleted_at, deleted_at)
