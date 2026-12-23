from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

import pytest
from sqlalchemy import inspect, text

from migrations.baseline import DatabaseState
from scripts import db_migrate
from tests.integration.postgresql.support import (
    create_legacy_schema,
    public_catalog_snapshot,
    release_migration_lock,
    run_with_engine_patch,
    try_migration_lock,
)


pytestmark = pytest.mark.postgresql_integration


def _assert_unlocked(connection):
    assert try_migration_lock(connection, db_migrate.TC_BACKEND_MIGRATION_LOCK_KEY)
    assert release_migration_lock(connection, db_migrate.TC_BACKEND_MIGRATION_LOCK_KEY)


def test_bootstrap_empty_reaches_head_with_both_schema_owners(empty_bootstrap_database):
    name, factory = empty_bootstrap_database
    config = db_migrate.build_alembic_config()
    with factory().connect() as connection:
        assert public_catalog_snapshot(connection) == ()

    run_with_engine_patch(factory, lambda: db_migrate.run_bootstrap_empty(name))

    with factory().connect() as connection:
        assessment = db_migrate.assess_database(config, connection)
        assert assessment.state is DatabaseState.VERSIONED
        assert assessment.current_revisions == (db_migrate.script_head(config),)
        assert not assessment.fingerprint_mismatches
        inspector = inspect(connection)
        assert inspector.has_table("common_files", schema="public")
        assert inspector.has_table("astro_equipment", schema="public")
        assert inspector.has_table("bookmanager_books", schema="public")
        assert inspector.has_table("bookmanager_book_recommendations", schema="public")
        assert inspector.get_pk_constraint("bookmanager_book_recommendations")["constrained_columns"] == [
            "profile_id", "book_id",
        ]
        assert connection.execute(text("SELECT count(*) FROM bookmanager_book_recommendations")).scalar_one() == 0
        countries = connection.execute(text(
            "SELECT name FROM bookmanager_original_countries WHERE is_active"
        )).scalars().all()
        assert set(countries) == {
            "대한민국", "일본", "중국", "대만", "미국", "영국", "프랑스", "독일",
            "러시아", "이탈리아", "스페인", "캐나다", "호주", "인도", "스웨덴", "네덜란드",
        }
        assert connection.execute(text(
            "SELECT count(*) FROM bookmanager_kdc_classifications WHERE is_active"
        )).scalar_one() == 887
        assert "capture_filters" in {
            column["name"] for column in inspector.get_columns(
                "astro_observation_records", schema="public",
            )
        }
        _assert_unlocked(connection)


def test_bootstrap_refuses_mismatched_database_confirmation(
    postgresql_engine, migration_engine_factory,
):
    with pytest.raises(db_migrate.MigrationVerificationError, match="--confirm-database"):
        run_with_engine_patch(
            migration_engine_factory,
            lambda: db_migrate.run_bootstrap_empty(f"{postgresql_engine.url.database}_wrong"),
        )

    with postgresql_engine.connect() as connection:
        assert public_catalog_snapshot(connection) == ()
        _assert_unlocked(connection)


@pytest.mark.parametrize(
    ("setup", "expected_error"),
    (
        ("unrelated", "INVALID_AMBIGUOUS"),
        ("legacy", "LEGACY_UNVERSIONED"),
        ("versioned", "VERSIONED"),
        ("nonpublic", r"existing relation tc_test_guard\.authorization"),
    ),
)
def test_bootstrap_refuses_existing_schema_without_mutation(
    setup, expected_error, postgresql_engine, migration_engine_factory,
):
    if setup == "unrelated":
        with postgresql_engine.begin() as connection:
            connection.execute(text("CREATE TABLE public.unrelated (id integer)"))
    if setup in {"legacy", "versioned"}:
        create_legacy_schema(postgresql_engine)
    if setup == "versioned":
        run_with_engine_patch(migration_engine_factory, db_migrate.run_stamp_baseline)

    with postgresql_engine.connect() as connection:
        before = public_catalog_snapshot(connection)

    with pytest.raises(db_migrate.MigrationVerificationError, match=expected_error):
        run_with_engine_patch(
            migration_engine_factory,
            lambda: db_migrate.run_bootstrap_empty(postgresql_engine.url.database),
        )

    with postgresql_engine.connect() as connection:
        assert public_catalog_snapshot(connection) == before
        _assert_unlocked(connection)


def test_failed_fingerprint_rolls_back_before_stamp_or_upgrade(empty_bootstrap_database):
    name, factory = empty_bootstrap_database
    with (
        patch("migrations.baseline.evaluate_baseline_fingerprint", return_value=("forced mismatch",)),
        patch("scripts.db_migrate.command.stamp") as stamp,
        patch("scripts.db_migrate.command.upgrade") as upgrade,
        pytest.raises(db_migrate.MigrationVerificationError, match="forced mismatch"),
    ):
        run_with_engine_patch(factory, lambda: db_migrate.run_bootstrap_empty(name))

    stamp.assert_not_called()
    upgrade.assert_not_called()
    with factory().connect() as connection:
        assert public_catalog_snapshot(connection) == ()
        _assert_unlocked(connection)


def test_upgrade_failure_preserves_verified_baseline_and_releases_lock(empty_bootstrap_database):
    name, factory = empty_bootstrap_database
    with (
        patch("scripts.db_migrate.command.upgrade", side_effect=RuntimeError("upgrade failed")),
        pytest.raises(RuntimeError, match="upgrade failed"),
    ):
        run_with_engine_patch(factory, lambda: db_migrate.run_bootstrap_empty(name))

    with factory().connect() as connection:
        assessment = db_migrate.assess_database(db_migrate.build_alembic_config(), connection)
        assert assessment.state is DatabaseState.VERSIONED
        assert assessment.current_revisions == (db_migrate.BASELINE_REVISION,)
        assert not inspect(connection).has_table("astro_equipment", schema="public")
        _assert_unlocked(connection)


def test_only_one_concurrent_bootstrap_runs_even_after_baseline_commit(empty_bootstrap_database):
    name, factory = empty_bootstrap_database
    baseline_committed = Event()
    continue_upgrade = Event()
    real_upgrade = db_migrate._upgrade_on_locked_connection

    def pause_before_upgrade(config, connection, head):
        assert not connection.in_transaction()
        baseline_committed.set()
        if not continue_upgrade.wait(timeout=15):
            raise TimeoutError("concurrent bootstrap test did not release the upgrade")
        real_upgrade(config, connection, head)

    with (
        patch("scripts.db_migrate.create_migration_engine", side_effect=factory),
        patch("scripts.db_migrate._upgrade_on_locked_connection", side_effect=pause_before_upgrade),
        ThreadPoolExecutor(max_workers=1) as runner,
    ):
        first = runner.submit(db_migrate.run_bootstrap_empty, name)
        try:
            assert baseline_committed.wait(timeout=15)
            with pytest.raises(db_migrate.MigrationLockUnavailable):
                db_migrate.run_bootstrap_empty(name)
        finally:
            continue_upgrade.set()
        first.result(timeout=45)
        with pytest.raises(db_migrate.MigrationVerificationError, match="VERSIONED"):
            db_migrate.run_bootstrap_empty(name)
