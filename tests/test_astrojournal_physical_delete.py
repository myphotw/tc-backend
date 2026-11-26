from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from uuid import uuid4

from fastapi import HTTPException
from PIL import Image
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from app.astrojournal.models.file_cleanup_request import AstroFileCleanupRequest
from app.astrojournal.models.observation_record import ObservationRecord
from app.astrojournal.models.plate_solve_job import AstroPlateSolveJob
from app.astrojournal.repositories.plate_solve_job_repository import (
    OBSERVATION_REMOVAL_RESOLVED,
    OBSERVATION_REMOVED,
)
from app.astrojournal.schemas.observation_record import ObservationRecordCreate
from app.astrojournal.services.file_cleanup_service import (
    AstroJournalFileCleanupService,
    FileCleanupStatus,
)
from app.astrojournal.services.gallery_service import AstroGalleryService
from app.astrojournal.services.observation_record_service import ObservationRecordService
from app.astrojournal.services.plate_solve_queue_service import PlateSolveQueueService
from app.common.database import Base
from app.common.models.change_event import CommonChangeEvent
from app.common.models.file import CommonFile
from app.common.models.file_metadata import CommonFileMetadata
from app.common.models.file_service import CommonFileService
from app.common.models.file_tag import CommonFileTag
from app.common.models.metadata_history import CommonMetadataHistory
from app.common.models.upload_job import UploadJob
from app.common.models.vision_job import CommonVisionJob
from app.common.repositories.vision_job_repository import VisionJobStatus
from app.common.repositories.upload_job_repository import UploadClaim, UploadClaimLost, UploadJobRepository
from app.common.services.changes_service import ChangesService
from app.common.services.api_clients.base_client import ApiClientError
from app.common.services.storage_service import AssetDeleteStatus, StorageService
from worker import background_worker, plate_solve_worker
from worker.shutdown import WorkerShutdown
from worker.plugins.base import PluginContext
from worker.plugins.hash_plugin import HashPlugin
from worker.plugins.metadata_plugin import MetadataPlugin
from worker.plugins.preview_plugin import PreviewPlugin
from worker.plugins.storage_plugin import StoragePlugin


class LocalStorageService(StorageService):
    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def storage_root(self) -> Path:
        return self.root

    @property
    def incoming_root(self) -> Path:
        return self.root / "incoming"

    @property
    def original_root(self) -> Path:
        return self.root / "original"

    @property
    def preview_root(self) -> Path:
        return self.root / "preview"

    @property
    def thumb_root(self) -> Path:
        return self.root / "thumb"


class AstroJournalPhysicalDeleteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.storage = LocalStorageService(Path(self.temp.name) / "PhotoPlatform")
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.sessions = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.session = self.sessions()
        self.cleanup = AstroJournalFileCleanupService(
            self.session,
            storage_service=self.storage,
        )
        self.records = ObservationRecordService(
            self.session,
            cleanup_service=self.cleanup,
        )
        self.file_counter = 0

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()
        self.temp.cleanup()

    def _create_file(self) -> tuple[CommonFile, dict[str, Path]]:
        self.file_counter += 1
        digest = f"{self.file_counter:064x}"
        paths = {
            "original": self.storage.original_root / "AstroJournal" / "2026" / "M42" / f"{digest}.jpg",
            "preview": self.storage.preview_root / digest[:2] / digest[2:4] / f"{digest}.jpg",
            "thumb": self.storage.thumb_root / digest[:2] / digest[2:4] / f"{digest}.jpg",
        }
        for kind, path in paths.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(kind.encode("ascii"))

        common_file = CommonFile(
            file_id=digest,
            original_name="astro.jpg",
            extension=".jpg",
            mime_type="image/jpeg",
            original_path=self.storage.to_relative_path(paths["original"]),
            preview_path=self.storage.to_relative_path(paths["preview"]),
            thumb_path=self.storage.to_relative_path(paths["thumb"]),
            service_name="AstroJournal",
            deleted=False,
        )
        self.session.add(common_file)
        self.session.flush()
        self.session.add(
            CommonFileService(file_id=common_file.id, service_name="AstroJournal")
        )
        self.session.commit()
        return common_file, paths

    def _create_record(self, common_file: CommonFile) -> ObservationRecord:
        return self.records.create(
            ObservationRecordCreate(
                file_id=common_file.id,
                catalog_object_id="M42",
                captured_at=datetime(2026, 8, 18, tzinfo=timezone.utc),
            )
        )

    def test_last_astro_record_deletes_assets_and_tombstones_common_file(self) -> None:
        common_file, paths = self._create_file()
        record = self._create_record(common_file)
        self.session.add_all(
            [
                CommonFileMetadata(file_id=common_file.id),
                CommonFileTag(
                    file_id=common_file.id,
                    tag="nebula",
                    tag_type="AI",
                    source="AI",
                    deleted=False,
                ),
                CommonMetadataHistory(
                    file_id=common_file.id,
                    field_name="memo",
                    new_value="history",
                    source="SYSTEM",
                    priority=1,
                ),
                CommonVisionJob(
                    file_id=common_file.id,
                    priority=0,
                    status=VisionJobStatus.COMPLETED,
                    vision_provider="GOOGLE",
                    deleted=False,
                ),
            ]
        )
        self.session.commit()

        deleted = self.records.soft_delete(record.id)

        self.assertIsNotNone(deleted.deleted_at)
        self.assertEqual(self.records.last_cleanup_result.status, FileCleanupStatus.CLEANED)
        self.assertTrue(self.records.last_cleanup_result.physical_file_deleted)
        self.assertTrue(all(not path.exists() for path in paths.values()))
        self.session.refresh(common_file)
        self.assertTrue(common_file.deleted)
        self.assertIsNone(common_file.original_path)
        self.assertIsNone(common_file.preview_path)
        self.assertIsNone(common_file.thumb_path)
        self.assertEqual(self.session.query(CommonFileService).count(), 0)
        self.assertEqual(self.session.query(CommonFileMetadata).count(), 0)
        self.assertEqual(self.session.query(CommonFileTag).count(), 0)
        self.assertTrue(self.session.query(CommonVisionJob).one().deleted)
        self.assertEqual(self.session.query(CommonMetadataHistory).count(), 1)
        self.assertEqual(AstroGalleryService(self.session).list_gallery().total, 0)

        event_count = self.session.query(CommonChangeEvent).count()
        replay = self.records.soft_delete(record.id)
        self.assertEqual(replay.revision, deleted.revision)
        self.assertEqual(
            self.records.last_cleanup_result.status,
            FileCleanupStatus.NOT_PENDING_PLATE_SOLVE_CLEANUP,
        )
        self.assertEqual(self.session.query(CommonChangeEvent).count(), event_count)
        queue = PlateSolveQueueService(self.session)
        job = queue.get_for_file(common_file.id)
        self.assertEqual((job.status, job.last_error), ("FAILED", OBSERVATION_REMOVAL_RESOLVED))
        with self.assertRaisesRegex(ApiClientError, "removed AstroJournal photo"):
            queue.retry(job.id)
        self.session.rollback()
        self.assertIsNone(queue.claim_next(worker_id="worker", lease_seconds=60))

    def test_delete_while_worker_polls_finishes_without_result_then_cleans_assets(self) -> None:
        common_file, paths = self._create_file()
        record = self._create_record(common_file)
        job = PlateSolveQueueService(self.session).get_for_file(common_file.id)
        job.provider_job_id = 42
        self.session.commit()
        client = MagicMock()

        def finished(**_):
            self.records.soft_delete(record.id)
            self.assertEqual(
                self.records.last_cleanup_result.status, FileCleanupStatus.PRESERVED_ACTIVE_PLATE_SOLVE,
            )
            self.session.refresh(job)
            self.assertEqual((job.status, job.last_error), ("PROCESSING", OBSERVATION_REMOVED))
            self.assertTrue(all(path.exists() for path in paths.values()))
            return {"status": "COMPLETED", "provider_job_id": 42, "ra": 9}

        client.get_job_status.side_effect = finished
        with patch.object(plate_solve_worker, "StorageService", return_value=self.storage), patch(
            "app.astrojournal.services.file_cleanup_service.StorageService", return_value=self.storage,
        ), patch.object(plate_solve_worker, "_fetch_optional_wcs", return_value={"CRVAL1": 9}):
            self.assertTrue(plate_solve_worker.process_next_plate_solve_job(
                session_factory=self.sessions, client_factory=lambda **_: client, api_key="test",
            ))
        self.session.refresh(job)
        self.session.refresh(common_file)
        self.assertEqual(job.status, "FAILED")
        self.assertIsNone(job.ra)
        self.assertIsNone(job.wcs)
        self.assertIsNone(job.provider_job_id)
        self.assertTrue(common_file.deleted)
        self.assertTrue(all(not path.exists() for path in paths.values()))
        client.submit.assert_not_called()

    def test_persisted_cleanup_is_retried_after_storage_failure_and_worker_restart(self) -> None:
        common_file, paths = self._create_file()
        record = self._create_record(common_file)
        queue = PlateSolveQueueService(self.session)
        original = queue.claim_next(worker_id="worker", lease_seconds=60)
        self.records.soft_delete(record.id)
        queue.complete(job_id=original.id, worker_id="worker", provider={"wcs": {"CRVAL1": 9}})
        # Simulate a crash after the result transaction: only the persisted
        # queue intent is available to the restarted worker.
        with patch(
            "app.astrojournal.services.file_cleanup_service.StorageService", return_value=self.storage,
        ):
            with patch.object(self.storage, "delete_common_file_assets", return_value={"original": "FAILED"}):
                plate_solve_worker._retry_pending_cleanup(
                    self.sessions, after_file_id=0, shutdown=WorkerShutdown(),
                )
                self.assertTrue(all(path.exists() for path in paths.values()))
                with self.sessions() as db:
                    request = db.get(AstroFileCleanupRequest, common_file.id)
                    self.assertTrue(request.ready)
                    self.assertIsNotNone(request.last_error)
                    self.assertEqual(
                        AstroJournalFileCleanupService(db).pending_file_cleanup(after_file_id=0, limit=5),
                        [(common_file.id, request.token)],
                    )
            plate_solve_worker._retry_pending_cleanup(
                self.sessions, after_file_id=0, shutdown=WorkerShutdown(),
            )
        self.assertTrue(all(not path.exists() for path in paths.values()))
        with self.sessions() as db:
            self.assertEqual(AstroJournalFileCleanupService(db).pending_file_cleanup(after_file_id=0, limit=5), [])

    def test_expired_retired_lease_never_reclaims_and_releases_stale_worker(self) -> None:
        common_file, paths = self._create_file()
        record = self._create_record(common_file)
        queue = PlateSolveQueueService(self.session)
        job = queue.claim_next(worker_id="old-owner", lease_seconds=60)
        self.records.soft_delete(record.id)
        job.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        self.session.commit()
        self.assertIsNone(queue.claim_next(worker_id="replacement", lease_seconds=60))
        self.cleanup.retry_file_cleanup(file_id=common_file.id)
        self.assertTrue(all(not path.exists() for path in paths.values()))
        with self.assertRaisesRegex(RuntimeError, "lease was lost"):
            queue.complete(job_id=job.id, worker_id="old-owner", provider={"ra": 5})
        self.session.refresh(job)
        self.assertEqual(job.status, "FAILED")
        self.assertIsNone(job.ra)

    def test_reregistration_reuses_job_but_rejects_old_claim_even_for_same_owner(self) -> None:
        common_file, paths = self._create_file()
        record = self._create_record(common_file)
        queue = PlateSolveQueueService(self.session)
        owner = "worker"
        claim = queue.claim_next(worker_id=owner, lease_seconds=60)
        job_id, old_started_at = claim.id, claim.started_at
        self.records.soft_delete(record.id)
        replacement = self._create_record(common_file)
        self.assertEqual(replacement.plate_solve_status, "WAITING")
        new_claim = queue.claim_next(worker_id=owner, lease_seconds=60)
        self.assertEqual(new_claim.id, job_id)
        self.assertNotEqual(old_started_at, new_claim.started_at)
        stale = PlateSolveQueueService(self.session, claim_started_at=old_started_at)
        with self.assertRaisesRegex(RuntimeError, "lease was lost"):
            stale.complete(job_id=job_id, worker_id=owner, provider={"ra": 99})
        self.assertFalse(stale.touch_lease(job_id=job_id, worker_id=owner, lease_seconds=60))
        self.assertIsNone(self.cleanup.retry_file_cleanup(file_id=common_file.id))
        self.assertTrue(all(path.exists() for path in paths.values()))
        self.session.refresh(new_claim)
        self.assertIsNone(new_claim.ra)
        self.assertEqual(new_claim.status, "PROCESSING")

    def _pending_duplicate_upload(self):
        common_file, paths = self._create_file()
        incoming = self.storage.incoming_root / "reused.jpg"
        incoming.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (20, 10)).save(incoming, format="JPEG")
        original_bytes = incoming.read_bytes()
        paths["original"].write_bytes(original_bytes)
        common_file.file_id = hashlib.sha256(original_bytes).hexdigest()
        self.session.commit()
        record = self._create_record(common_file)
        queue = PlateSolveQueueService(self.session)
        claimed = queue.claim_next(worker_id="worker", lease_seconds=60)
        self.records.soft_delete(record.id)
        self.assertEqual(
            self.records.last_cleanup_result.status, FileCleanupStatus.PRESERVED_ACTIVE_PLATE_SOLVE,
        )

        upload = UploadJob(
            job_id="c1000000-0000-0000-0000-000000000009",
            source_type="UPLOAD",
            status="PROCESSING",
            incoming_path=self.storage.to_relative_path(incoming),
            service_name="AstroJournal",
        )
        self.session.add(upload)
        self.session.commit()
        return common_file, paths, incoming, upload, queue, claimed

    def test_duplicate_upload_is_protected_until_new_observation_commits(self) -> None:
        common_file, paths, incoming, upload, queue, claimed = self._pending_duplicate_upload()
        with self.sessions(autoflush=False) as db, patch.object(
            background_worker, "StorageService", return_value=self.storage,
        ):
            background_worker.process_upload_job(db, db.get(UploadJob, upload.id), claim=UploadClaim.from_job(upload))
        self.session.refresh(upload)
        self.assertEqual(upload.status, "COMPLETED")
        self.assertIn("DUPLICATE_FOUND", upload.processing_log)
        self.assertFalse(incoming.exists())

        queue.complete(job_id=claimed.id, worker_id="worker", provider={"ra": 9})
        with self.sessions() as db:
            result = AstroJournalFileCleanupService(db, storage_service=self.storage).retry_file_cleanup(
                file_id=common_file.id,
            )
            self.assertEqual(result.status, FileCleanupStatus.PRESERVED_PENDING_ASTRO_UPLOAD)
        self.assertTrue(paths["original"].is_file())

        payload = ObservationRecordCreate(
            file_id=common_file.id, captured_at=datetime.now(timezone.utc), upload_job_id=upload.job_id,
        )
        with self.sessions() as db:
            records = ObservationRecordService(
                db, cleanup_service=AstroJournalFileCleanupService(db, storage_service=self.storage),
            )
            with patch.object(records, "_append_change", side_effect=RuntimeError("create failed")):
                with self.assertRaisesRegex(RuntimeError, "create failed"):
                    records.create(payload)
            db.rollback()
            self.assertTrue(UploadJobRepository(db).has_pending_astro_observation(common_file.file_id))
            replacement = records.create(payload)
            self.assertIsNone(replacement.deleted_at)
            self.assertEqual(replacement.plate_solve_status, "WAITING")
            self.assertTrue(paths["original"].is_file())
            self.assertFalse(UploadJobRepository(db).has_pending_astro_observation(common_file.file_id))
            records.soft_delete(replacement.id)
            self.assertEqual(records.last_cleanup_result.status, FileCleanupStatus.CLEANED)

    def _two_completed_duplicate_uploads(self):
        common_file, paths, _, upload_a, queue, claimed = self._pending_duplicate_upload()
        incoming_b = self.storage.incoming_root / "second.jpg"
        incoming_b.write_bytes(paths["original"].read_bytes())
        upload_b = UploadJob(
            job_id=str(uuid4()), source_type="UPLOAD", status="PROCESSING",
            incoming_path=self.storage.to_relative_path(incoming_b), service_name="AstroJournal",
        )
        self.session.add(upload_b)
        self.session.commit()
        for upload in (upload_a, upload_b):
            with self.sessions(autoflush=False) as db, patch.object(
                background_worker, "StorageService", return_value=self.storage,
            ):
                background_worker.process_upload_job(db, db.get(UploadJob, upload.id), claim=UploadClaim.from_job(upload))
        queue.complete(job_id=claimed.id, worker_id="worker", provider={})
        return common_file, paths["original"], (upload_a, upload_b)

    def _upload_protections(self, uploads):
        with self.sessions() as db:
            return [
                "ASTRO_REUSE_AWAITING_OBSERVATION" in db.get(UploadJob, upload.id).processing_log
                for upload in uploads
            ]

    def _new_astro_upload(self, filename, *, status="PROCESSING", content=None):
        incoming = self.storage.incoming_root / filename
        incoming.parent.mkdir(parents=True, exist_ok=True)
        if content is None:
            Image.new("RGB", (20, 10)).save(incoming, format="JPEG")
        else:
            incoming.write_bytes(content)
        upload = UploadJob(
            job_id=str(uuid4()), source_type="UPLOAD", status=status,
            incoming_path=self.storage.to_relative_path(incoming), service_name="AstroJournal",
        )
        self.session.add(upload)
        self.session.commit()
        return upload, incoming

    def _process_astro_upload(self, upload):
        with self.sessions(autoflush=False) as db, patch.object(
            background_worker, "StorageService", return_value=self.storage,
        ):
            background_worker.process_upload_job(db, db.get(UploadJob, upload.id), claim=UploadClaim.from_job(upload))
        self.session.refresh(upload)
        self.assertEqual(upload.status, "COMPLETED")

    def _reclaim_astro_upload(self, upload_id):
        with self.sessions() as db:
            db.get(UploadJob, upload_id).started_at = datetime.now(timezone.utc) - timedelta(minutes=10)
            db.commit()
            repo = UploadJobRepository(db)
            self.assertEqual(repo.recover_stale_processing_jobs(stale_seconds=300, worker_id="sweep"), 1)
            claimed = repo.claim_next_waiting_job("replacement")
            self.assertEqual(claimed.id, upload_id)
            return UploadClaim.from_job(claimed)

    def _first_and_reused_uploads(self):
        a, incoming = self._new_astro_upload("first.jpg")
        b, _ = self._new_astro_upload("second.jpg", content=incoming.read_bytes())
        self._process_astro_upload(a)
        self._process_astro_upload(b)
        self.assertIn("COMMON_FILE_CREATED", a.processing_log)
        self.assertIn("DUPLICATE_FOUND", b.processing_log)
        self.assertEqual(a.file_id, b.file_id)
        common_file = self.session.query(CommonFile).filter_by(file_id=a.file_id).one()
        return common_file, self.storage.resolve_storage_path(common_file.original_path), (a, b)

    def _assert_first_and_reused_upload_delete_order(self, first_index):
        common_file, original, uploads = self._first_and_reused_uploads()
        self.assertEqual(self._upload_protections(uploads), [True, True])
        for index in (first_index, 1 - first_index):
            record = self.records.create(ObservationRecordCreate(
                file_id=common_file.id, captured_at=datetime.now(timezone.utc),
                upload_job_id=uploads[index].job_id,
            ))
            self.assertIsNone(record.deleted_at)
            self.assertTrue(original.is_file())
            self.records.soft_delete(record.id)
            if index == first_index:
                self.assertEqual(self._upload_protections(uploads), [first_index == 1, first_index == 0])
                self.assertEqual(
                    self.records.last_cleanup_result.status, FileCleanupStatus.PRESERVED_PENDING_ASTRO_UPLOAD,
                )
                self.assertTrue(original.is_file())
            else:
                self.assertEqual(self._upload_protections(uploads), [False, False])
                self.assertEqual(self.records.last_cleanup_result.status, FileCleanupStatus.CLEANED)
                self.assertFalse(original.exists())

    def test_first_upload_observation_deleted_before_reuse_observation(self):
        self._assert_first_and_reused_upload_delete_order(0)

    def test_reuse_observation_deleted_before_first_upload_observation(self):
        self._assert_first_and_reused_upload_delete_order(1)

    def test_first_upload_is_protected_from_its_first_storage_commit(self):
        upload, _ = self._new_astro_upload("first.jpg")
        published = []

        def check_before_commit(db):
            if published or db.in_nested_transaction():
                return
            db.flush()
            common_file = db.query(CommonFile).one()
            self.assertIsNotNone(db.query(CommonFileService).filter_by(
                file_id=common_file.id, service_name="AstroJournal",
            ).first())
            stored = db.get(UploadJob, upload.id)
            self.assertEqual(stored.status, "PROCESSING")
            self.assertIsNone(stored.file_id)
            self.assertTrue(UploadJobRepository(db).has_pending_astro_observation(common_file.file_id))
            self.assertTrue(self.storage.resolve_storage_path(common_file.original_path).is_file())
            published.append(common_file.id)

        with self.sessions(autoflush=False) as db, patch.object(
            background_worker, "StorageService", return_value=self.storage,
        ):
            event.listen(db, "before_commit", check_before_commit)
            background_worker.process_upload_job(db, db.get(UploadJob, upload.id), claim=UploadClaim.from_job(upload))
        self.session.refresh(upload)
        self.assertEqual(upload.status, "COMPLETED")
        self.assertEqual(len(published), 1)
        self.assertEqual(self._upload_protections((upload,)), [True])
        self.assertNotIn("ASTRO_STORAGE_AWAITING_OBSERVATION", upload.processing_log)

    def test_first_storage_commit_failure_rolls_back_file_row_and_hold(self):
        upload, incoming = self._new_astro_upload("first.jpg")
        original_bytes = incoming.read_bytes()
        previous_claim = UploadClaim.from_job(upload)
        context = PluginContext(
            db=self.session, storage_service=self.storage, incoming_path=incoming, job=upload,
            upload_claim=previous_claim,
            original_name=incoming.name, extension=".jpg", mime_type="image/jpeg",
            service_name="AstroJournal",
        )
        HashPlugin().run(context)
        self.assertIsNone(context.common_file)

        def fail_after_flush(db):
            if db.in_nested_transaction():
                return
            db.flush()
            self.assertTrue(UploadJobRepository(db).has_pending_astro_observation(context.file_id))
            raise RuntimeError("first storage commit failed")

        event.listen(self.session, "before_commit", fail_after_flush)
        try:
            with self.assertRaisesRegex(RuntimeError, "first storage commit failed"):
                StoragePlugin().run(context)
        finally:
            event.remove(self.session, "before_commit", fail_after_flush)
        with self.sessions() as db:
            self.assertIsNone(db.query(CommonFile).filter_by(file_id=context.file_id).first())
            self.assertEqual(db.query(CommonFileService).count(), 0)
            self.assertFalse(UploadJobRepository(db).has_pending_astro_observation(context.file_id))
            self.assertEqual(db.get(UploadJob, upload.id).status, "PROCESSING")
        self.assertEqual(incoming.read_bytes(), original_bytes)
        self.assertEqual(context.original_path.read_bytes(), original_bytes)

        replacement = self._reclaim_astro_upload(upload.id)
        self.assertNotEqual(replacement.generation, previous_claim.generation)
        self.session.refresh(upload)
        with patch("app.common.services.storage_service.shutil.copyfileobj", side_effect=AssertionError(
            "a verified final original must not be copied again",
        )):
            self._process_astro_upload(upload)
        self.assertFalse(incoming.exists())
        self.assertEqual(context.original_path.read_bytes(), original_bytes)
        with self.sessions() as db:
            self.assertEqual(db.query(CommonFile).filter_by(file_id=context.file_id).count(), 1)
            self.assertEqual(db.query(CommonFileService).filter_by(service_name="AstroJournal").count(), 1)

    def test_failed_staged_copy_does_not_publish_partial_original(self):
        upload, incoming = self._new_astro_upload("partial.jpg")
        original_bytes = incoming.read_bytes()
        sha = hashlib.sha256(original_bytes).hexdigest()
        directory = self.storage.original_root / "AstroJournal"
        final = directory / f"{sha}.jpg"
        temp = final.with_name(f".{final.name}.astro-upload.tmp")
        directory.mkdir(parents=True)
        temp.write_bytes(b"left by an interrupted worker")

        def fail_copy(src, dst, **_):
            self.assertEqual(Path(dst.name), temp)
            dst.write(src.read(8))
            self.assertFalse(final.exists())
            raise OSError("interrupted copy")

        with patch("app.common.services.storage_service.shutil.copyfileobj", side_effect=fail_copy):
            with self.assertRaisesRegex(OSError, "interrupted copy"):
                self.storage.move_to_storage(
                    upload.incoming_path, sha, ".jpg", relative_dir="AstroJournal", preserve_incoming=True,
                )
        self.assertFalse(final.exists())
        self.assertFalse(temp.exists())
        self.assertEqual(incoming.read_bytes(), original_bytes)

        def copy_wrong_bytes(src, dst, **_):
            dst.write(b"x" * len(src.read()))

        with patch("app.common.services.storage_service.shutil.copyfileobj", side_effect=copy_wrong_bytes):
            with self.assertRaisesRegex(OSError, "Staged original does not match"):
                self.storage.move_to_storage(
                    upload.incoming_path, sha, ".jpg", relative_dir="AstroJournal", preserve_incoming=True,
                )
        self.assertFalse(final.exists())
        self.assertFalse(temp.exists())
        self.assertEqual(incoming.read_bytes(), original_bytes)

    def test_retry_does_not_reuse_existing_original_with_wrong_sha(self):
        upload, incoming = self._new_astro_upload("wrong-original.jpg")
        original_bytes = incoming.read_bytes()
        sha = hashlib.sha256(original_bytes).hexdigest()
        final = self.storage.original_root / "AstroJournal" / f"{sha}.jpg"
        final.parent.mkdir(parents=True)
        wrong_bytes = b"x" * len(original_bytes)  # Same size must not pass verification.
        final.write_bytes(wrong_bytes)

        def check_before_publish():
            self.assertEqual(final.read_bytes(), wrong_bytes)
            self.assertEqual(incoming.read_bytes(), original_bytes)

        result = self.storage.move_to_storage(
            upload.incoming_path, sha, ".jpg", relative_dir="AstroJournal",
            preserve_incoming=True, before_publish=check_before_publish,
        )
        self.assertEqual(result, final)
        self.assertEqual(final.read_bytes(), original_bytes)
        self.assertEqual(incoming.read_bytes(), original_bytes)

    def test_stale_generation_cannot_publish_a_staged_original(self):
        upload, incoming = self._new_astro_upload("stale.jpg")
        old_claim = UploadClaim.from_job(upload)
        original_bytes = incoming.read_bytes()
        staged_files = []

        def copy_then_lose_claim(src, dst, **_):
            dst.write(src.read())
            staged_files.append(Path(dst.name))
            new_claim = self._reclaim_astro_upload(upload.id)
            self.assertNotEqual(new_claim.generation, old_claim.generation)

        with self.sessions(autoflush=False) as db:
            context = PluginContext(
                db=db, storage_service=self.storage, incoming_path=incoming, job=db.get(UploadJob, upload.id),
                upload_claim=old_claim, original_name=incoming.name, extension=".jpg",
                mime_type="image/jpeg", service_name="AstroJournal",
            )
            HashPlugin().run(context)
            with patch("app.common.services.storage_service.shutil.copyfileobj", side_effect=copy_then_lose_claim):
                with self.assertRaises(UploadClaimLost):
                    StoragePlugin().run(context)
            db.rollback()
            self.assertIsNone(context.original_path)
            self.assertEqual(db.query(CommonFile).count(), 0)
            self.assertFalse(UploadJobRepository(db).has_pending_astro_observation(context.file_id))
        self.assertEqual(len(staged_files), 1)
        self.assertEqual(list(staged_files[0].parent.iterdir()), [])
        self.assertEqual(incoming.read_bytes(), original_bytes)
        self.session.refresh(upload)
        self._process_astro_upload(upload)

    def test_restart_after_storage_commit_resumes_metadata_and_vision(self):
        class WorkerInterrupted(BaseException):
            pass

        upload, incoming = self._new_astro_upload("resume.jpg")
        with self.sessions(autoflush=False) as db, patch.object(
            background_worker, "StorageService", return_value=self.storage,
        ), patch.object(MetadataPlugin, "run", side_effect=WorkerInterrupted):
            with self.assertRaises(WorkerInterrupted):
                background_worker.process_upload_job(db, db.get(UploadJob, upload.id), claim=UploadClaim.from_job(upload))

        self.assertTrue(incoming.is_file())
        with self.sessions() as db:
            published = db.query(CommonFile).one()
            published_id = published.id
            self.assertTrue(UploadJobRepository(db).has_pending_astro_observation(published.file_id))
            self.assertEqual(db.query(CommonFileService).filter_by(file_id=published.id).count(), 1)
            self.assertIsNone(db.query(CommonFileMetadata).filter_by(file_id=published.id).first())
            self.assertEqual(db.query(CommonVisionJob).count(), 0)

        self._reclaim_astro_upload(upload.id)
        self.session.refresh(upload)
        with patch.object(StoragePlugin, "run", side_effect=AssertionError("publication must not run again")):
            self._process_astro_upload(upload)
        self.assertIn("ASTRO_STORAGE_RESUMED", upload.processing_log)
        self.assertFalse(incoming.exists())
        with self.sessions() as db:
            self.assertEqual(db.query(CommonFile).one().id, published_id)
            self.assertEqual(db.query(CommonFileService).filter_by(file_id=published_id).count(), 1)
            self.assertIsNotNone(db.query(CommonFileMetadata).filter_by(file_id=published_id).one())
            self.assertEqual(db.query(CommonVisionJob).filter_by(file_id=published_id).count(), 1)

    def test_incoming_cleanup_failure_after_completion_does_not_fail_upload(self):
        upload, incoming = self._new_astro_upload("cleanup.jpg", status="WAITING")
        with patch.object(background_worker, "SessionLocal", side_effect=lambda: self.sessions(autoflush=False)), patch.object(
            background_worker, "StorageService", return_value=self.storage,
        ), patch.object(self.storage, "delete_incoming", side_effect=PermissionError("unlink failed")) as cleanup:
            self.assertTrue(background_worker.process_next_job(worker_id="test-worker"))
        cleanup.assert_called_once_with(upload.incoming_path)
        self.session.refresh(upload)
        self.assertEqual(upload.status, "COMPLETED")
        self.assertIsNone(upload.error_message)
        self.assertTrue(incoming.is_file())
        self.assertEqual(self._upload_protections((upload,)), [True])

    def test_storage_insert_conflict_protects_winning_file(self):
        upload, incoming = self._new_astro_upload("duplicate.jpg")
        context = PluginContext(
            db=self.session, storage_service=self.storage, incoming_path=incoming, job=upload,
            upload_claim=UploadClaim.from_job(upload),
            original_name=incoming.name, extension=".jpg", mime_type="image/jpeg",
            service_name="AstroJournal",
        )
        HashPlugin().run(context)
        self.assertIsNone(context.common_file)
        # Simulate a writer that inserted after the hash lookup.
        winner, paths = self._create_file()
        paths["original"].write_bytes(incoming.read_bytes())
        winner.file_id = context.file_id
        self.session.commit()

        StoragePlugin().run(context)
        self.assertTrue(context.stop_pipeline)
        self.assertEqual(context.common_file.id, winner.id)
        with self.sessions() as db:
            self.assertTrue(UploadJobRepository(db).has_pending_astro_observation(winner.file_id))
        UploadJobRepository(self.session, claim=context.upload_claim).mark_completed(upload, file_id=winner.file_id)
        self.assertEqual(self._upload_protections((upload,)), [True])
        self.assertTrue(paths["original"].is_file())

    def test_first_upload_failure_after_storage_does_not_leave_active_hold(self):
        upload, incoming = self._new_astro_upload("first.jpg", status="WAITING")
        sha = hashlib.sha256(incoming.read_bytes()).hexdigest()

        def fail_after_storage(db, _context):
            self.assertTrue(UploadJobRepository(db).has_pending_astro_observation(sha))
            raise RuntimeError("post-storage failure")

        with patch.object(background_worker, "SessionLocal", side_effect=lambda: self.sessions(autoflush=False)), patch.object(
            background_worker, "StorageService", return_value=self.storage,
        ), patch.object(background_worker, "_enqueue_vision_job", side_effect=fail_after_storage):
            self.assertTrue(background_worker.process_next_job(worker_id="test-worker"))

        with self.sessions() as db:
            failed = db.get(UploadJob, upload.id)
            self.assertEqual(failed.status, "FAILED")
            self.assertEqual(failed.error_message, "post-storage failure")
            self.assertIsNone(failed.file_id)
            self.assertFalse(UploadJobRepository(db).has_pending_astro_observation(sha))
        self.assertEqual(self._upload_protections((upload,)), [False])

    def test_one_observation_cannot_consume_second_upload_hold_on_same_sha(self) -> None:
        common_file, original, uploads = self._two_completed_duplicate_uploads()
        a, b = uploads
        record_key = uuid4()
        self.assertEqual(self._upload_protections(uploads), [True, True])
        observed_a = self.records.create(ObservationRecordCreate(
            file_id=common_file.id, captured_at=datetime.now(timezone.utc),
            client_record_id=record_key, upload_job_id=a.job_id,
        ))
        self.assertEqual(self._upload_protections(uploads), [False, True])
        replay = self.records.create(ObservationRecordCreate(
            file_id=common_file.id, captured_at=datetime.now(timezone.utc),
            client_record_id=record_key, upload_job_id=b.job_id,
        ))
        self.assertEqual(replay.id, observed_a.id)
        self.assertEqual(self._upload_protections(uploads), [False, True])
        self.records.soft_delete(observed_a.id)
        self.assertEqual(
            self.records.last_cleanup_result.status, FileCleanupStatus.PRESERVED_PENDING_ASTRO_UPLOAD,
        )
        self.assertTrue(original.is_file())
        observed_b = self.records.create(ObservationRecordCreate(
            file_id=common_file.id, captured_at=datetime.now(timezone.utc), upload_job_id=b.job_id,
        ))
        self.assertIsNone(observed_b.deleted_at)
        self.assertTrue(original.is_file())
        self.assertEqual(self._upload_protections(uploads), [False, False])

    def test_observation_rollback_keeps_both_upload_holds(self) -> None:
        common_file, _, uploads = self._first_and_reused_uploads()

        def fail_after_flush(*_, **__):
            self.session.flush()
            raise RuntimeError("observation transaction failed")

        with patch.object(self.records, "_append_change", side_effect=fail_after_flush):
            with self.assertRaisesRegex(RuntimeError, "observation transaction failed"):
                self.records.create(ObservationRecordCreate(
                    file_id=common_file.id, captured_at=datetime.now(timezone.utc),
                    upload_job_id=uploads[0].job_id,
                ))
        self.assertEqual(self._upload_protections(uploads), [True, True])
        self.assertEqual(
            self.session.query(ObservationRecord).filter_by(
                file_id=common_file.id, deleted_at=None,
            ).count(),
            0,
        )

    def test_legacy_create_without_upload_id_does_not_consume_any_hold(self) -> None:
        common_file, original, uploads = self._two_completed_duplicate_uploads()
        with self.assertRaises(HTTPException) as error:
            self.records.create(ObservationRecordCreate(
                file_id=common_file.id, captured_at=datetime.now(timezone.utc), upload_job_id=uuid4(),
            ))
        self.assertEqual(error.exception.status_code, 422)
        observed = self._create_record(common_file)
        self.assertIsNone(observed.deleted_at)
        self.records.soft_delete(observed.id)
        self.assertEqual(self._upload_protections(uploads), [True, True])
        self.assertTrue(original.is_file())

    def test_failed_duplicate_upload_does_not_leave_a_hold_or_discard_incoming(self) -> None:
        common_file, paths, incoming, upload, queue, claimed = self._pending_duplicate_upload()
        with self.sessions(autoflush=False) as db, patch.object(
            background_worker, "StorageService", return_value=self.storage,
        ):
            local_job = db.get(UploadJob, upload.id)
            claim = UploadClaim.from_job(local_job)
            with patch.object(
                UploadJobRepository, "_commit_keep_state",
                side_effect=RuntimeError("upload commit failed"),
            ):
                with self.assertRaisesRegex(RuntimeError, "upload commit failed"):
                    background_worker.process_upload_job(db, local_job, claim=claim)
            db.rollback()
            UploadJobRepository(db, claim=claim).mark_failed(local_job, error_message="upload commit failed")
            self.assertFalse(UploadJobRepository(db).has_pending_astro_observation(common_file.file_id))
        self.assertTrue(incoming.is_file())
        queue.complete(job_id=claimed.id, worker_id="worker", provider={})
        self.assertEqual(
            self.cleanup.retry_file_cleanup(file_id=common_file.id).status,
            FileCleanupStatus.CLEANED,
        )
        self.assertFalse(paths["original"].exists())

    def test_duplicate_with_missing_original_keeps_incoming_and_does_not_complete(self) -> None:
        common_file, paths, incoming, upload, _, _ = self._pending_duplicate_upload()
        paths["original"].unlink()
        with self.sessions() as db, patch.object(
            background_worker, "StorageService", return_value=self.storage,
        ):
            with self.assertRaisesRegex(FileNotFoundError, "reuse source is missing"):
                background_worker.process_upload_job(db, db.get(UploadJob, upload.id), claim=UploadClaim.from_job(upload))
            db.rollback()
            self.assertFalse(UploadJobRepository(db).has_pending_astro_observation(common_file.file_id))
        self.session.refresh(upload)
        self.assertNotEqual(upload.status, "COMPLETED")
        self.assertTrue(incoming.is_file())

    def test_duplicate_with_corrupt_registered_original_keeps_both_files(self) -> None:
        common_file, paths, incoming, upload, _, _ = self._pending_duplicate_upload()
        source_bytes = incoming.read_bytes()
        corrupt = b"x" * len(source_bytes)
        paths["original"].write_bytes(corrupt)
        with self.sessions(autoflush=False) as db, patch.object(
            background_worker, "StorageService", return_value=self.storage,
        ):
            with self.assertRaisesRegex(OSError, "reuse source is corrupt"):
                background_worker.process_upload_job(db, db.get(UploadJob, upload.id), claim=UploadClaim.from_job(upload))
            db.rollback()
            self.assertFalse(UploadJobRepository(db).has_pending_astro_observation(common_file.file_id))
        self.assertEqual(paths["original"].read_bytes(), corrupt)
        self.assertEqual(incoming.read_bytes(), source_bytes)

    def test_standalone_job_keeps_ownership_and_media_after_observation_is_deleted(self) -> None:
        common_file, paths = self._create_file()
        queue = PlateSolveQueueService(self.session)
        standalone, _ = queue.enqueue(common_file_id=common_file.id, observation_record_id=None)
        record = self._create_record(common_file)
        self.records.soft_delete(record.id)
        self.assertEqual(
            self.records.last_cleanup_result.status, FileCleanupStatus.PRESERVED_STANDALONE_PLATE_SOLVE,
        )
        self.session.refresh(standalone)
        self.assertIsNone(standalone.observation_record_id)
        self.assertEqual(standalone.status, "WAITING")
        self.assertTrue(all(path.exists() for path in paths.values()))
        self.assertEqual(queue.claim_next(worker_id="standalone", lease_seconds=60).id, standalone.id)

    def test_multiple_astro_records_preserve_until_last_delete(self) -> None:
        common_file, paths = self._create_file()
        first = self._create_record(common_file)
        second = self._create_record(common_file)

        self.records.soft_delete(first.id)
        self.assertEqual(
            self.records.last_cleanup_result.status,
            FileCleanupStatus.PRESERVED_ACTIVE_RECORD,
        )
        self.assertTrue(all(path.exists() for path in paths.values()))
        self.assertFalse(common_file.deleted)
        job = PlateSolveQueueService(self.session).get_for_file(common_file.id)
        self.assertEqual((job.status, job.observation_record_id), ("WAITING", second.id))

        self.records.soft_delete(second.id)
        self.assertEqual(self.records.last_cleanup_result.status, FileCleanupStatus.CLEANED)
        self.assertTrue(all(not path.exists() for path in paths.values()))

    def test_reassigning_completed_job_preserves_result_and_files(self):
        common_file, paths = self._create_file()
        first = self._create_record(common_file)
        second = self._create_record(common_file)
        queue = PlateSolveQueueService(self.session)
        job = queue.claim_next(worker_id="worker", lease_seconds=60)
        job.provider_submission_id = 12
        self.session.commit()
        job = queue.complete(job_id=job.id, worker_id="worker", provider={
            "ra": 9, "wcs": {"CRVAL1": 9}, "provider_job_id": 42,
        })
        self.assertEqual(job.observation_record_id, first.id)
        self.records.soft_delete(first.id)
        self.session.refresh(job)
        self.assertEqual(job.observation_record_id, second.id)
        self.assertEqual((job.status, job.ra, job.wcs), ("COMPLETED", 9, {"CRVAL1": 9}))
        self.assertEqual((job.provider_submission_id, job.provider_job_id), (12, 42))
        self.assertTrue(all(path.is_file() for path in paths.values()))
        self.assertIsNone(self.session.get(AstroFileCleanupRequest, common_file.id))

    def test_db_cleanup_commit_failure_cannot_unlink_assets(self):
        common_file, paths = self._create_file()
        record = self._create_record(common_file)
        queue = PlateSolveQueueService(self.session)
        job = queue.claim_next(worker_id="worker", lease_seconds=60)
        queue.complete(job_id=job.id, worker_id="worker", provider={"wcs": {"CRVAL1": 9}})
        file_id = common_file.id

        def reject_ready_commit(db):
            db.flush()
            request = db.get(AstroFileCleanupRequest, file_id)
            if request is not None and request.ready:
                raise RuntimeError("DB cleanup commit failed")

        event.listen(self.session, "before_commit", reject_ready_commit)
        try:
            with patch.object(self.storage, "delete_common_file_assets") as unlink:
                self.records.soft_delete(record.id)
                unlink.assert_not_called()
        finally:
            event.remove(self.session, "before_commit", reject_ready_commit)
        with self.sessions() as db:
            self.assertFalse(db.get(CommonFile, file_id).deleted)
            self.assertFalse(db.get(AstroFileCleanupRequest, file_id).ready)
            self.assertEqual(db.get(AstroPlateSolveJob, job.id).wcs, {"CRVAL1": 9})
            self.assertIsNotNone(db.get(ObservationRecord, record.id).deleted_at)
            self.assertTrue(db.query(CommonFileService).filter_by(file_id=file_id).count())
        self.assertTrue(all(path.is_file() for path in paths.values()))
        self.assertEqual(self.cleanup.retry_file_cleanup(file_id=file_id).status, FileCleanupStatus.CLEANED)

    def test_restart_drains_committed_request_without_plate_solve_job(self):
        common_file, paths = self._create_file()
        record = self._create_record(common_file)
        self.session.delete(PlateSolveQueueService(self.session).get_for_file(common_file.id))
        self.session.commit()
        with patch.object(self.cleanup, "_unlink_ready_request", side_effect=RuntimeError("process exited")):
            self.records.soft_delete(record.id)
        with self.sessions() as db:
            row = db.get(CommonFile, common_file.id)
            self.assertTrue(row.deleted)
            self.assertIsNone(row.original_path)
            self.assertFalse(db.query(CommonFileService).filter_by(file_id=row.id).count())
            self.assertTrue(db.get(AstroFileCleanupRequest, row.id).ready)
        self.assertTrue(all(path.is_file() for path in paths.values()))
        with patch("app.astrojournal.services.file_cleanup_service.StorageService", return_value=self.storage):
            plate_solve_worker._retry_pending_cleanup(self.sessions, after_file_id=0, shutdown=WorkerShutdown())
        self.assertTrue(all(not path.exists() for path in paths.values()))
        self.assertIsNone(self.cleanup.retry_file_cleanup(file_id=common_file.id))

    def test_same_path_restore_invalidates_old_request_and_delete_replay(self):
        first, incoming = self._new_astro_upload("first.jpg")
        content = incoming.read_bytes()
        self._process_astro_upload(first)
        common_file = self.session.query(CommonFile).filter_by(file_id=first.file_id).one()
        file_id = common_file.id
        original_path = common_file.original_path
        record = self.records.create(ObservationRecordCreate(
            file_id=file_id, captured_at=datetime.now(timezone.utc), upload_job_id=first.job_id,
        ))
        with patch.object(self.cleanup, "_unlink_ready_request", side_effect=RuntimeError("process exited")):
            self.records.soft_delete(record.id)
        token = self.session.get(AstroFileCleanupRequest, file_id).token

        second, _ = self._new_astro_upload("second.jpg", content=content)
        self._process_astro_upload(second)
        self.session.refresh(common_file)
        self.assertFalse(common_file.deleted)
        self.assertEqual(common_file.original_path, original_path)
        with patch.object(self.storage, "delete_common_file_assets") as unlink:
            self.assertIsNone(self.cleanup.process_cleanup_request(file_id=file_id, token=token))
            self.records.soft_delete(record.id)
            unlink.assert_not_called()
        self.assertIsNone(self.session.get(AstroFileCleanupRequest, file_id))
        self.assertEqual(self.storage.resolve_storage_path(original_path).read_bytes(), content)

    def test_memorykeeper_link_preserves_assets_and_removes_only_astro_link(self) -> None:
        common_file, paths = self._create_file()
        record = self._create_record(common_file)
        queue = PlateSolveQueueService(self.session)
        claim = queue.claim_next(worker_id="worker", lease_seconds=60)
        queue.complete(
            job_id=claim.id, worker_id="worker",
            provider={"ra": 9, "wcs": {"CRVAL1": 9}, "provider_job_id": 42},
        )
        self.session.add(
            CommonFileService(file_id=common_file.id, service_name="MemoryKeeper")
        )
        self.session.commit()

        self.records.soft_delete(record.id)

        self.assertEqual(
            self.records.last_cleanup_result.status,
            FileCleanupStatus.PRESERVED_OTHER_SERVICE,
        )
        self.assertTrue(all(path.exists() for path in paths.values()))
        self.session.refresh(common_file)
        self.assertFalse(common_file.deleted)
        links = {
            link.service_name
            for link in self.session.query(CommonFileService).filter_by(file_id=common_file.id)
        }
        self.assertEqual(links, {"MemoryKeeper"})
        self.session.refresh(claim)
        self.assertEqual((claim.status, claim.wcs), ("COMPLETED", {"CRVAL1": 9}))
        # The shared file can reuse the existing completed result.
        new_record = self._create_record(common_file)
        self.assertEqual(new_record.plate_solve_status, "COMPLETED")
        self.assertEqual(queue.get_for_file(common_file.id).id, claim.id)

    def test_missing_and_partial_assets_are_idempotent_success(self) -> None:
        common_file, paths = self._create_file()
        record = self._create_record(common_file)
        paths["original"].unlink()
        paths["thumb"].unlink()

        self.records.soft_delete(record.id)

        result = self.records.last_cleanup_result
        self.assertEqual(result.status, FileCleanupStatus.CLEANED)
        self.assertEqual(result.asset_results["original"], AssetDeleteStatus.ALREADY_ABSENT)
        self.assertEqual(result.asset_results["preview"], AssetDeleteStatus.DELETED)
        self.assertEqual(result.asset_results["thumb"], AssetDeleteStatus.ALREADY_ABSENT)
        self.assertFalse(paths["preview"].exists())
        self.assertTrue(common_file.deleted)

    def test_outside_path_is_rejected_before_any_asset_is_deleted(self) -> None:
        common_file, paths = self._create_file()
        record = self._create_record(common_file)
        outside = Path(self.temp.name) / "outside.jpg"
        outside.write_bytes(b"do-not-delete")
        common_file.original_path = str(outside.resolve())
        self.session.commit()

        self.records.soft_delete(record.id)

        result = self.records.last_cleanup_result
        self.assertEqual(result.status, FileCleanupStatus.ASSET_DELETE_FAILED)
        self.assertEqual(result.asset_results["original"], AssetDeleteStatus.UNSAFE_PATH)
        self.assertEqual(result.asset_results["preview"], AssetDeleteStatus.NOT_ATTEMPTED)
        self.assertTrue(outside.exists())
        self.assertTrue(paths["preview"].exists())
        self.assertTrue(paths["thumb"].exists())
        self.session.refresh(common_file)
        self.assertTrue(common_file.deleted)
        self.assertIsNone(common_file.original_path)
        request = self.session.get(AstroFileCleanupRequest, common_file.id)
        self.assertTrue(request.ready)
        self.assertEqual(request.original_path, str(outside.resolve()))
        # Simulate an explicit repair to the saved path for a subsequent retry.
        request.original_path = self.storage.to_relative_path(paths["original"])
        self.session.commit()
        event_count = self.session.query(CommonChangeEvent).count()
        self.assertEqual(self.cleanup.retry_file_cleanup(file_id=common_file.id).status, FileCleanupStatus.CLEANED)
        self.assertTrue(all(not path.exists() for path in paths.values()))
        self.assertTrue(outside.exists())
        self.assertEqual(self.session.query(CommonChangeEvent).count(), event_count)

    def test_processing_vision_job_is_a_temporary_preservation_reference(self) -> None:
        common_file, paths = self._create_file()
        record = self._create_record(common_file)
        vision_job = CommonVisionJob(
            file_id=common_file.id,
            priority=0,
            status=VisionJobStatus.PROCESSING,
            vision_provider="GOOGLE",
            deleted=False,
        )
        self.session.add(vision_job)
        self.session.commit()

        self.records.soft_delete(record.id)

        self.assertEqual(
            self.records.last_cleanup_result.status,
            FileCleanupStatus.PRESERVED_PROCESSING_VISION,
        )
        self.assertTrue(all(path.exists() for path in paths.values()))
        self.assertFalse(common_file.deleted)

        # The delete intent stays pending while Vision owns the file.
        self.assertEqual(
            self.cleanup.retry_file_cleanup(file_id=common_file.id).status,
            FileCleanupStatus.PRESERVED_PROCESSING_VISION,
        )
        vision_job.status = VisionJobStatus.COMPLETED
        self.session.commit()
        self.assertEqual(
            self.cleanup.retry_file_cleanup(file_id=common_file.id).status,
            FileCleanupStatus.CLEANED,
        )

    def test_gallery_and_changes_keep_existing_delete_projection(self) -> None:
        common_file, _ = self._create_file()
        record = self._create_record(common_file)

        self.records.soft_delete(record.id)

        self.assertEqual(AstroGalleryService(self.session).list_gallery().total, 0)
        changes = ChangesService(self.session).list_changes(service_name="AstroJournal")
        self.assertEqual([item.operation for item in changes.items], ["CREATE", "DELETE"])
        self.assertFalse(changes.items[0].tombstone)
        self.assertTrue(changes.items[1].tombstone)
        self.assertEqual(changes.items[1].resource_id, record.id)

    def test_reupload_restores_common_file_tombstone_instead_of_false_dedup(self) -> None:
        incoming = self.storage.storage_root / "incoming" / "restored.jpg"
        incoming.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (20, 10), color="navy").save(incoming, format="JPEG")
        digest = hashlib.sha256(incoming.read_bytes()).hexdigest()
        original = self.storage.original_root / f"{digest}.jpg"
        original.parent.mkdir(parents=True, exist_ok=True)
        original.write_bytes(incoming.read_bytes())
        common_file = CommonFile(
            file_id=digest,
            original_name="deleted.jpg",
            original_path=self.storage.to_relative_path(original),
            service_name="AstroJournal",
            deleted=False,
        )
        job = UploadJob(
            job_id="c1000000-0000-0000-0000-000000000001",
            source_type="UPLOAD",
            status="PROCESSING",
            incoming_path=self.storage.to_relative_path(incoming),
            service_name="AstroJournal",
        )
        self.session.add_all([common_file, job])
        self.session.commit()
        original_id = common_file.id
        record = self._create_record(common_file)
        queue = PlateSolveQueueService(self.session)
        claimed = queue.claim_next(worker_id="completed-owner", lease_seconds=60)
        queue.complete(
            job_id=claimed.id, worker_id="completed-owner",
            provider={"wcs": {"CRVAL1": 9}, "ra": 9, "provider_job_id": 42},
        )
        self.records.soft_delete(record.id)
        self.session.refresh(claimed)
        self.assertTrue(common_file.deleted)
        self.assertFalse(original.exists())
        self.assertIsNone(claimed.ra)
        self.assertIsNone(claimed.wcs)
        self.assertIsNone(claimed.provider_job_id)

        context = PluginContext(
            db=self.session,
            storage_service=self.storage,
            incoming_path=incoming,
            job=job,
            upload_claim=UploadClaim.from_job(job),
            original_name="restored.jpg",
            extension=".jpg",
            mime_type="image/jpeg",
            service_name="AstroJournal",
            metadata={"observation_date": "2026-08-18", "canonical_target_id": "M42"},
        )

        HashPlugin().run(context)
        self.assertTrue(context.restore_deleted_common_file)
        self.assertFalse(context.stop_pipeline)
        PreviewPlugin().run(context)
        StoragePlugin().run(context)

        self.session.refresh(common_file)
        self.assertEqual(common_file.id, original_id)
        self.assertFalse(common_file.deleted)
        self.assertIsNotNone(common_file.original_path)
        self.assertTrue(self.storage.resolve_storage_path(common_file.original_path).exists())
        self.assertTrue(self.storage.resolve_storage_path(common_file.preview_path).exists())
        self.assertTrue(self.storage.resolve_storage_path(common_file.thumb_path).exists())
        self.assertEqual(
            self.session.query(CommonFileService)
            .filter_by(file_id=common_file.id, service_name="AstroJournal")
            .count(),
            1,
        )
        self.assertIn("DELETED_FILE_REUPLOAD", context.processing_log)
        self.assertIn("COMMON_FILE_RESTORED", context.processing_log)
        self.assertEqual(claimed.status, "FAILED")
        self.assertEqual(self.cleanup.pending_file_cleanup(after_file_id=0, limit=5), [])
        self.assertIsNone(self.cleanup.retry_file_cleanup(file_id=common_file.id))
        self.records.soft_delete(record.id)
        self.assertEqual(
            self.records.last_cleanup_result.status, FileCleanupStatus.NOT_PENDING_PLATE_SOLVE_CLEANUP,
        )
        self.assertTrue(self.storage.resolve_storage_path(common_file.original_path).exists())
        replacement = self._create_record(common_file)
        self.assertEqual(replacement.plate_solve_status, "WAITING")
        self.assertEqual(queue.get_for_file(common_file.id).id, claimed.id)

    def _prepare_legacy_tombstone_restore(self, *, pending=False):
        common_file, _, incoming, upload, queue, claimed = self._pending_duplicate_upload()
        # Recreate the historical state: terminal job, tombstoned file and
        # either no old delete marker or an unresolved retirement.
        queue.complete(job_id=claimed.id, worker_id="worker", provider={})
        self.cleanup.retry_file_cleanup(file_id=common_file.id)
        self.assertTrue(common_file.deleted)
        claimed.status = "COMPLETED"
        claimed.last_error = OBSERVATION_REMOVED if pending else None
        self.session.commit()
        record = self.session.query(ObservationRecord).filter_by(file_id=common_file.id).one()
        context = PluginContext(
            db=self.session, storage_service=self.storage, incoming_path=incoming, job=upload,
            upload_claim=UploadClaim.from_job(upload),
            original_name="reused.jpg", extension=".jpg", mime_type="image/jpeg",
            service_name="AstroJournal",
        )
        HashPlugin().run(context)
        self.assertTrue(context.restore_deleted_common_file)
        return common_file, record, claimed, upload, context

    def test_restored_tombstone_is_protected_before_upload_completion(self) -> None:
        file, _, claimed, upload, context = self._prepare_legacy_tombstone_restore(pending=True)
        StoragePlugin().run(context)
        with self.sessions() as db:
            stored_upload = db.get(UploadJob, upload.id)
            self.assertEqual(stored_upload.status, "PROCESSING")
            self.assertIsNone(stored_upload.file_id)
            self.assertFalse(db.get(CommonFile, file.id).deleted)
            result = AstroJournalFileCleanupService(db, storage_service=self.storage).cleanup_if_unreferenced(file_id=file.id)
            self.assertEqual(result.status, FileCleanupStatus.PRESERVED_PENDING_ASTRO_UPLOAD)
        self.assertTrue(self.storage.resolve_storage_path(file.original_path).is_file())

        UploadJobRepository(self.session, claim=context.upload_claim).mark_completed(upload, file_id=file.file_id)
        self.assertNotIn("ASTRO_RESTORE_AWAITING_OBSERVATION", upload.processing_log)
        self.assertEqual(self._upload_protections((upload,)), [True])
        record = self.records.create(ObservationRecordCreate(
            file_id=file.id, captured_at=datetime.now(timezone.utc), upload_job_id=upload.job_id,
        ))
        self.assertIsNone(record.deleted_at)
        self.assertEqual(self._upload_protections((upload,)), [False])

    def test_delete_replay_cannot_remove_a_restored_legacy_file(self) -> None:
        file, record, _, upload, context = self._prepare_legacy_tombstone_restore()
        StoragePlugin().run(context)
        original_path = self.storage.resolve_storage_path(file.original_path)
        self.records.soft_delete(record.id)
        self.assertEqual(
            self.records.last_cleanup_result.status, FileCleanupStatus.NOT_PENDING_PLATE_SOLVE_CLEANUP,
        )
        self.assertTrue(original_path.is_file())
        UploadJobRepository(self.session, claim=context.upload_claim).mark_failed(
            upload, error_message="post-restore enrichment failed",
        )
        self.records.soft_delete(record.id)
        self.assertEqual(
            self.records.last_cleanup_result.status, FileCleanupStatus.NOT_PENDING_PLATE_SOLVE_CLEANUP,
        )
        self.assertTrue(original_path.is_file())

    def test_restore_commit_failure_rolls_back_file_link_and_hold(self) -> None:
        file, _, _, upload, context = self._prepare_legacy_tombstone_restore()

        def fail_after_flush(db):
            if db.in_nested_transaction():
                return
            db.flush()
            self.assertTrue(UploadJobRepository(db).has_pending_astro_observation(file.file_id))
            raise RuntimeError("restore commit failed")

        event.listen(self.session, "before_commit", fail_after_flush)
        try:
            with self.assertRaisesRegex(RuntimeError, "restore commit failed"):
                StoragePlugin().run(context)
        finally:
            event.remove(self.session, "before_commit", fail_after_flush)
        with self.sessions() as db:
            restored = db.get(CommonFile, file.id)
            self.assertTrue(restored.deleted)
            self.assertIsNone(restored.original_path)
            self.assertFalse(UploadJobRepository(db).has_pending_astro_observation(file.file_id))
            self.assertEqual(db.get(UploadJob, upload.id).status, "PROCESSING")
            self.assertIsNone(db.query(CommonFileService).filter_by(
                file_id=file.id, service_name="AstroJournal",
            ).first())


if __name__ == "__main__":
    unittest.main()
