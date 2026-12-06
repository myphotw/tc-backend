from datetime import datetime, timezone
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.common.config import Settings, settings
from app.common.database import get_db
from app.common.schema_sync import bootstrap_metadata_projection, is_migration_managed
from app.kbl.models import KblDeviceInstallation, KblTeam
from app.kbl.routers import router
from tests.test_backend_auth import request_app


PATH = "/api/kbl/device-installations/current"
DEVICE_TOKEN = "fixture-kbl-device-token"
READ_TOKEN = "fixture-kbl-read-token"
ADMIN_TOKEN = "fixture-admin-token"
FIRST_DEVICE = UUID("44444444-4444-4444-8444-444444444444")
SECOND_DEVICE = UUID("55555555-5555-4555-8555-555555555555")
FIRST_FID = "c0123456789abcdefghijk"
SECOND_FID = "d0123456789abcdefghijk"


def _bearer(token):
    return {"Authorization": f"Bearer {token}"}


def _request(**changes):
    return {
        "device_id": str(FIRST_DEVICE),
        "installation_id": FIRST_FID,
        "favorite_team_codes": ["06"],
        "notifications_enabled": True,
        "app_version": "1.0.0",
    } | changes


@pytest.fixture
def device_api(monkeypatch):
    monkeypatch.setattr(settings, "TC_BACKEND_AUTH_TOKEN", ADMIN_TOKEN)
    monkeypatch.setattr(settings, "KBL_APP_READ_TOKEN", SecretStr(READ_TOKEN))
    monkeypatch.setattr(settings, "KBL_APP_DEVICE_TOKEN", SecretStr(DEVICE_TOKEN))
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    KblTeam.metadata.create_all(engine, tables=[KblTeam.__table__, KblDeviceInstallation.__table__])
    with Session(engine) as db, db.begin():
        db.add_all(KblTeam(
            team_code=code, name=code, full_name=f"Fixture {code}", raw={}, fetched_at=datetime.now(timezone.utc),
        ) for code in ("06", "16"))

    def db_dependency():
        with Session(engine) as db:
            yield db

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = db_dependency
    try:
        with TestClient(app) as client:
            yield client, engine
    finally:
        engine.dispose()


def test_register_and_replace_fid_and_settings(device_api, monkeypatch):
    client, engine = device_api
    initial_time = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)
    updated_time = datetime(2026, 12, 6, 0, 1, tzinfo=timezone.utc)

    class Clock:
        current = initial_time

        @classmethod
        def now(cls, tz):
            return cls.current.astimezone(tz)

    monkeypatch.setattr("app.kbl.repositories.datetime", Clock)
    first = client.put(PATH, headers=_bearer(DEVICE_TOKEN), json=_request())
    assert first.status_code == 200
    assert set(first.json()) == {"success", "updated_at"}
    assert first.json()["success"] is True
    assert datetime.fromisoformat(first.json()["updated_at"]) == initial_time
    with Session(engine) as db:
        row = db.get(KblDeviceInstallation, FIRST_DEVICE)
        assert row.installation_id == FIRST_FID
        assert row.favorite_team_codes == ["06"]
        assert row.notifications_enabled is True
        assert row.created_at == row.updated_at == row.last_seen_at == initial_time.replace(tzinfo=None)

    Clock.current = updated_time
    second = client.put(PATH, headers=_bearer(DEVICE_TOKEN), json=_request(
        installation_id=SECOND_FID, favorite_team_codes=["16", "06"],
        notifications_enabled=False, app_version="1.1.0",
    ))
    assert second.status_code == 200
    assert set(second.json()) == {"success", "updated_at"}
    assert datetime.fromisoformat(second.json()["updated_at"]) == updated_time
    with Session(engine) as db:
        row = db.get(KblDeviceInstallation, FIRST_DEVICE)
        assert db.scalar(select(func.count()).select_from(KblDeviceInstallation)) == 1
        assert row.installation_id == SECOND_FID
        assert row.favorite_team_codes == ["16", "06"]
        assert row.notifications_enabled is False
        assert row.app_version == "1.1.0"
        assert row.created_at == initial_time.replace(tzinfo=None)
        assert row.updated_at == row.last_seen_at == updated_time.replace(tzinfo=None)

    # The previous FID is no longer reserved by the rotated registration.
    assert client.put(PATH, headers=_bearer(DEVICE_TOKEN), json=_request(
        device_id=str(SECOND_DEVICE), favorite_team_codes=[],
    )).status_code == 200


def test_fid_owned_by_another_device_is_not_reassigned(device_api):
    client, engine = device_api
    headers = _bearer(DEVICE_TOKEN)
    assert client.put(PATH, headers=headers, json=_request()).status_code == 200
    new_device = _request(device_id=str(SECOND_DEVICE))
    conflict = client.put(PATH, headers=headers, json=new_device)
    assert conflict.status_code == 409
    assert conflict.json() == {"detail": {"code": "KBL_INSTALLATION_ID_CONFLICT"}}
    assert client.put(PATH, headers=headers, json=new_device | {"installation_id": SECOND_FID}).status_code == 200
    assert client.put(PATH, headers=headers, json=new_device).status_code == 409
    with Session(engine) as db:
        assert db.get(KblDeviceInstallation, FIRST_DEVICE).installation_id == FIRST_FID
        assert db.get(KblDeviceInstallation, SECOND_DEVICE).installation_id == SECOND_FID


