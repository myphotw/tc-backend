from alembic import command
import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError

from scripts.db_migrate import build_alembic_config, run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch


pytestmark = pytest.mark.postgresql_integration

TABLE = "astro_file_cleanup_requests"
REVISION = "20261125_0012"
PREVIOUS_HEAD = "20261028_0011"
INCOMING_TABLE = "astro_incoming_cleanup_requests"
INCOMING_REVISION = "20261125_0013"


def test_cleanup_request_is_migration_owned_and_reversible(postgresql_engine, migration_engine_factory):
    create_legacy_schema(postgresql_engine)
    assert not inspect(postgresql_engine).has_table(TABLE)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(PREVIOUS_HEAD))
    assert not inspect(postgresql_engine).has_table(TABLE)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))

    inspector = inspect(postgresql_engine)
    assert inspector.get_pk_constraint(TABLE)["constrained_columns"] == ["common_file_id"]
    foreign_key, = inspector.get_foreign_keys(TABLE)
    assert foreign_key["referred_table"] == "common_files"
    columns = {column["name"]: column for column in inspector.get_columns(TABLE)}
    assert set(columns) == {"common_file_id", "token", "ready", "original_path", "preview_path", "thumb_path", "last_error"}
    assert not columns["ready"]["nullable"] and columns["ready"]["default"] == "false"

    with postgresql_engine.begin() as connection:
        file_id = connection.execute(text("""
            INSERT INTO common_files (file_id, original_name)
            VALUES (:sha, 'fixture.jpg') RETURNING id
        """), {"sha": "a" * 64}).scalar_one()
        connection.execute(text("""
            INSERT INTO astro_file_cleanup_requests (common_file_id, token, ready, original_path)
            VALUES (:file_id, 'test-token', TRUE, 'original/fixture.jpg')
        """), {"file_id": file_id})
    with pytest.raises(DBAPIError, match="Drain AstroJournal file cleanup requests"):
        _downgrade(postgresql_engine, PREVIOUS_HEAD)
    with postgresql_engine.begin() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == REVISION
        assert connection.execute(text("SELECT count(*) FROM astro_file_cleanup_requests")).scalar_one() == 1
        connection.execute(text("DELETE FROM astro_file_cleanup_requests"))

    _downgrade(postgresql_engine, PREVIOUS_HEAD)
    assert not inspect(postgresql_engine).has_table(TABLE)


def test_reset_incoming_cleanup_blocks_downgrade_while_requests_remain(postgresql_engine, migration_engine_factory):
    create_legacy_schema(postgresql_engine)
    assert not inspect(postgresql_engine).has_table(INCOMING_TABLE)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(INCOMING_REVISION))
    assert inspect(postgresql_engine).get_pk_constraint(INCOMING_TABLE)["constrained_columns"] == ["upload_job_id"]

    with postgresql_engine.begin() as connection:
        connection.execute(text("""
            INSERT INTO astro_incoming_cleanup_requests (upload_job_id, incoming_path)
            VALUES ('removed-job', 'incoming/fixture.jpg')
        """))
    with pytest.raises(DBAPIError, match="Drain AstroJournal incoming cleanup requests"):
        _downgrade(postgresql_engine, REVISION)
    with postgresql_engine.begin() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == INCOMING_REVISION
        assert connection.execute(text("SELECT incoming_path FROM astro_incoming_cleanup_requests")).scalar_one() == "incoming/fixture.jpg"
        connection.execute(text("DELETE FROM astro_incoming_cleanup_requests"))
    _downgrade(postgresql_engine, REVISION)
    assert not inspect(postgresql_engine).has_table(INCOMING_TABLE)
    assert inspect(postgresql_engine).has_table(TABLE)


def _downgrade(postgresql_engine, target):
    with postgresql_engine.connect() as connection:
        config = build_alembic_config()
        config.attributes["connection"] = connection
        command.downgrade(config, target)
        connection.commit()
