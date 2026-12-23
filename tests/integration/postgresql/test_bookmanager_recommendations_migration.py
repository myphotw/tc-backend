from alembic import command
import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from scripts.db_migrate import build_alembic_config, run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch


pytestmark = pytest.mark.postgresql_integration
PREVIOUS = "20261217_0026"
REVISION = "20261223_0027"
TABLE = "bookmanager_book_recommendations"


def _downgrade(engine):
    # Follow the existing isolated migration integration test pattern.
    with engine.connect() as connection:
        config = build_alembic_config()
        config.attributes["connection"] = connection
        command.downgrade(config, PREVIOUS)
        connection.commit()


def test_recommendations_migration_preserves_existing_books_and_records(postgresql_engine, migration_engine_factory):
    create_legacy_schema(postgresql_engine)
    assert not inspect(postgresql_engine).has_table(TABLE)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(PREVIOUS))
    assert not inspect(postgresql_engine).has_table(TABLE)
    with postgresql_engine.begin() as connection:
        profile_id = connection.execute(text(
            "INSERT INTO bookmanager_profiles (name, deactivated_at) VALUES ('Former', now()) RETURNING id"
        )).scalar_one()
        book_id = connection.execute(text(
            "INSERT INTO bookmanager_books (title, unowned_at, kdc_code) "
            "VALUES ('Existing book', now(), '810') RETURNING id"
        )).scalar_one()
        connection.execute(text(
            "INSERT INTO bookmanager_reading_records (profile_id, book_id, is_read, read_on, rating, review) "
            "VALUES (:profile_id, :book_id, true, '2026-12-15', 4, 'Existing review')"
        ), {"profile_id": profile_id, "book_id": book_id})

    queries = (
        text("SELECT * FROM bookmanager_profiles ORDER BY id"),
        text("SELECT * FROM bookmanager_books ORDER BY id"),
        text("SELECT * FROM bookmanager_reading_records ORDER BY profile_id, book_id"),
    )
    with postgresql_engine.connect() as connection:
        before = [connection.execute(query).all() for query in queries]

    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))
    inspector = inspect(postgresql_engine)
    assert inspector.get_pk_constraint(TABLE)["constrained_columns"] == ["profile_id", "book_id"]
    assert {fk["referred_table"]: fk["options"]["ondelete"] for fk in inspector.get_foreign_keys(TABLE)} == {
        "bookmanager_books": "CASCADE", "bookmanager_profiles": "RESTRICT",
    }
    assert "ix_bookmanager_book_recommendations_book" in {index["name"] for index in inspector.get_indexes(TABLE)}
    columns = {column["name"]: column for column in inspector.get_columns(TABLE)}
    assert set(columns) == {"profile_id", "book_id", "created_at"}
    assert columns["created_at"]["type"].timezone is True and not columns["created_at"]["nullable"]
    with postgresql_engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == REVISION
        assert connection.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar_one() == 0
        assert [connection.execute(query).all() for query in queries] == before

    # The empty expansion can be reversed without touching the existing data.
    _downgrade(postgresql_engine)
    assert not inspect(postgresql_engine).has_table(TABLE)
    with postgresql_engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == PREVIOUS
        assert [connection.execute(query).all() for query in queries] == before

    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))
    # Simulate a recommendation saved before the profile/book were deactivated/removed.
    insert = text(f"INSERT INTO {TABLE} (profile_id, book_id) VALUES (:profile_id, :book_id)")
    keys = {"profile_id": profile_id, "book_id": book_id}
    with postgresql_engine.begin() as connection:
        connection.execute(insert, keys)
    with pytest.raises(IntegrityError):
        with postgresql_engine.begin() as connection:
            connection.execute(insert, keys)
    with pytest.raises(DBAPIError, match="recommendations exist"):
        _downgrade(postgresql_engine)

    with postgresql_engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == REVISION
        assert connection.execute(text(f"SELECT profile_id, book_id FROM {TABLE}")).all() == [(profile_id, book_id)]
        assert [connection.execute(query).all() for query in queries] == before
