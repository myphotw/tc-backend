from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.orm import Session

from app.bookmanager.catalog_settings import BookCatalogSettings
from app.bookmanager.schemas import (
    CatalogDeletionEligibility, CatalogKind, CatalogNameCreate, CatalogNamePatch, CatalogNameResponse,
    KdcActivation, KdcCode, KdcResponse, ResourceId,
)
from app.common.database import get_db


router = APIRouter(prefix="/catalog-settings")
Db = Annotated[Session, Depends(get_db)]


@router.get("/kdc", response_model=list[KdcResponse])
def list_kdc(db: Db, include_inactive: bool = False) -> list[KdcResponse]:
    return BookCatalogSettings(db).list_kdc(include_inactive=include_inactive)


@router.patch("/kdc/{code}", response_model=KdcResponse)
def set_kdc_active(code: KdcCode, payload: KdcActivation, db: Db) -> KdcResponse:
    return BookCatalogSettings(db).set_kdc_active(code, payload.is_active)


@router.get("/{kind}", response_model=list[CatalogNameResponse])
def list_entries(kind: CatalogKind, db: Db, include_inactive: bool = False) -> list[CatalogNameResponse]:
    return BookCatalogSettings(db).list_entries(kind, include_inactive=include_inactive)


@router.post("/{kind}", response_model=CatalogNameResponse, status_code=status.HTTP_201_CREATED)
def create_entry(kind: CatalogKind, payload: CatalogNameCreate, db: Db) -> CatalogNameResponse:
    return BookCatalogSettings(db).create_entry(kind, payload)


@router.patch("/{kind}/{entry_id}", response_model=CatalogNameResponse)
def update_entry(kind: CatalogKind, entry_id: ResourceId, payload: CatalogNamePatch, db: Db) -> CatalogNameResponse:
    return BookCatalogSettings(db).update_entry(kind, entry_id, payload)


@router.get("/{kind}/{entry_id}/deletion-eligibility", response_model=CatalogDeletionEligibility)
def deletion_eligibility(kind: CatalogKind, entry_id: ResourceId, db: Db) -> CatalogDeletionEligibility:
    return BookCatalogSettings(db).deletion_eligibility(kind, entry_id)


@router.delete("/{kind}/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_entry(kind: CatalogKind, entry_id: ResourceId, db: Db) -> Response:
    BookCatalogSettings(db).delete_entry(kind, entry_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
