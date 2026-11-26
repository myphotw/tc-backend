"""Upload job 저장소."""

from __future__ import annotations

import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterator

from sqlalchemy import and_, case, event, func, or_, select, update
from sqlalchemy.orm import Session

from app.common.models.file import CommonFile
from app.common.models.upload_job import UploadJob

logger = logging.getLogger(__name__)

# Machine-readable log lines on completed AstroJournal uploads.
# Match the escaped line delimiter used by the existing upload log.
_ASTRO_AWAITING_OBSERVATION = "\\nASTRO_REUSE_AWAITING_OBSERVATION\\n"
_ASTRO_OBSERVATION_CREATED = "\\nASTRO_REUSE_OBSERVATION_CREATED\\n"


def _astro_storage_hold(file_sha: str, *, restored: bool = False) -> str:
    # SHA lives in this staged marker so PROCESSING jobs do not expose a
    # backend_file_id before the existing upload completion boundary.
    kind = "RESTORE" if restored else "STORAGE"
    return f"\\nASTRO_{kind}_AWAITING_OBSERVATION:{file_sha}\\n"


_CLAIMED_WORKER_RE = re.compile(r"CLAIMED worker=([^\s\\]+)")

# Interactive services are claimed ahead of bulk services. Add future
# interactive services here without changing the claim query structure.
_SERVICE_CLAIM_PRIORITIES = {
    "AstroJournal": 0,
}
_DEFAULT_SERVICE_CLAIM_PRIORITY = 100


class UploadJobStatus:
    """업로드 작업 상태 값."""

    WAITING = "WAITING"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class UploadClaim:
    """A job-scoped generation, captured from the committed claim, not a later lookup."""

    job_id: str
    generation: int

    @classmethod
    def from_job(cls, job: UploadJob) -> UploadClaim:
        if job.status != UploadJobStatus.PROCESSING or job.retry_count is None:
            raise ValueError("Expected a persisted PROCESSING upload claim")
        return cls(job.job_id, job.retry_count)


class UploadClaimLost(RuntimeError):
    """This attempt no longer owns the upload job."""


