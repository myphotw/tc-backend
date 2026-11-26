"""Exercise Astro deletion against independent PostgreSQL claim transactions."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
import time
from unittest.mock import patch

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.astrojournal.models.observation_record import ObservationRecord
from app.astrojournal.models.file_cleanup_request import AstroFileCleanupRequest
from app.astrojournal.models.plate_solve_job import AstroPlateSolveJob
from app.astrojournal.repositories.plate_solve_job_repository import (
    OBSERVATION_REMOVAL_RESOLVED,
    OBSERVATION_REMOVED,
    PlateSolveJobRepository,
)
from app.astrojournal.schemas.observation_record import ObservationRecordCreate
from app.astrojournal.services.file_cleanup_service import (
    AstroJournalFileCleanupService,
    FileCleanupStatus,
    cancel_astro_file_cleanup,
    lock_common_file,
)
from app.astrojournal.services.reset_guard import acquire_astrojournal_reset_lock
from app.astrojournal.services.observation_record_service import ObservationRecordService
from app.astrojournal.services.plate_solve_queue_service import PlateSolveQueueService
from app.astrojournal.services.reset_service import AstroJournalResetService
from app.common.model_registry import Base
from app.common.models.file import CommonFile
from app.common.models.vision_job import CommonVisionJob
from app.common.repositories.vision_job_repository import VisionJobRepository
from app.common.services.storage_service import AssetDeleteStatus
from app.common.services.upload_validation import acquire_upload_sha_transaction_lock

pytestmark = pytest.mark.postgresql_integration


class NoFilesystem:
    def delete_common_file_assets(self, _):
        return dict.fromkeys(("original", "preview", "thumb"), AssetDeleteStatus.ALREADY_ABSENT)


def records(db):
    cleanup = AstroJournalFileCleanupService(db, storage_service=NoFilesystem())
    return ObservationRecordService(db, cleanup_service=cleanup)


@pytest.fixture
def seeded(postgresql_engine):
    Base.metadata.create_all(postgresql_engine)
    with Session(postgresql_engine) as db:
        file = CommonFile(file_id="a" * 64, original_name="pg-test.jpg", deleted=False)
        db.add(file)
        db.flush()
        file_id = file.id
        record = records(db).create(
            ObservationRecordCreate(file_id=file_id, captured_at=datetime.now(timezone.utc))
        )
        return file_id, record.id, PlateSolveQueueService(db).get_for_file(file_id).id


@pytest.mark.parametrize("from_reset", [False, True], ids=["delete", "reset"])
def test_reregistration_wins_against_old_committed_unlink(postgresql_engine, seeded, from_reset):
    file_id, record_id, _ = seeded
    path = "original/AstroJournal/test.jpg"
    with Session(postgresql_engine) as db:
        db.get(CommonFile, file_id).original_path = path
        db.commit()
        if from_reset:
            with patch.object(AstroJournalResetService, "_finish_committed_cleanup", return_value=(
                dict.fromkeys(("original", "preview", "thumb"), 0), 1, 0,
            )):
                assert AstroJournalResetService(db).execute().reset_completed
        else:
            with patch.object(AstroJournalFileCleanupService, "_unlink_ready_request", side_effect=RuntimeError("interrupted")):
                records(db).soft_delete(record_id)
        request = db.get(AstroFileCleanupRequest, file_id)
        assert request.ready and request.original_path == path
        token = request.token

    started = Event()
    waiter_pids = []

    def sweep():
        class NeverUnlink:
            def delete_common_file_assets(self, _):
                pytest.fail("old cleanup must not unlink a newly registered asset")

        with Session(postgresql_engine) as db:
            waiter_pids.append(db.execute(text("SELECT pg_backend_pid()")).scalar_one())
            started.set()
            cleanup = AstroJournalFileCleanupService(db, storage_service=NeverUnlink())
            return cleanup.process_cleanup_request(file_id=file_id, token=token)

    with ThreadPoolExecutor(max_workers=1) as pool, Session(postgresql_engine) as restore:
        acquire_astrojournal_reset_lock(restore, exclusive=False)
        acquire_upload_sha_transaction_lock(restore, "a" * 64)
        common_file = lock_common_file(restore, file_id)
        assert common_file.deleted
        pending = pool.submit(sweep)
        try:
            assert started.wait(timeout=5)
            deadline = time.monotonic() + 5
            with Session(postgresql_engine) as observer:
                while not observer.execute(
                    text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": waiter_pids[0]},
                ).scalar_one():
                    assert time.monotonic() < deadline, "cleanup did not wait for registration's SHA lock"
                    time.sleep(0.01)
            common_file.deleted = False
            common_file.original_path = path
            cancel_astro_file_cleanup(restore, file_id)
            restore.commit()
        finally:
            restore.rollback()
        assert pending.result(timeout=10) is None

    with Session(postgresql_engine) as db:
        assert db.get(CommonFile, file_id).original_path == path
        assert db.get(AstroFileCleanupRequest, file_id) is None


def test_claim_wins_delete_does_not_overwrite_processing(postgresql_engine, seeded):
    file_id, record_id, job_id = seeded
    delete_reached_job_lock = Event()

    def delete():
        with Session(postgresql_engine) as db:
            def before_sql(conn, cursor, statement, params, context, many):
                if "FROM astro_plate_solve_jobs" in statement and "FOR UPDATE" in statement:
                    delete_reached_job_lock.set()

            event.listen(db.connection(), "before_cursor_execute", before_sql)
            service = records(db)
            service.soft_delete(record_id)
            return service.last_cleanup_result.status

    with Session(postgresql_engine) as claimant, ThreadPoolExecutor(max_workers=1) as pool:
        job = PlateSolveJobRepository(claimant).claim_next(worker_id="owner", lease_seconds=60)
        assert job.id == job_id
        start = job.started_at
        deletion = pool.submit(delete)
        try:
            assert delete_reached_job_lock.wait(timeout=5)
            assert not deletion.done()
        finally:
            claimant.commit()
        assert deletion.result(timeout=10) == FileCleanupStatus.PRESERVED_ACTIVE_PLATE_SOLVE

    with Session(postgresql_engine) as db:
        job = db.get(AstroPlateSolveJob, job_id)
        assert (job.status, job.worker_id, job.last_error) == ("PROCESSING", "owner", OBSERVATION_REMOVED)
        retired = PlateSolveQueueService(db, claim_started_at=start).complete(
            job_id=job_id, worker_id="owner", provider={"ra": 9, "wcs": {"CRVAL1": 9}}
        )
        assert (retired.status, retired.ra, retired.wcs) == ("FAILED", None, None)
    with Session(postgresql_engine) as db:
        cleanup = AstroJournalFileCleanupService(db, storage_service=NoFilesystem())
        request = db.get(AstroFileCleanupRequest, file_id)
        assert cleanup.pending_file_cleanup(after_file_id=0, limit=5) == [(file_id, request.token)]
        assert cleanup.retry_file_cleanup(file_id=file_id).status == FileCleanupStatus.CLEANED
        assert db.get(CommonFile, file_id).deleted is True
        assert db.query(AstroPlateSolveJob.id).filter(
            AstroPlateSolveJob.id == job_id, AstroPlateSolveJob.wcs.is_(None),
        ).scalar() == job_id


def test_delete_wins_locked_waiting_job_is_never_claimed(postgresql_engine, seeded):
    _, record_id, job_id = seeded
    staged, finish = Event(), Event()

    def delete():
        with Session(postgresql_engine) as db:
            def before_commit(_):
                staged.set()
                assert finish.wait(timeout=10)

            event.listen(db, "before_commit", before_commit, once=True)
            records(db).soft_delete(record_id)

    with ThreadPoolExecutor(max_workers=1) as pool:
        deletion = pool.submit(delete)
        try:
            assert staged.wait(timeout=5)
            with Session(postgresql_engine) as db:
                # READ COMMITTED still sees WAITING, but SKIP LOCKED cannot
                # claim the row held by the deletion transaction.
                assert db.get(AstroPlateSolveJob, job_id).status == "WAITING"
                assert PlateSolveQueueService(db).claim_next(worker_id="owner", lease_seconds=60) is None
        finally:
            finish.set()
        deletion.result(timeout=10)

    with Session(postgresql_engine) as db:
        assert db.get(ObservationRecord, record_id).deleted_at is not None
        job = db.get(AstroPlateSolveJob, job_id)
        assert (job.status, job.attempts, job.last_error) == ("FAILED", 0, OBSERVATION_REMOVAL_RESOLVED)
        assert PlateSolveQueueService(db).claim_next(worker_id="owner", lease_seconds=60) is None


@pytest.mark.parametrize("winner", ["cleanup", "vision"])
def test_vision_claim_and_physical_cleanup_share_file_lock(postgresql_engine, seeded, winner):
    file_id, record_id, _ = seeded
    with Session(postgresql_engine) as db:
        vision = CommonVisionJob(
            file_id=file_id, status="WAITING", vision_provider="GOOGLE", deleted=False,
        )
        db.add(vision)
        db.flush()
        vision_id = vision.id
        db.commit()

    held, proceed, contender_ready = Event(), Event(), Event()
    contender_pids = []

    def wait_as_winner():
        held.set()
        assert proceed.wait(timeout=15)

    def announce_contender(db):
        contender_pids.append(db.execute(text("SELECT pg_backend_pid()")).scalar_one())
        contender_ready.set()

    class GuardedStorage(NoFilesystem):
        def delete_common_file_assets(self, file):
            assert winner == "cleanup", "Cleanup must preserve a claimed Vision job"
            wait_as_winner()
            return super().delete_common_file_assets(file)

    def delete():
        with Session(postgresql_engine) as db:
            if winner == "vision":
                announce_contender(db)
            service = ObservationRecordService(
                db, cleanup_service=AstroJournalFileCleanupService(db, storage_service=GuardedStorage()),
            )
            service.soft_delete(record_id)
            return service.last_cleanup_result.status

    def claim():
        with Session(postgresql_engine) as db:
            if winner == "cleanup":
                announce_contender(db)
            else:
                event.listen(db, "before_commit", lambda _: wait_as_winner(), once=True)
            return VisionJobRepository(db).mark_processing(db.get(CommonVisionJob, vision_id)) is not None

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(delete if winner == "cleanup" else claim)
        try:
            assert held.wait(timeout=5)
            second = pool.submit(claim if winner == "cleanup" else delete)
            assert contender_ready.wait(timeout=5)
            deadline = time.monotonic() + 5
            with Session(postgresql_engine) as db:
                # Observe the lock wait at PostgreSQL, not merely that the
                # contender's thread attempted to execute a statement.
                while not db.execute(
                    text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": contender_pids[0]},
                ).scalar_one():
                    assert time.monotonic() < deadline, "contender did not wait for the file lock"
                    time.sleep(0.01)
        finally:
            proceed.set()
        results = first.result(timeout=10), second.result(timeout=10)

    with Session(postgresql_engine) as db:
        file = db.get(CommonFile, file_id)
        vision = db.get(CommonVisionJob, vision_id)
        if winner == "cleanup":
            assert results == (FileCleanupStatus.CLEANED, False)
            assert file.deleted and vision.deleted
        else:
            assert results == (True, FileCleanupStatus.PRESERVED_PROCESSING_VISION)
            assert not file.deleted and not vision.deleted and vision.status == "PROCESSING"
