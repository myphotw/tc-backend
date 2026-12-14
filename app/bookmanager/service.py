from __future__ import annotations

from datetime import datetime, timezone

from fastapi import HTTPException, status
from sqlalchemy import case, select
from sqlalchemy.orm import Session, selectinload

from app.bookmanager.models import Book, Profile, Series
from app.bookmanager.schemas import (
    BookCreate, BookResponse, BookUpdate, Ownership, ProfileResponse, SeriesResponse,
)


class BookManagerService:
    def __init__(self, db: Session) -> None:
        self.db = db

    def list_profiles(self, *, include_inactive: bool) -> list[ProfileResponse]:
        query = select(Profile).order_by(Profile.id)
        if not include_inactive:
            query = query.where(Profile.deactivated_at.is_(None))
        return [ProfileResponse.model_validate(profile) for profile in self.db.scalars(query)]

    def create_profile(self, name: str) -> ProfileResponse:
        with self.db.begin():
            profile = Profile(name=name)
            self.db.add(profile)
            self.db.flush()
            return ProfileResponse.model_validate(profile)

    def update_profile(self, profile_id: int, name: str) -> ProfileResponse:
        with self.db.begin():
            profile = self.db.get(Profile, profile_id, with_for_update=True)
            if profile is None or not profile.is_active:
                raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Active profile not found")
            profile.name = name
            self.db.flush()
            return ProfileResponse.model_validate(profile)

    def deactivate_profile(self, profile_id: int) -> None:
        with self.db.begin():
            # Lock the active set in a consistent order so two requests cannot
            # both deactivate what each believes is the second-to-last profile.
            active = self.db.scalars(
                select(Profile)
                .where(Profile.deactivated_at.is_(None))
                .order_by(Profile.id)
                .with_for_update()
            ).all()
            profile = next((item for item in active if item.id == profile_id), None)
            if profile is None:
                if self.db.get(Profile, profile_id) is None:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Profile not found")
                return
            if len(active) == 1:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    detail={
                        "code": "BOOKMANAGER_LAST_ACTIVE_PROFILE",
                        "message": "At least one profile must remain active",
                    },
                )
            profile.deactivated_at = datetime.now(timezone.utc)

    def list_series(self) -> list[SeriesResponse]:
        query = select(Series).order_by(Series.name, Series.id)
        return [SeriesResponse.model_validate(series) for series in self.db.scalars(query)]

    def create_series(self, name: str) -> SeriesResponse:
        with self.db.begin():
            series = Series(name=name)
            self.db.add(series)
            self.db.flush()
            return SeriesResponse.model_validate(series)

    def list_books(
        self, ownership: Ownership, *, series_id: int | None = None,
    ) -> list[BookResponse]:
        query = select(Book).options(selectinload(Book.series))
        if ownership == "owned":
            query = query.where(Book.unowned_at.is_(None))
        elif ownership == "unowned":
            query = query.where(Book.unowned_at.is_not(None))

        if series_id is None:
            query = query.order_by(Book.registered_at.desc(), Book.id.desc())
        else:
            self._get_series(series_id)
            part_order = case(
                (Book.series_part == "main", 0),
                (Book.series_part == "side_story", 1),
                else_=2,
            )
            query = query.where(Book.series_id == series_id).order_by(
                part_order, Book.series_volume.asc().nulls_last(), Book.id,
            )
        return [BookResponse.model_validate(book) for book in self.db.scalars(query)]

    def get_book(self, book_id: int) -> BookResponse:
        return BookResponse.model_validate(self._get_book(book_id))

    def create_book(self, payload: BookCreate) -> BookResponse:
        with self.db.begin():
            fields = payload.model_dump()
            series_id = fields.pop("series_id")
            self._validate_series_fields(series_id, fields["series_part"], fields["series_volume"])
            series = self._get_series(series_id) if series_id is not None else None
            book = Book(**fields, series=series)
            self.db.add(book)
            self.db.flush()
            return BookResponse.model_validate(book)

    def update_book(self, book_id: int, payload: BookUpdate) -> BookResponse:
        with self.db.begin():
            book = self._get_book(book_id, lock=True)
            changes = payload.model_dump(exclude_unset=True)
            series_id = changes.get("series_id", book.series_id)
            if "series_id" in changes and series_id is None:
                changes.setdefault("series_part", None)
                changes.setdefault("series_volume", None)
            self._validate_series_fields(
                series_id,
                changes.get("series_part", book.series_part),
                changes.get("series_volume", book.series_volume),
            )
            if "series_id" in changes:
                changes.pop("series_id")
                book.series = self._get_series(series_id) if series_id is not None else None
            for name, value in changes.items():
                setattr(book, name, value)
            self.db.flush()
            return BookResponse.model_validate(book)

    def set_ownership(self, book_id: int, *, is_owned: bool) -> BookResponse:
        with self.db.begin():
            book = self._get_book(book_id, lock=True)
            if book.is_owned != is_owned:
                book.unowned_at = None if is_owned else datetime.now(timezone.utc)
                self.db.flush()
            return BookResponse.model_validate(book)

    def delete_book(self, book_id: int) -> None:
        with self.db.begin():
            self.db.delete(self._get_book(book_id, lock=True))

    def _get_book(self, book_id: int, *, lock: bool = False) -> Book:
        book = self.db.get(Book, book_id, with_for_update=lock)
        if book is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Book not found")
        return book

    def _get_series(self, series_id: int) -> Series:
        series = self.db.get(Series, series_id)
        if series is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Series not found")
        return series

    @staticmethod
    def _validate_series_fields(
        series_id: int | None, part: str | None, volume: int | None,
    ) -> None:
        if series_id is None and (part is not None or volume is not None):
            raise HTTPException(
                422,
                detail={
                    "code": "BOOKMANAGER_SERIES_REQUIRED",
                    "message": "A series is required to set the part or volume",
                },
            )
