from collections.abc import AsyncIterator
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from python_multipart.exceptions import MultipartParseError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.bookmanager.cover_service import BookCoverService, CoverPrecondition
from app.bookmanager.cover_storage import MAX_COVER_BYTES, CoverVariant
from app.bookmanager.schemas import BookCoverResponse, ResourceId
from app.common.database import get_db


router = APIRouter(prefix="/books/{book_id}/cover")
Db = Annotated[Session, Depends(get_db)]
_MAX_MULTIPART_BYTES = MAX_COVER_BYTES + 64 * 1024


class _MultipartTooLarge(MultiPartException):
    pass


async def _bounded_stream(request: Request) -> AsyncIterator[bytes]:
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > _MAX_MULTIPART_BYTES:
            raise _MultipartTooLarge("Cover multipart request is too large")
        yield chunk


def _bad_multipart() -> HTTPException:
    return HTTPException(422, detail={
        "code": "BOOKMANAGER_COVER_FILE_REQUIRED", "message": "Send one multipart file field named file",
    })


@router.put(
    "",
    response_model=BookCoverResponse,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["file"],
                        "properties": {"file": {"type": "string", "format": "binary"}},
                    },
                },
            },
        },
    },
)
async def put_cover(
    book_id: ResourceId, request: Request, db: Db,
    expected_cover_id: Annotated[CoverPrecondition, Query()] = None,
) -> BookCoverResponse:
    # Parse only after the protected router's auth dependency. Bound the
    # multipart stream itself as well as the decoded file's exact byte size.
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "multipart/form-data":
        raise _bad_multipart()
    try:
        form = await MultiPartParser(
            request.headers, _bounded_stream(request), max_files=1, max_fields=0,
        ).parse()
    except _MultipartTooLarge:
        raise HTTPException(413, detail={
            "code": "BOOKMANAGER_COVER_TOO_LARGE", "message": "Cover exceeds the upload size limit",
        }) from None
    except (MultiPartException, MultipartParseError):
        raise _bad_multipart() from None
    except OSError:
        raise HTTPException(503, detail={
            "code": "BOOKMANAGER_COVER_STORAGE_UNAVAILABLE", "message": "Book cover storage is unavailable",
        }) from None
    try:
        file = form.get("file")
        if not isinstance(file, UploadFile):
            raise _bad_multipart()
        return await run_in_threadpool(BookCoverService(db).put_cover, book_id, file.file, expected_cover_id)
    finally:
        await form.close()


def _display(book_id: int, variant: CoverVariant, db: Session, expected_cover_id: UUID | None) -> Response:
    data, mime_type, cover_id = BookCoverService(db).get_display(book_id, variant, expected_cover_id)
    return Response(
        content=data, media_type=mime_type,
        headers={
            "Cache-Control": "private, no-cache",
            "ETag": f'"{cover_id.hex}-{variant}"',
            "X-Book-Cover-Id": str(cover_id),
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/thumbnail", response_class=Response, responses={200: {"content": {"image/jpeg": {}}}})
def get_thumbnail(book_id: ResourceId, db: Db, expected_cover_id: UUID | None = None) -> Response:
    return _display(book_id, "thumbnail", db, expected_cover_id)


@router.get("/large", response_class=Response, responses={200: {"content": {"image/jpeg": {}}}})
def get_large(book_id: ResourceId, db: Db, expected_cover_id: UUID | None = None) -> Response:
    return _display(book_id, "large", db, expected_cover_id)


@router.delete("", status_code=status.HTTP_204_NO_CONTENT)
def delete_cover(book_id: ResourceId, db: Db, expected_cover_id: UUID | None = None) -> Response:
    BookCoverService(db).delete_cover(book_id, expected_cover_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
