"""Persistent AstroJournal Plate Solve queue worker."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from http.client import RemoteDisconnected
import logging
import os
import socket
import time
from typing import Callable

import requests
from sqlalchemy.orm import Session

from app.astrojournal.services.file_cleanup_service import AstroJournalFileCleanupService
from app.astrojournal.models.plate_solve_job import AstroPlateSolveJob
from app.astrojournal.services.plate_solve_queue_service import PlateSolveQueueService
from app.common.database import SessionLocal, initialize_database
from app.common.models.file import CommonFile
from app.common.models.file_service import CommonFileService
from app.common.repositories.api_usage_repository import (
    ApiName,
    ApiProvider,
    ApiUsageRepository,
)
from app.common.services.api_clients.astrometry import (
    AstrometryClient,
    AstrometryProviderWorkNotFound,
)
from app.common.services.api_clients.base_client import (
    ApiClientError,
    ExternalApiErrorCode,
)
from app.common.services.api_clients.astrometry.wcs_parser import parse_wcs_fits
from app.common.services.key_resolver import ExternalServiceName, KeyResolver
from app.common.services.storage_service import StorageService
from worker.worker_monitor import WorkerMonitor
from worker.shutdown import WorkerShutdown, WorkerShutdownRequested

logger = logging.getLogger(__name__)
logging.basicConfig(level=logging.INFO)

WORKER_NAME = "PlateSolveWorker"
POLLING_INTERVAL = int(os.environ.get("PLATE_SOLVE_POLLING_INTERVAL", "5"))
PROVIDER_POLL_INTERVAL = int(
    os.environ.get("PLATE_SOLVE_PROVIDER_POLL_INTERVAL", "5")
)
PROVIDER_TIMEOUT = int(os.environ.get("PLATE_SOLVE_PROVIDER_TIMEOUT", "1800"))
LEASE_SECONDS = int(os.environ.get("PLATE_SOLVE_LEASE_SECONDS", "300"))
CLEANUP_RETRY_INTERVAL = 30
CLEANUP_BATCH_SIZE = 20


class PlateSolveDrainError(RuntimeError):
    """The shutdown path could not confirm a durable return of its claim."""


@dataclass(frozen=True)
class PlateSolveWork:
    job_id: str
    common_file_id: int
    submission_id: int | None
    provider_job_id: int | None
    image_path: str
    width: int | None
    height: int | None


def run_worker(
    poll_interval: int = POLLING_INTERVAL, *, shutdown: WorkerShutdown | None = None
) -> None:
    with shutdown or WorkerShutdown() as stopping:
        _run_worker(poll_interval, stopping)


def _run_worker(poll_interval: int, stopping: WorkerShutdown) -> None:
    initialize_database()
    worker_id = resolve_plate_solve_worker_id()
    monitor = WorkerMonitor(worker_id)
    monitor.start()
    logger.info("Plate Solve worker started worker_id=%s", worker_id)
    after_file_id = 0
    after_incoming_job_id = ""
    next_cleanup = 0.0
    try:
        while not stopping.requested:
            monitor.maybe_heartbeat()
            try:
                if time.monotonic() >= next_cleanup:
                    next_cleanup = time.monotonic() + CLEANUP_RETRY_INTERVAL
                    after_file_id = _retry_pending_cleanup(
                        SessionLocal, after_file_id=after_file_id, shutdown=stopping,
                    )
                    after_incoming_job_id = _retry_pending_reset_incoming(
                        SessionLocal, after_job_id=after_incoming_job_id, shutdown=stopping,
                    )
                processed = process_next_plate_solve_job(
                    monitor=monitor,
                    worker_id=worker_id,
                    shutdown=stopping,
                )
                if not processed:
                    stopping.wait(poll_interval)
            except PlateSolveDrainError:
                logger.exception("Plate Solve shutdown failed worker_id=%s", worker_id)
                raise
            except Exception:
                logger.exception("Unexpected Plate Solve worker error")
                stopping.wait(poll_interval)
    finally:
        monitor.stop()
    logger.info("Plate Solve worker shutdown complete worker_id=%s", worker_id)


def resolve_plate_solve_worker_id() -> str:
    configured = (os.environ.get("PLATE_SOLVE_WORKER_ID") or "").strip()
    if configured:
        return configured
    host = socket.gethostname().replace(" ", "-") or "host"
    return f"{WORKER_NAME}-{host}-{os.getpid()}"


def process_next_plate_solve_job(
    *,
    session_factory: Callable[[], Session] = SessionLocal,
    client_factory=AstrometryClient,
    monitor: WorkerMonitor | None = None,
    worker_id: str = WORKER_NAME,
    lease_seconds: int = LEASE_SECONDS,
    provider_poll_interval: int = PROVIDER_POLL_INTERVAL,
    provider_timeout: int = PROVIDER_TIMEOUT,
    api_key: str | None = None,
    shutdown: WorkerShutdown | None = None,
) -> bool:
    """Claim and process one job without holding a DB transaction during I/O."""
    if shutdown is not None and shutdown.requested:
        return False
    claim_db = session_factory()
    try:
        if shutdown is not None and shutdown.requested:
            return False
        claimed = PlateSolveQueueService(claim_db).claim_next(
            worker_id=worker_id,
            lease_seconds=lease_seconds,
        )
        if claimed is None:
            return False
        job_id = str(claimed.id)
        common_file_id = int(claimed.common_file_id)
        claim_started_at = claimed.started_at
        submission_id = (
            int(claimed.provider_submission_id)
            if claimed.provider_submission_id is not None
            else None
        )
        provider_job_id = (
            int(claimed.provider_job_id)
            if claimed.provider_job_id is not None
            else None
        )
    finally:
        claim_db.close()

    if monitor is not None:
        monitor.maybe_heartbeat(current_job_id=job_id, force=True)

    client = None
    try:
        if shutdown is not None:
            shutdown.check()
        work = _load_work(
            session_factory,
            job_id=job_id,
            common_file_id=common_file_id,
            submission_id=submission_id,
            provider_job_id=provider_job_id,
        )
        resolved_key = api_key or _resolve_api_key(session_factory)
        if not resolved_key:
            raise ApiClientError(
                "ASTROMETRY is not configured",
                code=ExternalApiErrorCode.API_KEY_NOT_CONFIGURED,
            )
        client = client_factory(api_key=resolved_key, db=None)

        submission_id = work.submission_id
        provider_job_id = work.provider_job_id
        resuming_saved_work = submission_id is not None or provider_job_id is not None
        if not resuming_saved_work:
            if shutdown is not None:
                shutdown.check()
            logger.info(
                "Creating initial Astrometry submission job_id=%s common_file_id=%s",
                job_id,
                common_file_id,
            )
            _reserve_submit_usage(session_factory, shutdown)
            # Do not interrupt submit -> persist-ID on SIGTERM/SIGINT. Once
            # this final admission check passes, finish and save the ID.
            if shutdown is not None:
                shutdown.check()
            submitted = client.submit(image_path=work.image_path)
            submission_id = int(submitted["submission_id"])
            _record_submission(
                session_factory,
                job_id=job_id,
                worker_id=worker_id,
                claim_started_at=claim_started_at,
                submission_id=submission_id,
            )
        else:
            logger.info(
                "Resuming existing Astrometry work job_id=%s "
                "provider_submission_id=%s provider_job_id=%s",
                job_id,
                submission_id,
                provider_job_id,
            )

        try:
            provider = _poll_provider(
                client,
                submission_id=submission_id,
                provider_job_id=provider_job_id,
                job_id=job_id,
                worker_id=worker_id,
                claim_started_at=claim_started_at,
                session_factory=session_factory,
                monitor=monitor,
                lease_seconds=lease_seconds,
                poll_interval=provider_poll_interval,
                timeout=provider_timeout,
                shutdown=shutdown,
            )
        except AstrometryProviderWorkNotFound as exc:
            if not resuming_saved_work:
                raise
            if shutdown is not None:
                shutdown.check()
            logger.warning(
                "Saved Astrometry work is explicitly absent; creating replacement "
                "submission job_id=%s provider_submission_id=%s provider_job_id=%s "
                "missing_resource=%s missing_provider_id=%s",
                job_id,
                submission_id,
                provider_job_id,
                exc.resource,
                exc.provider_id,
            )
            _reserve_submit_usage(session_factory, shutdown)
            if shutdown is not None:
                shutdown.check()
            submitted = client.submit(image_path=work.image_path)
            submission_id = int(submitted["submission_id"])
            provider_job_id = None
            _record_replacement_submission(
                session_factory,
                job_id=job_id,
                worker_id=worker_id,
                claim_started_at=claim_started_at,
                submission_id=submission_id,
            )
            provider = _poll_provider(
                client,
                submission_id=submission_id,
                provider_job_id=None,
                job_id=job_id,
                worker_id=worker_id,
                claim_started_at=claim_started_at,
                session_factory=session_factory,
                monitor=monitor,
                lease_seconds=lease_seconds,
                poll_interval=provider_poll_interval,
                timeout=provider_timeout,
                shutdown=shutdown,
            )
        provider = _normalize_result(provider, width=work.width, height=work.height)
        provider["wcs"] = _fetch_optional_wcs(client, provider=provider)
        result_db = session_factory()
        try:
            queue = PlateSolveQueueService(result_db, claim_started_at=claim_started_at)
            completed = queue.complete(
                job_id=job_id,
                worker_id=worker_id,
                provider=provider,
            )
            retired = queue.repository.is_retired(completed)
        finally:
            result_db.close()
        if monitor is not None:
            monitor.mark_processed()
        logger.info(
            "Finished Plate Solve claim job_id=%s common_file_id=%s result_discarded=%s",
            job_id,
            common_file_id,
            retired,
        )
    except WorkerShutdownRequested:
        returned = _return_claim(
            session_factory, job_id=job_id, worker_id=worker_id,
            claim_started_at=claim_started_at, error_message="Worker shutdown requested",
            shutdown=shutdown,
        )
        logger.info(
            "Plate Solve shutdown handling job_id=%s status=%s", job_id, returned.status,
        )
    except Exception as exc:
        if (
            submission_id is not None or provider_job_id is not None
        ) and _is_transient_provider_error(exc):
            logger.warning(
                "Transient Plate Solve provider error; requeueing job_id=%s "
                "submission_id=%s",
                job_id,
                submission_id,
                exc_info=True,
            )
            _return_claim(
                session_factory, job_id=job_id, worker_id=worker_id,
                claim_started_at=claim_started_at, error_message=str(exc)[:4000],
                shutdown=shutdown,
            )
            if monitor is not None:
                monitor.maybe_heartbeat(current_job_id=None, force=True)
        else:
            logger.exception("Plate Solve job failed job_id=%s", job_id)
            failure_db = session_factory()
            try:
                PlateSolveQueueService(
                    failure_db, claim_started_at=claim_started_at,
                ).fail(
                    job_id=job_id,
                    worker_id=worker_id,
                    error_message=str(exc)[:4000],
                )
            finally:
                failure_db.close()
            if monitor is not None:
                monitor.mark_failed()
    finally:
        try:
            if client is not None:
                client.close()
        finally:
            # Queue writes and their locks are finished before touching assets.
            if shutdown is None or not shutdown.requested:
                _retry_single_cleanup(session_factory, file_id=common_file_id)
    return True


def _return_claim(
    session_factory: Callable[[], Session], *, job_id: str, worker_id: str,
    claim_started_at: datetime | None, error_message: str, shutdown: WorkerShutdown | None,
) -> AstroPlateSolveJob:
    try:
        with session_factory() as retry_db:
            return PlateSolveQueueService(
                retry_db, claim_started_at=claim_started_at,
            ).requeue_transient(
                job_id=job_id, worker_id=worker_id, error_message=error_message,
            )
    except Exception as exc:
        if shutdown is not None and shutdown.requested:
            raise PlateSolveDrainError(
                f"Could not confirm shutdown return for job_id={job_id}; "
                "an outstanding claim depends on lease expiry",
            ) from exc
        raise


def _retry_single_cleanup(
    session_factory: Callable[[], Session], *, file_id: int, token: str | None = None,
) -> None:
    try:
        with session_factory() as db:
            cleanup = AstroJournalFileCleanupService(db)
            if token is None:
                cleanup.retry_file_cleanup(file_id=file_id)
            else:
                cleanup.process_cleanup_request(file_id=file_id, token=token)
    except Exception:
        # The durable delete intent remains for the next sweep.
        logger.exception(
            "AstroJournal deferred cleanup failed common_file_id=%s", file_id,
        )


def _retry_pending_cleanup(
    session_factory: Callable[[], Session], *, after_file_id: int, shutdown: WorkerShutdown,
) -> int:
    try:
        with session_factory() as db:
            pending = AstroJournalFileCleanupService(db).pending_file_cleanup(
                after_file_id=after_file_id, limit=CLEANUP_BATCH_SIZE,
            )
    except Exception:
        logger.exception("Unable to read deferred Plate Solve cleanup candidates")
        return after_file_id
    for file_id, token in pending:
        if shutdown.requested:
            return after_file_id
        _retry_single_cleanup(session_factory, file_id=file_id, token=token)
        after_file_id = file_id
    return after_file_id if len(pending) == CLEANUP_BATCH_SIZE else 0


def _retry_pending_reset_incoming(
    session_factory: Callable[[], Session], *, after_job_id: str, shutdown: WorkerShutdown,
) -> str:
    if shutdown.requested:
        return after_job_id
    try:
        with session_factory() as db:
            pending = AstroJournalFileCleanupService(db).pending_reset_incoming_cleanup(
                after_job_id=after_job_id, limit=CLEANUP_BATCH_SIZE,
            )
    except Exception:
        logger.exception("Unable to read AstroJournal Reset incoming cleanup candidates")
        return after_job_id
    for job_id in pending:
        if shutdown.requested:
            return after_job_id
        try:
            with session_factory() as db:
                AstroJournalFileCleanupService(db).process_reset_incoming_cleanup(upload_job_id=job_id)
        except Exception:
            logger.exception("AstroJournal Reset incoming cleanup deferred job_id=%s", job_id)
        after_job_id = job_id
    return after_job_id if len(pending) == CLEANUP_BATCH_SIZE else ""


def _load_work(
    session_factory: Callable[[], Session],
    *,
    job_id: str,
    common_file_id: int,
    submission_id: int | None,
    provider_job_id: int | None,
) -> PlateSolveWork:
    db = session_factory()
    try:
        common_file = (
            db.query(CommonFile)
            .join(
                CommonFileService,
                (CommonFileService.file_id == CommonFile.id)
                & (CommonFileService.service_name == "AstroJournal"),
            )
            .filter(CommonFile.id == common_file_id)
            .filter(CommonFile.deleted.is_(False))
            .first()
        )
        if common_file is None or not common_file.original_path:
            raise FileNotFoundError(
                f"AstroJournal original file not found: common_file_id={common_file_id}"
            )
        original_path = str(common_file.original_path)
        width = common_file.width
        height = common_file.height
    finally:
        db.close()

    # NAS filesystem access happens only after the read transaction is closed.
    image_path = StorageService().resolve_storage_path(original_path)
    if not image_path.is_file():
        raise FileNotFoundError(
            f"Plate Solve source file not found: common_file_id={common_file_id}"
        )
    return PlateSolveWork(
        job_id=job_id,
        common_file_id=common_file_id,
        submission_id=submission_id,
        provider_job_id=provider_job_id,
        image_path=str(image_path),
        width=width,
        height=height,
    )


def _resolve_api_key(session_factory: Callable[[], Session]) -> str | None:
    db = session_factory()
    try:
        return KeyResolver(db).resolve(ExternalServiceName.ASTROMETRY)
    finally:
        db.close()


def _reserve_submit_usage(
    session_factory: Callable[[], Session], shutdown: WorkerShutdown | None = None,
) -> None:
    db = session_factory()
    try:
        reserved = ApiUsageRepository(db).reserve_usage(
            provider=ApiProvider.ASTROMETRY,
            api_name=ApiName.PLATESOLVE,
            units=1,
            commit=False,
        )
        # If shutdown arrives during the reservation, return without committing
        # it. A signal during/after COMMIT is still caught at submit admission,
        # but we do not refund a committed counter outside its transaction.
        if shutdown is not None:
            shutdown.check()
        db.commit()
        if not reserved:
            raise ApiClientError(
                "Plate Solve monthly limit exceeded",
                code=ExternalApiErrorCode.API_LIMIT_EXCEEDED,
            )
    finally:
        db.close()


def _record_submission(
    session_factory: Callable[[], Session],
    *,
    job_id: str,
    worker_id: str,
    claim_started_at: datetime | None,
    submission_id: int,
) -> None:
    db = session_factory()
    try:
        PlateSolveQueueService(db, claim_started_at=claim_started_at).record_submission(
            job_id=job_id,
            worker_id=worker_id,
            submission_id=submission_id,
        )
    finally:
        db.close()


def _record_provider_job(
    session_factory: Callable[[], Session],
    *,
    job_id: str,
    worker_id: str,
    claim_started_at: datetime | None,
    provider_job_id: int,
) -> None:
    db = session_factory()
    try:
        PlateSolveQueueService(db, claim_started_at=claim_started_at).record_provider_job(
            job_id=job_id,
            worker_id=worker_id,
            provider_job_id=provider_job_id,
        )
    finally:
        db.close()


def _record_replacement_submission(
    session_factory: Callable[[], Session],
    *,
    job_id: str,
    worker_id: str,
    claim_started_at: datetime | None,
    submission_id: int,
) -> None:
    db = session_factory()
    try:
        PlateSolveQueueService(db, claim_started_at=claim_started_at).record_replacement_submission(
            job_id=job_id,
            worker_id=worker_id,
            submission_id=submission_id,
        )
    finally:
        db.close()


def _touch_lease(
    session_factory: Callable[[], Session],
    *,
    job_id: str,
    worker_id: str,
    claim_started_at: datetime | None,
    lease_seconds: int,
) -> None:
    db = session_factory()
    try:
        touched = PlateSolveQueueService(db, claim_started_at=claim_started_at).touch_lease(
            job_id=job_id,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
        )
        if not touched:
            raise RuntimeError("Plate Solve job lease was lost")
    finally:
        db.close()


def _poll_provider(
    client,
    *,
    submission_id: int | None,
    provider_job_id: int | None,
    job_id: str,
    worker_id: str,
    claim_started_at: datetime | None = None,
    session_factory: Callable[[], Session],
    monitor: WorkerMonitor | None,
    lease_seconds: int,
    poll_interval: int,
    timeout: int,
    shutdown: WorkerShutdown | None = None,
) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while True:
        if shutdown is not None:
            shutdown.check()
        _touch_lease(
            session_factory,
            job_id=job_id,
            worker_id=worker_id,
            claim_started_at=claim_started_at,
            lease_seconds=lease_seconds,
        )
        if monitor is not None:
            monitor.maybe_heartbeat(current_job_id=job_id)
        if provider_job_id is None:
            if submission_id is None:
                raise RuntimeError("Astrometry provider identifiers are missing")
            provider = client.get_submission_status(submission_id=submission_id)
            resolved_job_id = provider.get("provider_job_id")
            if resolved_job_id is not None:
                provider_job_id = int(resolved_job_id)
                _record_provider_job(
                    session_factory,
                    job_id=job_id,
                    worker_id=worker_id,
                    claim_started_at=claim_started_at,
                    provider_job_id=provider_job_id,
                )
                continue
            status = provider.get("status")
            if status == "FAILED":
                raise RuntimeError("Astrometry provider reported FAILED")
        else:
            provider = client.get_job_status(
                submission_id=submission_id,
                provider_job_id=provider_job_id,
            )
        status = provider.get("status")
        if status == "COMPLETED":
            return provider
        if status == "FAILED":
            raise RuntimeError("Astrometry provider reported FAILED")
        if time.monotonic() >= deadline:
            raise ApiClientError(
                "Astrometry provider timed out",
                code=ExternalApiErrorCode.PROVIDER_TIMEOUT,
            )
        if shutdown is None:
            time.sleep(poll_interval)
        else:
            shutdown.wait(poll_interval)


def _is_transient_provider_error(exc: BaseException) -> bool:
    """Return whether a provider lookup failure is safe to resume later."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(
            current,
            (requests.Timeout, requests.ConnectionError, RemoteDisconnected),
        ):
            return True
        if isinstance(current, ApiClientError):
            if current.code == ExternalApiErrorCode.PROVIDER_TIMEOUT:
                return True
            status_code = current.status_code
            if status_code in {408, 429} or (
                status_code is not None and status_code >= 500
            ):
                return True
            if current.code == ExternalApiErrorCode.PROVIDER_ERROR and (
                status_code is None or status_code < 400
            ):
                return True
        current = current.__cause__ or current.__context__
    return False


