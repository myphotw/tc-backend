from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy.orm import Session

from app.astrojournal.models.external_filter import AstroExternalFilter
from app.astrojournal.repositories.external_filter_repository import ExternalFilterRepository
from app.astrojournal.schemas.external_filter import (
    ExternalFilterCreate,
    ExternalFilterDeleteResponse,
    ExternalFilterResponse,
    ExternalFilterUpdate,
)
from app.astrojournal.services.equipment_filter_service import EquipmentFilterService
from app.common.repositories.change_event_repository import ChangeEventRepository, ChangeOperation


class ExternalFilterService:
    SERVICE_NAME = "AstroJournal"
    RESOURCE_TYPE = "ExternalFilter"

    def __init__(self, db: Session) -> None:
        self.db = db
        self.repository = ExternalFilterRepository(db)
        self.changes = ChangeEventRepository(db)

    def list(self) -> list[ExternalFilterResponse]:
        return [ExternalFilterResponse.model_validate(row) for row in self.repository.list()]

    def get(self, external_filter_id: str) -> ExternalFilterResponse:
        return ExternalFilterResponse.model_validate(self._require(external_filter_id))

    def create(self, payload: ExternalFilterCreate) -> ExternalFilterResponse:
        try:
            row = self.repository.create(AstroExternalFilter(**payload.model_dump()))
            self._append_change(row, ChangeOperation.CREATE)
            result = ExternalFilterResponse.model_validate(row)
            self.db.commit()
            return result
        except Exception:
            self.db.rollback()
            raise

    def update(self, external_filter_id: str, payload: ExternalFilterUpdate) -> ExternalFilterResponse:
        try:
            row = self._require(external_filter_id, lock=True)
            self._check_revision(row, payload.expected_revision)
            for field, value in payload.model_dump(exclude={"expected_revision"}, exclude_unset=True).items():
                setattr(row, field, value)
            row.revision += 1
            row.updated_at = datetime.now(timezone.utc)
            self._append_change(row, ChangeOperation.UPDATE)
            result = ExternalFilterResponse.model_validate(row)
            self.db.commit()
            return result
        except Exception:
            self.db.rollback()
            raise

    def soft_delete(self, external_filter_id: str, *, expected_revision: int) -> ExternalFilterDeleteResponse:
        try:
            row = self._require(external_filter_id, lock=True)
            self._check_revision(row, expected_revision)
            now = datetime.now(timezone.utc)
            EquipmentFilterService(self.db).tombstone_for_external_filter(row.id, now)
            row.deleted_at = row.updated_at = now
            row.revision += 1
            self._append_change(row, ChangeOperation.DELETE, tombstone=True)
            result = ExternalFilterDeleteResponse(
                external_filter_id=row.id, deleted=True, revision=row.revision, deleted_at=now,
            )
            self.db.commit()
            return result
        except Exception:
            self.db.rollback()
            raise

    def _require(self, external_filter_id: str, *, lock: bool = False) -> AstroExternalFilter:
        row = self.repository.get(external_filter_id, lock=lock)
        if row is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="External filter not found")
        return row

    @staticmethod
    def _check_revision(row: AstroExternalFilter, expected_revision: int) -> None:
        if row.revision != expected_revision:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "REVISION_CONFLICT",
                    "external_filter_id": row.id,
                    "expected_revision": expected_revision,
                    "current_revision": row.revision,
                },
            )

    def _append_change(self, row: AstroExternalFilter, operation: str, *, tombstone: bool = False) -> None:
        self.changes.append(
            service_name=self.SERVICE_NAME,
            resource_type=self.RESOURCE_TYPE,
            resource_id=row.id,
            operation=operation,
            revision=row.revision,
            tombstone=tombstone,
        )