@pytest.mark.parametrize("changes", [
    {"device_id": "invalid-uuid"},
    {"installation_id": "not-a-fid"},
    {"installation_id": FIRST_FID + "\n"},
    {"installation_id": 123},
    {"favorite_team_codes": [6]},
    {"favorite_team_codes": ["06", "06"]},
    {"notifications_enabled": "false"},
    {"app_version": " "},
])
def test_invalid_request_does_not_echo_body_or_persist(device_api, changes):
    client, engine = device_api
    response = client.put(PATH, headers=_bearer(DEVICE_TOKEN), json=_request(**changes))
    assert response.status_code == 422
    assert response.json() == {"detail": {"code": "INVALID_KBL_DEVICE_INSTALLATION"}}
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(KblDeviceInstallation)) == 0


def test_unknown_team_code_does_not_mutate_existing_settings(device_api):
    client, engine = device_api
    headers = _bearer(DEVICE_TOKEN)
    assert client.put(PATH, headers=headers, json=_request()).status_code == 200
    response = client.put(PATH, headers=headers, json=_request(
        installation_id=SECOND_FID, favorite_team_codes=["06", "6"],
    ))
    assert response.status_code == 422
    assert response.json() == {"detail": {"code": "UNKNOWN_KBL_FAVORITE_TEAM_CODE"}}
    with Session(engine) as db:
        row = db.get(KblDeviceInstallation, FIRST_DEVICE)
        assert row.installation_id == FIRST_FID
        assert row.favorite_team_codes == ["06"]


def test_database_failure_does_not_echo_fid(device_api, monkeypatch, caplog):
    client, _ = device_api

    def fail_write(*args, **kwargs):
        raise SQLAlchemyError(f"fixture DB error containing {FIRST_FID}")

    monkeypatch.setattr("app.kbl.routers.KblRepository.upsert_device_installation", fail_write)
    response = client.put(PATH, headers=_bearer(DEVICE_TOKEN), json=_request())
    assert response.status_code == 500
    assert response.json() == {"detail": {"code": "KBL_DEVICE_INSTALLATION_WRITE_FAILED"}}
    assert "exception_type=SQLAlchemyError" in caplog.text
    assert FIRST_FID not in caplog.text
    assert DEVICE_TOKEN not in caplog.text


@pytest.mark.parametrize("headers", [{}, _bearer(ADMIN_TOKEN), _bearer(READ_TOKEN), _bearer("wrong"),
                                    {"Authorization": f"Basic {DEVICE_TOKEN}"}])
def test_only_device_bearer_can_write_and_token_is_not_logged(device_api, headers, caplog):
    client, engine = device_api
    response = client.put(PATH, headers=headers, json=_request())
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "UNAUTHORIZED"
    assert response.headers["www-authenticate"] == "Bearer"
    assert all(token not in caplog.text for token in (DEVICE_TOKEN, ADMIN_TOKEN, READ_TOKEN))
    with Session(engine) as db:
        assert db.scalar(select(func.count()).select_from(KblDeviceInstallation)) == 0


def test_device_token_does_not_grant_read_admin_or_common_access(device_api):
    client, _ = device_api
    for path in ("seasons", "teams", "games", "standings", "sync-status"):
        assert client.get(f"/api/kbl/{path}", headers=_bearer(DEVICE_TOKEN)).status_code == 401
    assert request_app("GET", "/api/common/capabilities", headers=_bearer(DEVICE_TOKEN)).status_code == 401
    assert client.get("/api/kbl/teams", headers=_bearer(READ_TOKEN)).status_code == 200
    assert client.get("/api/kbl/teams", headers=_bearer(ADMIN_TOKEN)).status_code == 200


@pytest.mark.parametrize("token", [None, SecretStr(" ")])
def test_unconfigured_device_auth_fails_closed(device_api, monkeypatch, token):
    client, _ = device_api
    monkeypatch.setattr(settings, "KBL_APP_DEVICE_TOKEN", token)
    response = client.put(PATH, headers=_bearer(DEVICE_TOKEN), json=_request())
    assert response.status_code == 503
    assert response.json() == {"detail": {"code": "KBL_DEVICE_AUTH_NOT_CONFIGURED"}}


@pytest.mark.parametrize("admin_token,read_token,reason", [
    (None, None, "requires TC_BACKEND_AUTH_TOKEN"),
    (DEVICE_TOKEN, READ_TOKEN, "must differ from TC_BACKEND_AUTH_TOKEN"),
    (ADMIN_TOKEN, DEVICE_TOKEN, "must differ from KBL_APP_READ_TOKEN"),
])
def test_device_token_settings_reject_unsafe_configuration(admin_token, read_token, reason):
    with pytest.raises(RuntimeError, match=f"KBL_APP_DEVICE_TOKEN {reason}") as error:
        Settings(_env_file=None, TC_BACKEND_AUTH_TOKEN=admin_token, KBL_APP_READ_TOKEN=read_token,
                 KBL_APP_DEVICE_TOKEN=DEVICE_TOKEN)
    assert DEVICE_TOKEN not in str(error.value)


def test_device_installations_are_excluded_from_startup_bootstrap():
    table = KblDeviceInstallation.__table__
    assert is_migration_managed(table)
    assert table.name not in bootstrap_metadata_projection(table.metadata).tables