def _normalize_result(
    provider: dict[str, object],
    *,
    width: int | None,
    height: int | None,
) -> dict[str, object]:
    normalized = dict(provider)
    pixel_scale = provider.get("pixel_scale")
    if pixel_scale is not None and width:
        normalized["field_width"] = float(pixel_scale) * width / 3600.0
    if pixel_scale is not None and height:
        normalized["field_height"] = float(pixel_scale) * height / 3600.0
    return normalized


def _fetch_optional_wcs(
    client,
    *,
    provider: dict[str, object],
) -> dict[str, object] | None:
    """Best-effort WCS hydration that cannot invalidate scalar completion."""
    provider_job_id = provider.get("provider_job_id")
    fetch_wcs = getattr(client, "get_wcs_file", None)
    if provider_job_id is None or not callable(fetch_wcs):
        return None

    try:
        artifact = fetch_wcs(provider_job_id=int(provider_job_id))
        wcs = parse_wcs_fits(artifact)
    except Exception as exc:
        logger.warning(
            "Plate Solve WCS unavailable; completing scalar result "
            "provider_job_id=%s error_type=%s error=%s",
            provider_job_id,
            type(exc).__name__,
            str(exc)[:500],
        )
        return None

    sip = wcs.get("sip")
    logger.info(
        "Plate Solve WCS fetched provider_job_id=%s bytes=%s raster=%sx%s "
        "ctype=%s/%s sip=%s",
        provider_job_id,
        len(artifact),
        wcs["raster_width"],
        wcs["raster_height"],
        wcs["ctype1"],
        wcs["ctype2"],
        sip is not None,
    )
    return wcs


if __name__ == "__main__":
    run_worker()
