from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, func, null, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.astrojournal.models.observation_record import ObservationRecord
from app.astrojournal.models.plate_solve_job import AstroPlateSolveJob
from app.common.models.file import CommonFile
from app.common.models.file_service import CommonFileService


# Persist deletion intent on the existing queue row. This value is reserved
# for lifecycle transitions, not provider errors.
OBSERVATION_REMOVED = "[astrojournal] Last observation deleted"
OBSERVATION_REMOVAL_RESOLVED = "[astrojournal] Last observation deleted; cleanup resolved"
LEGACY_OBSERVATION_REMOVED = "Observation record was deleted before Plate Solve started"
REMOVAL_MARKERS = (
    OBSERVATION_REMOVED, OBSERVATION_REMOVAL_RESOLVED, LEGACY_OBSERVATION_REMOVED,
)
SCALAR_RESULT_FIELDS = (
    "ra", "dec", "rotation", "pixel_scale", "field_width", "field_height", "parity",
)


class PlateSolveJobStatus:
    WAITING = "WAITING"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"

    ALL = (WAITING, PROCESSING, COMPLETED, FAILED)


class PlateSolveJobRepository:
    def __init__(self, db: Session, *, claim_started_at: datetime | None = None) -> None:
        self.db = db
        self.claim_started_at = claim_started_at

    def enqueue(
        self,
        *,
        common_file_id: int,
        observation_record_id: str | None,
    ) -> tuple[AstroPlateSolveJob, bool]:
        existing = self.get_by_common_file_id(common_file_id, for_update=True)
        if existing is not None:
            # A standalone submission remains standalone even if an observation
            # later displays the shared result. Only re-registration may revive
            # a retired observation-owned job.
            if observation_record_id is not None and self.is_retired(existing):
                existing.observation_record_id = observation_record_id
                if existing.status == PlateSolveJobStatus.COMPLETED:
                    existing.last_error = None
                else:
                    self.retry(existing)
                self.db.flush()
            return existing, False

        job = AstroPlateSolveJob(
            common_file_id=common_file_id,
            observation_record_id=observation_record_id,
            status=PlateSolveJobStatus.WAITING,
            attempts=0,
        )
        try:
            with self.db.begin_nested():
                self.db.add(job)
                self.db.flush()
            return job, True
        except IntegrityError:
            existing = self.get_by_common_file_id(common_file_id)
            if existing is None:
                raise
            return existing, False

    def get(self, job_id: str) -> AstroPlateSolveJob | None:
        return self.db.get(AstroPlateSolveJob, job_id)

    def get_by_common_file_id(
        self, common_file_id: int, *, for_update: bool = False,
    ) -> AstroPlateSolveJob | None:
        query = self.db.query(AstroPlateSolveJob).filter(
            AstroPlateSolveJob.common_file_id == common_file_id
        )
        if for_update:
            query = query.populate_existing().with_for_update()
        return query.first()

    @staticmethod
    def is_retired(job: AstroPlateSolveJob) -> bool:
        return job.observation_record_id is not None and job.last_error in REMOVAL_MARKERS

    def claim_next(
        self,
        *,
        worker_id: str,
        lease_seconds: int,
    ) -> AstroPlateSolveJob | None:
        now = datetime.now(timezone.utc)
        active_file = self.db.query(CommonFile.id).join(
            CommonFileService, CommonFileService.file_id == CommonFile.id,
        ).filter(
            CommonFile.id == AstroPlateSolveJob.common_file_id,
            CommonFile.deleted.is_(False),
            CommonFileService.service_name == "AstroJournal",
        ).exists()
        active_observation = self.db.query(ObservationRecord.id).filter(
            ObservationRecord.file_id == AstroPlateSolveJob.common_file_id,
            ObservationRecord.service_name == "AstroJournal",
            ObservationRecord.deleted_at.is_(None),
        ).exists()
        job = (
            self.db.query(AstroPlateSolveJob)
            .filter(active_file)
            .filter(or_(AstroPlateSolveJob.observation_record_id.is_(None), active_observation))
            .filter(or_(
                AstroPlateSolveJob.observation_record_id.is_(None),
                AstroPlateSolveJob.last_error.is_(None),
                AstroPlateSolveJob.last_error.notin_(REMOVAL_MARKERS),
            ))
            .filter(
                or_(
                    AstroPlateSolveJob.status == PlateSolveJobStatus.WAITING,
                    and_(
                        AstroPlateSolveJob.status == PlateSolveJobStatus.PROCESSING,
                        or_(
                            AstroPlateSolveJob.lease_expires_at.is_(None),
                            AstroPlateSolveJob.lease_expires_at < now,
                        ),
                    ),
                )
            )
            .order_by(AstroPlateSolveJob.created_at.asc(), AstroPlateSolveJob.id.asc())
            .populate_existing()
            .with_for_update(skip_locked=True)
            .first()
        )
        if job is None:
            return None
        job.status = PlateSolveJobStatus.PROCESSING
        if job.provider_submission_id is None and job.provider_job_id is None:
            job.attempts = int(job.attempts or 0) + 1
        job.started_at = now
        job.completed_at = None
        job.last_error = None
        job.worker_id = worker_id
        job.lease_expires_at = now + timedelta(seconds=lease_seconds)
        self.db.flush()
        return job

    def touch_lease(
        self,
        *,
        job_id: str,
        worker_id: str,
        lease_seconds: int,
    ) -> bool:
        now = datetime.now(timezone.utc)
        updated = (
            self._owned_processing_query(job_id=job_id, worker_id=worker_id)
            .update(
                {
                    AstroPlateSolveJob.lease_expires_at: now
                    + timedelta(seconds=lease_seconds),
                    AstroPlateSolveJob.updated_at: now,
                },
                synchronize_session=False,
            )
        )
        return updated == 1

    def record_submission(
        self,
        *,
        job_id: str,
        worker_id: str,
        submission_id: int,
    ) -> AstroPlateSolveJob | None:
        job = self.get_owned_processing(job_id=job_id, worker_id=worker_id)
        if job is None:
            return None
        job.provider_submission_id = submission_id
        self.db.flush()
        return job

    def record_provider_job(
        self,
        *,
        job_id: str,
        worker_id: str,
        provider_job_id: int,
    ) -> AstroPlateSolveJob | None:
        job = self.get_owned_processing(job_id=job_id, worker_id=worker_id)
        if job is None:
            return None
        job.provider_job_id = provider_job_id
        self.db.flush()
        return job

    def record_replacement_submission(
        self,
        *,
        job_id: str,
        worker_id: str,
        submission_id: int,
    ) -> AstroPlateSolveJob | None:
        """Replace confirmed-missing provider work after a new submit succeeds."""
        job = self.get_owned_processing(job_id=job_id, worker_id=worker_id)
        if job is None:
            return None
        job.provider_submission_id = submission_id
        job.provider_job_id = None
        job.wcs = None
        job.attempts = int(job.attempts or 0) + 1
        self.db.flush()
        return job

    def mark_retryable(
        self,
        *,
        job_id: str,
        worker_id: str,
        error_message: str,
    ) -> AstroPlateSolveJob | None:
        """Release a transient provider failure without losing provider IDs."""
        job = self.get_owned_processing(job_id=job_id, worker_id=worker_id)
        if job is None:
            return None
        if self.is_retired(job):
            return self._finish_retired_claim(job)
        job.status = PlateSolveJobStatus.WAITING
        job.started_at = None
        job.completed_at = None
        job.last_error = error_message
        job.worker_id = None
        job.lease_expires_at = None
        self.db.flush()
        return job

    def mark_completed(
        self,
        *,
        job_id: str,
        worker_id: str,
        provider: dict[str, object],
    ) -> AstroPlateSolveJob | None:
        job = self.get_owned_processing(job_id=job_id, worker_id=worker_id)
        if job is None:
            return None
        if self.is_retired(job):
            return self._finish_retired_claim(job)
        job.status = PlateSolveJobStatus.COMPLETED
        job.provider_job_id = _optional_int(provider.get("provider_job_id"))
        for field in SCALAR_RESULT_FIELDS:
            value = provider.get(field)
            setattr(job, field, float(value) if value is not None else None)
        wcs = provider.get("wcs")
        job.wcs = dict(wcs) if isinstance(wcs, dict) else None
        job.completed_at = datetime.now(timezone.utc)
        job.last_error = None
        job.worker_id = None
        job.lease_expires_at = None
        self.db.flush()
        return job

    def mark_failed(
        self,
        *,
        job_id: str,
        worker_id: str,
        error_message: str,
    ) -> AstroPlateSolveJob | None:
        job = self.get_owned_processing(job_id=job_id, worker_id=worker_id)
        if job is None:
            return None
        if self.is_retired(job):
            return self._finish_retired_claim(job)
        job.status = PlateSolveJobStatus.FAILED
        job.completed_at = datetime.now(timezone.utc)
        job.last_error = error_message
        job.worker_id = None
        job.lease_expires_at = None
        self.db.flush()
        return job

    def retry(self, job: AstroPlateSolveJob) -> AstroPlateSolveJob:
        """Requeue a failed job while retaining all reusable provider identifiers."""
        job.status = PlateSolveJobStatus.WAITING
        for field in SCALAR_RESULT_FIELDS:
            setattr(job, field, None)
        job.wcs = None
        job.started_at = None
        job.completed_at = None
        job.last_error = None
        job.worker_id = None
        job.lease_expires_at = None
        self.db.flush()
        return job

    def request_retirement(self, job: AstroPlateSolveJob) -> None:
        """Caller holds the refreshed job row lock and checked active references."""
        if job.observation_record_id is None:
            return
        job.last_error = OBSERVATION_REMOVED
        if job.status == PlateSolveJobStatus.WAITING:
            self._finish_retired_claim(job)
        self.db.flush()

    def retire_expired_claim(self, job: AstroPlateSolveJob) -> None:
        if not self.is_retired(job) or job.status != PlateSolveJobStatus.PROCESSING:
            return
        expires = job.lease_expires_at
        if expires is not None and expires.tzinfo is None:
            # SQLite round trips timestamps without their UTC offset.
            expires = expires.replace(tzinfo=timezone.utc)
        if expires is None or expires <= datetime.now(timezone.utc):
            self._finish_retired_claim(job)

    def discard_retired_result(self, job: AstroPlateSolveJob) -> None:
        """Keep the unique queue identity, not the result for a removed asset."""
        for field in SCALAR_RESULT_FIELDS:
            setattr(job, field, None)
        job.wcs = null()  # SQL NULL, not a JSON null document.
        job.provider_submission_id = None
        job.provider_job_id = None
        job.last_error = OBSERVATION_REMOVAL_RESOLVED
        self._finish_retired_claim(job)

    def _finish_retired_claim(self, job: AstroPlateSolveJob) -> AstroPlateSolveJob:
        job.status = PlateSolveJobStatus.FAILED
        job.completed_at = datetime.now(timezone.utc)
        job.worker_id = None
        job.lease_expires_at = None
        self.db.flush()
        return job

    def count_by_status(self) -> dict[str, int]:
        counts = {status: 0 for status in PlateSolveJobStatus.ALL}
        rows = (
            self.db.query(AstroPlateSolveJob.status, func.count(AstroPlateSolveJob.id))
            .group_by(AstroPlateSolveJob.status)
            .all()
        )
        for status, count in rows:
            if status in counts:
                counts[str(status)] = int(count)
        return counts

    def get_owned_processing(
        self,
        *,
        job_id: str,
        worker_id: str,
    ) -> AstroPlateSolveJob | None:
        return self._owned_processing_query(
            job_id=job_id, worker_id=worker_id,
        ).populate_existing().with_for_update().first()

    def _owned_processing_query(self, *, job_id: str, worker_id: str):
        query = (
            self.db.query(AstroPlateSolveJob)
            .filter(AstroPlateSolveJob.id == job_id)
            .filter(AstroPlateSolveJob.status == PlateSolveJobStatus.PROCESSING)
            .filter(AstroPlateSolveJob.worker_id == worker_id)
        )
        if self.claim_started_at is not None:
            query = query.filter(AstroPlateSolveJob.started_at == self.claim_started_at)
        return query


def _optional_int(value: object) -> int | None:
    return int(value) if value is not None else None
