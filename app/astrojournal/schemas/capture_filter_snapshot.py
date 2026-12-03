from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_serializer

from app.astrojournal.schemas.external_filter import ExternalFilterType, ProductName


class CaptureFilterSnapshot(BaseModel):
    """Value captured by the app; it does not require a live filter or link."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["built_in", "external"]
    filterId: UUID
    filterType: ExternalFilterType
    productNameSnapshot: ProductName

    @field_serializer("filterId")
    def serialize_filter_id(self, value: UUID) -> str:
        # The existing record service uses model_dump() in Python mode for
        # writes. JSONB must receive a canonical string, not a UUID object.
        return str(value)


def _reject_duplicate_filters(
    value: list[CaptureFilterSnapshot],
) -> list[CaptureFilterSnapshot]:
    keys = {(item.source, item.filterId) for item in value}
    if len(keys) != len(value):
        raise ValueError("capture_filters cannot repeat the same source and filterId")
    return value


CaptureFilterSnapshots = Annotated[
    list[CaptureFilterSnapshot],
    Field(max_length=32, strict=True),
    AfterValidator(_reject_duplicate_filters),
]
