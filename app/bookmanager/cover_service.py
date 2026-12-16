from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
from typing import BinaryIO, Literal
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.bookmanager.cover_storage import BookCoverStorage, CoverInputError, CoverStorageError, CoverVariant
from app.bookmanager.models import Book, BookCover, BookCoverCleanup
from app.bookmanager.schemas import BookCoverResponse
from app.common.config import settings


logger = logging.getLogger(__name__)
_RESERVATION_GRACE = timedelta(minutes=15)
CoverPrecondition = UUID | Literal["none"] | None


def _missing_cover() -> HTTPException:
    return HTTPException(404, detail={
        "code": "BOOKMANAGER_COVER_NOT_FOUND", "message": "Book cover not found",
    })


def _storage_unavailable() -> HTTPException:
    return HTTPException(503, detail={
        "code": "BOOKMANAGER_COVER_STORAGE_UNAVAILABLE", "message": "Book cover storage is unavailable",
    })


def _check_cover_version(expected: CoverPrecondition, actual: UUID | None) -> None:
    if expected is None or expected == ("none" if actual is None else actual):
        return
    raise HTTPException(409, detail={
        "code": "BOOKMANAGER_COVER_CHANGED",
        "message": "Book cover changed; reload the book before continuing",
        "current_cover_id": str(actual) if actual is not None else None,
    })


class BookCoverService:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.storage = BookCoverStorage(settings.BOOKMANAGER_COVER_ROOT)

    def put_cover(
        self, book_id: int, source: BinaryIO, expected_cover_id: CoverPrecondition = None,
    ) -> BookCoverResponse:
        with self.db.begin():
            self._require_book(book_id)
        try:
            with self.storage.prepare(source) as prepared:
                old_id = None
                try:
                    # Persist a recovery marker before publishing any file. If a
                    # commit outcome is unknown, the marker decides what is safe.
                    with self.db.begin():
                        self.db.add(BookCoverCleanup(
                            cover_id=prepared.cover_id, original_mime_type=prepared.original.mime_type,
                            available_at=datetime.now(timezone.utc) + _RESERVATION_GRACE,
                        ))
                    with self.db.begin():
                        self._require_book(book_id, lock=True)
                        reservation = self.db.get(BookCoverCleanup, prepared.cover_id, with_for_update=True)
                        if reservation is None:
                            raise CoverStorageError("Cover publication reservation disappeared")
                        current = self._find_cover(book_id)
                        # A late retry of an opt-in request must not create another
                        # generation when the exact original is already current.
                        if (
                            expected_cover_id is not None and current is not None
                            and expected_cover_id != current.cover_id
                            and current.original_sha256 == prepared.original_sha256
                        ):
                            cover = current
                        else:
                            _check_cover_version(
                                expected_cover_id, current.cover_id if current is not None else None,
                            )
                            if current is not None:
                                old_id = self._queue_removal(current)
                                self.db.flush()  # Free the unique book_id before its replacement.
                            self.storage.publish(prepared)
                            cover = BookCover(book_id=book_id, **prepared.db_fields())
                            self.db.add(cover)
                        self.db.delete(reservation)
                        self.db.flush()
                        result = BookCoverResponse.model_validate(cover)
                except Exception:
                    self.try_cleanup(prepared.cover_id)
                    raise
                if old_id is not None:
                    self.try_cleanup(old_id)
                return result
        except CoverInputError as exc:
            raise HTTPException(exc.status_code, detail={"code": exc.code, "message": str(exc)}) from None
        except (OSError, CoverStorageError) as exc:
            logger.warning("bookmanager_cover_publish_failed error_type=%s", type(exc).__name__)
            raise _storage_unavailable() from None

    def get_display(
        self, book_id: int, variant: CoverVariant, expected_cover_id: UUID | None = None,
    ) -> tuple[bytes, str, UUID]:
        self._require_book(book_id)
        cover = self._find_cover(book_id)
        if cover is None:
            raise _missing_cover()
        _check_cover_version(expected_cover_id, cover.cover_id)
        try:
            mime_type = getattr(cover, f"{variant}_mime_type")
            if mime_type != "image/jpeg":
                raise CoverStorageError("Invalid display media type")
            data = self.storage.read_display(
                cover.cover_id, cover.original_mime_type, variant,
                getattr(cover, f"{variant}_path"), getattr(cover, f"{variant}_size_bytes"),
            )
        except FileNotFoundError:
            raise _missing_cover() from None
        except (OSError, CoverStorageError) as exc:
            logger.warning("bookmanager_cover_read_failed error_type=%s", type(exc).__name__)
            raise _storage_unavailable() from None
        return data, mime_type, cover.cover_id

    def delete_cover(self, book_id: int, expected_cover_id: UUID | None = None) -> None:
        with self.db.begin():
            self._require_book(book_id, lock=True)
            cover = self._find_cover(book_id)
            if cover is None:
                raise _missing_cover()
            _check_cover_version(expected_cover_id, cover.cover_id)
            cover_id = self._queue_removal(cover)
        self.try_cleanup(cover_id)

    def unlink_in_transaction(self, book_id: int) -> UUID | None:
        """Detach a cover while the caller holds its book row lock."""
        cover = self._find_cover(book_id)
        if cover is None:
            return None
        return self._queue_removal(cover)

    def _queue_removal(self, cover: BookCover) -> UUID:
        self.db.add(BookCoverCleanup(
            cover_id=cover.cover_id, original_mime_type=cover.original_mime_type,
            available_at=datetime.now(timezone.utc),
        ))
        self.db.delete(cover)
        return cover.cover_id

    def try_cleanup(self, cover_id: UUID) -> bool:
        try:
            with self.db.begin():
                job = self.db.get(BookCoverCleanup, cover_id, with_for_update=True)
                if job is None:
                    return True
                if self.db.get(BookCover, cover_id) is not None:
                    raise CoverStorageError("Cleanup refused for a referenced cover")
                self.storage.delete_generation(cover_id, job.original_mime_type)
                self.db.delete(job)
            return True
        except (OSError, CoverStorageError, SQLAlchemyError) as exc:
            # Retain the task for retry. Do not report a committed DB write as failed.
            logger.warning("bookmanager_cover_cleanup_pending cover_id=%s error_type=%s", cover_id, type(exc).__name__)
            return False

    def pending_cleanup_ids(self, *, limit: int) -> list[UUID]:
        return list(self.db.scalars(
            select(BookCoverCleanup.cover_id)
            .where(BookCoverCleanup.available_at <= datetime.now(timezone.utc))
            .order_by(BookCoverCleanup.available_at, BookCoverCleanup.cover_id)
            .limit(limit)
        ))

    def _find_cover(self, book_id: int) -> BookCover | None:
        return self.db.scalar(select(BookCover).where(BookCover.book_id == book_id))

    def _require_book(self, book_id: int, *, lock: bool = False) -> None:
        if self.db.get(Book, book_id, with_for_update=lock) is None:
            raise HTTPException(404, detail="Book not found")
