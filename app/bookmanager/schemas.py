from __future__ import annotations

from datetime import date, timezone
from typing import Annotated, Literal

from pydantic import (
    AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StrictBool,
    StringConstraints, model_validator,
)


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


class WriteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")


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


class BookCreate(WriteRequest):
    title: BookTitle
    author: Text300 = ""
    publisher: Text200 = ""
    primary_category: Text100 | None = None
    published_at: date | None = None
    storage_location: Text200 | None = None
    shelf_number: Text100 | None = None
    shelf_compartment: Text100 | None = None
    series_id: PositiveInt | None = None
    series_part: SeriesPart | None = None
    series_volume: PositiveInt | None = None


class BookUpdate(WriteRequest):
    title: BookTitle | None = None
    author: Text300 | None = None
    publisher: Text200 | None = None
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
        for name in ("title", "author", "publisher"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class BookOwnershipUpdate(WriteRequest):
    is_owned: StrictBool


class BookResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: ResourceId
    title: str
    author: str
    publisher: str
    primary_category: str | None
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