class UploadJobRepository:
    """common_upload_jobs 저장소."""

    def __init__(self, db: Session, *, claim: UploadClaim | None = None) -> None:
        self.db = db
        self.claim = claim
        self._guarding_logs = False
        self._pending_logs: list[str] | None = None

    def _claim_conditions(self, job_id: str) -> tuple:
        claim = self.claim
        if claim is None or claim.job_id != job_id:
            raise UploadClaimLost(f"No matching upload claim: job_id={job_id}")
        return (
            UploadJob.job_id == claim.job_id,
            UploadJob.status == UploadJobStatus.PROCESSING,
            UploadJob.retry_count == claim.generation,
        )

    def require_current_claim(self, job_id: str, *, lock: bool = False) -> None:
        conditions = self._claim_conditions(job_id)
        with self.db.no_autoflush:
            if lock and self._dialect_name() != "postgresql":
                # SQLite ignores FOR UPDATE. Acquire its write lock with the
                # same compare-and-set predicate before a guarded ORM write.
                found = self.db.execute(
                    update(UploadJob).where(*conditions)
                    .values(retry_count=UploadJob.retry_count)
                    .execution_options(synchronize_session=False)
                ).rowcount == 1
            else:
                query = self.db.query(UploadJob.id).filter(*conditions)
                if lock:
                    query = query.with_for_update()
                found = query.scalar() is not None
        if not found:
            raise UploadClaimLost(f"Upload claim is no longer current: job_id={job_id}")

    @contextmanager
    def guard_processing_logs(
        self,
        pending_logs: list[str] | None = None,
        *,
        check_progress: Callable[[], None] | None = None,
    ) -> Iterator[None]:
        """Fence ORM log flushes, including commits inside individual plugins."""
        claim = self.claim
        if check_progress is not None and claim is None:
            raise ValueError("An upload claim is required to renew the lease at commit")

        def before_flush(session: Session, *_: object) -> None:
            if check_progress is not None:
                check_progress()
            for job in session.dirty:
                if isinstance(job, UploadJob) and session.is_modified(job, include_collections=False):
                    self.require_current_claim(job.job_id, lock=True)

        def before_commit(session: Session) -> None:
            if check_progress is not None and claim is not None and not session.in_nested_transaction():
                check_progress()
                session.flush()
                # The background heartbeat can skip a lock we hold. Refresh
                # after the pipeline's writes, just before releasing it, not
                # from a second session that could wait on our own row lock.
                check_progress()
                self._renew_processing_lease(claim.job_id)

        def after_commit(session: Session) -> None:
            # Releasing a savepoint does not make these lines durable.
            if pending_logs is not None and not session.in_nested_transaction():
                pending_logs.clear()

        event.listen(self.db, "before_flush", before_flush)
        event.listen(self.db, "before_commit", before_commit)
        event.listen(self.db, "after_commit", after_commit)
        self._guarding_logs = True
        self._pending_logs = pending_logs
        try:
            yield
        finally:
            self._guarding_logs = False
            self._pending_logs = None
            event.remove(self.db, "before_flush", before_flush)
            event.remove(self.db, "before_commit", before_commit)
            event.remove(self.db, "after_commit", after_commit)

    @contextmanager
    def _commit_keep_state(self) -> Iterator[None]:
        """commit 후 refresh SELECT를 피하기 위해 expire_on_commit을 잠시 끈다."""
        previous = self.db.expire_on_commit
        self.db.expire_on_commit = False
        try:
            yield
            self.db.commit()
        finally:
            self.db.expire_on_commit = previous

    def _dialect_name(self) -> str:
        bind = self.db.get_bind()
        return bind.dialect.name if bind is not None else ""

    @staticmethod
    def _waiting_order_by() -> tuple:
        """서비스 우선순위 후 서비스 내부 FIFO 정렬을 반환한다."""
        service_priority = case(
            _SERVICE_CLAIM_PRIORITIES,
            value=UploadJob.service_name,
            else_=_DEFAULT_SERVICE_CLAIM_PRIORITY,
        )
        return (
            service_priority.asc(),
            UploadJob.created_at.asc(),
            UploadJob.id.asc(),
        )

    def create_waiting_job(
        self,
        *,
        job_id: str,
        source_type: str,
        incoming_path: str,
        service_name: str = "MemoryKeeper",
        client_file_id: str | None = None,
        client_content_sha256: str | None = None,
        processing_log: str | None = None,
    ) -> UploadJob:
        """WAITING 상태의 업로드 작업을 생성한다."""
        job = UploadJob(
            job_id=job_id,
            source_type=source_type,
            status=UploadJobStatus.WAITING,
            incoming_path=incoming_path,
            service_name=service_name,
            client_file_id=client_file_id,
            client_content_sha256=client_content_sha256,
            processing_log=processing_log,
        )
        self.db.add(job)
        self.db.flush()
        with self._commit_keep_state():
            pass
        return job

    def get_by_client_file_id(
        self,
        *,
        service_name: str,
        client_file_id: str,
    ) -> UploadJob | None:
        """Return an existing service-scoped idempotency job."""
        return (
            self.db.query(UploadJob)
            .filter(UploadJob.service_name == service_name)
            .filter(UploadJob.client_file_id == client_file_id)
            .first()
        )

    def resolve_common_file_id(self, file_id: str | None) -> int | None:
        """SHA-256 기반 file_id로 CommonFile 정수 PK를 조회한다."""
        if not file_id:
            return None
        return (
            self.db.query(CommonFile.id)
            .filter(CommonFile.file_id == file_id)
            .scalar()
        )

    def set_client_content_sha256_if_missing(
        self,
        job: UploadJob,
        *,
        client_content_sha256: str,
    ) -> UploadJob:
        """Backfill a hash supplied by a later retry without changing job state."""
        if job.client_content_sha256:
            return job
        job.client_content_sha256 = client_content_sha256
        with self._commit_keep_state():
            pass
        return job

    def get_next_waiting_job(self) -> UploadJob | None:
        """
        가장 오래된 WAITING 작업을 조회한다.

        Worker 실행 경로에서는 claim_next_waiting_job을 사용한다.
        """
        return (
            self.db.query(UploadJob)
            .filter(UploadJob.status == UploadJobStatus.WAITING)
            .order_by(*self._waiting_order_by())
            .first()
        )

    def claim_next_waiting_job(self, worker_id: str) -> UploadJob | None:
        """
        WAITING Job 1건을 원자적으로 claim하여 PROCESSING으로 바꾼다.

        PostgreSQL: SELECT ... FOR UPDATE SKIP LOCKED 후 동일 트랜잭션에서 UPDATE.
        SQLite 등: 동등한 atomic UPDATE fallback.
        claim transaction은 짧게 끝내고 lock을 즉시 해제한다.
        """
        now = datetime.now(timezone.utc)
        claim_line = f"CLAIMED worker={worker_id}\\n"
        dialect = self._dialect_name()

        try:
            if dialect == "postgresql":
                job = self._claim_postgres(worker_id=worker_id, now=now, claim_line=claim_line)
            else:
                job = self._claim_fallback(worker_id=worker_id, now=now, claim_line=claim_line)
        except Exception:
            self.db.rollback()
            logger.exception("claim_next_waiting_job failed worker_id=%s", worker_id)
            return None

        return job

    def _claim_postgres(
        self,
        *,
        worker_id: str,
        now: datetime,
        claim_line: str,
    ) -> UploadJob | None:
        """
        PostgreSQL SKIP LOCKED claim.

        실제 SQL 형태:
        SELECT ... FROM common_upload_jobs
        WHERE status='WAITING'
        ORDER BY service priority, created_at ASC, id ASC
        LIMIT 1
        FOR UPDATE SKIP LOCKED;
        -- 이어 UPDATE status/started_at/processing_log 후 COMMIT
        """
        job = (
            self.db.query(UploadJob)
            .filter(UploadJob.status == UploadJobStatus.WAITING)
            .order_by(*self._waiting_order_by())
            .populate_existing()
            .with_for_update(skip_locked=True)
            .first()
        )
        if job is None:
            self.db.commit()
            return None

        job.status = UploadJobStatus.PROCESSING
        job.started_at = now
        job.completed_at = None
        job.error_message = None
        job.processing_log = (job.processing_log or "") + claim_line + "START\\n"
        with self._commit_keep_state():
            pass
        logger.info(
            "Claimed upload job_id=%s worker_id=%s dialect=postgresql",
            job.job_id,
            worker_id,
        )
        return job

    def _claim_fallback(
        self,
        *,
        worker_id: str,
        now: datetime,
        claim_line: str,
    ) -> UploadJob | None:
        """
        SKIP LOCKED 미지원 DB용 claim fallback.

        row를 읽어 status=WAITING일 때만 PROCESSING으로 바꾼 뒤 commit한다.
        동시 작성자가 있으면 Integrity/경합 시 재시도하지 않고 None/다른 row로 넘어갈 수 있다.
        """
        job = (
            self.db.query(UploadJob)
            .filter(UploadJob.status == UploadJobStatus.WAITING)
            .order_by(*self._waiting_order_by())
            .populate_existing()
            .first()
        )
        if job is None:
            self.db.commit()
            return None

        # Optimistic conditional update (prevents double claim under races).
        new_log = (job.processing_log or "") + claim_line + "START\\n"
        result = self.db.execute(
            update(UploadJob)
            .where(UploadJob.id == job.id)
            .where(UploadJob.status == UploadJobStatus.WAITING)
            .where(UploadJob.retry_count == job.retry_count)
            .values(
                status=UploadJobStatus.PROCESSING,
                started_at=now,
                completed_at=None,
                error_message=None,
                processing_log=new_log,
            )
        )
        if not result.rowcount:
            self.db.rollback()
            return None

        with self._commit_keep_state():
            pass
        claimed = self.db.query(UploadJob).filter(UploadJob.id == job.id).first()
        logger.info(
            "Claimed upload job_id=%s worker_id=%s dialect=%s",
            getattr(claimed, "job_id", None),
            worker_id,
            self._dialect_name(),
        )
        return claimed

    def recover_stale_processing_jobs(
        self,
        *,
        stale_seconds: int,
        worker_id: str,
        limit: int = 50,
    ) -> int:
        """
        stale PROCESSING Job을 WAITING으로 복구한다.

        컬럼 추가 없이 started_at을 lease 시각으로 사용한다.
        FOR UPDATE SKIP LOCKED(또는 fallback)로 Worker 간 중복 복구를 방지한다.
        """
        if stale_seconds <= 0:
            return 0

        threshold = datetime.now(timezone.utc) - timedelta(seconds=stale_seconds)
        dialect = self._dialect_name()
        recovered = 0

        try:
            if dialect == "postgresql":
                jobs = (
                    self.db.query(UploadJob)
                    .filter(UploadJob.status == UploadJobStatus.PROCESSING)
                    .filter(UploadJob.completed_at.is_(None))
                    .filter(UploadJob.started_at.isnot(None))
                    .filter(UploadJob.started_at < threshold)
                    .order_by(UploadJob.started_at.asc(), UploadJob.id.asc())
                    .limit(limit)
                    .populate_existing()
                    .with_for_update(skip_locked=True)
                    .all()
                )
                for job in jobs:
                    previous_worker = self.extract_claimed_worker(job.processing_log)
                    job.status = UploadJobStatus.WAITING
                    job.started_at = None
                    job.error_message = None
                    job.retry_count = (job.retry_count or 0) + 1
                    job.processing_log = (job.processing_log or "") + (
                        f"STALE_JOB_RECOVERED previous_worker="
                        f"{previous_worker or 'unknown'} by={worker_id}\\n"
                    )
                    recovered += 1
                if recovered:
                    with self._commit_keep_state():
                        pass
            else:
                recovered = self._recover_stale_fallback(
                    threshold=threshold,
                    worker_id=worker_id,
                    limit=limit,
                )
        except Exception:
            self.db.rollback()
            logger.exception("recover_stale_processing_jobs failed worker_id=%s", worker_id)
            return 0

        if recovered:
            logger.warning(
                "Recovered stale upload jobs count=%s worker_id=%s stale_seconds=%s",
                recovered,
                worker_id,
                stale_seconds,
            )
        return recovered

    def _recover_stale_fallback(
        self,
        *,
        threshold: datetime,
        worker_id: str,
        limit: int,
    ) -> int:
        """SQLite 등에서 row-by-row conditional UPDATE로 stale을 복구한다."""
        ids = [
            row[0]
            for row in (
                self.db.query(UploadJob.id)
                .filter(UploadJob.status == UploadJobStatus.PROCESSING)
                .filter(UploadJob.completed_at.is_(None))
                .filter(UploadJob.started_at.isnot(None))
                .filter(UploadJob.started_at < threshold)
                .order_by(UploadJob.started_at.asc(), UploadJob.id.asc())
                .limit(limit)
                .all()
            )
        ]
        recovered = 0
        for job_id in ids:
            job = (
                self.db.query(UploadJob)
                .filter(UploadJob.id == job_id)
                .filter(UploadJob.status == UploadJobStatus.PROCESSING)
                .filter(UploadJob.completed_at.is_(None))
                .filter(UploadJob.started_at < threshold)
                .populate_existing()
                .first()
            )
            if job is None:
                continue
            previous_worker = self.extract_claimed_worker(job.processing_log)
            recovery_line = (
                f"STALE_JOB_RECOVERED previous_worker="
                f"{previous_worker or 'unknown'} by={worker_id}\\n"
            )
            result = self.db.execute(
                update(UploadJob)
                .where(UploadJob.id == job.id)
                .where(UploadJob.status == UploadJobStatus.PROCESSING)
                .where(UploadJob.completed_at.is_(None))
                .where(UploadJob.retry_count == job.retry_count)
                .where(UploadJob.started_at < threshold)
                .values(
                    status=UploadJobStatus.WAITING,
                    started_at=None,
                    error_message=None,
                    retry_count=UploadJob.retry_count + 1,
                    processing_log=func.coalesce(UploadJob.processing_log, "") + recovery_line,
                )
                .execution_options(synchronize_session=False)
            )
            if result.rowcount:
                self.db.expire(job)
                recovered += 1
        if recovered:
            with self._commit_keep_state():
                pass
        else:
            self.db.rollback()
        return recovered

    def _renew_processing_lease(self, job_id: str) -> bool:
        conditions = (*self._claim_conditions(job_id), UploadJob.completed_at.is_(None))
        now = datetime.now(timezone.utc)
        statement = update(UploadJob).where(*conditions).values(started_at=now)
        if self._dialect_name() == "postgresql":
            # Select and lock the current generation in the same statement.
            # A busy row is not a lost claim; the caller may try again later.
            candidate = select(UploadJob.id).where(*conditions).with_for_update(skip_locked=True)
            statement = statement.where(UploadJob.id.in_(candidate))
        with self.db.no_autoflush:
            return self.db.execute(statement.execution_options(synchronize_session=False)).rowcount == 1

    def touch_processing_lease(self, *, job_id: str) -> bool:
        """Commit a claim-scoped lease renewal, skipping busy PostgreSQL rows."""
        if not self._renew_processing_lease(job_id):
            self.db.rollback()
            return False
        with self._commit_keep_state():
            pass
        return True

    def requeue_claim(self, *, job_id: str) -> bool:
        """Return only the caller's current claim to WAITING and invalidate it."""
        try:
            self.require_current_claim(job_id, lock=True)
        except UploadClaimLost:
            self.db.rollback()
            return False
        self.db.flush()
        result = self.db.execute(
            update(UploadJob).where(*self._claim_conditions(job_id)).values(
                status=UploadJobStatus.WAITING,
                started_at=None,
                retry_count=UploadJob.retry_count + 1,
            )
        )
        if not result.rowcount:
            self.db.rollback()
            return False
        with self._commit_keep_state():
            pass
        return True

    @staticmethod
    def extract_claimed_worker(processing_log: str | None) -> str | None:
        """processing_log에서 마지막 CLAIMED worker 값을 추출한다."""
        if not processing_log:
            return None
        matches = _CLAIMED_WORKER_RE.findall(processing_log.replace("\\n", "\n"))
        if not matches:
            return None
        return matches[-1]

    def mark_processing(self, job: UploadJob) -> UploadJob:
        """작업을 PROCESSING 상태로 변경한다. (claim 미사용 경로 호환용)"""
        result = self.db.execute(
            update(UploadJob).where(
                UploadJob.job_id == job.job_id,
                UploadJob.status == UploadJobStatus.WAITING,
                UploadJob.retry_count == job.retry_count,
            ).values(
                status=UploadJobStatus.PROCESSING,
                started_at=datetime.now(timezone.utc),
                completed_at=None,
                error_message=None,
                processing_log=func.coalesce(UploadJob.processing_log, "") + "START\\n",
            )
        )
        if not result.rowcount:
            self.db.rollback()
            raise UploadClaimLost("Upload is no longer available to claim")
        with self._commit_keep_state():
            pass
        return job

    def mark_completed(
        self, job: UploadJob, *, file_id: str, awaiting_astro_observation: bool = False,
    ) -> UploadJob | None:
        """
        작업을 COMPLETED로 변경한다.

        PROCESSING인 경우에만 성공하여 중복 완료를 방지한다.
        """
        try:
            self.require_current_claim(job.job_id, lock=True)
        except UploadClaimLost:
            self.db.rollback()
            return None
        now = datetime.now(timezone.utc)
        new_log = job.processing_log or ""
        storage_holds = ()
        if job.service_name == "AstroJournal":
            storage_holds = (_astro_storage_hold(file_id), _astro_storage_hold(file_id, restored=True))
        # Runtime sessions disable autoflush. Persist plugin log and link/event
        # writes under the current claim before transitioning away from PROCESSING.
        self.db.flush()
        if awaiting_astro_observation or any(marker in new_log for marker in storage_holds):
            for marker in storage_holds:
                new_log = new_log.replace(marker, "", 1)
            new_log += _ASTRO_AWAITING_OBSERVATION
        new_log += "COMPLETED\\n"
        result = self.db.execute(
            update(UploadJob)
            .where(*self._claim_conditions(job.job_id))
            .values(
                status=UploadJobStatus.COMPLETED,
                file_id=file_id,
                completed_at=now,
                error_message=None,
                processing_log=new_log,
            )
        )
        if not result.rowcount:
            self.db.rollback()
            logger.warning(
                "mark_completed skipped (not PROCESSING) job_id=%s",
                job.job_id,
            )
            return None
        with self._commit_keep_state():
            pass
        job.status = UploadJobStatus.COMPLETED
        job.file_id = file_id
        job.completed_at = now
        job.processing_log = new_log
        return job

    def _pending_astro_observation(self, file_sha: str):
        return (
            UploadJob.file_id == file_sha,
            UploadJob.service_name == "AstroJournal",
            UploadJob.status == UploadJobStatus.COMPLETED,
            UploadJob.processing_log.contains(_ASTRO_AWAITING_OBSERVATION, autoescape=True),
        )

    def has_pending_astro_observation(self, file_sha: str) -> bool:
        # Evaluate all forms in one READ COMMITTED snapshot: completion can
        # replace the staged marker while cleanup is checking protection.
        return self.db.query(UploadJob.id).filter(
            UploadJob.service_name == "AstroJournal",
            or_(
                and_(*self._pending_astro_observation(file_sha)),
                and_(
                    UploadJob.status.in_((UploadJobStatus.PROCESSING, UploadJobStatus.WAITING)),
                    UploadJob.processing_log.contains(_astro_storage_hold(file_sha), autoescape=True),
                ),
                # Keep the existing tombstone policy: an old DELETE must
                # not undo an already published restoration even if enrichment fails.
                UploadJob.processing_log.contains(_astro_storage_hold(file_sha, restored=True), autoescape=True),
            ),
        ).first() is not None

    def stage_astro_storage_hold(self, job: UploadJob, *, file_sha: str, restored: bool = False) -> None:
        """Persist with file publication; caller owns the new or locked CommonFile row."""
        self.require_current_claim(job.job_id, lock=True)
        if job.service_name != "AstroJournal":
            raise ValueError("Only AstroJournal uploads can stage an observation hold")
        marker = _astro_storage_hold(file_sha, restored=restored)
        log = job.processing_log or ""
        if marker not in log:
            job.processing_log = log + marker

    @staticmethod
    def has_staged_astro_storage_hold(job: UploadJob, *, file_sha: str, restored: bool = False) -> bool:
        return (
            job.service_name == "AstroJournal"
            and _astro_storage_hold(file_sha, restored=restored) in (job.processing_log or "")
        )

    def consume_pending_astro_observation(self, *, file_sha: str, upload_job_id: str) -> bool:
        """Validate one upload and consume only its hold in the caller's transaction."""
        job = (
            self.db.query(UploadJob)
            .filter(
                UploadJob.job_id == upload_job_id,
                UploadJob.file_id == file_sha,
                UploadJob.service_name == "AstroJournal",
                UploadJob.status == UploadJobStatus.COMPLETED,
            )
            .populate_existing()
            .with_for_update()
            .one_or_none()
        )
        if job is None:
            return False
        log = job.processing_log or ""
        if _ASTRO_AWAITING_OBSERVATION in log:
            job.processing_log = log.replace(_ASTRO_AWAITING_OBSERVATION, _ASTRO_OBSERVATION_CREATED)
        return True

    def mark_failed(
        self, job: UploadJob, *, error_message: str, pending_logs: list[str] | None = None,
    ) -> UploadJob | None:
        """작업을 FAILED로 변경한다. PROCESSING인 경우만."""
        try:
            self.require_current_claim(job.job_id, lock=True)
        except UploadClaimLost:
            self.db.rollback()
            return None
        now = datetime.now(timezone.utc)
        # Read persisted data, never replay an earlier attempt's ORM log snapshot.
        with self.db.no_autoflush:
            base_log, generation = self.db.query(UploadJob.processing_log, UploadJob.retry_count).filter(
                *self._claim_conditions(job.job_id),
            ).one()
        next_retry = generation + 1
        # Only new diagnostic lines from this attempt survive the rollback.
        # Staged protection is not a diagnostic line and can only survive a commit.
        new_log = (base_log or "") + "".join(pending_logs or ()) + f"FAILED: {error_message}\\n"
        result = self.db.execute(
            update(UploadJob)
            .where(*self._claim_conditions(job.job_id))
            .values(
                status=UploadJobStatus.FAILED,
                retry_count=next_retry,
                error_message=error_message,
                completed_at=now,
                processing_log=new_log,
            )
        )
        if not result.rowcount:
            self.db.rollback()
            return None
        with self._commit_keep_state():
            pass
        job.status = UploadJobStatus.FAILED
        job.retry_count = next_retry
        job.error_message = error_message
        job.completed_at = now
        job.processing_log = new_log
        return job

    def append_log(self, job: UploadJob, message: str) -> UploadJob:
        """
        processing_log에 메시지를 추가한다.

        매 로그마다 commit/refresh 하지 않는다.
        """
        self._claim_conditions(job.job_id)
        if not self._guarding_logs:
            raise RuntimeError("Upload job logs require a guarded processing session")
        line = f"{message}\\n"
        job.processing_log = (job.processing_log or "") + line
        if self._pending_logs is not None:
            self._pending_logs.append(line)
        return job

    def count_by_status(self, status: str) -> int:
        """상태별 UploadJob 건수를 반환한다."""
        return (
            self.db.query(func.count(UploadJob.id))
            .filter(UploadJob.status == status)
            .scalar()
            or 0
        )

    def count_completed_today(self) -> int:
        """오늘 완료된 UploadJob 건수를 반환한다."""
        start = datetime.now(timezone.utc).replace(
            hour=0,
            minute=0,
            second=0,
            microsecond=0,
        )
        return (
            self.db.query(func.count(UploadJob.id))
            .filter(UploadJob.status == UploadJobStatus.COMPLETED)
            .filter(UploadJob.completed_at >= start)
            .scalar()
            or 0
        )

    def get(self, job_id: str) -> UploadJob | None:
        """job_id로 UploadJob을 조회한다."""
        return (
            self.db.query(UploadJob)
            .filter(UploadJob.job_id == job_id)
            .first()
        )

    def list(
        self,
        *,
        status: str | None = None,
        page: int = 1,
        page_size: int = 20,
        sort: str = "created_at_desc",
    ) -> tuple[list[UploadJob], int]:
        """UploadJob 목록을 페이징 조회한다."""
        query = self.db.query(UploadJob)
        if status:
            query = query.filter(UploadJob.status == status)

        total = query.count()
        query = self._apply_sort(query, sort)
        items = (
            query.offset(max(page - 1, 0) * page_size)
            .limit(page_size)
            .all()
        )
        return items, total

    def _apply_sort(self, query, sort: str):
        normalized = (sort or "created_at_desc").lower()
        if normalized in {"created_at_asc", "requested_at_asc"}:
            return query.order_by(UploadJob.created_at.asc(), UploadJob.id.asc())
        if normalized in {"started_at_desc"}:
            return query.order_by(
                UploadJob.started_at.desc().nullslast(),
                UploadJob.id.desc(),
            )
        if normalized in {"started_at_asc"}:
            return query.order_by(
                UploadJob.started_at.asc().nullslast(),
                UploadJob.id.asc(),
            )
        if normalized in {"completed_at_desc"}:
            return query.order_by(
                UploadJob.completed_at.desc().nullslast(),
                UploadJob.id.desc(),
            )
        if normalized in {"completed_at_asc"}:
            return query.order_by(
                UploadJob.completed_at.asc().nullslast(),
                UploadJob.id.asc(),
            )
        if normalized in {"status_asc"}:
            return query.order_by(UploadJob.status.asc(), UploadJob.id.asc())
        if normalized in {"status_desc"}:
            return query.order_by(UploadJob.status.desc(), UploadJob.id.desc())
        return query.order_by(UploadJob.created_at.desc(), UploadJob.id.desc())
