from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from app.bookmanager.schemas import (
    BookCreate, BookOwnershipUpdate, BookResponse, BookUpdate, Ownership,
    ProfileResponse, ProfileWrite, ResourceId, SeriesCreate, SeriesResponse,
)
from app.bookmanager.service import BookManagerService
from app.common.database import get_db


router = APIRouter(prefix="/api/bookmanager", tags=["BookManager"])
Db = Annotated[Session, Depends(get_db)]


@router.get("/profiles", response_model=list[ProfileResponse])
def list_profiles(db: Db, include_inactive: bool = False) -> list[ProfileResponse]:
    return BookManagerService(db).list_profiles(include_inactive=include_inactive)


@router.post("/profiles", response_model=ProfileResponse, status_code=status.HTTP_201_CREATED)
def create_profile(payload: ProfileWrite, db: Db) -> ProfileResponse:
    return BookManagerService(db).create_profile(payload.name)


@router.patch("/profiles/{profile_id}", response_model=ProfileResponse)
def update_profile(profile_id: ResourceId, payload: ProfileWrite, db: Db) -> ProfileResponse:
    return BookManagerService(db).update_profile(profile_id, payload.name)


@router.delete("/profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT)
def deactivate_profile(profile_id: ResourceId, db: Db) -> Response:
    BookManagerService(db).deactivate_profile(profile_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/series", response_model=list[SeriesResponse])
def list_series(db: Db) -> list[SeriesResponse]:
    return BookManagerService(db).list_series()


@router.post("/series", response_model=SeriesResponse, status_code=status.HTTP_201_CREATED)
def create_series(payload: SeriesCreate, db: Db) -> SeriesResponse:
    return BookManagerService(db).create_series(payload.name)


@router.get("/series/{series_id}/books", response_model=list[BookResponse])
def list_series_books(
    series_id: ResourceId, db: Db, ownership: Ownership = "all",
) -> list[BookResponse]:
    return BookManagerService(db).list_books(ownership, series_id=series_id)


@router.get("/books", response_model=list[BookResponse])
def list_books(db: Db, ownership: Ownership = "owned") -> list[BookResponse]:
    return BookManagerService(db).list_books(ownership)


@router.post("/books", response_model=BookResponse, status_code=status.HTTP_201_CREATED)
def create_book(payload: BookCreate, db: Db) -> BookResponse:
    return BookManagerService(db).create_book(payload)


@router.get("/books/{book_id}", response_model=BookResponse)
def get_book(book_id: ResourceId, db: Db) -> BookResponse:
    return BookManagerService(db).get_book(book_id)


@router.patch("/books/{book_id}", response_model=BookResponse)
def update_book(book_id: ResourceId, payload: BookUpdate, db: Db) -> BookResponse:
    return BookManagerService(db).update_book(book_id, payload)


@router.patch("/books/{book_id}/ownership", response_model=BookResponse)
def set_book_ownership(
    book_id: ResourceId, payload: BookOwnershipUpdate, db: Db,
) -> BookResponse:
    return BookManagerService(db).set_ownership(book_id, is_owned=payload.is_owned)


@router.delete("/books/{book_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_book(book_id: ResourceId, db: Db) -> Response:
    BookManagerService(db).delete_book(book_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
