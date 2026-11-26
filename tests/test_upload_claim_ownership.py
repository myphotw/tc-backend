from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import sessionmaker

from app.common.models.upload_job import UploadJob
from app.common.repositories.upload_job_repository import (
    UploadClaim,
    UploadClaimLost,
    UploadJobRepository,
)
from worker import background_worker


SHA = "a" * 64
JOB_ID = "upload-claim-ownership"


@pytest.fixture
def sessions(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'upload-claims.db').as_posix()}")
    UploadJob.__table__.create(engine)
    factory = sessionmaker(engine, autoflush=False, expire_on_commit=False)
    with factory() as db:
        UploadJobRepository(db).create_waiting_job(
            job_id=JOB_ID, source_type="UPLOAD", incoming_path="incoming/first.jpg",
            service_name="AstroJournal",
        )
    try:
        yield factory
    finally:
        engine.dispose()


def _recover_and_claim(sessions, worker_id):
    with sessions() as db:
        # Age the lease without sleeping or modifying the claim generation.
        db.execute(update(UploadJob).where(UploadJob.job_id == JOB_ID).values(
            started_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        ))
        db.commit()
        repository = UploadJobRepository(db)
        assert repository.recover_stale_processing_jobs(stale_seconds=300, worker_id="sweep") == 1
        return UploadClaim.from_job(repository.claim_next_waiting_job(worker_id))


@pytest.mark.parametrize("finish", ["completed", "failed"])
def test_reclaim_rejects_old_completion_failure_logs_hold_lease_and_requeue(sessions, finish):
    with sessions() as a_db:
        a_job = UploadJobRepository(a_db).claim_next_waiting_job("same-worker")
        a = UploadClaim.from_job(a_job)
        b = _recover_and_claim(sessions, "same-worker")
        assert a.job_id == b.job_id and b.generation == a.generation + 1

        with sessions() as b_db:
            b_repo = UploadJobRepository(b_db, claim=b)
            b_job = b_repo.get(JOB_ID)
            with b_repo.guard_processing_logs():
                b_repo.append_log(b_job, "B saved log")
                b_repo.stage_astro_storage_hold(b_job, file_sha=SHA)
                b_db.commit()
            assert b_repo.touch_processing_lease(job_id=JOB_ID)
            b_db.refresh(b_job)
            b_log = b_job.processing_log
            b_started = b_job.started_at

        a_repo = UploadJobRepository(a_db, claim=a)
        assert a_repo.mark_completed(a_job, file_id=SHA) is None
        assert a_repo.mark_failed(a_job, error_message="A failed late") is None
        assert not a_repo.touch_processing_lease(job_id=JOB_ID)
        assert not a_repo.requeue_claim(job_id=JOB_ID)
        with pytest.raises(UploadClaimLost):
            a_repo.stage_astro_storage_hold(a_job, file_sha="b" * 64)
        a_db.rollback()
        with a_repo.guard_processing_logs():
            a_repo.append_log(a_job, "A late plugin log")
            with pytest.raises(UploadClaimLost):
                a_db.commit()
            a_db.rollback()

    with sessions() as db:
        repo = UploadJobRepository(db, claim=b)
        job = repo.get(JOB_ID)
        assert job.status == "PROCESSING"
        assert job.started_at == b_started
        assert job.processing_log == b_log
        assert repo.has_pending_astro_observation(SHA)
        if finish == "completed":
            assert repo.mark_completed(job, file_id=SHA).status == "COMPLETED"
            assert repo.has_pending_astro_observation(SHA)
            assert "ASTRO_REUSE_AWAITING_OBSERVATION" in job.processing_log
            assert "ASTRO_STORAGE_AWAITING_OBSERVATION" not in job.processing_log
        else:
            assert repo.mark_failed(job, error_message="B failed").status == "FAILED"
            assert not repo.has_pending_astro_observation(SHA)
            assert job.error_message == "B failed"
        assert "B saved log" in job.processing_log


