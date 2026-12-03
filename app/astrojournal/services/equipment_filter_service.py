from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.astrojournal.repositories.equipment_filter_repository import BuiltIn, EquipmentFilterRepository, Link
from app.astrojournal.repositories.external_filter_repository import ExternalFilterRepository
from app.astrojournal.schemas.equipment_filter import (
    AvailableEquipmentFilter,
    BuiltInFilterCreate,
    BuiltInFilterResponse,
    BuiltInFilterUpdate,
    ExternalFilterLinkResponse,
)
from app.common.repositories.change_event_repository import ChangeEventRepository, ChangeOperation


class EquipmentFilterService:
    """Own filter mutations; parent-delete hooks deliberately never commit."""

    def __init__(self, db: Session) -> None:
        self.db = db
        self.repository = EquipmentFilterRepository(db)
        self.changes = ChangeEventRepository(db)

    @contextmanager
    def _write(self):
        try:
            yield
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            raise HTTPException(409, detail={"code": "EQUIPMENT_FILTER_WRITE_CONFLICT"}) from exc
        except Exception:
            self.db.rollback()
            raise

    def _equipment(self, equipment_id: str, *, lock: bool = False):
        row = self.repository.equipment(equipment_id, lock=lock)
        if row is None:
            raise HTTPException(404, detail="Equipment not found")
        return row

    def _row(self, model, row_id: str, *, equipment_id=None, lock=False, include_deleted=False):
        row = self.repository.by_id(model, row_id, equipment_id=equipment_id, lock=lock)
        if row is None or (not include_deleted and row.deleted_at is not None):
            raise HTTPException(404, detail="Equipment filter resource not found")
        return row

    @staticmethod
    def _revision(row, expected_revision: int) -> None:
        if row.revision != expected_revision:
            raise HTTPException(409, detail={
                "code": "REVISION_CONFLICT",
                "resource_id": row.id,
                "expected_revision": expected_revision,
                "current_revision": row.revision,
            })

    def _emit(self, row, operation: str, *, tombstone: bool = False) -> None:
        self.changes.append(
            service_name="AstroJournal",
            resource_type="EquipmentBuiltInFilter" if isinstance(row, BuiltIn) else "EquipmentExternalFilterLink",
            resource_id=row.id,
            operation=operation,
            revision=row.revision,
            tombstone=tombstone,
        )

    def _tombstone(self, row, now: datetime) -> None:
        row.updated_at = row.deleted_at = now
        row.revision += 1
        self._emit(row, ChangeOperation.DELETE, tombstone=True)

    def _replay(self, model, request_id: str, equipment_id: str, external_filter_id: str | None = None):
        row = self.repository.by_request(model, request_id)
        if row is None:
            return None
        if row.equipment_id != equipment_id or (
            isinstance(row, Link) and row.external_filter_id != external_filter_id
        ):
            raise HTTPException(409, detail={"code": "IDEMPOTENCY_KEY_CONFLICT"})
        if row.deleted_at is not None:
            raise HTTPException(409, detail={"code": "RESOURCE_TOMBSTONED", "resource_id": row.id})
        return row

    @staticmethod
    def _duplicate(row) -> None:
        if row is not None:
            raise HTTPException(409, detail={"code": "EQUIPMENT_FILTER_ALREADY_EXISTS", "resource_id": row.id})

    def list_builtins(self, equipment_id: str) -> list[BuiltInFilterResponse]:
        self._equipment(equipment_id)
        return [BuiltInFilterResponse.model_validate(row) for row in self.repository.active_builtins(equipment_id)]

    def get_builtin(self, equipment_id: str, filter_id: str) -> BuiltInFilterResponse:
        self._equipment(equipment_id)
        return BuiltInFilterResponse.model_validate(self._row(BuiltIn, filter_id, equipment_id=equipment_id))

    def pull_builtin(self, filter_id: str) -> BuiltInFilterResponse:
        row = self._row(BuiltIn, filter_id, include_deleted=True)
        if row.deleted_at is None:
            self._equipment(row.equipment_id)
        return BuiltInFilterResponse.model_validate(row)

    def pull_link(self, link_id: str) -> ExternalFilterLinkResponse:
        row = self._row(Link, link_id, include_deleted=True)
        if row.deleted_at is None:
            self._equipment(row.equipment_id)
            if ExternalFilterRepository(self.db).get(row.external_filter_id) is None:
                raise HTTPException(404, detail="External filter not found")
        return ExternalFilterLinkResponse.model_validate(row)

    def create_builtin(self, equipment_id: str, payload: BuiltInFilterCreate, request_id: str) -> BuiltInFilterResponse:
        with self._write():
            self._equipment(equipment_id, lock=True)
            row = self._replay(BuiltIn, request_id, equipment_id)
            if row is None:
                self._duplicate(self.repository.find_active_builtin(equipment_id, payload.filter_type, payload.product_name))
                row = BuiltIn(equipment_id=equipment_id, create_request_id=request_id, **payload.model_dump())
                self.repository.add(row)
                self._emit(row, ChangeOperation.CREATE)
            return BuiltInFilterResponse.model_validate(row)

    def update_builtin(self, equipment_id: str, filter_id: str, payload: BuiltInFilterUpdate) -> BuiltInFilterResponse:
        with self._write():
            self._equipment(equipment_id, lock=True)
            row = self._row(BuiltIn, filter_id, equipment_id=equipment_id, lock=True)
            self._revision(row, payload.expected_revision)
            filter_type = payload.filter_type or row.filter_type
            product_name = payload.product_name or row.product_name
            self._duplicate(self.repository.find_active_builtin(equipment_id, filter_type, product_name, except_id=row.id))
            row.filter_type, row.product_name = filter_type, product_name
            row.revision += 1
            row.updated_at = datetime.now(timezone.utc)
            self._emit(row, ChangeOperation.UPDATE)
            return BuiltInFilterResponse.model_validate(row)

    def delete_builtin(self, equipment_id: str, filter_id: str, expected_revision: int) -> BuiltInFilterResponse:
        return self._delete(BuiltIn, BuiltInFilterResponse, equipment_id, filter_id, expected_revision)

    def list_links(self, equipment_id: str) -> list[ExternalFilterLinkResponse]:
        self._equipment(equipment_id)
        return [ExternalFilterLinkResponse.model_validate(row) for row, _ in self.repository.available_external(equipment_id)]

    def attach(self, equipment_id: str, external_filter_id: str, request_id: str) -> ExternalFilterLinkResponse:
        with self._write():
            # Master -> equipment -> link. Master and equipment cascades each
            # lock their own parent before acquiring child locks.
            master = ExternalFilterRepository(self.db).get(external_filter_id, lock=True)
            equipment = self._equipment(equipment_id, lock=True)
            row = self._replay(Link, request_id, equipment_id, external_filter_id)
            if row is not None:
                return ExternalFilterLinkResponse.model_validate(row)
            if master is None:
                raise HTTPException(404, detail="External filter not found")
            if not equipment.is_active:
                raise HTTPException(422, detail={"code": "EQUIPMENT_INACTIVE"})
            self._duplicate(self.repository.find_active_link(equipment_id, external_filter_id))
            row = Link(equipment_id=equipment_id, external_filter_id=external_filter_id, create_request_id=request_id)
            self.repository.add(row)
            self._emit(row, ChangeOperation.CREATE)
            return ExternalFilterLinkResponse.model_validate(row)

    def detach(self, equipment_id: str, link_id: str, expected_revision: int) -> ExternalFilterLinkResponse:
        return self._delete(Link, ExternalFilterLinkResponse, equipment_id, link_id, expected_revision)

    def _delete(self, model, response, equipment_id: str, row_id: str, expected_revision: int):
        with self._write():
            self._equipment(equipment_id, lock=True)
            row = self._row(model, row_id, equipment_id=equipment_id, lock=True, include_deleted=True)
            if row.deleted_at is not None and row.revision == expected_revision + 1:
                return response.model_validate(row)
            self._revision(row, expected_revision)
            if row.deleted_at is None:
                self._tombstone(row, datetime.now(timezone.utc))
            return response.model_validate(row)

    def available(self, equipment_id: str) -> list[AvailableEquipmentFilter]:
        equipment = self._equipment(equipment_id)
        if not equipment.is_active:
            return []
        items = [
            AvailableEquipmentFilter(
                source="built_in", filter_id=row.id, filter_type=row.filter_type, product_name=row.product_name,
            )
            for row in self.repository.active_builtins(equipment_id)
        ]
        items.extend(
            AvailableEquipmentFilter(
                source="external", filter_id=master.id, link_id=link.id,
                filter_type=master.filter_type, product_name=master.product_name,
            )
            for link, master in self.repository.available_external(equipment_id)
        )
        return items

    def tombstone_for_equipment(self, equipment_id: str, now: datetime) -> None:
        for row in self.repository.active_builtins(equipment_id, lock=True):
            self._tombstone(row, now)
        for row in self.repository.active_links_for_equipment(equipment_id, lock=True):
            self._tombstone(row, now)

    def tombstone_for_external_filter(self, external_filter_id: str, now: datetime) -> None:
        for row in self.repository.active_links_for_filter(external_filter_id):
            self._tombstone(row, now)
