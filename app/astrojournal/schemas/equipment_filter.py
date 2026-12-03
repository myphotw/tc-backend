from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from app.astrojournal.schemas.external_filter import ExternalFilterCreate, ExternalFilterType, ExternalFilterUpdate


class BuiltInFilterCreate(ExternalFilterCreate):
    pass


class BuiltInFilterUpdate(ExternalFilterUpdate):
    pass


class ExternalFilterLinkCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    external_filter_id: UUID


class _EquipmentFilterResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    equipment_id: UUID
    revision: int
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None


class BuiltInFilterResponse(_EquipmentFilterResponse):
    filter_type: ExternalFilterType
    product_name: str


class ExternalFilterLinkResponse(_EquipmentFilterResponse):
    external_filter_id: UUID


class AvailableEquipmentFilter(BaseModel):
    source: Literal["built_in", "external"]
    filter_id: UUID
    link_id: UUID | None = None
    filter_type: ExternalFilterType
    product_name: str
