from __future__ import annotations

import logging

from app.astrojournal.services.gallery_visibility_service import AstroGalleryVisibilityService

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.astrojournal.models.equipment import AstroEquipment
from app.astrojournal.models.observation_record import ObservationRecord
from app.astrojournal.repositories.equipment_repository import EquipmentRepository
from app.astrojournal.repositories.observation_record_repository import (
    ObservationRecordRepository,
)
from app.astrojournal.services.file_cleanup_service import (
    AstroJournalFileCleanupService,
    FileCleanupResult,
    FileCleanupStatus,
    cancel_astro_file_cleanup,
    lock_common_file,
)
from app.astrojournal.services.reset_guard import acquire_astrojournal_reset_lock
from app.astrojournal.services.plate_solve_queue_service import PlateSolveQueueService
from app.astrojournal.schemas.observation_record import (
    ObservationRecordCreate,
    ObservationRecordDetailResponse,
    ObservationRecordResponse,
    ObservationRecordUpdate,
)
from app.astrojournal.services.plate_solve_read_service import PlateSolveReadService
from app.common.models.file import CommonFile
from app.common.repositories.change_event_repository import (
    ChangeEventRepository,
    ChangeOperation,
)
from app.common.repositories.file_service_repository import FileServiceRepository
from app.common.repositories.upload_job_repository import UploadJobRepository

logger = logging.getLogger(__name__)


