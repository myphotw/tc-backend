from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.common.config import settings
from app.common.database import get_db
from app.common.security import require_backend_auth
from app.kbl.repositories import KblRepository
from app.kbl.schemas import GameResponse, SeasonResponse, StandingResponse, SyncStatusResponse, TeamResponse


def require_kbl_admin(_auth: Annotated[None, Depends(require_backend_auth)]) -> None:
    # KBL is admin-only even in the common backend's LAN compatibility mode.
    if not (settings.TC_BACKEND_AUTH_TOKEN or "").strip():
        raise HTTPException(status_code=503, detail={"code": "KBL_ADMIN_AUTH_NOT_CONFIGURED"})


router = APIRouter(prefix="/api/kbl", tags=["KBL"], dependencies=[Depends(require_kbl_admin)])
Db = Annotated[Session, Depends(get_db)]
SeasonKey = Annotated[str | None, Query(min_length=1, max_length=64)]


@router.get("/seasons", response_model=list[SeasonResponse])
def list_seasons(db: Db):
    return KblRepository(db).seasons()


@router.get("/teams", response_model=list[TeamResponse])
def list_teams(db: Db):
    return KblRepository(db).teams()


@router.get("/games", response_model=list[GameResponse])
def list_games(
    db: Db, glkey: SeasonKey = None, from_date: date | None = None, to_date: date | None = None,
    include_non_regular: bool = False, limit: Annotated[int, Query(ge=1, le=500)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    if from_date is not None and to_date is not None and from_date > to_date:
        raise HTTPException(status_code=422, detail={"code": "INVALID_KBL_DATE_RANGE"})
    return KblRepository(db).games(
        glkey=glkey, from_date=from_date, to_date=to_date, include_non_regular=include_non_regular,
        limit=limit, offset=offset,
    )


@router.get("/standings", response_model=list[StandingResponse])
def list_standings(db: Db, glkey: SeasonKey = None):
    return KblRepository(db).standings(glkey)


@router.get("/sync-status", response_model=SyncStatusResponse)
def sync_status(db: Db):
    latest_run, last_success = KblRepository(db).sync_status()
    return {"latest_run": latest_run, "last_success": last_success}
