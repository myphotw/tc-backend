from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.bookmanager.models import Book, BookRecommendation, Profile
from app.bookmanager.schemas import (
    BookRecommendationResponse, BookRecommendationsResponse, BookResponse,
    FamilyRecommendationsResponse, FamilyRecommendedBookResponse,
    ProfileRecommendedBookResponse, RecommendationProfileItem,
)


def _book_load_options():
    # Load the existing BookResponse relationships in batches for list responses.
    return (
        selectinload(Book.series), selectinload(Book.tag_rows), selectinload(Book.country),
        selectinload(Book.kdc), selectinload(Book.cover),
    )


class BookRecommendationService:
    def __init__(self, db: Session) -> None:
        self.db = db

    def recommend(self, profile_id: int, book_id: int) -> BookRecommendationResponse:
        with self.db.begin():
            book = self._lock_active_parents(profile_id, book_id)
            record = self.db.get(BookRecommendation, (profile_id, book_id))
            # An existing recommendation is an idempotent replay even after removal.
            if record is None:
                if not book.is_owned:
                    raise HTTPException(409, detail={
                        "code": "BOOKMANAGER_BOOK_MUST_BE_OWNED",
                        "message": "Only an owned book can be newly recommended",
                    })
                record = BookRecommendation(profile_id=profile_id, book_id=book_id)
                self.db.add(record)
                self.db.flush()
            return BookRecommendationResponse.model_validate(record)

    def cancel(self, profile_id: int, book_id: int) -> None:
        with self.db.begin():
            self._lock_active_parents(profile_id, book_id)
            record = self.db.get(BookRecommendation, (profile_id, book_id))
            if record is not None:
                self.db.delete(record)

    def list_profile_books(self, profile_id: int) -> list[ProfileRecommendedBookResponse]:
        self._get_profile(profile_id)
        query = (
            select(Book, BookRecommendation.created_at)
            .join(BookRecommendation, BookRecommendation.book_id == Book.id)
            .where(BookRecommendation.profile_id == profile_id)
            .options(*_book_load_options())
            .order_by(BookRecommendation.created_at.desc(), Book.id)
        )
        return [
            ProfileRecommendedBookResponse(book=BookResponse.model_validate(book), created_at=created_at)
            for book, created_at in self.db.execute(query)
        ]

    def list_book_profiles(self, book_id: int, *, include_inactive: bool = False) -> BookRecommendationsResponse:
        self._get_book(book_id)
        query = (
            select(
                Profile.id.label("profile_id"), Profile.name.label("profile_name"),
                Profile.deactivated_at.is_(None).label("profile_is_active"), BookRecommendation.created_at,
            )
            .select_from(BookRecommendation)
            .join(Profile, Profile.id == BookRecommendation.profile_id)
            .where(BookRecommendation.book_id == book_id)
            .order_by(Profile.id)
        )
        if not include_inactive:
            query = query.where(Profile.deactivated_at.is_(None))
        items = [RecommendationProfileItem.model_validate(row) for row in self.db.execute(query).mappings()]
        return BookRecommendationsResponse(book_id=book_id, recommendation_count=len(items), items=items)

    def list_family_books(self, *, page: int, page_size: int) -> FamilyRecommendationsResponse:
        # Only active recommendations on owned books participate in ranking.
        visible = (
            select(
                BookRecommendation.book_id, BookRecommendation.profile_id,
                BookRecommendation.created_at, Profile.name.label("profile_name"),
            )
            .select_from(BookRecommendation)
            .join(Profile, Profile.id == BookRecommendation.profile_id)
            .join(Book, Book.id == BookRecommendation.book_id)
            .where(Profile.deactivated_at.is_(None), Book.unowned_at.is_(None))
            .cte("visible_recommendations")
        )
        count = func.count().label("recommendation_count")
        latest = func.max(visible.c.created_at).label("latest_recommended_at")
        # Page by distinct book before expanding individual recommenders. The
        # window count and profile rows use the same SQL statement/snapshot.
        ranked_page = (
            select(visible.c.book_id, count, latest, func.count().over().label("total_count"))
            .group_by(visible.c.book_id)
            .order_by(count.desc(), latest.desc(), visible.c.book_id)
            .offset((page - 1) * page_size)
            .limit(page_size)
            .cte("recommended_book_page")
        )
        query = (
            select(
                Book, ranked_page.c.recommendation_count, ranked_page.c.latest_recommended_at,
                ranked_page.c.total_count, visible.c.profile_id, visible.c.profile_name, visible.c.created_at,
            )
            .select_from(ranked_page)
            .join(Book, Book.id == ranked_page.c.book_id)
            .join(visible, visible.c.book_id == Book.id)
            .options(*_book_load_options())
            .order_by(
                ranked_page.c.recommendation_count.desc(), ranked_page.c.latest_recommended_at.desc(),
                Book.id, visible.c.profile_id,
            )
        )
        rows = self.db.execute(query).all()
        # An out-of-range page has no row carrying the window count.
        total_count = rows[0].total_count if rows else self.db.scalar(
            select(func.count(visible.c.book_id.distinct())).select_from(visible)
        )
        items: dict[int, FamilyRecommendedBookResponse] = {}
        for book, recommendation_count, latest_at, _, profile_id, profile_name, created_at in rows:
            if book.id not in items:
                items[book.id] = FamilyRecommendedBookResponse(
                    book=BookResponse.model_validate(book), recommendation_count=recommendation_count,
                    latest_recommended_at=latest_at, recommended_by=[],
                )
            items[book.id].recommended_by.append(RecommendationProfileItem(
                profile_id=profile_id, profile_name=profile_name, profile_is_active=True, created_at=created_at,
            ))
        return FamilyRecommendationsResponse(
            page=page, page_size=page_size, total_count=total_count, items=list(items.values()),
        )

    def _lock_active_parents(self, profile_id: int, book_id: int) -> Book:
        # Same book -> profile lock order as reading writes. This serializes
        # duplicate PUTs with each other, removal and permanent book deletion.
        book = self._get_book(book_id, lock=True)
        profile = self._get_profile(profile_id, lock=True)
        if not profile.is_active:
            raise HTTPException(409, detail={
                "code": "BOOKMANAGER_PROFILE_INACTIVE",
                "message": "Recommendations of an inactive profile are read-only",
            })
        return book

    def _get_book(self, book_id: int, *, lock: bool = False) -> Book:
        book = self.db.get(Book, book_id, with_for_update=lock)
        if book is None:
            raise HTTPException(404, detail="Book not found")
        return book

    def _get_profile(self, profile_id: int, *, lock: bool = False) -> Profile:
        profile = self.db.get(Profile, profile_id, with_for_update=lock)
        if profile is None:
            raise HTTPException(404, detail="Profile not found")
        return profile
