"""Keep one PostgreSQL upload claim leased while a bounded phase is in progress."""

from __future__ import annotations

import logging
import os
from threading import Event, Lock, Thread
from time import monotonic
from typing import Callable

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.common.repositories.upload_job_repository import UploadClaim, UploadClaimLost, UploadJobRepository


logger = logging.getLogger(__name__)
DEFAULT_NO_PROGRESS_SECONDS = 1800


def resolve_no_progress_seconds() -> int:
    try:
        seconds = int(os.environ.get("UPLOAD_JOB_NO_PROGRESS_TIMEOUT_SECONDS", str(DEFAULT_NO_PROGRESS_SECONDS)))
    except ValueError:
        return DEFAULT_NO_PROGRESS_SECONDS
    return seconds if seconds > 0 else DEFAULT_NO_PROGRESS_SECONDS


class UploadLeaseHeartbeat:
    """Renew off the processing thread, but stop renewing after a stalled phase."""

    def __init__(
        self,
        claim: UploadClaim,
        session_factory: Callable[[], Session],
        *,
        stale_seconds: int,
        no_progress_seconds: int,
    ) -> None:
        self.claim = claim
        self._session_factory = session_factory
        self._interval = min(10.0, max(1, stale_seconds) / 3, no_progress_seconds / 3)
        self._no_progress_seconds = no_progress_seconds
        self._last_progress = monotonic()
        self._expired = False
        self._progress_lock = Lock()
        self._stop = Event()
        self._thread = Thread(target=self._run, name="upload-job-lease", daemon=True)

    def __enter__(self) -> UploadLeaseHeartbeat:
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self._stop.set()
        # A broken DB connection/pool must not hold up worker shutdown.
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            logger.warning("Upload lease renewal still stopping job_id=%s", self.claim.job_id)

    def _within_progress_budget(self, *, progressed: bool = False) -> bool:
        with self._progress_lock:
            now = monotonic()
            if now - self._last_progress >= self._no_progress_seconds:
                self._expired = True
            if self._expired:
                return False
            if progressed:
                self._last_progress = now
            return True

    def check_progress(self) -> None:
        if not self._within_progress_budget():
            raise UploadClaimLost(f"Upload stopped making progress: job_id={self.claim.job_id}")

    def record_progress(self) -> None:
        if not self._within_progress_budget(progressed=True):
            raise UploadClaimLost(f"Upload stopped making progress: job_id={self.claim.job_id}")

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            if not self._within_progress_budget():
                logger.warning("Upload lease stopped renewing after no progress job_id=%s", self.claim.job_id)
                return
            try:
                with self._session_factory() as db:
                    # SKIP LOCKED handles job row locks; bound other DB waits too.
                    db.execute(text("SET LOCAL lock_timeout = '1s'"))
                    db.execute(text("SET LOCAL statement_timeout = '3s'"))
                    if not self._stop.is_set() and self._within_progress_budget():
                        UploadJobRepository(db, claim=self.claim).touch_processing_lease(job_id=self.claim.job_id)
            except Exception:
                logger.exception("Upload lease renewal failed job_id=%s", self.claim.job_id)
