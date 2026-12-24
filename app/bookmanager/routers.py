from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from app.bookmanager.catalog_schemas import CatalogSearchQuery, CatalogSearchResponse
from app.bookmanager.catalog_service import BookCatalogService
from app.bookmanager.catalog_settings_router import router as catalog_settings_router
from app.bookmanager.cover_router import router as cover_router
from app.bookmanager.reading_service import BookReadingService
from app.bookmanager.recommendation_service import BookRecommendationService
from app.bookmanager.schemas import (
    BookCreate, BookDeletionEligibility, BookFamilyReadingRecordsResponse, BookIsbnCheckResponse,
    BookOwnershipUpdate, BookRecommendationResponse, BookRecommendationsResponse, BookResponse, BookUpdate,
    FamilyReadingOverviewResponse, FamilyReadingStatisticsResponse, FamilyRecommendationsResponse,
    FamilyTagReadingStatisticsResponse, Ownership, ProfileReadingOverviewResponse,
    ProfileRecommendedBookResponse, ProfileResponse, ProfileWrite,
    ReadingRecordResponse, ReadingRecordUpdate, ReadingStatisticsResponse,
    ResourceId, SeriesCreate, SeriesResponse, TagReadingStatisticsResponse, UtcTimestamp,
)
from app.bookmanager.service import BookManagerService
from app.common.database import get_db


router = APIRouter(prefix="/api/bookmanager", tags=["BookManager"])
router.include_router(catalog_settings_router)
router.include_router(cover_router)
Db = Annotated[Session, Depends(get_db)]
StatsYear = Annotated[int | None, Query(ge=1, le=9998)]


@router.get("/catalog/search", response_model=CatalogSearchResponse)
def search_catalog(query: Annotated[CatalogSearchQuery, Query()]) -> CatalogSearchResponse:
    return BookCatalogService().search(query)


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


@router.get("/books/isbn-check", response_model=BookIsbnCheckResponse)
def check_isbn(
    db: Db, isbn: Annotated[str, Query(max_length=32)], exclude_book_id: ResourceId | None = None,
) -> BookIsbnCheckResponse:
    return BookManagerService(db).check_isbn(isbn, exclude_book_id=exclude_book_id)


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
def remove_book(book_id: ResourceId, db: Db) -> Response:
    BookManagerService(db).remove_book(book_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/books/{book_id}/deletion-eligibility", response_model=BookDeletionEligibility)
def deletion_eligibility(book_id: ResourceId, db: Db) -> BookDeletionEligibility:
    return BookManagerService(db).deletion_eligibility(book_id)


@router.delete("/books/{book_id}/permanent", status_code=status.HTTP_204_NO_CONTENT)
def permanent_delete_book(
    book_id: ResourceId, db: Db, confirm_book_id: ResourceId, expected_unowned_at: UtcTimestamp,
) -> Response:
    BookManagerService(db).delete_book_permanently(
        book_id, confirm_book_id=confirm_book_id, expected_unowned_at=expected_unowned_at,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/books/{book_id}/reading-records", response_model=BookFamilyReadingRecordsResponse)
def list_book_reading_records(
    book_id: ResourceId, db: Db, include_inactive: bool = False,
) -> BookFamilyReadingRecordsResponse:
    return BookReadingService(db).list_book_records(book_id, include_inactive=include_inactive)


@router.get("/profiles/{profile_id}/reading-records", response_model=list[ReadingRecordResponse])
def list_reading_records(profile_id: ResourceId, db: Db) -> list[ReadingRecordResponse]:
    return BookReadingService(db).list_records(profile_id)


@router.get("/profiles/{profile_id}/reading-records/{book_id}", response_model=ReadingRecordResponse)
def get_reading_record(profile_id: ResourceId, book_id: ResourceId, db: Db) -> ReadingRecordResponse:
    return BookReadingService(db).get_record(profile_id, book_id)


@router.patch("/profiles/{profile_id}/reading-records/{book_id}", response_model=ReadingRecordResponse)
def update_reading_record(
    profile_id: ResourceId, book_id: ResourceId, payload: ReadingRecordUpdate, db: Db,
) -> ReadingRecordResponse:
    return BookReadingService(db).update_record(profile_id, book_id, payload)


@router.delete(
    "/profiles/{profile_id}/reading-records/{book_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_reading_record(profile_id: ResourceId, book_id: ResourceId, db: Db) -> Response:
    BookReadingService(db).delete_record(profile_id, book_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.put("/profiles/{profile_id}/recommendations/{book_id}", response_model=BookRecommendationResponse)
def recommend_book(profile_id: ResourceId, book_id: ResourceId, db: Db) -> BookRecommendationResponse:
    return BookRecommendationService(db).recommend(profile_id, book_id)


@router.delete("/profiles/{profile_id}/recommendations/{book_id}", status_code=status.HTTP_204_NO_CONTENT)
def cancel_book_recommendation(profile_id: ResourceId, book_id: ResourceId, db: Db) -> Response:
    BookRecommendationService(db).cancel(profile_id, book_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/profiles/{profile_id}/recommendations", response_model=list[ProfileRecommendedBookResponse])
def list_profile_recommendations(profile_id: ResourceId, db: Db) -> list[ProfileRecommendedBookResponse]:
    return BookRecommendationService(db).list_profile_books(profile_id)


@router.get("/books/{book_id}/recommendations", response_model=BookRecommendationsResponse)
def list_book_recommendations(
    book_id: ResourceId, db: Db, include_inactive: bool = False,
) -> BookRecommendationsResponse:
    return BookRecommendationService(db).list_book_profiles(book_id, include_inactive=include_inactive)


@router.get("/recommendations", response_model=FamilyRecommendationsResponse)
def list_family_recommendations(
    db: Db, page: Annotated[int, Query(ge=1, le=2_147_483_647)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
) -> FamilyRecommendationsResponse:
    return BookRecommendationService(db).list_family_books(page=page, page_size=page_size)


@router.get("/profiles/{profile_id}/statistics", response_model=ReadingStatisticsResponse)
def reading_statistics(
    profile_id: ResourceId, db: Db, year: StatsYear = None,
) -> ReadingStatisticsResponse:
    return BookReadingService(db).statistics(profile_id, year)


@router.get("/profiles/{profile_id}/statistics/tags", response_model=TagReadingStatisticsResponse)
def tag_reading_statistics(
    profile_id: ResourceId, db: Db, year: StatsYear = None,
) -> TagReadingStatisticsResponse:
    return BookReadingService(db).tag_statistics(profile_id, year)


@router.get("/profiles/{profile_id}/statistics/overview", response_model=ProfileReadingOverviewResponse)
def profile_reading_overview(
    profile_id: ResourceId, db: Db, year: StatsYear = None,
) -> ProfileReadingOverviewResponse:
    return BookReadingService(db).profile_overview(profile_id, year)


@router.get("/statistics/family", response_model=FamilyReadingStatisticsResponse)
def family_reading_statistics(db: Db, year: StatsYear = None) -> FamilyReadingStatisticsResponse:
    return BookReadingService(db).family_statistics(year)


@router.get("/statistics/family/tags", response_model=FamilyTagReadingStatisticsResponse)
def family_tag_reading_statistics(db: Db, year: StatsYear = None) -> FamilyTagReadingStatisticsResponse:
    return BookReadingService(db).family_tag_statistics(year)


@router.get("/statistics/family/overview", response_model=FamilyReadingOverviewResponse)
def family_reading_overview(db: Db, year: StatsYear = None) -> FamilyReadingOverviewResponse:
    return BookReadingService(db).family_overview(year)
