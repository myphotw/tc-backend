from __future__ import annotations

from app.astrojournal.services.gallery_visibility_service import AstroGalleryVisibilityService
from app.astrojournal.services.reset_guard import acquire_astrojournal_reset_lock

from app.common.models.file import CommonFile
from app.common.models.file_metadata import CommonFileMetadata
from app.common.models.file_service import CommonFileService
from app.common.models.file_tag import CommonFileTag
from app.common.models.upload_job import UploadSourceType
from app.common.repositories.file_service_repository import FileServiceRepository
from app.common.repositories.upload_job_repository import UploadJobRepository
from app.common.repositories.vision_job_repository import (
    VisionJobRepository,
    VisionJobStatus,
)
from app.common.services.media_probe import MediaCategory
from app.common.services.upload_validation import (
    UploadFailureCode,
    UploadValidationError,
    acquire_upload_sha_transaction_lock,
)
from app.memorykeeper.services.capture_date_service import (
    MemoryKeeperCaptureDateService,
)
from app.memorykeeper.services.place_service import MemoryKeeperPlaceService
from worker.plugins.base import BasePlugin, PluginContext


class HashPlugin(BasePlugin):
    """SHA256 계산 및 중복 검사를 담당한다."""

    plugin_name = "HashPlugin"
    plugin_version = "1.0.0"
    plugin_priority = 10
    worker_scope = "upload"

    def run(self, context: PluginContext) -> None:
        if context.incoming_path is None:
            raise ValueError("incoming_path is required")
        if not context.incoming_path.exists():
            raise FileNotFoundError(f"Incoming file not found: {context.incoming_path}")
        if context.job is None:
            raise ValueError("upload job is required")

        context.file_size = context.incoming_path.stat().st_size
        context.file_id = context.storage_service.calculate_sha256(context.incoming_path)
        context.log("SHA256_COMPLETE")

        mobile_memorykeeper = self._is_mobile_memorykeeper(context)
        if (
            mobile_memorykeeper
            and context.job.client_content_sha256 is not None
            and context.job.client_content_sha256 != context.file_id
        ):
            self._reject_mobile_upload(
                context,
                code=UploadFailureCode.CONTENT_SHA256_MISMATCH,
                message="The client SHA-256 does not match the uploaded content.",
            )

        service_name = context.service_name or "MemoryKeeper"
        astro_reuse = service_name == "AstroJournal"
        if astro_reuse:
            acquire_astrojournal_reset_lock(context.db, exclusive=False)
        acquire_upload_sha_transaction_lock(context.db, context.file_id)
        if astro_reuse:
            UploadJobRepository(context.db, claim=context.upload_claim).require_current_claim(context.job.job_id)

        existing = (
            context.db.query(CommonFile)
            .filter(CommonFile.file_id == context.file_id)
            .populate_existing()
            .with_for_update()
            .first()
        )
        context.log("DUPLICATE_CHECK_COMPLETE")

        if existing is not None:
            if existing.deleted:
                # Physical cleanup keeps a CommonFile tombstone because deleted
                # ObservationRecords retain its FK. Re-upload restores that row
                # instead of treating the now-absent asset as a valid duplicate.
                context.common_file = existing
                context.restore_deleted_common_file = True
                context.log("DELETED_FILE_REUPLOAD")
                return
            original = None
            if astro_reuse:
                original = (
                    context.storage_service.resolve_storage_path(existing.original_path)
                    if existing.original_path else None
                )
                if original is None or not original.is_file():
                    raise FileNotFoundError(
                        f"AstroJournal reuse source is missing: common_file_id={existing.id}"
                    )
                if not context.storage_service.original_matches_upload(
                    original, file_id=context.file_id, file_size=context.file_size,
                ):
                    # Do not overwrite a live, referenced asset or discard
                    # the incoming copy when the duplicate cannot be verified.
                    raise IOError(f"AstroJournal reuse source is corrupt: common_file_id={existing.id}")
            if mobile_memorykeeper and self._has_service_link(
                context,
                file_id=existing.id,
                service_name=service_name,
            ):
                self._reject_mobile_upload(
                    context,
                    code=UploadFailureCode.DUPLICATE_CONTENT,
                    message="The file is already registered in MemoryKeeper.",
                )
            try:
                link, link_created = FileServiceRepository(context.db).ensure_link(
                    file_id=existing.id,
                    service_name=service_name,
                    commit=False,
                )
                if mobile_memorykeeper and not link_created:
                    context.db.rollback()
                    self._reject_mobile_upload(
                        context,
                        code=UploadFailureCode.DUPLICATE_CONTENT,
                        message="The file is already registered in MemoryKeeper.",
                    )
                state = None
                if service_name.casefold() == "memorykeeper":
                    metadata = (
                        context.db.query(CommonFileMetadata)
                        .filter(CommonFileMetadata.file_id == existing.id)
                        .first()
                    )
                    state = MemoryKeeperCaptureDateService(context.db).synchronize(
                        common_file=existing,
                        service_link=link,
                        metadata=metadata,
                        state_missing_known=link_created,
                    )
                if service_name == "AstroJournal" and link_created:
                    AstroGalleryVisibilityService(context.db).notify_for_files([existing.id])
                if not astro_reuse:
                    context.db.commit()
            except Exception:
                context.db.rollback()
                raise

            context.common_file = existing
            context.file_service_link = link
            context.memorykeeper_state = state
            if astro_reuse:
                restored = UploadJobRepository.has_staged_astro_storage_hold(
                    context.job, file_sha=context.file_id, restored=True,
                )
                if restored or UploadJobRepository.has_staged_astro_storage_hold(context.job, file_sha=context.file_id):
                    # This same job committed publication before interruption.
                    # Continue enrichment/queueing rather than finishing as a duplicate.
                    context.original_path = context.storage_path = original
                    context.preview_path = (
                        context.storage_service.resolve_storage_path(existing.preview_path)
                        if existing.preview_path else None
                    )
                    context.thumb_path = (
                        context.storage_service.resolve_storage_path(existing.thumb_path)
                        if existing.thumb_path else None
                    )
                    context.width, context.height = existing.width, existing.height
                    context.restore_deleted_common_file = restored
                    context.plugin_enabled.update({"PreviewPlugin": False, "StoragePlugin": False})
                    context.log("ASTRO_STORAGE_RESUMED")
                    context.log("LINK_CREATED" if link_created else "LINK_EXISTS")
                    return
            if not astro_reuse:
                context.storage_service.delete_incoming(context.job.incoming_path)
            # Keep the file lock and incoming bytes until the worker commits
            # the upload completion and its observation hold together.
            context.astro_reused_upload = astro_reuse
            context.stop_pipeline = True
            context.log("DUPLICATE_FOUND")
            context.log(
                "DUPLICATE_FOUND "
                f"existing_service={existing.service_name or 'MemoryKeeper'} "
                f"requested_service={context.service_name}"
            )
            context.log("LINK_CREATED" if link_created else "LINK_EXISTS")
            if service_name.casefold() == "memorykeeper":
                if link_created:
                    self._reuse_or_enqueue_vision(context, existing)
                if MemoryKeeperPlaceService(context.db).auto_match_file(
                    file_id=existing.id
                ):
                    context.log("MEMORYKEEPER_PLACE_MATCHED")

    @staticmethod
    def _is_mobile_memorykeeper(context: PluginContext) -> bool:
        return bool(
            context.job is not None
            and context.job.source_type == UploadSourceType.UPLOAD_MOBILE
            and (context.service_name or "MemoryKeeper") == "MemoryKeeper"
        )

    @staticmethod
    def _has_service_link(
        context: PluginContext,
        *,
        file_id: int,
        service_name: str,
    ) -> bool:
        return (
            context.db.query(CommonFileService.id)
            .filter(CommonFileService.file_id == file_id)
            .filter(CommonFileService.service_name == service_name)
            .first()
            is not None
        )

    @staticmethod
    def _reject_mobile_upload(
        context: PluginContext,
        *,
        code: str,
        message: str,
    ) -> None:
        if context.job is None:
            raise ValueError("upload job is required")
        context.log(code)
        context.storage_service.delete_incoming(context.job.incoming_path)
        raise UploadValidationError(code, message)

    @staticmethod
    def _reuse_or_enqueue_vision(
        context: PluginContext,
        common_file: CommonFile,
    ) -> None:
        if context.media is not None and context.media.category == MediaCategory.VIDEO:
            context.log("VISION_QUEUE_SKIPPED:VIDEO")
            return
        if (
            context.media is not None
            and context.media.category == MediaCategory.HEIC
            and not common_file.preview_path
        ):
            context.log("VISION_QUEUE_SKIPPED:HEIC_DERIVATIVE_UNAVAILABLE")
            return
        repository = VisionJobRepository(context.db)
        blocking_status = repository.get_blocking_status(file_id=common_file.id)
        if blocking_status == VisionJobStatus.COMPLETED:
            context.log("VISION_RAW_REUSED:COMPLETED")
            return
        if blocking_status in {
            VisionJobStatus.WAITING,
            VisionJobStatus.PROCESSING,
        }:
            context.log("VISION_QUEUE_SKIPPED:ALREADY_EXISTS")
            return
        raw_exists = (
            context.db.query(CommonFileTag.id)
            .filter(CommonFileTag.file_id == common_file.id)
            .filter(CommonFileTag.source == "AI")
            .filter(CommonFileTag.deleted.is_(False))
            .first()
            is not None
        )
        if raw_exists:
            context.log("VISION_RAW_REUSED:LABELS")
            return
        repository.create(
            file_id=common_file.id,
            priority=0,
            skip_duplicate_check=True,
        )
        context.log("VISION_QUEUE_CREATED:RESET_REIMPORT")
