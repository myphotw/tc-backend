from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, field_validator

from app.bookmanager.isbn import normalize_isbn


SearchText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]


class CatalogSearchQuery(BaseModel):
    isbn: Annotated[str, Field(max_length=32)] | None = None
    title: SearchText | None = None
    author: SearchText | None = None
    publisher: SearchText | None = None
    page: int = Field(default=1, ge=1, le=2_147_483_647)
    page_size: int = Field(default=20, ge=1, le=50)

    @field_validator("isbn")
    @classmethod
    def validate_isbn(cls, value: str | None) -> str | None:
        return normalize_isbn(value)


class CatalogSearchItem(BaseModel):
    isbn: str | None = None
    title: str | None = None
    author: str | None = None
    publisher: str | None = None
    edition: str | None = None
    pages: str | None = None
    planned_publication_date: str | None = None
    planned_price: str | None = None
    revised_price: str | None = None
    cover_url: str | None = None
    table_of_contents: str | None = None
    table_of_contents_url: str | None = None
    description: str | None = None
    description_url: str | None = None
    review: str | None = None
    review_url: str | None = None
    publication_form: str | None = None
    publication_form_detail: str | None = None
    series_title: str | None = None
    volume: str | None = None


class CatalogSearchResponse(BaseModel):
    page: int
    page_size: int
    total_count: int
    items: list[CatalogSearchItem]
