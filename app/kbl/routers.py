from datetime import date
from secrets import compare_digest
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from app.common.config import settings
from app.common.database import get_db
from app.common.security.auth import backend_bearer_scheme, require_backend_auth
from app.kbl.repositories import KblRepository
from app.kbl.schemas import GameResponse, SeasonResponse, StandingResponse, SyncStatusResponse, TeamResponse


def _require_kbl_admin_configured() -> None:
    # Do not inherit the common backend's unauthenticated LAN mode.
    if not (settings.TC_BACKEND_AUTH_TOKEN or "").strip():
        raise HTTPException(status_code=503, detail={"code": "KBL_ADMIN_AUTH_NOT_CONFIGURED"})


def require_kbl_admin(_auth: Annotated[None, Depends(require_backend_auth)]) -> None:
    _require_kbl_admin_configured()


_kbl_read_bearer = HTTPBearer(
    auto_error=False,
    scheme_name="KBLReadBearer",
    description="KBL app read token",
)


def require_kbl_read(
    request: Request,
    admin_credentials: Annotated[HTTPAuthorizationCredentials | None, Security(backend_bearer_scheme)],
    app_credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_kbl_read_bearer)],
) -> None:
    _require_kbl_admin_configured()
    app_token = settings.KBL_APP_READ_TOKEN
    if (
        app_token is not None
        and app_credentials is not None
        and app_credentials.scheme.casefold() == "bearer"
        and bool(app_credentials.credentials)
        and compare_digest(
            app_credentials.credentials.encode("utf-8"),
            app_token.get_secret_value().encode("utf-8"),
        )
    ):
        return
    # Keep the existing administrator comparison and standard 401 response.
    require_backend_auth(request, admin_credentials)


router = APIRouter(prefix="/api/kbl", tags=["KBL"])
read_router = APIRouter(dependencies=[Depends(require_kbl_read)])
admin_router = APIRouter(dependencies=[Depends(require_kbl_admin)])
Db = Annotated[Session, Depends(get_db)]
SeasonKey = Annotated[str | None, Query(min_length=1, max_length=64)]


@read_router.get("/seasons", response_model=list[SeasonResponse])
def list_seasons(db: Db):
    return KblRepository(db).seasons()


@read_router.get("/teams", response_model=list[TeamResponse])
def list_teams(db: Db):
    return KblRepository(db).teams()


@read_router.get("/games", response_model=list[GameResponse])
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


@read_router.get("/standings", response_model=list[StandingResponse])
def list_standings(db: Db, glkey: SeasonKey = None):
    return KblRepository(db).standings(glkey)


@admin_router.get("/sync-status", response_model=SyncStatusResponse)
def sync_status(db: Db):
    latest_run, last_success = KblRepository(db).sync_status()
    return {"latest_run": latest_run, "last_success": last_success}


router.include_router(read_router)
router.include_router(admin_router)
