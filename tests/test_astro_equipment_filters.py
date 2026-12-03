from datetime import datetime, timezone
from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.astrojournal.models.equipment import AstroEquipment
from app.astrojournal.schemas.equipment import EquipmentCreate
from app.astrojournal.schemas.equipment_filter import BuiltInFilterCreate, BuiltInFilterUpdate
from app.astrojournal.schemas.external_filter import ExternalFilterCreate, ExternalFilterUpdate
from app.astrojournal.services.equipment_filter_service import EquipmentFilterService
from app.astrojournal.services.equipment_service import EquipmentService
from app.astrojournal.services.external_filter_service import ExternalFilterService
from app.common.model_registry import Base
from app.common.repositories.change_event_repository import ChangeEventRepository
from app.common.schema_sync import bootstrap_metadata_projection
from app.common.services.changes_service import ChangesService
from app.main import app


@pytest.fixture
def db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            yield session
    finally:
        engine.dispose()


def _equipment(db, *, is_active=True):
    return str(EquipmentService(db).create(EquipmentCreate(
        id=uuid4(), name="test", kind="smartTelescope", purpose="imaging", is_active=is_active,
    )).id)


def _master(db):
    return str(ExternalFilterService(db).create(
        ExternalFilterCreate(filter_type="Hα/OIII", product_name="Shared filter"),
    ).id)


def _key():
    return str(uuid4())


def _builtin(service, equipment, *, key=None):
    return service.create_builtin(
        equipment, BuiltInFilterCreate(filter_type="IR-cut", product_name=" Built-in "), key or _key(),
    )


def test_builtin_scope_revisions_replay_and_pull(db):
    a, b = _equipment(db), _equipment(db)
    service, key = EquipmentFilterService(db), _key()
    original = _builtin(service, a, key=key)
    filter_id = str(original.id)
    assert filter_id != key
    assert service.get_builtin(a, filter_id).product_name == "Built-in"
    assert service.list_builtins(a)[0].id == original.id
    assert _builtin(service, a, key=key).id == original.id
    with pytest.raises(HTTPException) as duplicate:
        _builtin(service, a)
    assert duplicate.value.status_code == 409
    assert _builtin(service, b).id != original.id
    for access in (
        lambda: service.get_builtin(b, filter_id),
        lambda: service.update_builtin(b, filter_id, BuiltInFilterUpdate(expected_revision=1, product_name="bad")),
        lambda: service.delete_builtin(b, filter_id, 1),
    ):
        with pytest.raises(HTTPException) as missing:
            access()
        assert missing.value.status_code == 404
    updated = service.update_builtin(a, filter_id, BuiltInFilterUpdate(expected_revision=1, filter_type="SII/OIII"))
    assert updated.revision == 2 and updated.product_name == "Built-in"
    assert service.pull_builtin(filter_id).filter_type == "SII/OIII"
    with pytest.raises(HTTPException) as stale:
        service.delete_builtin(a, filter_id, 1)
    assert stale.value.detail["current_revision"] == 2
    deleted = service.delete_builtin(a, filter_id, 2)
    assert deleted.deleted_at and deleted.revision == 3
    assert service.delete_builtin(a, filter_id, 2).revision == 3
    assert service.pull_builtin(filter_id).deleted_at
    assert service.list_builtins(a) == []
    with pytest.raises(HTTPException) as tombstone:
        _builtin(service, a, key=key)
    assert tombstone.value.detail["code"] == "RESOURCE_TOMBSTONED"
    events = ChangesService(db).list_changes(service_name="AstroJournal").items
    assert [(e.operation, e.revision, e.tombstone) for e in events if e.resource_id == filter_id] == [
        ("CREATE", 1, False), ("UPDATE", 2, False), ("DELETE", 3, True),
    ]


def test_links_available_and_reattachment(db):
    a, b, c = _equipment(db), _equipment(db), _equipment(db)
    master = _master(db)
    service, key = EquipmentFilterService(db), _key()
    built_in_a, _ = _builtin(service, a), _builtin(service, c)
    a_link = service.attach(a, master, key)
    b_link = service.attach(b, master, _key())
    assert a_link.id != b_link.id
    assert service.attach(a, master, key).id == a_link.id
    with pytest.raises(HTTPException) as duplicate:
        service.attach(a, master, _key())
    assert duplicate.value.detail["resource_id"] == str(a_link.id)
    assert service.list_links(a)[0].id == a_link.id
    assert [(f.source, str(f.filter_id)) for f in service.available(a)] == [
        ("built_in", str(built_in_a.id)), ("external", master),
    ]
    assert [f.source for f in service.available(b)] == ["external"]
    assert [f.source for f in service.available(c)] == ["built_in"]
    ExternalFilterService(db).update(master, ExternalFilterUpdate(expected_revision=1, product_name="Renamed"))
    assert service.available(a)[1].product_name == "Renamed"
    service.detach(a, str(a_link.id), 1)
    assert [f.source for f in service.available(a)] == ["built_in"]
    assert service.pull_link(str(a_link.id)).deleted_at is not None
    with pytest.raises(HTTPException) as tombstone:
        service.attach(a, master, key)
    assert tombstone.value.detail["code"] == "RESOURCE_TOMBSTONED"
    replacement = service.attach(a, master, _key())
    assert replacement.id != a_link.id
    service.detach(a, str(a_link.id), 1)
    assert service.pull_link(str(replacement.id)).deleted_at is None


