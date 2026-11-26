"""최종 storage 이동과 common_files 생성을 담당한다."""

from __future__ import annotations

import mimetypes
import time

from app.astrojournal.services.gallery_visibility_service import AstroGalleryVisibilityService
from app.astrojournal.services.file_cleanup_service import cancel_astro_file_cleanup
from app.astrojournal.services.reset_guard import acquire_astrojournal_reset_lock

from sqlalchemy.exc import IntegrityError

from app.common.models.file import CommonFile
from app.common.models.file_metadata import CommonFileMetadata
from app.common.models.file_service import CommonFileService
from app.common.models.upload_job import UploadSourceType
from app.common.repositories.file_service_repository import FileServiceRepository
from app.common.repositories.upload_job_repository import UploadJobRepository
from app.common.services.storage import StorageRuleEngine
from app.common.services.upload_validation import (
    UploadFailureCode,
    UploadValidationError,
    acquire_upload_sha_transaction_lock,
)
from app.common.utils.perf import elapsed_ms, log_perf
from app.memorykeeper.services.capture_date_service import (
    MemoryKeeperCaptureDateService,
)
from app.memorykeeper.services.place_service import MemoryKeeperPlaceService
from worker.plugins.base import BasePlugin, PluginContext


class StoragePlugin(BasePlugin):
    """최종 storage 이동과 common_files 생성을 담당한다."""

    plugin_name = "StoragePlugin"
    plugin_version = "1.0.0"
    plugin_priority = 30
    worker_scope = "upload"

    def run(self, context: PluginContext) -> None:
        if context.file_id is None:
            raise ValueError("file_id is required before storage")
        if context.job is None:
            raise ValueError("upload job is required")
        if context.incoming_path is None:
            raise ValueError("incoming_path is required")

        total_started = time.perf_counter()
        move_timings: dict[str, float] = {}

        astro_upload = context.service_name == "AstroJournal"
        if astro_upload:
            acquire_astrojournal_reset_lock(context.db, exclusive=False)
        self._acquire_file_storage_lock(context)
        storage_options = {}
        if astro_upload:
            repository = UploadJobRepository(context.db, claim=context.upload_claim)
            job_id = context.job.job_id
            repository.require_current_claim(job_id)

            def fence_publication() -> None:
                # Leave the job row available to the heartbeat during the copy.
                if context.on_upload_progress is not None:
                    context.on_upload_progress()
                repository.require_current_claim(job_id, lock=True)

            storage_options = dict(preserve_incoming=True, before_publish=fence_publication)

        started = time.perf_counter()
        relative_dir = StorageRuleEngine().build_path(context)
        rule_build_ms = elapsed_ms(started)
        destination_root = None
        if context.job.source_type == UploadSourceType.UPLOAD_MOBILE:
            destination_root = context.storage_service.original_root_for_upload(
                source_type=context.job.source_type,
                service_name=context.service_name,
            )

        context.original_path = context.storage_service.move_to_storage(
            incoming_path=context.job.incoming_path,
            file_id=context.file_id,
            extension=context.extension or context.incoming_path.suffix.lower(),
            relative_dir=relative_dir,
            destination_root=destination_root,
            timings=move_timings,
            **storage_options,
        )
        context.storage_path = context.original_path
        context.log("MOVE_STORAGE_COMPLETE")

        if context.restore_deleted_common_file:
            common_file = context.common_file
            if common_file is None:
                raise ValueError("deleted CommonFile is required for restore")
            common_file.original_name = context.original_name or context.incoming_path.name
            common_file.extension = context.extension
            common_file.mime_type = context.mime_type
            common_file.file_size = context.file_size
            common_file.width = context.width
            common_file.height = context.height
            common_file.original_path = context.storage_service.to_relative_path(
                context.original_path
            )
            common_file.preview_path = (
                context.storage_service.to_relative_path(context.preview_path)
                if context.preview_path is not None
                else None
            )
            common_file.thumb_path = (
                context.storage_service.to_relative_path(context.thumb_path)
                if context.thumb_path is not None
                else None
            )
            common_file.service_name = context.service_name or "MemoryKeeper"
            common_file.deleted = False
            try:
                # File recovery, link recovery and visibility notification must
                # commit together in _ensure_service_link_and_projection below.
                context.db.flush()
            except Exception:
                context.db.rollback()
                raise
            link_created = self._ensure_service_link_and_projection(
                context,
                common_file,
                load_existing_metadata=True,
                allow_existing_mobile_link=True,
            )
            context.common_file = common_file
            context.log("COMMON_FILE_RESTORED")
            context.log("LINK_CREATED" if link_created else "LINK_EXISTS")
            log_perf(
                "storage_plugin",
                rule_build_ms=rule_build_ms,
                path_resolve_ms=move_timings.get("path_resolve_ms"),
                mkdir_ms=move_timings.get("mkdir_ms"),
                file_move_ms=move_timings.get("file_move_ms"),
                common_file_insert_ms=0,
                commit_ms=0,
                restored=True,
                elapsed_ms=elapsed_ms(total_started),
                job_id=getattr(context.job, "job_id", None),
            )
            return

        common_file = CommonFile(
            file_id=context.file_id,
            original_name=context.original_name or context.incoming_path.name,
            extension=context.extension,
            mime_type=context.mime_type,
            file_size=context.file_size,
            width=context.width,
            height=context.height,
            original_path=context.storage_service.to_relative_path(context.original_path),
            preview_path=(
                context.storage_service.to_relative_path(context.preview_path)
                if context.preview_path is not None
                else None
            ),
            thumb_path=(
                context.storage_service.to_relative_path(context.thumb_path)
                if context.thumb_path is not None
                else None
            ),
            service_name=context.service_name or "MemoryKeeper",
        )

        started = time.perf_counter()
        context.db.add(common_file)
        insert_ms = 0.0
        commit_ms = 0.0
        inserted = False
        try:
            previous = context.db.expire_on_commit
            context.db.expire_on_commit = False
            try:
                context.db.flush()
                inserted = True
                insert_ms = elapsed_ms(started)
                started_commit = time.perf_counter()
                if astro_upload:
                    # Publish the file, its AstroJournal link and this Job's hold together.
                    link_created = self._ensure_service_link_and_projection(
                        context, common_file, load_existing_metadata=False, stage_astro_hold=True,
                    )
                else:
                    context.db.commit()
                commit_ms = elapsed_ms(started_commit)
            finally:
                context.db.expire_on_commit = previous
        except IntegrityError:
            context.db.rollback()
            if astro_upload and inserted:
                raise
            existing_query = context.db.query(CommonFile).filter(CommonFile.file_id == context.file_id)
            if astro_upload:
                # Rollback released the original locks. Protect the winner in
                # the same order as HashPlugin before publishing its service link.
                acquire_astrojournal_reset_lock(context.db, exclusive=False)
                self._acquire_file_storage_lock(context)
                existing_query = existing_query.populate_existing().with_for_update()
            existing = existing_query.first()
            if existing is None:
                raise
            existing_original = (
                context.storage_service.resolve_storage_path(existing.original_path)
                if existing.original_path
                else None
            )
            if astro_upload:
                if existing.deleted or existing_original is None or not existing_original.is_file():
                    file_row_id = existing.id
                    context.db.rollback()
                    raise FileNotFoundError(f"AstroJournal reuse source is missing: common_file_id={file_row_id}")
                if not context.storage_service.original_matches_upload(
                    existing_original, file_id=context.file_id, file_size=context.incoming_path.stat().st_size,
                ):
                    context.db.rollback()
                    raise IOError("AstroJournal reuse source does not match the incoming upload")
                fence_publication()
            if (
                not astro_upload and existing_original is not None
                and existing_original.resolve(strict=False)
                != context.original_path.resolve(strict=False)
            ):
                context.storage_service.delete_unreferenced_original(
                    context.original_path
                )
            context.common_file = existing
            if self._is_mobile_memorykeeper(context) and self._has_service_link(
                context,
                file_id=existing.id,
            ):
                self._reject_mobile_duplicate(context)
            link_created = self._ensure_service_link_and_projection(
                context,
                existing,
                load_existing_metadata=True,
                stage_astro_hold=astro_upload,
            )
            context.stop_pipeline = True
            context.log("DUPLICATE_FOUND")
            context.log("LINK_CREATED" if link_created else "LINK_EXISTS")
            if (context.service_name or "MemoryKeeper").casefold() == "memorykeeper":
                if MemoryKeeperPlaceService(context.db).auto_match_file(
                    file_id=existing.id
                ):
                    context.log("MEMORYKEEPER_PLACE_MATCHED")
            log_perf(
                "storage_plugin",
                rule_build_ms=rule_build_ms,
                path_resolve_ms=move_timings.get("path_resolve_ms"),
                mkdir_ms=move_timings.get("mkdir_ms"),
                file_move_ms=move_timings.get("file_move_ms"),
                common_file_insert_ms=0,
                commit_ms=0,
                duplicate=True,
                elapsed_ms=elapsed_ms(total_started),
                job_id=getattr(context.job, "job_id", None),
            )
            return
        except Exception:
            context.db.rollback()
            raise

        context.common_file = common_file
        context.log("COMMON_FILE_CREATED")
        if not astro_upload:
            link_created = self._ensure_service_link_and_projection(
                context,
                common_file,
                load_existing_metadata=False,
            )
        context.log("LINK_CREATED" if link_created else "LINK_EXISTS")
        log_perf(
            "storage_plugin",
            rule_build_ms=rule_build_ms,
            path_resolve_ms=move_timings.get("path_resolve_ms"),
            mkdir_ms=move_timings.get("mkdir_ms"),
            file_move_ms=move_timings.get("file_move_ms"),
            common_file_insert_ms=insert_ms,
            commit_ms=commit_ms,
            elapsed_ms=elapsed_ms(total_started),
            job_id=getattr(context.job, "job_id", None),
        )

    @staticmethod
    def _ensure_service_link_and_projection(
        context: PluginContext,
        common_file: CommonFile,
        *,
        load_existing_metadata: bool,
        allow_existing_mobile_link: bool = False,
        stage_astro_hold: bool = False,
    ) -> bool:
        service_name = context.service_name or "MemoryKeeper"
        try:
            link, link_created = FileServiceRepository(context.db).ensure_link(
                file_id=common_file.id,
                service_name=service_name,
                commit=False,
            )
            if (
                not allow_existing_mobile_link
                and StoragePlugin._is_mobile_memorykeeper(context)
                and not link_created
            ):
                context.db.rollback()
                StoragePlugin._reject_mobile_duplicate(context)
            state = None
            if service_name.casefold() == "memorykeeper":
                metadata = None
                if load_existing_metadata:
                    metadata = (
                        context.db.query(CommonFileMetadata)
                        .filter(CommonFileMetadata.file_id == common_file.id)
                        .first()
                    )
                state = MemoryKeeperCaptureDateService(context.db).synchronize(
                    common_file=common_file,
                    service_link=link,
                    metadata=metadata,
                    state_missing_known=link_created,
                )
            if context.restore_deleted_common_file or (
                service_name == "AstroJournal" and link_created
            ):
                AstroGalleryVisibilityService(context.db).notify_for_files([common_file.id])
            if service_name == "AstroJournal" and (context.restore_deleted_common_file or stage_astro_hold):
                UploadJobRepository(context.db, claim=context.upload_claim).stage_astro_storage_hold(
                    context.job, file_sha=common_file.file_id, restored=context.restore_deleted_common_file,
                )
                if context.restore_deleted_common_file:
                    cancel_astro_file_cleanup(context.db, common_file.id)
            context.db.commit()
        except Exception:
            context.db.rollback()
            raise

        context.file_service_link = link
        context.memorykeeper_state = state
        return link_created

    @staticmethod
    def _is_mobile_memorykeeper(context: PluginContext) -> bool:
        return bool(
            context.job is not None
            and context.job.source_type == UploadSourceType.UPLOAD_MOBILE
            and (context.service_name or "MemoryKeeper") == "MemoryKeeper"
        )

    @staticmethod
    def _acquire_file_storage_lock(context: PluginContext) -> None:
        """Ensure direct StoragePlugin calls hold the shared per-SHA lock.

        Normal pipelines acquire it in HashPlugin before derivative creation.
        The transaction-scoped lock is released by every existing commit or
        rollback path. Portable unit databases intentionally do not emulate
        this PostgreSQL concurrency guarantee.
        """

        if context.file_id is None:
            raise ValueError("file_id is required before storage")
        acquire_upload_sha_transaction_lock(context.db, context.file_id)

    @staticmethod
    def _has_service_link(context: PluginContext, *, file_id: int) -> bool:
        return (
            context.db.query(CommonFileService.id)
            .filter(CommonFileService.file_id == file_id)
            .filter(CommonFileService.service_name == "MemoryKeeper")
            .first()
            is not None
        )

    @staticmethod
    def _reject_mobile_duplicate(context: PluginContext) -> None:
        if context.job is None:
            raise ValueError("upload job is required")
        context.log(UploadFailureCode.DUPLICATE_CONTENT)
        context.storage_service.delete_incoming(context.job.incoming_path)
        raise UploadValidationError(
            UploadFailureCode.DUPLICATE_CONTENT,
            "The file is already registered in MemoryKeeper.",
        )


def guess_mime_type(extension: str | None) -> str | None:
    """확장자 기반 MIME type을 추정한다."""
    if not extension:
        return None
    mime_type, _ = mimetypes.guess_type(f"file{extension}")
    return mime_type
