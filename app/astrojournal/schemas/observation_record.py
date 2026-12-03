from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from app.astrojournal.schemas.capture_filter_snapshot import CaptureFilterSnapshots
from app.common.schemas.external_api import PlateSolveResult


class ObservationRecordCreate(BaseModel):
    file_id: int
    client_record_id: UUID | None = None
    upload_job_id: UUID | None = None
    catalog_object_id: str | None = Field(default=None, max_length=255)
    captured_at: datetime
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    location_name: str | None = Field(default=None, max_length=255)
    equipment_id: str | None = Field(default=None, max_length=255)
    equipment_ref_id: UUID | None = None
    equipment_name_snapshot: str | None = Field(default=None, max_length=200)
    integration_seconds: StrictInt | None = Field(default=None, ge=0)
    address: str | None = Field(default=None, max_length=500)
    capture_filters: CaptureFilterSnapshots | None = None
    memo: str | None = None
    favorite: bool = False
    representative: bool = False
    plate_solve_status: str = Field(default="PENDING", max_length=30)


class ObservationRecordUpdate(BaseModel):
    revision: int = Field(ge=1)
    catalog_object_id: str | None = Field(default=None, max_length=255)
    captured_at: datetime | None = None
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    location_name: str | None = Field(default=None, max_length=255)
    equipment_id: str | None = Field(default=None, max_length=255)
    equipment_ref_id: UUID | None = None
    equipment_name_snapshot: str | None = Field(default=None, max_length=200)
    integration_seconds: StrictInt | None = Field(default=None, ge=0)
    address: str | None = Field(default=None, max_length=500)
    capture_filters: CaptureFilterSnapshots | None = None
    memo: str | None = None
    favorite: bool | None = None
    representative: bool | None = None
    plate_solve_status: str | None = Field(default=None, max_length=30)

    @model_validator(mode="after")
    def reject_null_for_required_fields(self) -> "ObservationRecordUpdate":
        for field_name in ("captured_at", "favorite", "representative"):
            if field_name in self.model_fields_set and getattr(self, field_name) is None:
                raise ValueError(f"{field_name} cannot be null")
        return self


class ObservationRecordResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    id: UUID
    record_id: UUID = Field(validation_alias="id")
    file_id: int
    service_name: str
    client_record_id: UUID | None
    catalog_object_id: str | None
    captured_at: datetime
    latitude: float | None
    longitude: float | None
    location_name: str | None
    equipment_id: str | None
    equipment_ref_id: UUID | None
    equipment_name_snapshot: str | None
    integration_seconds: int | None
    address: str | None
    capture_filters: CaptureFilterSnapshots | None = None
    memo: str | None
    favorite: bool
    representative: bool
    plate_solve_status: str
    created_at: datetime
    updated_at: datetime
    deleted_at: datetime | None
    revision: int


class ObservationRecordDetailResponse(ObservationRecordResponse):
    plate_solve_job_id: str | None = None
    plate_solve_result: PlateSolveResult | None = None


class ObservationRecordDeleteResponse(BaseModel):
    record_id: UUID
    deleted: bool
    revision: int
    deleted_at: datetime


class ObservationRecordConflictDetail(BaseModel):
    code: str
    record_id: UUID
    expected_revision: int
    current_revision: int


class ObservationRecordConflictResponse(BaseModel):
    detail: ObservationRecordConflictDetail
