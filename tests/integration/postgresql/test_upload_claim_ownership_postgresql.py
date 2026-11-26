from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from PIL import Image
from sqlalchemy import event, text, update
from sqlalchemy.orm import sessionmaker

from app.common.model_registry import Base
from app.common.models.file import CommonFile
from app.common.models.file_metadata import CommonFileMetadata
from app.common.models.file_service import CommonFileService
from app.common.models.upload_job import UploadJob
from app.common.models.vision_job import CommonVisionJob
from app.common.repositories.upload_job_repository import (
    UploadClaim,
    UploadClaimLost,
    UploadJobRepository,
)
from app.common.services import storage_service
from app.common.services.storage_service import StorageService
from worker import background_worker
from worker.plugins.metadata_plugin import MetadataPlugin


pytestmark = pytest.mark.postgresql_integration


def test_concurrent_claim_and_stale_reclaim_have_only_one_owner(postgresql_engine):
    UploadJob.__table__.create(postgresql_engine)
    sessions = sessionmaker(postgresql_engine, autoflush=False, expire_on_commit=False)
    job_id = "postgres-upload-claim"
    with sessions() as db:
        UploadJobRepository(db).create_waiting_job(
            job_id=job_id, source_type="UPLOAD", incoming_path="incoming/claim.jpg",
            service_name="AstroJournal",
        )

    ready = Barrier(2, timeout=5)

    def claim(worker_id):
        with sessions() as db:
            ready.wait()
            job = UploadJobRepository(db).claim_next_waiting_job(worker_id)
            return UploadClaim.from_job(job) if job is not None else None

    with ThreadPoolExecutor(max_workers=2) as pool:
        winners = [result for result in pool.map(claim, ("A", "B")) if result is not None]
    assert len(winners) == 1
    old_claim = winners[0]

    with sessions() as a_db, sessions() as b_db:
        a_db.execute(update(UploadJob).where(UploadJob.job_id == job_id).values(
            started_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        ))
        a_db.commit()
        a_repo = UploadJobRepository(a_db, claim=old_claim)
        b_repo = UploadJobRepository(b_db)
        a_job = a_repo.get(job_id)
        with a_repo.guard_processing_logs():
            a_repo.append_log(a_job, "still locked by A")
            a_db.flush()
            assert b_repo.recover_stale_processing_jobs(stale_seconds=300, worker_id="sweep") == 0
            a_db.commit()
        assert b_repo.recover_stale_processing_jobs(stale_seconds=300, worker_id="sweep") == 1
        b_job = b_repo.claim_next_waiting_job("new-owner")
        b_claim = UploadClaim.from_job(b_job)
        assert b_claim.generation == old_claim.generation + 1
        owner = UploadJobRepository(b_db, claim=b_claim)
        owner.stage_astro_storage_hold(b_job, file_sha="a" * 64)
        b_db.commit()

        with a_repo.guard_processing_logs():
            a_repo.append_log(a_job, "late A")
            with pytest.raises(UploadClaimLost):
                a_db.commit()
            a_db.rollback()
        assert a_repo.mark_failed(a_job, error_message="late A") is None
        assert a_repo.mark_completed(a_job, file_id="a" * 64) is None
        b_db.refresh(b_job)
        assert "late A" not in b_job.processing_log
        assert owner.has_pending_astro_observation("a" * 64)
        assert owner.mark_completed(b_job, file_id="a" * 64).status == "COMPLETED"


def test_lease_renewal_skips_locked_job_and_commit_prevents_stale_reclaim(postgresql_engine):
    UploadJob.__table__.create(postgresql_engine)
    sessions = sessionmaker(postgresql_engine, autoflush=False, expire_on_commit=False)
    job_id = "postgres-upload-lease"
    expired = datetime.now(timezone.utc) - timedelta(minutes=10)

    with sessions() as processing, sessions() as heartbeat, sessions() as sweep:
        queue = UploadJobRepository(processing)
        queue.create_waiting_job(job_id=job_id, source_type="UPLOAD", incoming_path="incoming/lease.jpg")
        job = queue.claim_next_waiting_job("same-worker")
        claim = UploadClaim.from_job(job)
        job.started_at = expired
        processing.commit()
        owner = UploadJobRepository(processing, claim=claim)
        renewal = UploadJobRepository(heartbeat, claim=claim)
        recovery = UploadJobRepository(sweep)

        with owner.guard_processing_logs(check_progress=lambda: None):
            owner.append_log(job, "long processing phase")
            processing.flush()  # Keep the Job row locked across the simulated phase.
            heartbeat.execute(text("SET LOCAL lock_timeout = '250ms'"))
            assert not renewal.touch_processing_lease(job_id=job_id)  # No blocked UPDATE/timeout.
            assert recovery.recover_stale_processing_jobs(stale_seconds=300, worker_id="sweep") == 0
            processing.commit()  # Last renewal happens before releasing the row lock.

        processing.refresh(job)
        assert job.started_at > expired and UploadClaim.from_job(job) == claim
        assert recovery.recover_stale_processing_jobs(stale_seconds=300, worker_id="sweep") == 0

        job.started_at = expired  # Simulate the stopped worker no longer renewing.
        processing.commit()
        assert recovery.recover_stale_processing_jobs(stale_seconds=300, worker_id="sweep") == 1
        replacement = recovery.claim_next_waiting_job("same-worker")
        assert UploadClaim.from_job(replacement).generation == claim.generation + 1
        assert not renewal.touch_processing_lease(job_id=job_id)


