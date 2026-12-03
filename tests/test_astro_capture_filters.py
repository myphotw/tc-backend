from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.astrojournal.models.observation_record import ObservationRecord
from app.astrojournal.schemas.observation_record import (
    ObservationRecordCreate,
    ObservationRecordResponse,
    ObservationRecordUpdate,
)
from app.astrojournal.services.gallery_service import AstroGalleryService
from app.astrojournal.services.observation_record_service import ObservationRecordService
from app.common.model_registry import Base
from app.common.models.file import CommonFile
from app.common.schema_sync import bootstrap_metadata_projection, is_migration_managed
from app.common.services.changes_service import ChangesService
from app.main import app


@pytest.fixture
def record_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as db:
            file = CommonFile(file_id="c" * 64, original_name="capture.jpg")
            db.add(file)
            db.flush()
            file_id = file.id
            db.commit()
            yield db, file_id
    finally:
        engine.dispose()


def _snapshot(source="external", filter_type="Hα/OIII", **overrides):
    return {
        "source": source,
        "filterId": str(uuid4()),
        "filterType": filter_type,
        "productNameSnapshot": "촬영 당시 필터",
        **overrides,
    }


def _create_payload(file_id, **fields):
    return ObservationRecordCreate(
        file_id=file_id,
        captured_at=datetime(2026, 12, 3, tzinfo=timezone.utc),
        catalog_object_id="M42",
        **fields,
    )


def _sql_is_null(db, record_id):
    return db.scalar(select(ObservationRecord.capture_filters.is_(None)).where(
        ObservationRecord.id == record_id,
    ))


@pytest.mark.parametrize("fields, expected", [({}, None), ({"capture_filters": None}, None), ({"capture_filters": []}, [])])
def test_create_distinguishes_missing_null_and_empty_array(record_db, fields, expected):
    db, file_id = record_db
    record = ObservationRecordService(db).create(_create_payload(file_id, **fields))
    assert _sql_is_null(db, record.id) is (expected is None)
    assert ObservationRecordResponse.model_validate(record).model_dump()["capture_filters"] == expected


def test_snapshot_round_trip_in_record_and_gallery_list_and_detail(record_db):
    db, file_id = record_db
    filters = [_snapshot("built_in", "IR-cut"), _snapshot("external", "SII/OIII")]
    # These IDs deliberately have no matching active master or equipment link.
    records = ObservationRecordService(db)
    record = records.create(_create_payload(file_id, capture_filters=filters))
    assert record.capture_filters == filters
    assert ObservationRecordResponse.model_validate(records.list()[0]).model_dump()["capture_filters"] == filters
    assert records.get_detail(record.id).model_dump()["capture_filters"] == filters
    gallery = AstroGalleryService(db)
    item = gallery.list_gallery().items[0]
    assert item.model_dump()["capture_filters"] == filters
    assert gallery.get_detail(record.id).model_dump()["capture_filters"] == filters
    assert item.file_id == "c" * 64 and item.common_file_id == file_id


def test_patch_preserves_omitted_and_replaces_clears_or_stores_empty(record_db):
    db, file_id = record_db
    records = ObservationRecordService(db)
    initial = [_snapshot(), _snapshot("built_in", "IR-cut")]
    created = records.create(_create_payload(file_id, capture_filters=initial))
    record_id = created.id
    cursor = ChangesService(db).list_changes(service_name="AstroJournal").next_cursor
    assert records.update(record_id, ObservationRecordUpdate(revision=1, memo="keep")).capture_filters == initial

    replacement = [_snapshot("external", "SII/OIII")]
    for revision, filters in ((2, replacement), (3, []), (4, None)):
        updated = records.update(
            record_id, ObservationRecordUpdate(revision=revision, capture_filters=filters),
        )
        assert updated.revision == revision + 1
        assert updated.capture_filters == filters
        assert _sql_is_null(db, record_id) is (filters is None)
        assert records.get_detail(record_id).memo == "keep"

    with pytest.raises(HTTPException) as conflict:
        records.update(record_id, ObservationRecordUpdate(revision=4, capture_filters=initial))
    assert conflict.value.status_code == 409
    assert conflict.value.detail["current_revision"] == 5
    events = ChangesService(db).list_changes(cursor=cursor, service_name="AstroJournal").items
    assert [(event.resource_type, event.operation, event.resource_id, event.revision) for event in events] == [
        ("ObservationRecord", "UPDATE", record_id, revision) for revision in (2, 3, 4, 5)
    ]


def test_post_replay_does_not_replace_existing_snapshot(record_db):
    db, file_id = record_db
    records = ObservationRecordService(db)
    client_id = uuid4()
    filters = [_snapshot()]
    first = records.create(_create_payload(file_id, client_record_id=client_id, capture_filters=filters))
    replay = records.create(_create_payload(file_id, client_record_id=client_id, capture_filters=[]))
    assert (replay.id, replay.revision, replay.capture_filters) == (first.id, 1, filters)


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        ({"source": "external"},),
        [{}],
        [_snapshot(filterId="not-a-uuid")],
        [_snapshot(source="unknown")],
        [_snapshot(filter_type="SHO")],
        [_snapshot(productNameSnapshot="")],
        [_snapshot(productNameSnapshot="x" * 201)],
        [_snapshot(linkId=str(uuid4()))],
        [_snapshot() for _ in range(33)],
    ],
)
def test_rejects_invalid_snapshots_in_create_and_patch(invalid):
    with pytest.raises(ValidationError):
        _create_payload(1, capture_filters=invalid)
    with pytest.raises(ValidationError):
        ObservationRecordUpdate(revision=1, capture_filters=invalid)


def test_duplicate_ids_are_normalized_and_checked_per_source():
    first = _snapshot(filterId="a0b0c0d0-1111-2222-3333-444455556666")
    uppercase = {**first, "filterId": first["filterId"].upper()}
    with pytest.raises(ValidationError, match="cannot repeat"):
        ObservationRecordUpdate(revision=1, capture_filters=[first, uppercase])
    valid = ObservationRecordUpdate(
        revision=1, capture_filters=[first, {**uppercase, "source": "built_in"}],
    )
    assert valid.model_dump()["capture_filters"][1]["filterId"] == first["filterId"]


def test_openapi_and_migration_ownership_are_additive():
    schemas = app.openapi()["components"]["schemas"]
    for name in (
        "ObservationRecordCreate", "ObservationRecordUpdate", "ObservationRecordResponse",
        "ObservationRecordDetailResponse", "AstroGalleryItem", "AstroGalleryDetailItem",
    ):
        assert "capture_filters" in schemas[name]["properties"]
    assert "file_id" in schemas["ObservationRecordResponse"]["properties"]
    assert "common_file_id" in schemas["AstroGalleryItem"]["properties"]
    table = ObservationRecord.__table__
    assert is_migration_managed(table.c.capture_filters)
    projected = bootstrap_metadata_projection(Base.metadata).tables[table.name]
    assert projected.c.capture_filters.system  # Omitted from startup DDL.
