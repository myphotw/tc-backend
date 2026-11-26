from __future__ import annotations

from dataclasses import dataclass, field
import logging
from uuid import uuid4

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.astrojournal.models.file_cleanup_request import AstroFileCleanupRequest
from app.astrojournal.models.incoming_cleanup_request import AstroIncomingCleanupRequest
from app.astrojournal.models.observation_record import ObservationRecord
from app.astrojournal.models.plate_solve_job import AstroPlateSolveJob
from app.astrojournal.repositories.plate_solve_job_repository import (
    OBSERVATION_REMOVAL_RESOLVED,
    PlateSolveJobRepository,
    PlateSolveJobStatus,
)
from app.astrojournal.services.reset_guard import acquire_astrojournal_reset_lock
from app.common.models.file import CommonFile
from app.common.models.file_metadata import CommonFileMetadata
from app.common.models.file_service import CommonFileService
from app.common.models.file_tag import CommonFileTag
from app.common.models.upload_job import UploadJob
from app.common.models.vision_job import CommonVisionJob
from app.common.repositories.upload_job_repository import UploadJobRepository
from app.common.repositories.vision_job_repository import VisionJobStatus
from app.common.services.storage_service import AssetDeleteStatus, StorageService
from app.common.services.upload_validation import acquire_upload_sha_transaction_lock

logger = logging.getLogger(__name__)


def lock_common_file(db: Session, file_id: int) -> CommonFile | None:
    """Serialize Astro observation/queue lifecycle and asset cleanup per file."""
    return (
        db.query(CommonFile)
        .filter(CommonFile.id == file_id)
        .populate_existing()
        .with_for_update()
        .first()
    )


def cancel_astro_file_cleanup(db: Session, file_id: int) -> None:
    """Invalidate old intent within the caller's locked file registration transaction."""
    db.query(AstroFileCleanupRequest).filter_by(common_file_id=file_id).delete()


class FileCleanupStatus:
    CLEANED = "CLEANED"
    ALREADY_CLEANED = "ALREADY_CLEANED"
    PRESERVED_ACTIVE_RECORD = "PRESERVED_ACTIVE_RECORD"
    PRESERVED_PENDING_ASTRO_UPLOAD = "PRESERVED_PENDING_ASTRO_UPLOAD"
    PRESERVED_OTHER_SERVICE = "PRESERVED_OTHER_SERVICE"
    PRESERVED_PROCESSING_VISION = "PRESERVED_PROCESSING_VISION"
    PRESERVED_ACTIVE_PLATE_SOLVE = "PRESERVED_ACTIVE_PLATE_SOLVE"
    PRESERVED_STANDALONE_PLATE_SOLVE = "PRESERVED_STANDALONE_PLATE_SOLVE"
    NOT_PENDING_PLATE_SOLVE_CLEANUP = "NOT_PENDING_PLATE_SOLVE_CLEANUP"
    READY_FOR_ASSET_DELETE = "READY_FOR_ASSET_DELETE"
    ASSET_DELETE_FAILED = "ASSET_DELETE_FAILED"
    DATABASE_CLEANUP_FAILED = "DATABASE_CLEANUP_FAILED"
    FILE_NOT_FOUND = "FILE_NOT_FOUND"


@dataclass(frozen=True)
class FileCleanupResult:
    file_id: int
    status: str
    physical_file_deleted: bool = False
    asset_results: dict[str, str] = field(default_factory=dict)


