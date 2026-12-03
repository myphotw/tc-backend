from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query
from sqlalchemy.orm import Session

from app.astrojournal.schemas.equipment_filter import (
    AvailableEquipmentFilter,
    BuiltInFilterCreate,
    BuiltInFilterResponse,
    BuiltInFilterUpdate,
    ExternalFilterLinkCreate,
    ExternalFilterLinkResponse,
)
from app.astrojournal.services.equipment_filter_service import EquipmentFilterService
from app.common.database import get_db


router = APIRouter(prefix="/api/astro", tags=["AstroJournal Equipment Filters"])

_EQUIPMENT = "/equipment/{equipment_id}"
_BUILTINS = _EQUIPMENT + "/built-in-filters"
_LINKS = _EQUIPMENT + "/external-filter-links"
_CONFLICT = {409: {"description": "Revision, duplicate resource, or idempotency conflict"}}
Db = Annotated[Session, Depends(get_db)]
RequestId = Annotated[UUID, Header(alias="Idempotency-Key")]
ExpectedRevision = Annotated[int, Query(ge=1)]


@router.get(_BUILTINS, response_model=list[BuiltInFilterResponse])
def list_built_in_filters(equipment_id: UUID, db: Db):
    return EquipmentFilterService(db).list_builtins(str(equipment_id))


@router.post(_BUILTINS, response_model=BuiltInFilterResponse, status_code=201, responses=_CONFLICT)
def create_built_in_filter(equipment_id: UUID, payload: BuiltInFilterCreate, request_id: RequestId, db: Db):
    return EquipmentFilterService(db).create_builtin(str(equipment_id), payload, str(request_id))


@router.get(_BUILTINS + "/{filter_id}", response_model=BuiltInFilterResponse)
def get_built_in_filter(equipment_id: UUID, filter_id: UUID, db: Db):
    return EquipmentFilterService(db).get_builtin(str(equipment_id), str(filter_id))


@router.patch(_BUILTINS + "/{filter_id}", response_model=BuiltInFilterResponse, responses=_CONFLICT)
def update_built_in_filter(equipment_id: UUID, filter_id: UUID, payload: BuiltInFilterUpdate, db: Db):
    return EquipmentFilterService(db).update_builtin(str(equipment_id), str(filter_id), payload)


@router.delete(_BUILTINS + "/{filter_id}", response_model=BuiltInFilterResponse, responses=_CONFLICT)
def delete_built_in_filter(equipment_id: UUID, filter_id: UUID, expected_revision: ExpectedRevision, db: Db):
    return EquipmentFilterService(db).delete_builtin(str(equipment_id), str(filter_id), expected_revision)


@router.get(_LINKS, response_model=list[ExternalFilterLinkResponse])
def list_external_filter_links(equipment_id: UUID, db: Db):
    return EquipmentFilterService(db).list_links(str(equipment_id))


@router.post(_LINKS, response_model=ExternalFilterLinkResponse, status_code=201, responses=_CONFLICT)
def attach_external_filter(equipment_id: UUID, payload: ExternalFilterLinkCreate, request_id: RequestId, db: Db):
    return EquipmentFilterService(db).attach(str(equipment_id), str(payload.external_filter_id), str(request_id))


@router.delete(_LINKS + "/{link_id}", response_model=ExternalFilterLinkResponse, responses=_CONFLICT)
def detach_external_filter(equipment_id: UUID, link_id: UUID, expected_revision: ExpectedRevision, db: Db):
    return EquipmentFilterService(db).detach(str(equipment_id), str(link_id), expected_revision)


@router.get(_EQUIPMENT + "/available-filters", response_model=list[AvailableEquipmentFilter])
def list_available_equipment_filters(equipment_id: UUID, db: Db):
    return EquipmentFilterService(db).available(str(equipment_id))


# Feed events identify the child UUID, not its equipment UUID. These reads
# intentionally include tombstones; the nested management lists do not.
@router.get("/equipment-built-in-filters/{filter_id}", response_model=BuiltInFilterResponse)
def pull_built_in_filter(filter_id: UUID, db: Db):
    return EquipmentFilterService(db).pull_builtin(str(filter_id))


@router.get("/equipment-external-filter-links/{link_id}", response_model=ExternalFilterLinkResponse)
def pull_external_filter_link(link_id: UUID, db: Db):
    return EquipmentFilterService(db).pull_link(str(link_id))
