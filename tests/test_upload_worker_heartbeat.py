from __future__ import annotations

import threading
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.common.database import Base
from app.common.models.upload_job import UploadJob
from app.common.repositories.upload_job_repository import (
    UploadClaim,
    UploadClaimLost,
    UploadJobRepository,
    UploadJobStatus,
)
from worker.plugins.base import PluginContext
from worker.upload_lease import UploadLeaseHeartbeat
from worker.worker_monitor import WorkerMonitor


class UploadWorkerHeartbeatTests(unittest.TestCase):
    def test_plugin_boundary_updates_worker_status_without_touching_locked_job(self) -> None:
        """10초 지난 Job의 row lock을 별도 lease UPDATE로 기다리지 않는다."""
        worker_heartbeats: list[tuple[str, str | None]] = []
        lease_touch_started = threading.Event()
        release_row_lock = threading.Event()

        class FakeSession:
            def __init__(self) -> None:
                self.closed = False

            def close(self) -> None:
                self.closed = True

        class RecordingWorkerStatusRepository:
            def __init__(self, db: FakeSession) -> None:
                self.db = db

            def heartbeat(
                self,
                worker_name: str,
                *,
                current_job_id: str | None = None,
                clear_current_job: bool = False,
            ) -> None:
                worker_heartbeats.append((worker_name, current_job_id))

        class LockedUploadJobRepository:
            def __init__(self, db: FakeSession) -> None:
                self.db = db

            def touch_processing_lease(self, *, job_id: str) -> None:
                lease_touch_started.set()
                release_row_lock.wait(timeout=10)

        monitor = WorkerMonitor(
            "upload-worker-test",
            heartbeat_interval=30,
            job_heartbeat_interval=10,
        )
        monitor._last_heartbeat_at = 100.0
        monitor._last_job_touch_at = 100.0
        heartbeat_session = FakeSession()
        record_progress = Mock()
        context = PluginContext(
            db=SimpleNamespace(),
            storage_service=SimpleNamespace(),
            job=SimpleNamespace(job_id="locked-upload-job"),
            worker_monitor=monitor,
            on_upload_progress=record_progress,
        )

        with patch(
            "worker.worker_monitor.SessionLocal",
            return_value=heartbeat_session,
        ), patch(
            "worker.worker_monitor.WorkerStatusRepository",
            RecordingWorkerStatusRepository,
        ), patch(
            "worker.worker_monitor.UploadJobRepository",
            LockedUploadJobRepository,
        ), patch(
            "worker.worker_monitor.time.monotonic",
            return_value=111.0,
        ):
            boundary_thread = threading.Thread(
                target=context.notify_plugin_boundary,
                daemon=True,
            )
            boundary_thread.start()
            boundary_thread.join(timeout=0.5)

        release_row_lock.set()
        self.assertFalse(boundary_thread.is_alive())
        self.assertFalse(lease_touch_started.is_set())
        record_progress.assert_called_once_with()
        self.assertEqual(
            worker_heartbeats,
            [("upload-worker-test", "locked-upload-job")],
        )
        self.assertTrue(heartbeat_session.closed)

    def test_lease_renews_between_boundaries_but_stops_after_no_progress(self) -> None:
        claim = UploadClaim("upload-job", 2)
        session_factory = Mock()
        db = Mock()
        session_factory.return_value = nullcontext(db)
        with patch("worker.upload_lease.monotonic", side_effect=[0, 10, 10, 20, 20, 30, 30]), patch(
            "worker.upload_lease.UploadJobRepository",
        ) as repository:
            lease = UploadLeaseHeartbeat(claim, session_factory, stale_seconds=15, no_progress_seconds=30)
            lease._stop = Mock()
            lease._stop.wait.return_value = False
            lease._stop.is_set.return_value = False
            lease._run()
            self.assertEqual(repository.return_value.touch_processing_lease.call_count, 2)
            repository.assert_called_with(db, claim=claim)
            repository.return_value.touch_processing_lease.assert_called_with(job_id="upload-job")
            lease._stop.wait.assert_called_with(5.0)
            with self.assertRaises(UploadClaimLost):
                lease.record_progress()

    def test_progress_extends_phase_deadline_without_reviving_expired_attempt(self) -> None:
        clock_values = [0, 20, 40, 50, 51]
        with patch("worker.upload_lease.monotonic", side_effect=clock_values):
            lease = UploadLeaseHeartbeat(
                UploadClaim("upload-job", 0), Mock(), stale_seconds=15, no_progress_seconds=30,
            )
            lease.record_progress()
            lease.check_progress()
            with self.assertRaises(UploadClaimLost):
                lease.record_progress()
            with self.assertRaises(UploadClaimLost):
                lease.check_progress()

    def test_failed_lease_touch_logs_the_claim_job_id_and_closes_session(self) -> None:
        claim = UploadClaim("upload-job", 1)
        db = Mock()
        with patch("worker.worker_monitor.SessionLocal", return_value=db), patch(
            "worker.worker_monitor.UploadJobRepository",
        ) as repo, self.assertLogs("worker.worker_monitor", "ERROR") as logs:
            repo.return_value.touch_processing_lease.side_effect = RuntimeError("lease update failed")
            WorkerMonitor("upload-worker-test")._touch_job_lease(claim)
        self.assertIn("job_id=upload-job", logs.output[0])
        db.close.assert_called_once_with()


class UploadJobStateRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = sessionmaker(bind=self.engine, expire_on_commit=False)()
        self.repository = UploadJobRepository(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self.engine.dispose()

    def _waiting_job(self, job_id: str) -> UploadJob:
        job = UploadJob(
            job_id=job_id,
            source_type="UPLOAD",
            status=UploadJobStatus.WAITING,
            incoming_path=f"incoming/{job_id}.jpg",
            service_name="MemoryKeeper",
        )
        self.db.add(job)
        self.db.commit()
        return job

    def test_claim_and_completed_state_transitions_are_unchanged(self) -> None:
        job = self._waiting_job("heartbeat-completed-job")

        claimed = self.repository.claim_next_waiting_job("upload-worker-test")
        completed = UploadJobRepository(self.db, claim=UploadClaim.from_job(claimed)).mark_completed(claimed, file_id="a" * 64)

        self.assertEqual(claimed.job_id, job.job_id)
        self.assertEqual(completed.status, UploadJobStatus.COMPLETED)
        self.assertEqual(completed.file_id, "a" * 64)

    def test_claim_and_failed_state_transitions_are_unchanged(self) -> None:
        job = self._waiting_job("heartbeat-failed-job")

        claimed = self.repository.claim_next_waiting_job("upload-worker-test")
        failed = UploadJobRepository(self.db, claim=UploadClaim.from_job(claimed)).mark_failed(claimed, error_message="pipeline failed")

        self.assertEqual(claimed.job_id, job.job_id)
        self.assertEqual(failed.status, UploadJobStatus.FAILED)
        self.assertEqual(failed.error_message, "pipeline failed")
        self.assertEqual(failed.retry_count, 1)


if __name__ == "__main__":
    unittest.main()
