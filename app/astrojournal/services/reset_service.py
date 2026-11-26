from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging

from fastapi import HTTPException, status
from sqlalchemy import tuple_
from sqlalchemy.orm import Session

from app.astrojournal.models.file_cleanup_request import AstroFileCleanupRequest
from app.astrojournal.models.incoming_cleanup_request import AstroIncomingCleanupRequest
from app.astrojournal.models.observation_record import ObservationRecord
from app.astrojournal.models.plate_solve_job import AstroPlateSolveJob
from app.astrojournal.repositories.plate_solve_job_repository import PlateSolveJobStatus
from app.astrojournal.schemas.reset import (
    AstroJournalResetExecuteResponse,
    AstroJournalResetPreviewResponse,
)
from app.astrojournal.services.file_cleanup_service import (
    AstroJournalFileCleanupService,
)
from app.astrojournal.services.reset_guard import acquire_astrojournal_reset_lock
from app.common.models.file import CommonFile
from app.common.models.file_service import CommonFileService
from app.common.models.upload_job import UploadJob
from app.common.models.vision_job import CommonVisionJob
from app.common.repositories.change_event_repository import (
    ChangeEventRepository,
    ChangeOperation,
)
from app.common.repositories.upload_job_repository import UploadJobStatus
from app.common.repositories.vision_job_repository import VisionJobStatus
from app.common.services.storage_service import AssetDeleteStatus, StorageService


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResetScope:
    target_file_ids: list[int]
    astro_only_file_ids: list[int]
    shared_file_ids: list[int]


