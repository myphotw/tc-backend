from __future__ import annotations

from datetime import date, timezone
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StrictBool,
    StringConstraints, model_validator,
)

from app.bookmanager.isbn import normalize_isbn


ResourceId = Annotated[int, Field(ge=1, le=2_147_483_647)]
PositiveInt = Annotated[int, Field(strict=True, ge=1, le=2_147_483_647)]
Text100 = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]
Text200 = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]
Text300 = Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]
ProfileName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
SeriesName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
BookTitle = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=300)]
SeriesPart = Literal["main", "side_story"]
Ownership = Literal["owned", "unowned", "all"]
UtcTimestamp = Annotated[AwareDatetime, AfterValidator(lambda value: value.astimezone(timezone.utc))]
IsbnInput = Annotated[str, StringConstraints(max_length=32)]
TagName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Rating = Annotated[int, Field(strict=True, ge=1, le=5)]
ReviewText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=10_000)]


def _normalize_tags(tags: list[str]) -> list[str]:
    by_key: dict[str, str] = {}
    for tag in tags:
        by_key.setdefault(tag.casefold(), tag)
    return list(by_key.values())


BookTags = Annotated[list[TagName], Field(max_length=30), AfterValidator(_normalize_tags)]
OptionalIsbn = Annotated[IsbnInput | None, AfterValidator(normalize_isbn)]


class WriteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


CatalogKind = Literal["categories", "tags", "countries"]
CatalogOrder = Annotated[int, Field(strict=True, ge=0, le=2_147_483_647)]
KdcCode = Annotated[str, StringConstraints(pattern=r"^[0-9]{3}$")]


class CatalogNameCreate(WriteRequest):
    name: TagName
    is_active: StrictBool = True
    sort_order: CatalogOrder = 0


class CatalogNamePatch(WriteRequest):
    name: TagName | None = None
    is_active: StrictBool | None = None
    sort_order: CatalogOrder | None = None

    @model_validator(mode="after")
    def validate_patch(self) -> CatalogNamePatch:
        if not self.model_fields_set or any(getattr(self, field) is None for field in self.model_fields_set):
            raise ValueError("Provide at least one field, without null values")
        return self


class CatalogNameResponse(BaseModel):
    id: ResourceId
    name: str
    is_active: bool
    sort_order: int
    book_count: int


class CatalogDeletionEligibility(BaseModel):
    can_delete: bool
    book_count: int


class KdcActivation(WriteRequest):
    is_active: StrictBool


class KdcResponse(BaseModel):
    code: KdcCode
    name: str
    parent_code: KdcCode | None
    is_active: bool
    effective_is_active: bool


class ProfileWrite(WriteRequest):
    name: ProfileName


class ProfileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: ResourceId
    name: str
    is_active: bool
    deactivated_at: UtcTimestamp | None
    created_at: UtcTimestamp
    updated_at: UtcTimestamp


class SeriesCreate(WriteRequest):
    name: SeriesName


class SeriesResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: ResourceId
    name: str
    created_at: UtcTimestamp


class BookClassificationWrite(WriteRequest):
    primary_category_id: PositiveInt | None = None
    tag_ids: Annotated[list[PositiveInt], Field(max_length=30)] | None = None
    original_country_id: PositiveInt | None = None
    kdc_code: KdcCode | None = None

    @model_validator(mode="after")
    def validate_classification_fields(self) -> BookClassificationWrite:
        fields = self.model_fields_set
        if {"primary_category", "primary_category_id"} <= fields or {"tags", "tag_ids"} <= fields:
            raise ValueError("Use either legacy names or catalog IDs for each classification")
        if "tag_ids" in fields and self.tag_ids is None:
            raise ValueError("tag_ids cannot be null; use [] to remove tags")
        return self


class BookCreate(BookClassificationWrite):
    title: BookTitle
    author: Text300 = ""
    publisher: Text200 = ""
    isbn: OptionalIsbn = None
    tags: BookTags = Field(default_factory=list)
    primary_category: Text100 | None = None
    published_at: date | None = None
    storage_location: Text200 | None = None
    shelf_number: Text100 | None = None
    shelf_compartment: Text100 | None = None
    series_id: PositiveInt | None = None
    series_part: SeriesPart | None = None
    series_volume: PositiveInt | None = None