@pytest.fixture
def astro_upload_env(postgresql_engine, tmp_path, monkeypatch):
    Base.metadata.create_all(postgresql_engine)
    sessions = sessionmaker(postgresql_engine, autoflush=False, expire_on_commit=False)

    class LocalStorage(StorageService):
        storage_root = tmp_path
        incoming_root = tmp_path / "incoming"
        original_root = tmp_path / "original"
        preview_root = tmp_path / "preview"
        thumb_root = tmp_path / "thumb"

    storage = LocalStorage()
    storage.incoming_root.mkdir()
    monkeypatch.setattr(background_worker, "StorageService", lambda: storage)
    return sessions, storage


def _seed_processing_upload(sessions, storage, path):
    with sessions() as db:
        job = UploadJob(
            job_id=str(uuid4()), source_type="UPLOAD", status="PROCESSING",
            incoming_path=storage.to_relative_path(path), service_name="AstroJournal",
            started_at=datetime.now(timezone.utc) - timedelta(minutes=10),
        )
        db.add(job)
        db.commit()
        return job.id, UploadClaim.from_job(job)


def _stale_reclaim(sessions, upload_id):
    with sessions() as db:
        db.execute(text("SET LOCAL statement_timeout = '5s'"))
        repo = UploadJobRepository(db)
        assert repo.recover_stale_processing_jobs(stale_seconds=300, worker_id="sweep") == 1
        job = repo.claim_next_waiting_job("replacement")
        assert job.id == upload_id
        return UploadClaim.from_job(job)


def test_concurrent_astro_uploads_publish_one_verified_original(astro_upload_env, monkeypatch):
    sessions, storage = astro_upload_env
    a, b = (storage.incoming_root / name for name in ("first.jpg", "second.jpg"))
    Image.new("RGB", (20, 10)).save(a, format="JPEG")
    original_bytes = a.read_bytes()
    b.write_bytes(original_bytes)
    sha = storage.calculate_sha256(a)
    with sessions() as db:
        jobs = [
            UploadJob(
                job_id=str(uuid4()), source_type="UPLOAD", status="PROCESSING",
                incoming_path=storage.to_relative_path(path), service_name="AstroJournal",
            )
            for path in (a, b)
        ]
        db.add_all(jobs)
        db.commit()
        first_id, second_id = [job.id for job in jobs]

    in_publication = Event()
    second_connected = Event()
    release = Event()
    second_pids = []
    publish = storage._publish_original_copy

    def block_first_publication(source_path, *args, **kwargs):
        assert source_path == a
        in_publication.set()
        assert release.wait(timeout=10)
        return publish(source_path, *args, **kwargs)

    monkeypatch.setattr(storage, "_publish_original_copy", block_first_publication)

    def process(upload_id):
        with sessions() as db:
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            if upload_id == second_id:
                second_pids.append(db.execute(text("SELECT pg_backend_pid()")).scalar_one())
                second_connected.set()
            job = db.get(UploadJob, upload_id)
            background_worker.process_upload_job(db, job, claim=UploadClaim.from_job(job))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(process, first_id)
        try:
            assert in_publication.wait(timeout=5)
            second = pool.submit(process, second_id)
            assert second_connected.wait(timeout=5)
            with sessions() as db:
                deadline = monotonic() + 5
                while not db.execute(
                    text("SELECT cardinality(pg_blocking_pids(:pid))"), {"pid": second_pids[0]},
                ).scalar_one():
                    assert monotonic() < deadline, "second upload did not wait for the first publication"
                    sleep(0.01)
        finally:
            release.set()
        first.result(timeout=15)
        second.result(timeout=15)

    with sessions() as db:
        file = db.query(CommonFile).filter_by(file_id=sha).one()
        original = storage.resolve_storage_path(file.original_path)
        assert original.read_bytes() == original_bytes
        assert db.query(CommonFileService).filter_by(file_id=file.id, service_name="AstroJournal").count() == 1
        assert db.query(CommonVisionJob).filter_by(file_id=file.id).count() == 1
        assert db.get(UploadJob, first_id).status == db.get(UploadJob, second_id).status == "COMPLETED"
        assert "COMMON_FILE_CREATED" in db.get(UploadJob, first_id).processing_log
        assert "DUPLICATE_FOUND" in db.get(UploadJob, second_id).processing_log
    assert not a.exists() and not b.exists()


