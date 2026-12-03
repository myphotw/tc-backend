from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from alembic import command
import pytest
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from app.astrojournal.models.equipment_filter import AstroEquipmentExternalFilterLink
from app.astrojournal.schemas.equipment import EquipmentCreate
from app.astrojournal.schemas.external_filter import ExternalFilterCreate
from app.astrojournal.services.equipment_filter_service import EquipmentFilterService
from app.astrojournal.services.equipment_service import EquipmentService
from app.astrojournal.services.external_filter_service import ExternalFilterService
from app.common.models.change_event import CommonChangeEvent
from scripts.db_migrate import build_alembic_config, run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch


pytestmark = pytest.mark.postgresql_integration
PREVIOUS = "20261203_0014"
REVISION = "20261203_0015"
BUILTINS = "astro_equipment_builtin_filters"
LINKS = "astro_equipment_external_filter_links"


@pytest.fixture
def migrated(postgresql_engine, migration_engine_factory):
    create_legacy_schema(postgresql_engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(PREVIOUS))
    assert not inspect(postgresql_engine).has_table(BUILTINS)
    assert not inspect(postgresql_engine).has_table(LINKS)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))
    return postgresql_engine


def _downgrade(engine):
    with engine.connect() as connection:
        config = build_alembic_config()
        config.attributes["connection"] = connection
        command.downgrade(config, PREVIOUS)
        connection.commit()


def test_migration_foreign_keys_active_uniqueness_and_empty_downgrade(migrated):
    inspector = inspect(migrated)
    for table, foreign_tables, index_name in (
        (BUILTINS, {"astro_equipment"}, "uq_astro_equipment_builtin_filters_active"),
        (LINKS, {"astro_equipment", "astro_external_filters"}, "uq_astro_equipment_external_filter_links_active"),
    ):
        assert {fk["referred_table"] for fk in inspector.get_foreign_keys(table)} == foreign_tables
        assert inspector.get_pk_constraint(table)["constrained_columns"] == ["id"]
        index = next(index for index in inspector.get_indexes(table) if index["name"] == index_name)
        assert index["unique"]
        assert "deleted_at IS NULL" in index["dialect_options"]["postgresql_where"]
    _downgrade(migrated)
    assert not inspect(migrated).has_table(BUILTINS)
    assert not inspect(migrated).has_table(LINKS)
    assert inspect(migrated).has_table("astro_external_filters")


def test_concurrent_attach_replay_and_downgrade_guard(migrated):
    with Session(migrated) as db:
        equipment_id = str(EquipmentService(db).create(EquipmentCreate(
            id=uuid4(), name="test", kind="smartTelescope", purpose="imaging",
        )).id)
        external_filter_id = str(ExternalFilterService(db).create(
            ExternalFilterCreate(filter_type="Hα/OIII", product_name="test"),
        ).id)
    key = str(uuid4())
    barrier = Barrier(2)

    def attach():
        with Session(migrated) as db:
            barrier.wait(timeout=10)
            return str(EquipmentFilterService(db).attach(equipment_id, external_filter_id, key).id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.submit(attach), pool.submit(attach)
        link_id = left.result(timeout=20)
        assert right.result(timeout=20) == link_id
    with Session(migrated) as db:
        creates = list(db.scalars(select(CommonChangeEvent).where(
            CommonChangeEvent.resource_type == "EquipmentExternalFilterLink",
            CommonChangeEvent.resource_id == link_id,
        )))
        assert [(event.operation, event.revision) for event in creates] == [("CREATE", 1)]
        ExternalFilterService(db).soft_delete(external_filter_id, expected_revision=1)
        assert db.get(AstroEquipmentExternalFilterLink, link_id).deleted_at is not None
    with pytest.raises(DBAPIError, match="Equipment filter data exists"):
        _downgrade(migrated)
    with migrated.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == REVISION