class AstroJournalFileCleanupService:
    """Apply the shared DELETE_IF_UNREFERENCED physical file policy.

    MemoryKeeper and every non-AstroJournal service link are preservation
    references. Soft-deleted ObservationRecords and append-only history rows do
    not require physical media, but remain in the database for sync/idempotency.
    """

    SERVICE_NAME = "AstroJournal"
    SUCCESSFUL_ASSET_RESULTS = {
        AssetDeleteStatus.DELETED,
        AssetDeleteStatus.ALREADY_ABSENT,
    }

    def __init__(
        self,
        db: Session,
        *,
        storage_service: StorageService | None = None,
        service_name: str | None = None,
    ) -> None:
        self.db = db
        self.storage_service = storage_service or StorageService()
        self.service_name = service_name or self.SERVICE_NAME

    def cleanup_if_unreferenced(self, *, file_id: int) -> FileCleanupResult:
        if self.service_name != self.SERVICE_NAME:
            return self.cleanup_for_reset(file_id=file_id, commit=True)
        result = self.retry_file_cleanup(file_id=file_id)
        if result is not None:
            return result
        common_file = self.db.get(CommonFile, file_id)
        if common_file is None:
            return FileCleanupResult(file_id, FileCleanupStatus.FILE_NOT_FOUND)
        if UploadJobRepository(self.db).has_pending_astro_observation(common_file.file_id):
            return FileCleanupResult(file_id, FileCleanupStatus.PRESERVED_PENDING_ASTRO_UPLOAD)
        return FileCleanupResult(file_id, FileCleanupStatus.NOT_PENDING_PLATE_SOLVE_CLEANUP)

    def schedule_file_cleanup(self, *, file_id: int) -> str:
        """Caller holds the file lock; persist with the observation tombstone."""
        request = AstroFileCleanupRequest(common_file_id=file_id, token=str(uuid4()), ready=False)
        self.db.add(request)
        return request.token

    def pending_file_cleanup(
        self, *, after_file_id: int, limit: int,
    ) -> list[tuple[int, str]]:
        """Bounded rediscovery of committed delete intents (including after restart)."""
        return [
            (file_id, token)
            for file_id, token in (
                self.db.query(AstroFileCleanupRequest.common_file_id, AstroFileCleanupRequest.token)
                .filter(AstroFileCleanupRequest.common_file_id > after_file_id)
                .order_by(AstroFileCleanupRequest.common_file_id)
                .limit(limit)
                .all()
            )
        ]

    def pending_reset_incoming_cleanup(self, *, after_job_id: str, limit: int) -> list[str]:
        return [
            job_id for (job_id,) in self.db.query(AstroIncomingCleanupRequest.upload_job_id)
            .filter(AstroIncomingCleanupRequest.upload_job_id > after_job_id)
            .order_by(AstroIncomingCleanupRequest.upload_job_id)
            .limit(limit)
            .all()
        ]

    def process_reset_incoming_cleanup(
        self, *, upload_job_id: str, storage_service: StorageService | None = None,
    ) -> str | None:
        """Unlink the private incoming asset only after its Job deletion committed."""
        try:
            acquire_astrojournal_reset_lock(self.db, exclusive=False)
            request = self.db.query(AstroIncomingCleanupRequest).filter_by(
                upload_job_id=upload_job_id,
            ).populate_existing().with_for_update().one_or_none()
            if request is None:
                self.db.rollback()
                return None
            protected = self.db.query(UploadJob.id).filter(or_(
                UploadJob.job_id == upload_job_id,
                UploadJob.incoming_path == request.incoming_path,
            )).first()
            if protected is not None:
                # A live row owns the path (including any legacy shared path).
                # Do not let this old request unlink it on a later sweep.
                self.db.delete(request)
                self.db.commit()
                return AssetDeleteStatus.NOT_ATTEMPTED
            try:
                result = (storage_service or self.storage_service).delete_incoming_asset(request.incoming_path)
            except Exception:
                logger.exception("AstroJournal Reset incoming deletion failed job_id=%s", upload_job_id)
                result = AssetDeleteStatus.FAILED
            if result in self.SUCCESSFUL_ASSET_RESULTS:
                self.db.delete(request)
            else:
                request.last_error = result
            self.db.commit()
            return result
        except Exception:
            self.db.rollback()
            raise

    def retry_file_cleanup(self, *, file_id: int) -> FileCleanupResult | None:
        token = self.db.query(AstroFileCleanupRequest.token).filter_by(common_file_id=file_id).scalar()
        return self.process_cleanup_request(file_id=file_id, token=token) if token is not None else None

    def _lock_request(self, file_id: int, token: str) -> tuple[CommonFile, AstroFileCleanupRequest] | None:
        acquire_astrojournal_reset_lock(self.db, exclusive=False)
        file_sha = self.db.query(CommonFile.file_id).filter_by(id=file_id).scalar()
        if file_sha is None:
            return None
        # Same order as HashPlugin: reset → SHA → file → dependent rows.
        acquire_upload_sha_transaction_lock(self.db, file_sha)
        common_file = lock_common_file(self.db, file_id)
        if common_file is None or common_file.file_id != file_sha:
            return None
        request = self.db.query(AstroFileCleanupRequest).filter_by(
            common_file_id=file_id, token=token,
        ).populate_existing().with_for_update().one_or_none()
        return (common_file, request) if request is not None else None

    def process_cleanup_request(self, *, file_id: int, token: str) -> FileCleanupResult | None:
        """Commit DB cleanup before unlinking any asset, including on restart."""
        try:
            locked = self._lock_request(file_id, token)
            if locked is None:
                self.db.rollback()
                return None
            common_file, request = locked
            if not request.ready:
                result = self.cleanup_for_reset(file_id=file_id, _request=request)
                if result.status in {
                    FileCleanupStatus.PRESERVED_ACTIVE_RECORD,
                    FileCleanupStatus.PRESERVED_OTHER_SERVICE,
                    FileCleanupStatus.PRESERVED_STANDALONE_PLATE_SOLVE,
                    FileCleanupStatus.ALREADY_CLEANED,
                    FileCleanupStatus.NOT_PENDING_PLATE_SOLVE_CLEANUP,
                }:
                    self.db.delete(request)
                self.db.commit()
                if result.status != FileCleanupStatus.READY_FOR_ASSET_DELETE:
                    return result
                # Reacquire and revalidate after commit: a registration may have won.
                locked = self._lock_request(file_id, token)
                if locked is None:
                    self.db.rollback()
                    return None
                common_file, request = locked
            if not request.ready or not common_file.deleted or any((
                common_file.original_path, common_file.preview_path, common_file.thumb_path,
            )):
                self.db.rollback()
                return None
            if self.db.query(CommonFileService.id).filter_by(file_id=file_id).first() is not None or (
                self.db.query(ObservationRecord.id).filter_by(file_id=file_id, deleted_at=None).first() is not None
            ):
                self.db.rollback()
                return None
            return self._unlink_ready_request(request)
        except Exception:
            self.db.rollback()
            raise

    def _unlink_ready_request(self, request: AstroFileCleanupRequest) -> FileCleanupResult:
        file_id = request.common_file_id
        try:
            results = self.storage_service.delete_common_file_assets(request)
        except Exception:
            logger.exception("AstroJournal asset deletion failed file_id=%s", file_id)
            request.last_error = FileCleanupStatus.ASSET_DELETE_FAILED
            self.db.commit()
            return FileCleanupResult(file_id, FileCleanupStatus.ASSET_DELETE_FAILED)
        if all(results.get(kind) in self.SUCCESSFUL_ASSET_RESULTS for kind in ("original", "preview", "thumb")):
            self.db.delete(request)
            status = FileCleanupStatus.CLEANED
        else:
            request.last_error = ", ".join(f"{kind}={status}" for kind, status in sorted(results.items()))
            status = FileCleanupStatus.ASSET_DELETE_FAILED
        self.db.commit()
        return FileCleanupResult(file_id, status, AssetDeleteStatus.DELETED in results.values(), results)

    def cleanup_for_reset(
        self,
        *,
        file_id: int,
        commit: bool = False,
        _request: AstroFileCleanupRequest | None = None,
    ) -> FileCleanupResult:
        """Stage Reset cleanup while reusing the established asset policy.

        A durable AstroJournal request stops at DB preparation. The existing
        non-request callers keep their separate asset cleanup contract.
        """
        if self.service_name == self.SERVICE_NAME and _request is None:
            raise ValueError("AstroJournal file cleanup requires a durable request")
        common_file = lock_common_file(self.db, file_id)
        if common_file is None:
            return FileCleanupResult(file_id=file_id, status=FileCleanupStatus.FILE_NOT_FOUND)

        active_record_exists = False
        if self.service_name == self.SERVICE_NAME:
            active_record_exists = (
                self.db.query(ObservationRecord.id)
                .filter(ObservationRecord.file_id == file_id)
                .filter(ObservationRecord.service_name == self.SERVICE_NAME)
                .filter(ObservationRecord.deleted_at.is_(None))
                .first()
                is not None
            )
        if active_record_exists:
            return FileCleanupResult(
                file_id=file_id,
                status=FileCleanupStatus.PRESERVED_ACTIVE_RECORD,
            )

        if self.service_name == self.SERVICE_NAME and UploadJobRepository(
            self.db,
        ).has_pending_astro_observation(common_file.file_id):
            return FileCleanupResult(
                file_id=file_id, status=FileCleanupStatus.PRESERVED_PENDING_ASTRO_UPLOAD,
            )

        plate_jobs = PlateSolveJobRepository(self.db)
        plate_job = (
            plate_jobs.get_by_common_file_id(file_id, for_update=True)
            if self.service_name == self.SERVICE_NAME else None
        )
        retired = plate_job is not None and plate_jobs.is_retired(plate_job)
        resolved = retired and plate_job.last_error == OBSERVATION_REMOVAL_RESOLVED
        already_cleaned = common_file.deleted and not any(
            (common_file.original_path, common_file.preview_path, common_file.thumb_path)
        )
        if resolved:
            # The same SHA may be uploaded again before its new observation
            # is created. A replay of the old DELETE must not delete that upload.
            return FileCleanupResult(
                file_id=file_id,
                status=(
                    FileCleanupStatus.ALREADY_CLEANED if already_cleaned
                    else FileCleanupStatus.NOT_PENDING_PLATE_SOLVE_CLEANUP
                ),
            )
        if plate_job is not None and plate_job.observation_record_id is None:
            return FileCleanupResult(
                file_id=file_id, status=FileCleanupStatus.PRESERVED_STANDALONE_PLATE_SOLVE,
            )

        if _request is not None and retired:
            plate_jobs.retire_expired_claim(plate_job)
        if plate_job is not None and plate_job.status in (
            PlateSolveJobStatus.WAITING, PlateSolveJobStatus.PROCESSING,
        ):
            return FileCleanupResult(
                file_id=file_id, status=FileCleanupStatus.PRESERVED_ACTIVE_PLATE_SOLVE,
            )

        other_service_exists = (
            self.db.query(CommonFileService.id)
            .filter(CommonFileService.file_id == file_id)
            .filter(CommonFileService.service_name != self.service_name)
            .first()
            is not None
        )
        if other_service_exists:
            try:
                self.db.query(CommonFileService).filter(
                    CommonFileService.file_id == file_id,
                    CommonFileService.service_name == self.service_name,
                ).delete(synchronize_session=False)
                if retired:
                    plate_job.last_error = OBSERVATION_REMOVAL_RESOLVED
                if commit:
                    self.db.commit()
                else:
                    self.db.flush()
            except Exception:
                self.db.rollback()
                logger.exception(
                    "Failed to remove AstroJournal file link: common_file_id=%s",
                    file_id,
                )
                return FileCleanupResult(
                    file_id=file_id,
                    status=FileCleanupStatus.DATABASE_CLEANUP_FAILED,
                )
            return FileCleanupResult(
                file_id=file_id,
                status=FileCleanupStatus.PRESERVED_OTHER_SERVICE,
            )

        processing_vision_exists = (
            self.db.query(CommonVisionJob.id)
            .filter(CommonVisionJob.file_id == file_id)
            .filter(CommonVisionJob.deleted.is_(False))
            .filter(CommonVisionJob.status == VisionJobStatus.PROCESSING)
            .first()
            is not None
        )
        if processing_vision_exists:
            return FileCleanupResult(
                file_id=file_id,
                status=FileCleanupStatus.PRESERVED_PROCESSING_VISION,
            )

        active_plate_solve_exists = self.service_name != self.SERVICE_NAME and (
            self.db.query(AstroPlateSolveJob.id)
            .filter(AstroPlateSolveJob.common_file_id == file_id)
            .filter(
                AstroPlateSolveJob.status.in_(
                    [PlateSolveJobStatus.WAITING, PlateSolveJobStatus.PROCESSING]
                )
            )
            .first()
            is not None
        )
        if active_plate_solve_exists:
            return FileCleanupResult(
                file_id=file_id,
                status=FileCleanupStatus.PRESERVED_ACTIVE_PLATE_SOLVE,
            )

        if already_cleaned:
            if retired:
                plate_jobs.discard_retired_result(plate_job)
                if commit:
                    self.db.commit()
            return FileCleanupResult(
                file_id=file_id,
                status=FileCleanupStatus.ALREADY_CLEANED,
            )

        if _request is not None:
            _request.original_path = common_file.original_path
            _request.preview_path = common_file.preview_path
            _request.thumb_path = common_file.thumb_path
            self._stage_file_database_cleanup(common_file, plate_job if retired else None)
            _request.ready = True
            return FileCleanupResult(file_id, FileCleanupStatus.READY_FOR_ASSET_DELETE)

        asset_results = self.storage_service.delete_common_file_assets(common_file)
        if any(
            result not in self.SUCCESSFUL_ASSET_RESULTS
            for result in asset_results.values()
        ):
            logger.error(
                "AstroJournal asset cleanup incomplete: common_file_id=%s results=%s",
                file_id,
                asset_results,
            )
            return FileCleanupResult(
                file_id=file_id,
                status=FileCleanupStatus.ASSET_DELETE_FAILED,
                physical_file_deleted=any(
                    result == AssetDeleteStatus.DELETED
                    for result in asset_results.values()
                ),
                asset_results=asset_results,
            )

        try:
            self._stage_file_database_cleanup(common_file, plate_job if retired else None)
            if commit:
                self.db.commit()
            else:
                self.db.flush()
        except Exception:
            self.db.rollback()
            logger.exception(
                "AstroJournal CommonFile database cleanup failed: common_file_id=%s",
                file_id,
            )
            return FileCleanupResult(
                file_id=file_id,
                status=FileCleanupStatus.DATABASE_CLEANUP_FAILED,
                physical_file_deleted=any(
                    result == AssetDeleteStatus.DELETED
                    for result in asset_results.values()
                ),
                asset_results=asset_results,
            )

        return FileCleanupResult(
            file_id=file_id,
            status=FileCleanupStatus.CLEANED,
            physical_file_deleted=any(
                result == AssetDeleteStatus.DELETED
                for result in asset_results.values()
            ),
            asset_results=asset_results,
        )

    def _stage_file_database_cleanup(self, common_file: CommonFile, retired_job: AstroPlateSolveJob | None) -> None:
        file_id = common_file.id
        self.db.query(CommonFileMetadata).filter_by(file_id=file_id).delete(synchronize_session=False)
        self.db.query(CommonFileTag).filter_by(file_id=file_id).delete(synchronize_session=False)
        self.db.query(CommonVisionJob).filter_by(file_id=file_id).update(
            {CommonVisionJob.deleted: True}, synchronize_session=False,
        )
        self.db.query(CommonFileService).filter_by(file_id=file_id, service_name=self.service_name).delete(
            synchronize_session=False,
        )
        # The row remains a tombstone for the soft-deleted observations' FK.
        common_file.original_path = common_file.preview_path = common_file.thumb_path = None
        common_file.deleted = True
        if retired_job is not None:
            PlateSolveJobRepository(self.db).discard_retired_result(retired_job)

    def stage_reset_file_cleanup(self, common_files: list[CommonFile]) -> list[tuple[int, str]]:
        """Save the paths before tombstoning, under the caller's exclusive Reset lock."""
        if not common_files:
            return []
        by_file_id = {
            row.common_file_id: row for row in self.db.query(AstroFileCleanupRequest)
            .filter(AstroFileCleanupRequest.common_file_id.in_([item.id for item in common_files]))
            .all()
        }
        scheduled = []
        for common_file in common_files:
            request = by_file_id.get(common_file.id)
            paths = (common_file.original_path, common_file.preview_path, common_file.thumb_path)
            if request is None and not any(paths):
                continue
            if request is None:
                request = AstroFileCleanupRequest(common_file_id=common_file.id, token=str(uuid4()))
                self.db.add(request)
            if not request.ready or any(paths):
                request.original_path, request.preview_path, request.thumb_path = paths
            request.ready = True
            scheduled.append((common_file.id, request.token))
        return scheduled

    def stage_reset_database_cleanup(
        self,
        *,
        astro_only_file_ids: list[int],
        target_file_ids: list[int],
    ) -> int:
        """Bulk-stage CommonFile cleanup without touching MemoryKeeper state."""
        if astro_only_file_ids:
            self.db.query(CommonFileMetadata).filter(
                CommonFileMetadata.file_id.in_(astro_only_file_ids)
            ).delete(synchronize_session=False)
            self.db.query(CommonFileTag).filter(
                CommonFileTag.file_id.in_(astro_only_file_ids)
            ).delete(synchronize_session=False)
            self.db.query(CommonVisionJob).filter(
                CommonVisionJob.file_id.in_(astro_only_file_ids)
            ).update(
                {CommonVisionJob.deleted: True},
                synchronize_session=False,
            )
            self.db.query(CommonFile).filter(
                CommonFile.id.in_(astro_only_file_ids)
            ).update(
                {
                    CommonFile.original_path: None,
                    CommonFile.preview_path: None,
                    CommonFile.thumb_path: None,
                    CommonFile.deleted: True,
                },
                synchronize_session=False,
            )
        removed_links = 0
        if target_file_ids:
            removed_links = self.db.query(CommonFileService).filter(
                CommonFileService.file_id.in_(target_file_ids),
                CommonFileService.service_name == self.service_name,
            ).delete(synchronize_session=False)
        self.db.flush()
        return int(removed_links or 0)
