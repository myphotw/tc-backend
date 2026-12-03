from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator


# Extend the public vocabulary here; the database stores the official text.
ExternalFilterType = Literal["IR-cut", "Hα/OIII", "SII/OIII"]


def _normalize_product_name(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("product_name cannot be blank")
    return value


ProductName = Annotated[str, Field(max_length=200), AfterValidator(_normalize_product_name)]


class ExternalFilterCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    filter_type: ExternalFilterType
    product_name: ProductName


class ExternalFilterUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_revision: int = Field(ge=1)
    filter_type: ExternalFilterType | None = None
    product_name: ProductName | None = None

    @model_validator(mode="after")
    def validate_patch(self) -> ExternalFilterUpdate:
        changed = self.model_fields_set - {"expected_revision"}
        if not changed:
            raise ValueError("at least one mutable field is required")
        for field in changed:
            if getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class ExternalFilterResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    filter_type: ExternalFilterType
    product_name: str
    revision: int
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None


class ExternalFilterDeleteResponse(BaseModel):
    external_filter_id: UUID
    deleted: bool
    revision: int
    deleted_at: datetime


class ExternalFilterConflictDetail(BaseModel):
    code: Literal["REVISION_CONFLICT"]
    external_filter_id: UUID
    expected_revision: int
    current_revision: int


class ExternalFilterConflictResponse(BaseModel):
    detail: ExternalFilterConflictDetail
