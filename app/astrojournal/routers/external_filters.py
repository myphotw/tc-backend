from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.orm import Session

from app.astrojournal.schemas.external_filter import (
    ExternalFilterConflictResponse,
    ExternalFilterCreate,
    ExternalFilterDeleteResponse,
    ExternalFilterResponse,
    ExternalFilterUpdate,
)
from app.astrojournal.services.external_filter_service import ExternalFilterService
from app.common.database import get_db


router = APIRouter(prefix="/api/astro/external-filters", tags=["AstroJournal External Filters"])


@router.get("", response_model=list[ExternalFilterResponse])
def list_external_filters(db: Session = Depends(get_db)) -> list[ExternalFilterResponse]:
    return ExternalFilterService(db).list()


@router.post("", response_model=ExternalFilterResponse, status_code=status.HTTP_201_CREATED)
def create_external_filter(payload: ExternalFilterCreate, db: Session = Depends(get_db)) -> ExternalFilterResponse:
    return ExternalFilterService(db).create(payload)


@router.get("/{external_filter_id}", response_model=ExternalFilterResponse)
def get_external_filter(external_filter_id: UUID, db: Session = Depends(get_db)) -> ExternalFilterResponse:
    return ExternalFilterService(db).get(str(external_filter_id))


@router.patch(
    "/{external_filter_id}",
    response_model=ExternalFilterResponse,
    responses={409: {"model": ExternalFilterConflictResponse}},
)
def update_external_filter(
    external_filter_id: UUID, payload: ExternalFilterUpdate, db: Session = Depends(get_db),
) -> ExternalFilterResponse:
    return ExternalFilterService(db).update(str(external_filter_id), payload)


@router.delete(
    "/{external_filter_id}",
    response_model=ExternalFilterDeleteResponse,
    responses={409: {"model": ExternalFilterConflictResponse}},
)
def delete_external_filter(
    external_filter_id: UUID,
    expected_revision: int = Query(..., ge=1),
    db: Session = Depends(get_db),
) -> ExternalFilterDeleteResponse:
    return ExternalFilterService(db).soft_delete(str(external_filter_id), expected_revision=expected_revision)
