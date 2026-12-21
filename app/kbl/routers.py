import logging
from datetime import date
from secrets import compare_digest
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.common.config import settings
from app.common.database import get_db
from app.common.security.auth import backend_bearer_scheme, require_backend_auth
from app.kbl.repositories import KblInstallationIdConflict, KblRepository, UnknownKblFavoriteTeamCode
from app.kbl.clients import KblClient
from app.kbl.standings_refresh import StandingsOwnershipLost, refresh_standings
from app.kbl.schemas import (
    DeviceInstallationRequest, DeviceInstallationResponse, GameResponse, SeasonResponse,
    StandingResponse, SyncStatusResponse, TeamResponse,
)


logger = logging.getLogger(__name__)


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


_kbl_device_bearer = HTTPBearer(auto_error=False, scheme_name="KBLDeviceBearer", description="KBL device write token")


def require_kbl_device(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Security(_kbl_device_bearer)],
) -> None:
    app_token = settings.KBL_APP_DEVICE_TOKEN
    if app_token is None or not app_token.get_secret_value().strip():
        raise HTTPException(status_code=503, detail={"code": "KBL_DEVICE_AUTH_NOT_CONFIGURED"})
    _require_kbl_admin_configured()
    if (
        credentials is None
        or credentials.scheme.casefold() != "bearer"
        or not compare_digest(credentials.credentials.encode("utf-8"), app_token.get_secret_value().encode("utf-8"))
    ):
        raise HTTPException(
            status_code=401, detail={"code": "UNAUTHORIZED", "message": "Authentication required"},
            headers={"WWW-Authenticate": "Bearer"},
        )


class _DeviceInstallationRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def without_request_values(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                # FastAPI's normal validation payload can repeat the submitted FID or body.
                raise HTTPException(status_code=422, detail={"code": "INVALID_KBL_DEVICE_INSTALLATION"}) from None

        return without_request_values


router = APIRouter(prefix="/api/kbl", tags=["KBL"])
read_router = APIRouter(dependencies=[Depends(require_kbl_read)])
admin_router = APIRouter(dependencies=[Depends(require_kbl_admin)])
device_router = APIRouter(dependencies=[Depends(require_kbl_device)], route_class=_DeviceInstallationRoute)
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


@device_router.post("/standings/refresh", response_model=list[StandingResponse])
def refresh_current_standings(db: Db):
    if settings.KBL_AUTOMATION_MODE == "compare":
        raise HTTPException(503, detail={"code": "KBL_STANDINGS_REFRESH_DISABLED_IN_COMPARE_MODE"})
    client = KblClient()
    try:
        result = refresh_standings(db.get_bind(), client, trigger="manual")
    except (SQLAlchemyError, StandingsOwnershipLost) as exc:
        logger.warning("kbl_standings_refresh_failed exception_type=%s", type(exc).__name__)
        raise HTTPException(503, detail={"code": "KBL_STANDINGS_REFRESH_UNAVAILABLE"}) from None
    finally:
        client.close()
    if result.status == "BUSY":
        raise HTTPException(409, detail={"code": "KBL_STANDINGS_REFRESH_BUSY"})
    if result.status == "COOLDOWN":
        raise HTTPException(429, detail={"code": "KBL_STANDINGS_REFRESH_COOLDOWN"},
                            headers={"Retry-After": str(result.retry_after)})
    if result.status != "SUCCESS":
        if result.reason == "ACTIVE_REGULAR_SEASON_UNAVAILABLE":
            raise HTTPException(503, detail={"code": "KBL_ACTIVE_REGULAR_SEASON_UNAVAILABLE"})
        if result.reason == "DATABASE_WRITE_FAILED":
            raise HTTPException(503, detail={"code": "KBL_STANDINGS_REFRESH_UNAVAILABLE"})
        raise HTTPException(502, detail={"code": "KBL_STANDINGS_REFRESH_FAILED", "reason": result.reason})
    return result.rows


@admin_router.get("/sync-status", response_model=SyncStatusResponse)
def sync_status(db: Db):
    latest_run, last_success = KblRepository(db).sync_status()
    return {"latest_run": latest_run, "last_success": last_success}


@device_router.put(
    "/device-installations/current", response_model=DeviceInstallationResponse,
    responses={
        401: {"description": "Device bearer token required"},
        409: {"description": "Installation ID belongs to another device"},
        422: {"description": "Invalid registration or unknown favorite team code"},
        500: {"description": "Device registration could not be saved"},
        503: {"description": "Device authentication is not configured"},
    },
)
def save_current_device_installation(payload: DeviceInstallationRequest, db: Db) -> DeviceInstallationResponse:
    try:
        with db.begin():
            updated_at = KblRepository(db).upsert_device_installation(**payload.model_dump())
    except UnknownKblFavoriteTeamCode:
        raise HTTPException(status_code=422, detail={"code": "UNKNOWN_KBL_FAVORITE_TEAM_CODE"}) from None
    except KblInstallationIdConflict:
        raise HTTPException(status_code=409, detail={"code": "KBL_INSTALLATION_ID_CONFLICT"}) from None
    except SQLAlchemyError as exc:
        # Do not expose DB exception text or SQL parameters, which may contain a FID.
        logger.error("kbl_device_installation_write_failed exception_type=%s", type(exc).__name__)
        raise HTTPException(status_code=500, detail={"code": "KBL_DEVICE_INSTALLATION_WRITE_FAILED"}) from None
    return DeviceInstallationResponse(success=True, updated_at=updated_at)


router.include_router(read_router)
router.include_router(admin_router)
router.include_router(device_router)
