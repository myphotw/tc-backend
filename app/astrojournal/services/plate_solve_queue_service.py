from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import logging
from typing import Iterator

from sqlalchemy.orm import Session

from app.astrojournal.models.observation_record import ObservationRecord
from app.astrojournal.models.plate_solve_job import AstroPlateSolveJob
from app.astrojournal.repositories.plate_solve_job_repository import (
    PlateSolveJobRepository,
    PlateSolveJobStatus,
)
from app.astrojournal.services.file_cleanup_service import lock_common_file
from app.astrojournal.services.reset_guard import acquire_astrojournal_reset_lock
from app.common.models.file import CommonFile
from app.common.repositories.change_event_repository import (
    ChangeEventRepository,
    ChangeOperation,
)
from app.common.repositories.file_service_repository import FileServiceRepository
from app.common.services.api_clients.base_client import (
    ApiClientError,
    ExternalApiErrorCode,
)

logger = logging.getLogger(__name__)


class PlateSolveQueueService:
    SERVICE_NAME = "AstroJournal"
    RESOURCE_TYPE = "ObservationRecord"

    def __init__(self, db: Session, *, claim_started_at: datetime | None = None) -> None:
        self.db = db
        self.repository = PlateSolveJobRepository(db, claim_started_at=claim_started_at)

    def enqueue(
        self,
        *,
        common_file_id: int,
        observation_record_id: str | None,
        commit: bool = True,
    ) -> tuple[AstroPlateSolveJob, bool]:
        job, created = self.repository.enqueue(
            common_file_id=common_file_id,
            observation_record_id=observation_record_id,
        )
        if commit:
            with self._commit_keep_state():
                pass
        return job, created

    def get_optional(self, job_id: str) -> AstroPlateSolveJob | None:
        return self.repository.get(job_id)

    def get_for_file(self, common_file_id: int) -> AstroPlateSolveJob | None:
        return self.repository.get_by_common_file_id(common_file_id)

    def response(self, job: AstroPlateSolveJob) -> dict[str, object]:
        result = None
        if job.status == PlateSolveJobStatus.COMPLETED:
            common_file = self.db.get(CommonFile, job.common_file_id)
            result = {
                "ra": job.ra,
                "dec": job.dec,
                "rotation": job.rotation,
                "pixel_scale": job.pixel_scale,
                "field_width": job.field_width,
                "field_height": job.field_height,
                "parity": job.parity,
                "image_width": (
                    common_file.width if common_file is not None else None
                ),
                "image_height": (
                    common_file.height if common_file is not None else None
                ),
                "wcs": job.wcs,
            }
        return {
            "job_id": job.id,
            "status": job.status,
            "common_file_id": job.common_file_id,
            "provider": job.provider,
            "result": result,
            "provider_metadata": {
                "submission_id": job.provider_submission_id,
                "provider_job_id": job.provider_job_id,
            },
        }

    def summary(self) -> dict[str, int]:
        counts = self.repository.count_by_status()
        return {"total": sum(counts.values()), **counts}

    def retry(self, job_id: str) -> AstroPlateSolveJob:
        common_file = self._lock_job_file(job_id)
        if common_file is None:
            self._raise_invalid_job()
        job = self.repository.get_by_common_file_id(common_file.id, for_update=True)
        if job is None:
            self._raise_invalid_job()
        if (
            self.repository.is_retired(job)
            or common_file.deleted
            or FileServiceRepository(self.db).get(
                file_id=common_file.id, service_name=self.SERVICE_NAME,
            ) is None
            or (
                job.observation_record_id is not None
                and not self._has_active_observation(common_file.id)
            )
        ):
            raise ApiClientError(
                "Plate Solve job cannot be retried for a removed AstroJournal photo",
                code=ExternalApiErrorCode.INVALID_REQUEST,
            )
        if job.status != PlateSolveJobStatus.FAILED:
            raise ApiClientError(
                "Only FAILED Plate Solve jobs can be retried",
                code=ExternalApiErrorCode.INVALID_REQUEST,
            )
        logger.info(
            "Retrying failed Plate Solve job_id=%s while preserving "
            "provider_submission_id=%s provider_job_id=%s",
            job.id,
            job.provider_submission_id,
            job.provider_job_id,
        )
        self.repository.retry(job)
        self._sync_observation_status(job, PlateSolveJobStatus.WAITING)
        with self._commit_keep_state():
            pass
        return job

    def on_observation_deleted(
        self,
        *,
        common_file_id: int,
        observation_record_id: str,
    ) -> bool:
        """Reassign a shared job or retire it. Return whether this was the last observation."""
        # The deletion transaction already owns the CommonFile row lock.
        surviving_id = self.db.query(ObservationRecord.id).filter(
            ObservationRecord.file_id == common_file_id,
            ObservationRecord.service_name == self.SERVICE_NAME,
            ObservationRecord.deleted_at.is_(None),
        ).order_by(ObservationRecord.id).limit(1).scalar()
        job = self.repository.get_by_common_file_id(
            common_file_id, for_update=True,
        )
        if surviving_id is not None:
            if job is not None and job.observation_record_id == observation_record_id:
                job.observation_record_id = surviving_id
            return False
        if job is not None:
            self.repository.request_retirement(job)
        return True

    def _has_active_observation(self, common_file_id: int) -> bool:
        return (
            self.db.query(ObservationRecord.id)
            .filter(ObservationRecord.file_id == common_file_id)
            .filter(ObservationRecord.service_name == self.SERVICE_NAME)
            .filter(ObservationRecord.deleted_at.is_(None))
            .first()
            is not None
        )

    def claim_next(
        self,
        *,
        worker_id: str,
        lease_seconds: int,
    ) -> AstroPlateSolveJob | None:
        acquire_astrojournal_reset_lock(self.db, exclusive=False)
        job = self.repository.claim_next(
            worker_id=worker_id,
            lease_seconds=lease_seconds,
        )
        if job is None:
            self.db.rollback()
            return None
        # Release the queue row before touching ObservationRecord. Keeping both
        # locks in one transaction would invert the delete/reset lock order.
        with self._commit_keep_state():
            pass
        self._lock_job_file(job.id)
        current = PlateSolveJobRepository(
            self.db, claim_started_at=job.started_at,
        ).get_owned_processing(job_id=job.id, worker_id=worker_id)
        if current is None:
            self.db.rollback()
            return None
        if not self.repository.is_retired(current):
            self._sync_observation_status(current, PlateSolveJobStatus.PROCESSING)
        with self._commit_keep_state():
            pass
        return current

    def touch_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int,
    ) -> bool:
        touched = self.repository.touch_lease(
            job_id=job_id,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
        )
        self.db.commit()
        return touched

    def record_submission(
        self,
        *,
        job_id: str,
        worker_id: str,
        submission_id: int,
    ) -> None:
        job = self.repository.record_submission(
            job_id=job_id,
            worker_id=worker_id,
            submission_id=submission_id,
        )
        if job is None:
            self.db.rollback()
            raise RuntimeError("Plate Solve job lease was lost")
        self.db.commit()

    def record_provider_job(
        self,
        *,
        job_id: str,
        worker_id: str,
        provider_job_id: int,
    ) -> None:
        job = self.repository.record_provider_job(
            job_id=job_id,
            worker_id=worker_id,
            provider_job_id=provider_job_id,
        )
        if job is None:
            self.db.rollback()
            raise RuntimeError("Plate Solve job lease was lost")
        self.db.commit()

    def record_replacement_submission(
        self,
        *,
        job_id: str,
        worker_id: str,
        submission_id: int,
    ) -> None:
        job = self.repository.record_replacement_submission(
            job_id=job_id,
            worker_id=worker_id,
            submission_id=submission_id,
        )
        if job is None:
            self.db.rollback()
            raise RuntimeError("Plate Solve job lease was lost")
        self.db.commit()

    def requeue_transient(
        self,
        *,
        job_id: str,
        worker_id: str,
        error_message: str,
    ) -> AstroPlateSolveJob:
        self._lock_job_file(job_id)
        job = self.repository.mark_retryable(
            job_id=job_id,
            worker_id=worker_id,
            error_message=error_message,
        )
        if job is None:
            self.db.rollback()
            raise RuntimeError("Plate Solve job lease was lost")
        if not self.repository.is_retired(job):
            self._sync_observation_status(job, PlateSolveJobStatus.WAITING)
        with self._commit_keep_state():
            pass
        return job

    def complete(
        self,
        *,
        job_id: str,
        worker_id: str,
        provider: dict[str, object],
    ) -> AstroPlateSolveJob:
        self._lock_job_file(job_id)
        job = self.repository.mark_completed(
            job_id=job_id,
            worker_id=worker_id,
            provider=provider,
        )
        if job is None:
            self.db.rollback()
            raise RuntimeError("Plate Solve job lease was lost")
        if not self.repository.is_retired(job):
            self._sync_observation_status(job, PlateSolveJobStatus.COMPLETED)
        with self._commit_keep_state():
            pass
        return job

    def fail(
        self,
        *,
        job_id: str,
        worker_id: str,
        error_message: str,
    ) -> AstroPlateSolveJob:
        self._lock_job_file(job_id)
        job = self.repository.mark_failed(
            job_id=job_id,
            worker_id=worker_id,
            error_message=error_message,
        )
        if job is None:
            self.db.rollback()
            raise RuntimeError("Plate Solve job lease was lost")
        if not self.repository.is_retired(job):
            self._sync_observation_status(job, PlateSolveJobStatus.FAILED)
        with self._commit_keep_state():
            pass
        return job

    def _lock_job_file(self, job_id: str) -> CommonFile | None:
        # Claim commits before acquiring this lock. All paths that also
        # update observations take the file lock before locking the job.
        acquire_astrojournal_reset_lock(self.db, exclusive=False)
        file_id = self.db.query(AstroPlateSolveJob.common_file_id).filter(
            AstroPlateSolveJob.id == job_id,
        ).scalar()
        return lock_common_file(self.db, file_id) if file_id is not None else None

    def _sync_observation_status(
        self,
        job: AstroPlateSolveJob,
        status: str,
    ) -> None:
        records = (
            self.db.query(ObservationRecord)
            .filter(ObservationRecord.file_id == job.common_file_id)
            .filter(ObservationRecord.service_name == self.SERVICE_NAME)
            .filter(ObservationRecord.deleted_at.is_(None))
            .with_for_update()
            .all()
        )
        for record in records:
            if record.plate_solve_status == status:
                continue
            record.plate_solve_status = status
            record.revision = int(record.revision or 0) + 1
            self.db.flush()
            ChangeEventRepository(self.db).append(
                service_name=self.SERVICE_NAME,
                resource_type=self.RESOURCE_TYPE,
                resource_id=record.id,
                operation=ChangeOperation.UPDATE,
                revision=record.revision,
            )

    @contextmanager
    def _commit_keep_state(self) -> Iterator[None]:
        previous = self.db.expire_on_commit
        self.db.expire_on_commit = False
        try:
            yield
            self.db.commit()
        finally:
            self.db.expire_on_commit = previous

    @staticmethod
    def _raise_invalid_job() -> None:
        raise ApiClientError(
            "Plate solve job_id is invalid",
            code=ExternalApiErrorCode.INVALID_REQUEST,
        )