def test_worker_late_exception_does_not_replay_old_log_over_new_hold(sessions):
    def lose_claim_then_fail(db, job, *, claim, pending_logs, **_):
        assert claim.job_id == JOB_ID
        repo_a = UploadJobRepository(db, claim=claim)
        with repo_a.guard_processing_logs(pending_logs):
            repo_a.append_log(job, "A uncommitted debug log")
        b = _recover_and_claim(sessions, "B")
        with sessions() as b_db:
            repo_b = UploadJobRepository(b_db, claim=b)
            with repo_b.guard_processing_logs():
                current = repo_b.get(JOB_ID)
                repo_b.append_log(current, "B saved log")
                repo_b.stage_astro_storage_hold(current, file_sha=SHA)
                b_db.commit()
        raise RuntimeError("A failed late")

    with patch.object(background_worker, "SessionLocal", sessions), patch.object(
        background_worker, "process_upload_job", side_effect=lose_claim_then_fail,
    ):
        assert background_worker.process_next_job(worker_id="A")

    with sessions() as db:
        repo = UploadJobRepository(db)
        job = repo.get(JOB_ID)
        assert job.status == "PROCESSING" and job.retry_count == 1
        assert "CLAIMED worker=B" in job.processing_log and "B saved log" in job.processing_log
        assert "A uncommitted debug log" not in job.processing_log and "FAILED" not in job.processing_log
        assert repo.has_pending_astro_observation(SHA)


def test_current_worker_failure_appends_diagnostics_without_copying_rolled_back_hold(sessions):
    def fail_after_savepoint(db, job, *, claim, pending_logs, **_):
        repo = UploadJobRepository(db, claim=claim)
        with repo.guard_processing_logs(pending_logs):
            repo.append_log(job, "already committed")
            db.commit()
            repo.require_current_claim(JOB_ID, lock=True)  # Real outer transaction on SQLite.
            with db.begin_nested():
                repo.append_log(job, "rolled back diagnostic")
                repo.stage_astro_storage_hold(job, file_sha=SHA, restored=True)
            raise RuntimeError("normal pipeline failure")

    with patch.object(background_worker, "SessionLocal", sessions), patch.object(
        background_worker, "process_upload_job", side_effect=fail_after_savepoint,
    ):
        assert background_worker.process_next_job(worker_id="A")

    with sessions() as db:
        repo = UploadJobRepository(db)
        job = repo.get(JOB_ID)
        assert job.status == "FAILED"
        assert job.processing_log.count("already committed") == 1
        assert job.processing_log.count("rolled back diagnostic") == 1
        assert "FAILED: normal pipeline failure" in job.processing_log
        assert not repo.has_pending_astro_observation(SHA)


def test_one_valid_owner_for_concurrent_claims_and_normal_completion(sessions):
    ready = Barrier(2, timeout=5)

    def claim(worker_id):
        with sessions() as db:
            ready.wait()
            job = UploadJobRepository(db).claim_next_waiting_job(worker_id)
            return UploadClaim.from_job(job) if job is not None else None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [claim for claim in pool.map(claim, ("A", "B")) if claim is not None]
    assert len(winners) == 1
    with sessions() as db:
        repo = UploadJobRepository(db, claim=winners[0])
        assert repo.mark_completed(repo.get(JOB_ID), file_id=SHA).status == "COMPLETED"


def test_owner_can_requeue_but_next_claim_is_a_new_generation(sessions):
    with sessions() as db:
        repo = UploadJobRepository(db)
        first = UploadClaim.from_job(repo.claim_next_waiting_job("A"))
        owned = UploadJobRepository(db, claim=first)
        assert owned.requeue_claim(job_id=JOB_ID)
        second = UploadClaim.from_job(repo.claim_next_waiting_job("A"))
        assert second.generation == first.generation + 1
        assert not owned.requeue_claim(job_id=JOB_ID)