def test_astro_copy_fences_original_publication_after_postgresql_stale_reclaim(astro_upload_env, monkeypatch):
    sessions, storage = astro_upload_env
    incoming = storage.incoming_root / "copy.jpg"
    Image.new("RGB", (20, 10)).save(incoming, format="JPEG")
    upload_id, old_claim = _seed_processing_upload(sessions, storage, incoming)
    writing, release = Event(), Event()
    copy = storage_service.shutil.copyfileobj

    def copy_while_job_is_reclaimed(src, dst, *args, **kwargs):
        dst.write(src.read(8))
        writing.set()
        assert release.wait(timeout=10)
        return copy(src, dst, *args, **kwargs)

    def run_generation(claim):
        with sessions() as db:
            db.execute(text("SET LOCAL statement_timeout = '15s'"))
            background_worker.process_upload_job(db, db.get(UploadJob, upload_id), claim=claim)

    with monkeypatch.context() as patcher, ThreadPoolExecutor(max_workers=1) as pool:
        patcher.setattr(storage_service.shutil, "copyfileobj", copy_while_job_is_reclaimed)
        old = pool.submit(run_generation, old_claim)
        try:
            assert writing.wait(timeout=5)
            replacement = _stale_reclaim(sessions, upload_id)
            assert replacement.generation > old_claim.generation
        finally:
            release.set()
        with pytest.raises(UploadClaimLost):
            old.result(timeout=15)

    assert incoming.is_file()
    assert not list(storage.original_root.rglob("*.jpg"))
    assert not list(storage.original_root.rglob("*.astro-upload.tmp"))
    with sessions() as db:
        assert db.query(CommonFile).count() == 0
        assert not UploadJobRepository(db).has_pending_astro_observation(storage.calculate_sha256(incoming))
    run_generation(replacement)
    with sessions() as db:
        assert db.get(UploadJob, upload_id).status == "COMPLETED"
        assert db.query(CommonFile).count() == 1
    assert not incoming.exists()


@pytest.mark.parametrize("after_storage_commit", [False, True])
def test_astro_upload_resumes_across_postgresql_storage_commit(astro_upload_env, monkeypatch, after_storage_commit):
    class Interrupted(BaseException):
        pass

    sessions, storage = astro_upload_env
    incoming = storage.incoming_root / "resume.jpg"
    Image.new("RGB", (20, 10)).save(incoming, format="JPEG")
    upload_id, first_claim = _seed_processing_upload(sessions, storage, incoming)
    sha = storage.calculate_sha256(incoming)

    def stop_before_commit(db):
        if not db.in_nested_transaction():
            raise Interrupted

    with sessions() as db, monkeypatch.context() as patcher:
        if after_storage_commit:
            def interrupt_metadata(_plugin, _context):
                raise Interrupted

            patcher.setattr(MetadataPlugin, "run", interrupt_metadata)
        else:
            event.listen(db, "before_commit", stop_before_commit)
        with pytest.raises(Interrupted):
            background_worker.process_upload_job(db, db.get(UploadJob, upload_id), claim=first_claim)

    original, = list(storage.original_root.rglob("*.jpg"))
    assert storage.calculate_sha256(original) == sha
    assert incoming.is_file()
    with sessions() as db:
        published = db.query(CommonFile).filter_by(file_id=sha).one_or_none()
        assert (published is not None) == after_storage_commit
        published_id = published.id if published is not None else None
        assert db.query(CommonFileService).count() == int(after_storage_commit)
        assert UploadJobRepository(db).has_pending_astro_observation(sha) == after_storage_commit

    next_claim = _stale_reclaim(sessions, upload_id)

    def unexpected_copy(*_args, **_kwargs):
        pytest.fail("an already verified original must not be copied on recovery")

    monkeypatch.setattr(storage_service.shutil, "copyfileobj", unexpected_copy)
    with sessions() as db:
        background_worker.process_upload_job(db, db.get(UploadJob, upload_id), claim=next_claim)
    with sessions() as db:
        file = db.query(CommonFile).filter_by(file_id=sha).one()
        if published_id is not None:
            assert file.id == published_id
        assert db.query(CommonFileService).filter_by(file_id=file.id, service_name="AstroJournal").count() == 1
        assert db.query(CommonFileMetadata).filter_by(file_id=file.id).count() == 1
        assert db.query(CommonVisionJob).filter_by(file_id=file.id).count() == 1
        assert db.get(UploadJob, upload_id).status == "COMPLETED"
    assert not incoming.exists()
