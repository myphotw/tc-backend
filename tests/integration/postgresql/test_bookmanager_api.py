from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import inspect
from sqlalchemy.orm import Session

from app.bookmanager.routers import router
from app.bookmanager.service import BookManagerService
from app.common.database import get_db
from scripts.db_migrate import run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch


pytestmark = pytest.mark.postgresql_integration
REVISION = "20261214_0022"
BASE = "/api/bookmanager"


@pytest.fixture
def migrated_engine(postgresql_engine, migration_engine_factory):
    create_legacy_schema(postgresql_engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))
    return postgresql_engine


@pytest.fixture
def client(migrated_engine):
    app = FastAPI()
    app.include_router(router)

    def test_db():
        with migrated_engine.connect() as connection:
            # Exercise timestamp round trips with a non-UTC database session.
            connection.exec_driver_sql("SET TIME ZONE 'Asia/Seoul'")
            connection.commit()
            with Session(connection) as session:
                yield session

    app.dependency_overrides[get_db] = test_db
    with TestClient(app) as client:
        yield client


def test_profile_seed_and_soft_deactivation(client):
    default, = client.get(f"{BASE}/profiles").json()
    assert default["name"] == "기본 프로필" and default["is_active"] is True
    response = client.delete(f"{BASE}/profiles/{default['id']}")
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "BOOKMANAGER_LAST_ACTIVE_PROFILE"

    assert client.post(f"{BASE}/profiles", json={"id": 300, "name": "가족"}).status_code == 422
    created = client.post(f"{BASE}/profiles", json={"name": " 가족 "})
    assert created.status_code == 201
    profile = created.json()
    assert profile["id"] != default["id"] and profile["name"] == "가족"

    path = f"{BASE}/profiles/{default['id']}"
    assert client.patch(path, json={"name": "이전 프로필"}).json()["name"] == "이전 프로필"
    assert client.delete(path).status_code == 204
    assert client.delete(path).status_code == 204
    assert client.get(f"{BASE}/profiles").json() == [profile]
    inactive, active = client.get(f"{BASE}/profiles", params={"include_inactive": True}).json()
    assert (inactive["id"], inactive["is_active"], active["id"]) == (
        default["id"], False, profile["id"],
    )
    assert inactive["deactivated_at"] is not None


def test_concurrent_deactivation_preserves_one_active_profile(migrated_engine):
    with Session(migrated_engine) as session:
        service = BookManagerService(session)
        member = service.create_profile("가족")
        profiles = service.list_profiles(include_inactive=False)

    barrier = Barrier(2)

    def deactivate(profile_id):
        with Session(migrated_engine) as session:
            barrier.wait(timeout=5)
            try:
                BookManagerService(session).deactivate_profile(profile_id)
            except HTTPException as exc:
                return exc.status_code
            return 204

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(deactivate, [profiles[0].id, member.id])) == [204, 409]

    with Session(migrated_engine) as session:
        assert len(BookManagerService(session).list_profiles(include_inactive=False)) == 1


def test_book_series_ownership_and_permanent_delete(client, migrated_engine):
    series = client.post(f"{BASE}/series", json={"name": "은하수"}).json()
    other = client.post(f"{BASE}/series", json={"name": "은하수"}).json()
    assert series["id"] != other["id"]
    assert len(client.get(f"{BASE}/series").json()) == 2
    fk, = inspect(migrated_engine).get_foreign_keys("bookmanager_books")
    assert fk["referred_table"] == "bookmanager_series"
    assert fk["options"]["ondelete"] == "RESTRICT"

    assert client.post(f"{BASE}/books", json={"title": "권차만", "series_volume": 1}).status_code == 422
    assert client.post(f"{BASE}/books", json={"title": "미등록 시리즈", "series_id": 999}).status_code == 404
    invalid = {"title": "정수가 아닌 권차", "series_id": series["id"], "series_volume": 1.5}
    assert client.post(f"{BASE}/books", json=invalid).status_code == 422

    created = client.post(f"{BASE}/books", json={
        "title": " 은하수 2 ", "author": "작가", "publisher": "출판사",
        "published_at": "2026-12-14", "series_id": series["id"],
        "series_part": "main", "series_volume": 2,
    })
    assert created.status_code == 201
    book = created.json()
    assert book["series_name"] == "은하수" and book["title"] == "은하수 2"
    assert book["published_at"] == "2026-12-14"
    assert book["registered_at"].endswith("Z")
    path = f"{BASE}/books/{book['id']}"
    assert client.get(path).json() == book
    assert client.get(f"{BASE}/series/{other['id']}/books").json() == []
    assert client.get(f"{BASE}/series/{series['id']}/books").json() == [book]

    unowned = client.patch(f"{path}/ownership", json={"is_owned": False}).json()
    assert unowned["is_owned"] is False and unowned["unowned_at"].endswith("Z")
    assert client.patch(f"{path}/ownership", json={"is_owned": False}).json() == unowned
    assert client.get(f"{BASE}/books").json() == []
    assert client.get(f"{BASE}/books", params={"ownership": "unowned"}).json() == [unowned]
    assert client.get(f"{BASE}/books", params={"ownership": "all"}).json() == [unowned]

    restored = client.patch(f"{path}/ownership", json={"is_owned": True}).json()
    assert restored["id"] == book["id"] and restored["unowned_at"] is None
    edited = client.patch(path, json={"title": "독립 도서", "series_id": None}).json()
    assert (edited["series_id"], edited["series_name"], edited["series_volume"], edited["series_part"]) == (
        None, None, None, None,
    )
    assert edited["author"] == "작가"
    assert client.get(f"{BASE}/books").json() == [edited]
    assert client.delete(path).status_code == 204
    assert client.get(path).status_code == 404
    assert client.get(f"{BASE}/books", params={"ownership": "all"}).json() == []
    assert len(client.get(f"{BASE}/series").json()) == 2