class AstroJournalResetService:
    SERVICE_NAME = "AstroJournal"
    RESOURCE_TYPE = "AstroJournalReset"
    RESOURCE_ID = "AstroJournal"

    def __init__(
        self,
        db: Session,
        *,
        cleanup_service: AstroJournalFileCleanupService | None = None,
        storage_service: StorageService | None = None,
    ) -> None:
        self.db = db
        self.cleanup_service = cleanup_service or AstroJournalFileCleanupService(db)
        self.storage_service = storage_service or self.cleanup_service.storage_service

    def preview(self) -> AstroJournalResetPreviewResponse:
        scope = self._scope()
        processing_upload_count = self._processing_upload_jobs().count()
        processing_vision_count = self._processing_vision_jobs(
            scope.astro_only_file_ids
        ).count()
        processing_plate_solve_count = self._processing_plate_solve_jobs().count()
        processing_job_count = (
            processing_upload_count
            + processing_vision_count
            + processing_plate_solve_count
        )
        astro_only_files = self._common_files(scope.astro_only_file_ids)
        return AstroJournalResetPreviewResponse(
            observation_record_count=(
                self.db.query(ObservationRecord.id)
                .filter(ObservationRecord.service_name == self.SERVICE_NAME)
                .count()
            ),
            astro_file_count=len(scope.target_file_ids),
            astro_only_file_count=len(scope.astro_only_file_ids),
            shared_file_count=len(scope.shared_file_ids),
            # Persistent Plate Solve retention is not part of Reset yet.
            # PhotoObject has no Backend persistence model in the current schema.
            plate_solve_result_count=0,
            photo_object_count=0,
            upload_job_count=self._upload_jobs().count(),
            pending_upload_count=self._pending_upload_jobs().count(),
            processing_upload_count=processing_upload_count,
            processing_vision_job_count=processing_vision_count,
            processing_job_count=processing_job_count,
            physical_original_delete_count=sum(
                bool(item.original_path) for item in astro_only_files
            ),
            physical_preview_delete_count=sum(
                bool(item.preview_path) for item in astro_only_files
            ),
            physical_thumbnail_delete_count=sum(
                bool(item.thumb_path) for item in astro_only_files
            ),
            preserved_shared_file_count=len(scope.shared_file_ids),
            reset_blocked=processing_job_count > 0,
            blocked_reason=(
                "PROCESSING_JOBS" if processing_job_count > 0 else None
            ),
        )

    def execute(self) -> AstroJournalResetExecuteResponse:
        try:
            acquire_astrojournal_reset_lock(self.db, exclusive=True)
            self._lock_scope()
            snapshot = self.preview()
            if snapshot.reset_blocked:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": "ASTROJOURNAL_RESET_BLOCKED",
                        "processing_upload_count": snapshot.processing_upload_count,
                        "processing_vision_job_count": (
                            snapshot.processing_vision_job_count
                        ),
                    },
                )

            scope = self._scope()
            astro_only_files = self._common_files(scope.astro_only_file_ids)

            self._plate_solve_jobs().filter(
                AstroPlateSolveJob.status == PlateSolveJobStatus.WAITING
            ).update(
                {
                    AstroPlateSolveJob.status: PlateSolveJobStatus.FAILED,
                    AstroPlateSolveJob.completed_at: datetime.now(timezone.utc),
                    AstroPlateSolveJob.last_error: (
                        "AstroJournal Reset occurred before Plate Solve started"
                    ),
                },
                synchronize_session=False,
            )

            file_requests = self.cleanup_service.stage_reset_file_cleanup(astro_only_files)
            incoming_requests = self._stage_upload_incoming_cleanup()

            deleted_observation_count = (
                self.db.query(ObservationRecord)
                .filter(ObservationRecord.service_name == self.SERVICE_NAME)
                .delete(synchronize_session=False)
            )
            removed_links = self.cleanup_service.stage_reset_database_cleanup(
                astro_only_file_ids=scope.astro_only_file_ids,
                target_file_ids=scope.target_file_ids,
            )
            deleted_upload_count = self._upload_jobs().delete(
                synchronize_session=False
            )

            # Preserve the append-only cursor log and emit one high-level
            # invalidation instead of thousands of per-record tombstones.
            event = ChangeEventRepository(self.db).append(
                service_name=self.SERVICE_NAME,
                resource_type=self.RESOURCE_TYPE,
                resource_id=self.RESOURCE_ID,
                operation=ChangeOperation.UPDATE,
                revision=None,
            )
            reset_event_cursor = int(event.id)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        self.db.expire_all()
        deleted, pending_files, pending_incoming = self._finish_committed_cleanup(file_requests, incoming_requests)
        return AstroJournalResetExecuteResponse(
            reset_completed=True,
            deleted_observation_record_count=int(deleted_observation_count or 0),
            removed_astro_file_link_count=removed_links,
            tombstoned_common_file_count=len(scope.astro_only_file_ids),
            preserved_shared_file_count=len(scope.shared_file_ids),
            deleted_upload_job_count=int(deleted_upload_count or 0),
            deleted_original_count=deleted["original"],
            deleted_preview_count=deleted["preview"],
            deleted_thumbnail_count=deleted["thumb"],
            deleted_plate_solve_result_count=0,
            deleted_photo_object_count=0,
            reset_event_cursor=reset_event_cursor,
            pending_file_cleanup_count=pending_files,
            pending_incoming_cleanup_count=pending_incoming,
        )

    def _scope(self) -> ResetScope:
        linked_ids = {
            int(file_id)
            for (file_id,) in (
                self.db.query(CommonFileService.file_id)
                .filter(CommonFileService.service_name == self.SERVICE_NAME)
                .all()
            )
        }
        record_ids = {
            int(file_id)
            for (file_id,) in (
                self.db.query(ObservationRecord.file_id)
                .filter(ObservationRecord.service_name == self.SERVICE_NAME)
                .distinct()
                .all()
            )
        }
        target_ids = linked_ids | record_ids
        if not target_ids:
            return ResetScope([], [], [])
        existing_ids = {
            int(file_id)
            for (file_id,) in (
                self.db.query(CommonFile.id)
                .filter(CommonFile.id.in_(target_ids))
                .all()
            )
        }
        shared_ids = {
            int(file_id)
            for (file_id,) in (
                self.db.query(CommonFileService.file_id)
                .filter(CommonFileService.file_id.in_(existing_ids))
                .filter(CommonFileService.service_name != self.SERVICE_NAME)
                .distinct()
                .all()
            )
        }
        return ResetScope(
            target_file_ids=sorted(existing_ids),
            astro_only_file_ids=sorted(existing_ids - shared_ids),
            shared_file_ids=sorted(shared_ids),
        )

    def _lock_scope(self) -> None:
        self._upload_jobs().with_for_update().all()
        self._plate_solve_jobs().with_for_update().all()
        (
            self.db.query(ObservationRecord)
            .filter(ObservationRecord.service_name == self.SERVICE_NAME)
            .with_for_update()
            .all()
        )
        (
            self.db.query(CommonFileService)
            .filter(CommonFileService.service_name == self.SERVICE_NAME)
            .with_for_update()
            .all()
        )
        scope = self._scope()
        if scope.target_file_ids:
            (
                self.db.query(CommonFile)
                .filter(CommonFile.id.in_(scope.target_file_ids))
                .order_by(CommonFile.id.asc())
                .populate_existing()
                .with_for_update()
                .all()
            )
        if scope.astro_only_file_ids:
            (
                self.db.query(CommonVisionJob)
                .filter(CommonVisionJob.file_id.in_(scope.astro_only_file_ids))
                .filter(CommonVisionJob.deleted.is_(False))
                .with_for_update()
                .all()
            )

    def _common_files(self, file_ids: list[int]) -> list[CommonFile]:
        if not file_ids:
            return []
        return (
            self.db.query(CommonFile)
            .filter(CommonFile.id.in_(file_ids))
            .order_by(CommonFile.id.asc())
            .all()
        )

    def _upload_jobs(self):
        return self.db.query(UploadJob).filter(
            UploadJob.service_name == self.SERVICE_NAME
        )

    def _pending_upload_jobs(self):
        return self._upload_jobs().filter(
            UploadJob.status == UploadJobStatus.WAITING
        )

    def _processing_upload_jobs(self):
        return self._upload_jobs().filter(
            UploadJob.status == UploadJobStatus.PROCESSING
        )

    def _processing_vision_jobs(self, astro_only_file_ids: list[int]):
        query = self.db.query(CommonVisionJob).filter(False)
        if astro_only_file_ids:
            query = (
                self.db.query(CommonVisionJob)
                .filter(CommonVisionJob.file_id.in_(astro_only_file_ids))
                .filter(CommonVisionJob.deleted.is_(False))
                .filter(CommonVisionJob.status == VisionJobStatus.PROCESSING)
            )
        return query

    def _plate_solve_jobs(self):
        return self.db.query(AstroPlateSolveJob)

    def _processing_plate_solve_jobs(self):
        return self._plate_solve_jobs().filter(
            AstroPlateSolveJob.status == PlateSolveJobStatus.PROCESSING
        )

    def _stage_upload_incoming_cleanup(self) -> list[str]:
        jobs = self._upload_jobs().with_entities(UploadJob.job_id, UploadJob.incoming_path).all()
        self.db.add_all([
            AstroIncomingCleanupRequest(upload_job_id=job_id, incoming_path=path)
            for job_id, path in jobs
        ])
        return [job_id for job_id, _ in jobs]

    def _finish_committed_cleanup(
        self, file_requests: list[tuple[int, str]], incoming_requests: list[str],
    ) -> tuple[dict[str, int], int, int]:
        """Keep normal inline cleanup/counts; on failure the worker can retry committed requests."""
        deleted = dict.fromkeys(("original", "preview", "thumb"), 0)
        for file_id, token in file_requests:
            try:
                result = self.cleanup_service.process_cleanup_request(file_id=file_id, token=token)
                if result is not None:
                    for kind in deleted:
                        deleted[kind] += result.asset_results.get(kind) == AssetDeleteStatus.DELETED
            except Exception:
                self.db.rollback()
                logger.exception("Committed AstroJournal Reset file cleanup deferred file_id=%s", file_id)
        for job_id in incoming_requests:
            try:
                self.cleanup_service.process_reset_incoming_cleanup(
                    upload_job_id=job_id, storage_service=self.storage_service,
                )
            except Exception:
                self.db.rollback()
                logger.exception("Committed AstroJournal Reset incoming cleanup deferred job_id=%s", job_id)

        pending_files, pending_incoming = len(file_requests), len(incoming_requests)
        try:
            if file_requests:
                pending_files = self.db.query(AstroFileCleanupRequest).filter(tuple_(
                    AstroFileCleanupRequest.common_file_id, AstroFileCleanupRequest.token,
                ).in_(file_requests)).count()
            if incoming_requests:
                pending_incoming = self.db.query(AstroIncomingCleanupRequest).filter(
                    AstroIncomingCleanupRequest.upload_job_id.in_(incoming_requests),
                ).count()
        except Exception:
            self.db.rollback()
            logger.exception("Could not count deferred cleanup after committed AstroJournal Reset")
        return deleted, pending_files, pending_incoming