class ObservationRecordService:
    SERVICE_NAME = "AstroJournal"
    RESOURCE_TYPE = "ObservationRecord"

    def __init__(
        self,
        db: Session,
        *,
        cleanup_service: AstroJournalFileCleanupService | None = None,
    ) -> None:
        self.db = db
        self.repository = ObservationRecordRepository(db)
        self.equipment_repository = EquipmentRepository(db)
        self.change_repository = ChangeEventRepository(db)
        self.plate_solve_queue = PlateSolveQueueService(db)
        self.cleanup_service = cleanup_service or AstroJournalFileCleanupService(db)
        self.last_cleanup_result: FileCleanupResult | None = None

    def create(self, payload: ObservationRecordCreate) -> ObservationRecord:
        acquire_astrojournal_reset_lock(self.db, exclusive=False)
        client_record_id = (
            str(payload.client_record_id) if payload.client_record_id is not None else None
        )
        if client_record_id is not None:
            existing = self.repository.get_by_client_record_id(client_record_id)
            if existing is not None:
                lock_common_file(self.db, existing.file_id)
                self.db.refresh(existing)
                if existing.deleted_at is None:
                    self.plate_solve_queue.enqueue(
                        common_file_id=existing.file_id,
                        observation_record_id=existing.id,
                    )
                return existing

        common_file = self._require_file(payload.file_id)
        if payload.representative and not payload.catalog_object_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="representative requires catalog_object_id",
            )

        values = payload.model_dump(exclude={"client_record_id", "upload_job_id"})
        self._prepare_created_equipment(values)

        _, link_created = FileServiceRepository(self.db).ensure_link(
            file_id=payload.file_id,
            service_name=self.SERVICE_NAME,
            commit=False,
        )
        demoted_records: list[ObservationRecord] = []
        if payload.representative:
            demoted_records = self.repository.clear_representative(
                payload.catalog_object_id
            )

        record = ObservationRecord(
            service_name=self.SERVICE_NAME,
            client_record_id=client_record_id,
            **values,
        )
        try:
            if link_created:
                AstroGalleryVisibilityService(self.db).notify_for_files([payload.file_id])
            self.repository.create(record, commit=False)
            cancel_astro_file_cleanup(self.db, record.file_id)
            plate_solve_job, _ = self.plate_solve_queue.enqueue(
                common_file_id=record.file_id,
                observation_record_id=record.id,
                commit=False,
            )
            record.plate_solve_status = plate_solve_job.status
            if payload.upload_job_id is not None and not UploadJobRepository(
                self.db,
            ).consume_pending_astro_observation(
                file_sha=common_file.file_id, upload_job_id=str(payload.upload_job_id),
            ):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="upload_job_id must identify a completed AstroJournal upload for this file",
                )
            for demoted in demoted_records:
                self._append_change(demoted, ChangeOperation.UPDATE)
            self._append_change(record, ChangeOperation.CREATE)
            self.db.commit()
            self.db.refresh(record)
            return record
        except IntegrityError:
            self.db.rollback()
            if client_record_id is not None:
                existing = self.repository.get_by_client_record_id(client_record_id)
                if existing is not None:
                    return existing
            if payload.representative:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "REPRESENTATIVE_CONFLICT",
                        "catalog_object_id": payload.catalog_object_id,
                    },
                )
            raise
        except Exception:
            self.db.rollback()
            raise

    def get(self, record_id: str) -> ObservationRecord:
        record = self.repository.get(record_id)
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Record not found")
        return record

    def get_detail(self, record_id: str) -> ObservationRecordDetailResponse:
        record = self.get(record_id)
        projection = PlateSolveReadService(self.db).for_file(
            common_file_id=record.file_id,
            fallback_status=record.plate_solve_status,
            include_result=True,
        )
        base = ObservationRecordResponse.model_validate(record)
        return ObservationRecordDetailResponse.model_validate(
            {
                **base.model_dump(),
                "plate_solve_status": projection.plate_solve_status,
                "plate_solve_job_id": projection.plate_solve_job_id,
                "plate_solve_result": projection.plate_solve_result,
            }
        )

    def list(
        self,
        *,
        catalog_object_id: str | None = None,
        favorite: bool | None = None,
        representative: bool | None = None,
    ) -> list[ObservationRecord]:
        return self.repository.list(
            catalog_object_id=catalog_object_id,
            favorite=favorite,
            representative=representative,
        )

    def update(self, record_id: str, payload: ObservationRecordUpdate) -> ObservationRecord:
        acquire_astrojournal_reset_lock(self.db, exclusive=False)
        record = self.get(record_id)
        if record.revision != payload.revision:
            self._raise_revision_conflict(record, payload.revision)

        values = payload.model_dump(exclude={"revision"}, exclude_unset=True)
        self._prepare_updated_equipment(record, values)
        catalog_object_id = values.get("catalog_object_id", record.catalog_object_id)
        representative = values.get("representative", record.representative)
        if representative and not catalog_object_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="representative requires catalog_object_id",
            )
        demoted_records: list[ObservationRecord] = []
        if representative:
            demoted_records = self.repository.clear_representative(
                catalog_object_id,
                except_id=record.id,
            )

        try:
            updated = self.repository.update_if_revision(
                record_id,
                revision=payload.revision,
                values=values,
                commit=False,
            )
            if updated is not None:
                for demoted in demoted_records:
                    self._append_change(demoted, ChangeOperation.UPDATE)
                self._append_change(updated, ChangeOperation.UPDATE)
                self.db.commit()
                self.db.refresh(updated)
        except IntegrityError:
            self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "REPRESENTATIVE_CONFLICT",
                    "catalog_object_id": catalog_object_id,
                },
            )
        if updated is None:
            current = self.repository.get(record_id, include_deleted=True)
            if current is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Record not found",
                )
            self._raise_revision_conflict(current, payload.revision)
        return updated

    def soft_delete(self, record_id: str) -> ObservationRecord:
        acquire_astrojournal_reset_lock(self.db, exclusive=False)
        record = self.repository.get(record_id, include_deleted=True)
        if record is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Record not found")
        if record.service_name != self.SERVICE_NAME:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Record not found")
        lock_common_file(self.db, record.file_id)
        # Another delete can have committed while this request waited.
        self.db.refresh(record)
        file_id = record.file_id
        if record.deleted_at is not None:
            # Never revive cleanup for a new registration by replaying an old DELETE.
            self.db.rollback()
            self.last_cleanup_result = FileCleanupResult(file_id, FileCleanupStatus.NOT_PENDING_PLATE_SOLVE_CLEANUP)
            return record
        try:
            self.repository.soft_delete(record, commit=False)
            last_observation = self.plate_solve_queue.on_observation_deleted(
                common_file_id=file_id, observation_record_id=record.id,
            )
            token = self.cleanup_service.schedule_file_cleanup(file_id=file_id) if last_observation else None
            self._append_change(record, ChangeOperation.DELETE, tombstone=True)
            self.db.commit()
            self.db.refresh(record)
        except Exception:
            self.db.rollback()
            raise

        if token is None:
            self.last_cleanup_result = FileCleanupResult(file_id, FileCleanupStatus.PRESERVED_ACTIVE_RECORD)
            return record
        # The request is durable even if this process exits before cleanup.
        self.last_cleanup_result = None
        try:
            self.last_cleanup_result = self.cleanup_service.process_cleanup_request(file_id=file_id, token=token)
            logger.info(
                "AstroJournal delete cleanup result: record_id=%s common_file_id=%s status=%s",
                record.id,
                record.file_id,
                self.last_cleanup_result.status if self.last_cleanup_result is not None else "CANCELLED",
            )
        except Exception:
            self.db.rollback()
            logger.exception(
                "AstroJournal delete cleanup failed after soft delete: record_id=%s common_file_id=%s",
                record.id,
                record.file_id,
            )
        return record

    def _append_change(
        self,
        record: ObservationRecord,
        operation: str,
        *,
        tombstone: bool = False,
    ) -> None:
        self.change_repository.append(
            service_name=self.SERVICE_NAME,
            resource_type=self.RESOURCE_TYPE,
            resource_id=record.id,
            operation=operation,
            revision=record.revision,
            tombstone=tombstone,
        )

    @staticmethod
    def _raise_revision_conflict(
        record: ObservationRecord,
        expected_revision: int,
    ) -> None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "REVISION_CONFLICT",
                "record_id": record.id,
                "expected_revision": expected_revision,
                "current_revision": record.revision,
            },
        )

    def _require_file(self, file_id: int) -> CommonFile:
        file = lock_common_file(self.db, file_id)
        if file is None or file.deleted:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="File not found")
        return file

    def _prepare_created_equipment(self, values: dict[str, object]) -> None:
        equipment_ref_id = values.get("equipment_ref_id")
        if equipment_ref_id is None:
            return
        equipment = self._require_selectable_equipment(str(equipment_ref_id))
        values["equipment_ref_id"] = equipment.id
        values["equipment_name_snapshot"] = equipment.name

    def _prepare_updated_equipment(
        self,
        record: ObservationRecord,
        values: dict[str, object],
    ) -> None:
        if "equipment_ref_id" in values:
            equipment_ref_id = values["equipment_ref_id"]
            if equipment_ref_id is None:
                # Unlinking preserves the last authoritative name. The legacy
                # free-form equipment_id is never rewritten.
                if record.equipment_ref_id is not None:
                    equipment = self.equipment_repository.get(
                        record.equipment_ref_id,
                        include_deleted=True,
                    )
                    if equipment is not None:
                        values["equipment_name_snapshot"] = equipment.name
                    else:
                        values.pop("equipment_name_snapshot", None)
                else:
                    values.pop("equipment_name_snapshot", None)
                return

            equipment = self._require_selectable_equipment(str(equipment_ref_id))
            values["equipment_ref_id"] = equipment.id
            values["equipment_name_snapshot"] = equipment.name
            return

        # A linked snapshot is server-owned. Clients may maintain a standalone
        # snapshot only while no canonical Equipment is linked.
        if (
            "equipment_name_snapshot" in values
            and record.equipment_ref_id is not None
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={"code": "EQUIPMENT_SNAPSHOT_SERVER_MANAGED"},
            )

    def _require_selectable_equipment(self, equipment_id: str) -> AstroEquipment:
        equipment = self.equipment_repository.get(
            equipment_id,
            include_deleted=True,
        )
        if (
            equipment is None
            or equipment.deleted_at is not None
            or not equipment.is_active
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail={
                    "code": "ACTIVE_EQUIPMENT_NOT_FOUND",
                    "equipment_id": equipment_id,
                },
            )
        return equipment