def test_deleted_parents_and_inactive_equipment(db):
    deleted, inactive, active = _equipment(db), _equipment(db, is_active=False), _equipment(db)
    master = _master(db)
    valid_master = _master(db)
    EquipmentService(db).soft_delete(deleted, expected_revision=1)
    ExternalFilterService(db).soft_delete(master, expected_revision=1)
    service = EquipmentFilterService(db)
    for mutation, status in (
        (lambda: _builtin(service, deleted), 404),
        (lambda: _builtin(service, _key()), 404),
        (lambda: service.attach(deleted, valid_master, _key()), 404),
        (lambda: service.attach(active, master, _key()), 404),
        (lambda: service.attach(active, _key(), _key()), 404),
        (lambda: service.attach(inactive, valid_master, _key()), 422),
    ):
        with pytest.raises(HTTPException) as error:
            mutation()
        assert error.value.status_code == status
    assert service.available(inactive) == []


def test_unreconciled_children_do_not_leak_under_an_already_deleted_equipment(db):
    equipment, master = _equipment(db), _master(db)
    service = EquipmentFilterService(db)
    built_in = _builtin(service, equipment)
    link = service.attach(equipment, master, _key())
    db.get(AstroEquipment, equipment).deleted_at = datetime.now(timezone.utc)
    db.commit()
    for read in (
        lambda: service.available(equipment),
        lambda: service.pull_builtin(str(built_in.id)),
        lambda: service.pull_link(str(link.id)),
    ):
        with pytest.raises(HTTPException) as not_found:
            read()
        assert not_found.value.status_code == 404


def test_external_and_equipment_deletions_keep_scope_and_emit_tombstones(db):
    a, b = _equipment(db), _equipment(db)
    master = _master(db)
    service = EquipmentFilterService(db)
    built_in = _builtin(service, a)
    a_link, b_link = service.attach(a, master, _key()), service.attach(b, master, _key())
    EquipmentService(db).soft_delete(a, expected_revision=1)
    assert service.pull_builtin(str(built_in.id)).deleted_at
    assert service.pull_link(str(a_link.id)).deleted_at
    assert service.pull_link(str(b_link.id)).deleted_at is None
    assert ExternalFilterService(db).get(master).revision == 1
    c = _equipment(db)
    independent = _builtin(service, c)
    c_link = service.attach(c, master, _key())
    ExternalFilterService(db).soft_delete(master, expected_revision=1)
    assert EquipmentService(db).get(b).revision == 1
    assert service.available(b) == []
    assert [f.filter_id for f in service.available(c)] == [independent.id]
    for link in (a_link, b_link, c_link):
        removed = service.pull_link(str(link.id))
        assert removed.deleted_at and removed.revision == 2
    feed = ChangesService(db)
    first = feed.list_changes(service_name="AstroJournal", limit=2)
    rest = feed.list_changes(service_name="AstroJournal", cursor=first.next_cursor)
    tombstones = [e for e in first.items + rest.items if e.tombstone]
    for row, resource in [
        (built_in, "EquipmentBuiltInFilter"),
        *((link, "EquipmentExternalFilterLink") for link in (a_link, b_link, c_link)),
    ]:
        assert [(e.operation, e.revision) for e in tombstones if e.resource_type == resource and e.resource_id == str(row.id)] == [
            ("DELETE", 2),
        ]


@pytest.mark.parametrize("parent", ["equipment", "external"])
def test_parent_delete_rolls_back_children_and_events(db, parent):
    equipment, master = _equipment(db), _master(db)
    service = EquipmentFilterService(db)
    built_in = _builtin(service, equipment)
    link = service.attach(equipment, master, _key())
    before = ChangesService(db).list_changes().next_cursor
    append = ChangeEventRepository.append

    def fail_after_parent_event(self, **event):
        result = append(self, **event)
        if event["resource_type"] in {"Equipment", "ExternalFilter"} and event["tombstone"]:
            raise RuntimeError("failed after flush")
        return result

    with patch.object(ChangeEventRepository, "append", fail_after_parent_event):
        with pytest.raises(RuntimeError, match="failed after flush"):
            if parent == "equipment":
                EquipmentService(db).soft_delete(equipment, expected_revision=1)
            else:
                ExternalFilterService(db).soft_delete(master, expected_revision=1)
    assert EquipmentService(db).get(equipment).revision == ExternalFilterService(db).get(master).revision == 1
    assert service.pull_builtin(str(built_in.id)).deleted_at is None
    assert service.pull_link(str(link.id)).deleted_at is None
    assert ChangesService(db).list_changes(cursor=before).items == []


def test_migration_ownership_and_protected_routes():
    bootstrap = bootstrap_metadata_projection(Base.metadata)
    for name in ("astro_equipment_builtin_filters", "astro_equipment_external_filter_links"):
        assert name in Base.metadata.tables
        assert name not in bootstrap.tables
    paths = app.openapi()["paths"]
    prefix = "/api/astro/equipment/{equipment_id}"
    endpoints = {
        prefix + "/built-in-filters": ("get", "post"),
        prefix + "/built-in-filters/{filter_id}": ("get", "patch", "delete"),
        prefix + "/external-filter-links": ("get", "post"),
        prefix + "/external-filter-links/{link_id}": ("delete",),
        prefix + "/available-filters": ("get",),
        "/api/astro/equipment-built-in-filters/{filter_id}": ("get",),
        "/api/astro/equipment-external-filter-links/{link_id}": ("get",),
    }
    for path, methods in endpoints.items():
        for method in methods:
            assert {"TCBackendBearer": []} in paths[path][method]["security"]