class BookUpdate(BookClassificationWrite):
    title: BookTitle | None = None
    author: Text300 | None = None
    publisher: Text200 | None = None
    isbn: OptionalIsbn = None
    tags: BookTags | None = None
    primary_category: Text100 | None = None
    published_at: date | None = None
    storage_location: Text200 | None = None
    shelf_number: Text100 | None = None
    shelf_compartment: Text100 | None = None
    series_id: PositiveInt | None = None
    series_part: SeriesPart | None = None
    series_volume: PositiveInt | None = None

    @model_validator(mode="after")
    def validate_patch(self) -> BookUpdate:
        if not self.model_fields_set:
            raise ValueError("at least one mutable field is required")
        for name in ("title", "author", "publisher", "tags"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class BookOwnershipUpdate(WriteRequest):
    is_owned: StrictBool


class BookCoverResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    cover_id: UUID
    original_sha256: str
    original_mime_type: str
    original_size_bytes: int
    original_width: int
    original_height: int
    thumbnail_mime_type: str
    thumbnail_size_bytes: int
    thumbnail_width: int
    thumbnail_height: int
    large_mime_type: str
    large_size_bytes: int
    large_width: int
    large_height: int
    created_at: UtcTimestamp
    updated_at: UtcTimestamp


class BookResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: ResourceId
    title: str
    author: str
    publisher: str
    isbn: str | None
    tags: list[str]
    primary_category: str | None
    primary_category_id: ResourceId | None
    tag_ids: list[ResourceId]
    original_country_id: ResourceId | None
    original_country: str | None
    kdc_code: KdcCode | None
    kdc_name: str | None
    published_at: date | None
    storage_location: str | None
    shelf_number: str | None
    shelf_compartment: str | None
    series_id: ResourceId | None
    series_name: str | None
    series_part: SeriesPart | None
    series_volume: int | None
    is_owned: bool
    unowned_at: UtcTimestamp | None
    registered_at: UtcTimestamp
    updated_at: UtcTimestamp
    cover: BookCoverResponse | None = None


class BookIsbnCheckResponse(BaseModel):
    isbn: str
    exists: bool
    book_id: ResourceId | None
    is_owned: bool | None


class BookDeletionEligibility(BaseModel):
    book_id: ResourceId
    can_delete: bool
    unowned_at: UtcTimestamp | None
    reading_record_count: int
    reason: Literal["BOOKMANAGER_BOOK_MUST_BE_UNOWNED", "BOOKMANAGER_BOOK_HAS_READING_RECORDS"] | None


class ReadingRecordUpdate(WriteRequest):
    is_read: StrictBool | None = None
    read_on: date | None = None
    rating: Rating | None = None
    review: ReviewText | None = None

    @model_validator(mode="after")
    def validate_patch(self) -> ReadingRecordUpdate:
        if not self.model_fields_set:
            raise ValueError("at least one mutable field is required")
        if "is_read" in self.model_fields_set and self.is_read is None:
            raise ValueError("is_read cannot be null")
        return self


class ReadingRecordResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    profile_id: ResourceId
    book_id: ResourceId
    is_read: bool
    read_on: date | None
    rating: int | None
    review: str | None
    created_at: UtcTimestamp | None
    updated_at: UtcTimestamp | None


class BookFamilyReadingRecordItem(BaseModel):
    profile_id: ResourceId
    profile_name: str
    profile_is_active: bool
    is_read: bool
    rating: int | None
    read_on: date | None
    review: str | None


class BookFamilyReadingRecordsResponse(BaseModel):
    book_id: ResourceId
    items: list[BookFamilyReadingRecordItem]


class BookRecommendationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    profile_id: ResourceId
    book_id: ResourceId
    created_at: UtcTimestamp


class RecommendationProfileItem(BaseModel):
    profile_id: ResourceId
    profile_name: str
    profile_is_active: bool
    created_at: UtcTimestamp


class BookRecommendationsResponse(BaseModel):
    book_id: ResourceId
    recommendation_count: int
    items: list[RecommendationProfileItem]


class ProfileRecommendedBookResponse(BaseModel):
    book: BookResponse
    created_at: UtcTimestamp


class FamilyRecommendedBookResponse(BaseModel):
    book: BookResponse
    recommendation_count: int
    recommended_by: list[RecommendationProfileItem]
    latest_recommended_at: UtcTimestamp


class FamilyRecommendationsResponse(BaseModel):
    page: int
    page_size: int
    total_count: int
    items: list[FamilyRecommendedBookResponse]


class ReadingMonthCount(BaseModel):
    month: int
    books_read: int


class ReadingStatisticsResponse(BaseModel):
    profile_id: ResourceId
    year: int | None
    books_read: int
    by_month: list[ReadingMonthCount]


class FamilyReadingMonthCount(ReadingMonthCount):
    unique_books_read: int


class FamilyReadingStatisticsResponse(BaseModel):
    year: int | None
    books_read: int
    unique_books_read: int
    by_month: list[FamilyReadingMonthCount]


class TagReadingCount(BaseModel):
    tag: str
    book_count: int
    weighted_books: float
    percent_tenths: int


class TagReadingStatisticsResponse(BaseModel):
    profile_id: ResourceId
    year: int | None
    tagged_books: int
    items: list[TagReadingCount]


class FamilyTagReadingStatisticsResponse(BaseModel):
    year: int | None
    tagged_books: int
    items: list[TagReadingCount]


class ReadingOwnershipSummary(BaseModel):
    owned_books: int
    read_owned_books: int
    unread_owned_books: int


class ReadingRatingSummary(BaseModel):
    rated_count: int
    average_rating: float | None


class ReadingClassificationCount(BaseModel):
    id: ResourceId | None
    name: str | None
    book_count: int


class ReadingKdcCount(BaseModel):
    code: KdcCode
    name: str
    parent_code: KdcCode | None
    direct_book_count: int
    total_book_count: int


class ReadingKdcSummary(BaseModel):
    unclassified_book_count: int
    items: list[ReadingKdcCount]


class FamilyReadingOverviewResponse(BaseModel):
    year: int | None
    ownership_summary: ReadingOwnershipSummary
    rating_summary: ReadingRatingSummary
    categories: list[ReadingClassificationCount]
    countries: list[ReadingClassificationCount]
    kdc: ReadingKdcSummary


class ProfileReadingOverviewResponse(FamilyReadingOverviewResponse):
    profile_id: ResourceId
