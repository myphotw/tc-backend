from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from datetime import date
from fractions import Fraction
from itertools import groupby

from fastapi import HTTPException
from sqlalchemy import and_, extract, false, func, null, select
from sqlalchemy.engine import Row
from sqlalchemy.orm import Session

from app.bookmanager.models import Book, BookReadingRecord, BookTag, Profile
from app.bookmanager.schemas import (
    BookFamilyReadingRecordItem, BookFamilyReadingRecordsResponse,
    FamilyReadingMonthCount, FamilyReadingStatisticsResponse, FamilyTagReadingStatisticsResponse,
    ReadingMonthCount, ReadingRecordResponse, ReadingRecordUpdate,
    ReadingStatisticsResponse, TagReadingCount, TagReadingStatisticsResponse,
)


class BookReadingService:
    def __init__(self, db: Session) -> None:
        self.db = db

    def list_records(self, profile_id: int) -> list[ReadingRecordResponse]:
        self._get_profile(profile_id)
        records = self.db.scalars(
            select(BookReadingRecord)
            .where(BookReadingRecord.profile_id == profile_id)
            .order_by(BookReadingRecord.book_id)
        )
        return [ReadingRecordResponse.model_validate(record) for record in records]

    def get_record(self, profile_id: int, book_id: int) -> ReadingRecordResponse:
        self._get_profile(profile_id)
        self._get_book(book_id)
        record = self.db.get(BookReadingRecord, (profile_id, book_id))
        if record is None:
            return self._unrecorded(profile_id, book_id)
        return ReadingRecordResponse.model_validate(record)

    def list_book_records(
        self, book_id: int, *, include_inactive: bool = False,
    ) -> BookFamilyReadingRecordsResponse:
        self._get_book(book_id)
        query = (
            select(
                Profile.id.label("profile_id"),
                Profile.name.label("profile_name"),
                Profile.deactivated_at.is_(None).label("profile_is_active"),
                func.coalesce(BookReadingRecord.is_read, false()).label("is_read"),
                BookReadingRecord.rating, BookReadingRecord.read_on, BookReadingRecord.review,
            )
            .select_from(Profile)
            .outerjoin(BookReadingRecord, and_(
                BookReadingRecord.profile_id == Profile.id,
                BookReadingRecord.book_id == book_id,
            ))
            .order_by(Profile.id)
        )
        if not include_inactive:
            query = query.where(Profile.deactivated_at.is_(None))
        return BookFamilyReadingRecordsResponse(
            book_id=book_id,
            items=[BookFamilyReadingRecordItem.model_validate(row) for row in self.db.execute(query).mappings()],
        )

    def update_record(
        self, profile_id: int, book_id: int, payload: ReadingRecordUpdate,
    ) -> ReadingRecordResponse:
        with self.db.begin():
            record = self._get_record_for_write(profile_id, book_id)
            exists = record is not None
            if record is None:
                record = BookReadingRecord(profile_id=profile_id, book_id=book_id, is_read=False)
            changes = payload.model_dump(exclude_unset=True)
            if changes.get("review") == "":
                changes["review"] = None
            for name, value in changes.items():
                setattr(record, name, value)
            if record.is_read and record.read_on is None:
                raise HTTPException(422, detail={
                    "code": "BOOKMANAGER_READ_DATE_REQUIRED",
                    "message": "Set read_on when marking a book as read for the first time",
                })
            if not exists and not record.is_read and all(
                item is None for item in (record.read_on, record.rating, record.review)
            ):
                return self._unrecorded(profile_id, book_id)
            if not exists:
                self.db.add(record)
            self.db.flush()
            return ReadingRecordResponse.model_validate(record)

    def delete_record(self, profile_id: int, book_id: int) -> None:
        with self.db.begin():
            record = self._get_record_for_write(profile_id, book_id)
            if record is not None:
                self.db.delete(record)

    def _get_record_for_write(self, profile_id: int, book_id: int) -> BookReadingRecord | None:
        # Use the same parent locks for every write, including when the record
        # is absent. Book deletion locks the book before counting records.
        self._get_book(book_id, lock=True)
        profile = self._get_profile(profile_id, lock=True)
        if not profile.is_active:
            raise HTTPException(409, detail={
                "code": "BOOKMANAGER_PROFILE_INACTIVE",
                "message": "Reading records of an inactive profile are read-only",
            })
        return self.db.get(BookReadingRecord, (profile_id, book_id))

    def statistics(self, profile_id: int, year: int | None) -> ReadingStatisticsResponse:
        self._get_profile(profile_id)
        filters = (BookReadingRecord.profile_id == profile_id, *self._read_filters(year))
        if year is None:
            count = self.db.scalar(select(func.count()).select_from(BookReadingRecord).where(*filters))
            return ReadingStatisticsResponse(
                profile_id=profile_id, year=None, books_read=count, by_month=[],
            )
        month = extract("month", BookReadingRecord.read_on)
        counts = {
            int(read_month): count
            for read_month, count in self.db.execute(
                select(month, func.count())
                .select_from(BookReadingRecord)
                .where(*filters)
                .group_by(month)
            )
        }
        return ReadingStatisticsResponse(
            profile_id=profile_id, year=year, books_read=sum(counts.values()),
            by_month=[
                ReadingMonthCount(month=month_number, books_read=counts.get(month_number, 0))
                for month_number in range(1, 13)
            ],
        )

    def tag_statistics(self, profile_id: int, year: int | None) -> TagReadingStatisticsResponse:
        self._get_profile(profile_id)
        query = (
            select(BookReadingRecord.profile_id, BookTag.book_id, BookTag.tag_key, BookTag.name)
            .select_from(BookTag)
            .join(BookReadingRecord, BookReadingRecord.book_id == BookTag.book_id)
            .where(BookReadingRecord.profile_id == profile_id, *self._read_filters(year))
            .order_by(BookTag.book_id)
        )
        tagged_books, items = self._aggregate_tags(self.db.execute(query))
        return TagReadingStatisticsResponse(
            profile_id=profile_id, year=year, tagged_books=tagged_books, items=items,
        )

    def family_statistics(self, year: int | None) -> FamilyReadingStatisticsResponse:
        reads = self._active_family_reads(year).cte("family_reads")
        counts = select(
            func.count().label("books_read"),
            func.count(reads.c.book_id.distinct()).label("unique_books_read"),
        ).select_from(reads)
        if year is None:
            total = self.db.execute(counts).one()
            return FamilyReadingStatisticsResponse(
                year=None, books_read=total.books_read,
                unique_books_read=total.unique_books_read, by_month=[],
            )

        month = extract("month", reads.c.read_on)
        # Count annual distinct books independently of month boundaries and
        # return both aggregates from the same database snapshot.
        summary = counts.add_columns(null().label("month"))
        monthly = counts.add_columns(month.label("month")).group_by(month)
        rows = self.db.execute(summary.union_all(monthly)).all()
        total = next(row for row in rows if row.month is None)
        by_month = {int(row.month): row for row in rows if row.month is not None}
        return FamilyReadingStatisticsResponse(
            year=year, books_read=total.books_read, unique_books_read=total.unique_books_read,
            by_month=[
                FamilyReadingMonthCount(
                    month=number,
                    books_read=by_month[number].books_read if number in by_month else 0,
                    unique_books_read=by_month[number].unique_books_read if number in by_month else 0,
                )
                for number in range(1, 13)
            ],
        )

    def family_tag_statistics(self, year: int | None) -> FamilyTagReadingStatisticsResponse:
        reads = self._active_family_reads(year).subquery()
        query = (
            select(reads.c.profile_id, BookTag.book_id, BookTag.tag_key, BookTag.name)
            .select_from(BookTag)
            .join(reads, reads.c.book_id == BookTag.book_id)
            .order_by(reads.c.profile_id, BookTag.book_id)
        )
        tagged_books, items = self._aggregate_tags(self.db.execute(query))
        return FamilyTagReadingStatisticsResponse(year=year, tagged_books=tagged_books, items=items)

    def _active_family_reads(self, year: int | None):
        return (
            select(BookReadingRecord.profile_id, BookReadingRecord.book_id, BookReadingRecord.read_on)
            .join(Profile, Profile.id == BookReadingRecord.profile_id)
            .where(Profile.deactivated_at.is_(None), *self._read_filters(year))
        )

    @staticmethod
    def _aggregate_tags(rows: Iterable[Row]) -> tuple[int, list[TagReadingCount]]:
        counts: Counter[str] = Counter()
        weights: dict[str, Fraction] = defaultdict(Fraction)
        names: dict[str, str] = {}
        tagged_books = 0
        for _, group in groupby(rows, key=lambda row: (row.profile_id, row.book_id)):
            tags = list(group)
            tagged_books += 1
            for tag in tags:
                counts[tag.tag_key] += 1
                weights[tag.tag_key] += Fraction(1, len(tags))
                names[tag.tag_key] = min(names.get(tag.tag_key, tag.name), tag.name)

        keys = sorted(weights, key=lambda key: (-weights[key], names[key], key))
        # Allocate the residual tenths in descending remainder order so
        # nonempty charts round to exactly 100.0% (like the local app).
        scaled = {key: weights[key] * 1000 / tagged_books for key in keys}
        tenths = {key: int(scaled[key]) for key in keys}
        remaining = 1000 - sum(tenths.values()) if keys else 0
        for key in sorted(keys, key=lambda key: -(scaled[key] - tenths[key]))[:remaining]:
            tenths[key] += 1
        return tagged_books, [
            TagReadingCount(
                tag=names[key], book_count=counts[key], weighted_books=float(weights[key]),
                percent_tenths=tenths[key],
            )
            for key in keys
        ]

    @staticmethod
    def _read_filters(year: int | None) -> list:
        filters = [BookReadingRecord.is_read.is_(True)]
        if year is not None:
            filters.extend((
                BookReadingRecord.read_on >= date(year, 1, 1),
                BookReadingRecord.read_on < date(year + 1, 1, 1),
            ))
        return filters

    @staticmethod
    def _unrecorded(profile_id: int, book_id: int) -> ReadingRecordResponse:
        return ReadingRecordResponse(
            profile_id=profile_id, book_id=book_id, is_read=False, read_on=None,
            rating=None, review=None, created_at=None, updated_at=None,
        )

    def _get_book(self, book_id: int, *, lock: bool = False) -> None:
        if self.db.get(Book, book_id, with_for_update=lock) is None:
            raise HTTPException(404, detail="Book not found")

    def _get_profile(self, profile_id: int, *, lock: bool = False) -> Profile:
        profile = self.db.get(Profile, profile_id, with_for_update=lock)
        if profile is None:
            raise HTTPException(404, detail="Profile not found")
        return profile
