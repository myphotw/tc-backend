from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from importlib import import_module
from threading import Barrier

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from PIL import Image, PngImagePlugin
from sqlalchemy import event, inspect, text
from sqlalchemy.orm import Session

from app.bookmanager.routers import router
from app.bookmanager import cover_storage
from app.bookmanager.cover_service import BookCoverService
from app.bookmanager.cover_storage import BookCoverStorage
from app.bookmanager.recommendation_service import BookRecommendationService
from app.bookmanager.schemas import BookCreate
from app.bookmanager.service import BookManagerService
from app.common.config import settings
from app.common.database import get_db
from scripts.db_migrate import run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch


pytestmark = pytest.mark.postgresql_integration
REVISION = "20261223_0027"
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


def _cover_png(color: str = "blue") -> bytes:
    output = BytesIO()
    info = PngImagePlugin.PngInfo()
    info.add_text("Comment", "test-only original metadata")
    with Image.new("RGB", (480, 240), color) as image:
        image.save(output, format="PNG", pnginfo=info)
    return output.getvalue()


def test_book_cover_preserves_original_and_cleans_files_on_permanent_book_delete(client, monkeypatch, tmp_path):
    root = tmp_path / "covers"
    monkeypatch.setattr(settings, "BOOKMANAGER_COVER_ROOT", root)
    book = client.post(f"{BASE}/books", json={"title": "표지 도서"}).json()
    assert book["cover"] is None
    path = f"{BASE}/books/{book['id']}"
    cover_path = f"{path}/cover"
    assert client.get(f"{cover_path}/thumbnail").status_code == 404

    source = _cover_png()
    uploaded = client.put(cover_path, files={"file": ("misleading.jpg", source, "image/jpeg")})
    assert uploaded.status_code == 200
    metadata = uploaded.json()
    assert metadata["original_mime_type"] == "image/png"
    assert metadata["original_size_bytes"] == len(source)
    assert not any("path" in key for key in metadata)
    assert client.get(path).json()["cover"] == metadata
    assert client.get(f"{BASE}/books").json()[0]["cover"] == metadata
    original, = (root / "original").glob("*.png")
    assert original.read_bytes() == source
    for variant, size in (("thumbnail", (320, 160)), ("large", (480, 240))):
        returned = client.get(f"{cover_path}/{variant}")
        assert returned.status_code == 200
        assert returned.headers["content-type"] == "image/jpeg"
        with Image.open(BytesIO(returned.content)) as image:
            assert image.size == size and not image.getexif()
        assert b"test-only original metadata" not in returned.content

    assert client.delete(path).status_code == 204
    assert original.is_file() and client.get(f"{cover_path}/large").status_code == 200
    eligibility = client.get(f"{path}/deletion-eligibility").json()
    response = client.delete(f"{path}/permanent", params={
        "confirm_book_id": book["id"], "expected_unowned_at": eligibility["unowned_at"],
    })
    assert response.status_code == 204
    assert all(not list((root / folder).iterdir()) for folder in ("original", "thumb", "large"))


def test_failed_cover_put_preserves_existing_cover_and_no_reading_data_is_removed(
    client, migrated_engine, monkeypatch, tmp_path,
):
    root = tmp_path / "covers"
    monkeypatch.setattr(settings, "BOOKMANAGER_COVER_ROOT", root)
    book = client.post(f"{BASE}/books", json={"title": "보존할 책"}).json()
    path = f"{BASE}/books/{book['id']}"
    cover_path = f"{path}/cover"
    profile = client.get(f"{BASE}/profiles").json()[0]
    record_path = f"{BASE}/profiles/{profile['id']}/reading-records/{book['id']}"
    reading = client.patch(record_path, json={"is_read": True, "read_on": "2026-12-16"}).json()
    first = client.put(cover_path, files={"file": ("first.png", _cover_png(), "image/png")})
    assert first.status_code == 200
    assert client.put(cover_path, files={"file": ("fake.png", b"not an image", "image/png")}).status_code == 415
    too_large = client.put(cover_path, files={
        "file": ("large.png", b"x" * 10_100_000, "image/png"),
    })
    assert too_large.status_code == 413
    with monkeypatch.context() as patch:
        patch.setattr(cover_storage, "MAX_COVER_PIXELS", 100)
        excessive_pixels = client.put(cover_path, files={"file": ("pixels.png", _cover_png(), "image/png")})
        assert excessive_pixels.status_code == 413
        assert excessive_pixels.json()["detail"]["code"] == "BOOKMANAGER_COVER_PIXEL_LIMIT"
    assert client.get(path).json()["cover"] == first.json()
    publish = BookCoverStorage.publish

    def fail_after_publish(storage, prepared):
        publish(storage, prepared)
        raise OSError("simulated publication interruption")

    with monkeypatch.context() as patch:
        patch.setattr(BookCoverStorage, "publish", fail_after_publish)
        rejected = client.put(cover_path, files={"file": ("second.png", _cover_png("green"), "image/png")})
        assert rejected.status_code == 503
        assert client.get(path).json()["cover"] == first.json()
        assert len(list((root / "original").iterdir())) == 1

    source = _cover_png("green")
    second = client.put(cover_path, files={"file": ("second.png", source, "image/png")})
    assert second.status_code == 200
    assert second.json()["cover_id"] != first.json()["cover_id"]
    assert len(list((root / "original").iterdir())) == 1
    with migrated_engine.connect() as connection:
        assert connection.execute(text(
            "SELECT original_sha256 FROM bookmanager_book_covers WHERE book_id = :book_id"
        ), {"book_id": book["id"]}).scalar_one() == sha256(source).hexdigest()

    def fail_cleanup(storage, cover_id, mime_type):
        raise OSError("simulated cleanup interruption")

    with monkeypatch.context() as patch:
        patch.setattr(BookCoverStorage, "delete_generation", fail_cleanup)
        assert client.delete(cover_path).status_code == 204
        assert client.get(path).json()["cover"] is None
        assert client.get(record_path).json() == reading
        assert client.get(f"{cover_path}/large").status_code == 404
    with Session(migrated_engine) as db:
        service = BookCoverService(db)
        with db.begin():
            pending = service.pending_cleanup_ids(limit=10)
        assert len(pending) == 1
        assert service.try_cleanup(pending[0]) is True
    assert not list((root / "original").iterdir())


def test_book_cover_rejects_tampered_display_path(client, migrated_engine, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "BOOKMANAGER_COVER_ROOT", tmp_path / "covers")
    book = client.post(f"{BASE}/books", json={"title": "경로 검사"}).json()
    cover_path = f"{BASE}/books/{book['id']}/cover"
    response = client.put(cover_path, files={"file": ("cover.png", _cover_png(), "image/png")})
    assert response.status_code == 200
    sentinel = tmp_path / "escape.jpg"
    sentinel.write_bytes(b"test-only external file")
    with migrated_engine.begin() as connection:
        connection.execute(text(
            "UPDATE bookmanager_book_covers SET large_path = '../escape.jpg' WHERE book_id = :book_id"
        ), {"book_id": book["id"]})
    failed = client.get(f"{cover_path}/large")
    assert failed.status_code == 503
    assert b"test-only external file" not in failed.content
    assert client.delete(cover_path).status_code == 204
    assert sentinel.read_bytes() == b"test-only external file"


def test_cover_version_guards_replacement_reads_and_delete(client, monkeypatch, tmp_path):
    root = tmp_path / "covers"
    monkeypatch.setattr(settings, "BOOKMANAGER_COVER_ROOT", root)
    book = client.post(f"{BASE}/books", json={"title": "표지 버전"}).json()
    path = f"{BASE}/books/{book['id']}"
    cover = f"{path}/cover"

    def upload(color, expected):
        return client.put(cover, params={"expected_cover_id": expected}, files={
            "file": ("cover.png", _cover_png(color), "image/png"),
        })

    original = upload("blue", "none")
    assert original.status_code == 200
    original_id = original.json()["cover_id"]
    assert original.json()["original_sha256"] == sha256(_cover_png("blue")).hexdigest()
    first_read = client.get(f"{cover}/thumbnail", params={"expected_cover_id": original_id})
    assert first_read.status_code == 200
    assert first_read.headers["X-Book-Cover-Id"] == original_id

    replaced = upload("green", original_id)
    assert replaced.status_code == 200
    replacement_id = replaced.json()["cover_id"]
    assert replacement_id != original_id
    for result in (
        client.get(f"{cover}/large", params={"expected_cover_id": original_id}),
        client.delete(cover, params={"expected_cover_id": original_id}),
        upload("red", original_id),
    ):
        assert result.status_code == 409
        assert result.json()["detail"]["code"] == "BOOKMANAGER_COVER_CHANGED"
        assert result.json()["detail"]["current_cover_id"] == replacement_id
    assert upload("green", original_id).json()["cover_id"] == replacement_id
    assert client.get(path).json()["cover"] == replaced.json()
    assert len(list((root / "original").iterdir())) == 1
    assert client.get(f"{cover}/large").headers["X-Book-Cover-Id"] == replacement_id

    assert client.delete(cover, params={"expected_cover_id": replacement_id}).status_code == 204
    already_gone = client.delete(cover, params={"expected_cover_id": replacement_id})
    assert already_gone.status_code == 404
    assert already_gone.json()["detail"]["code"] == "BOOKMANAGER_COVER_NOT_FOUND"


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
    fk, = [
        key for key in inspect(migrated_engine).get_foreign_keys("bookmanager_books")
        if key["constrained_columns"] == ["series_id"]
    ]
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
    assert edited["isbn"] is None and edited["tags"] == []
    assert client.get(f"{BASE}/books").json() == [edited]
    assert client.get(f"{path}/deletion-eligibility").json()["can_delete"] is False
    assert client.delete(path).status_code == 204
    removed = client.get(path).json()
    assert removed["is_owned"] is False and removed["unowned_at"].endswith("Z")
    assert client.delete(path).status_code == 204
    assert client.get(path).json() == removed
    assert client.get(f"{BASE}/books").json() == []
    assert client.get(f"{BASE}/books", params={"ownership": "all"}).json() == [removed]

    eligibility = client.get(f"{path}/deletion-eligibility").json()
    assert eligibility["can_delete"] is True and eligibility["reading_record_count"] == 0
    assert client.delete(f"{path}/permanent").status_code == 422
    confirm = {"confirm_book_id": book["id"], "expected_unowned_at": removed["unowned_at"]}
    assert client.delete(f"{path}/permanent", params={**confirm, "confirm_book_id": book["id"] + 1}).status_code == 422
    stale = client.delete(
        f"{path}/permanent", params={**confirm, "expected_unowned_at": "2020-01-01T00:00:00Z"},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "BOOKMANAGER_DELETE_CONFIRMATION_STALE"
    assert client.delete(f"{path}/permanent", params=confirm).status_code == 204
    assert client.get(path).status_code == 404
    assert client.get(f"{BASE}/books", params={"ownership": "all"}).json() == []
    assert len(client.get(f"{BASE}/series").json()) == 2


def test_isbn_check_duplicate_and_tag_patch(client):
    iso = "9780306406157"
    books = f"{BASE}/books"
    check = f"{books}/isbn-check"
    assert client.get(check, params={"isbn": "0-306-40615-2"}).json() == {
        "isbn": iso, "exists": False, "book_id": None, "is_owned": None,
    }
    response = client.post(f"{BASE}/books", json={
        "title": "등록", "isbn": "0-306-40615-2", "tags": ["SF", " sf ", "엔지니어링"],
    })
    assert response.status_code == 201
    book = response.json()
    assert book["isbn"] == iso and book["tags"] == ["SF", "엔지니어링"]
    path = f"{books}/{book['id']}"

    other = client.post(books, json={"title": "ISBN 없음"}).json()
    bad = client.patch(f"{books}/{other['id']}", json={"isbn": iso})
    duplicate = client.post(books, json={"title": "중복", "isbn": iso})
    for conflict in (bad, duplicate):
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "BOOKMANAGER_ISBN_ALREADY_EXISTS"
    assert client.get(check, params={"isbn": iso, "exclude_book_id": book["id"]}).json()["exists"] is False
    assert client.patch(path, json={"title": "제목만 변경"}).json()["tags"] == book["tags"]
    assert client.patch(path, json={"tags": ["sF", "물리"]}).json()["tags"] == ["sF", "물리"]
    assert client.patch(path, json={"tags": []}).json()["tags"] == []
    assert client.delete(path).status_code == 204
    assert client.get(check, params={"isbn": iso}).json() == {
        "isbn": iso, "exists": True, "book_id": book["id"], "is_owned": False,
    }
    assert client.patch(path, json={"isbn": None}).json()["isbn"] is None


def test_shared_catalog_assignments_rename_and_deletion_policy(client):
    settings = f"{BASE}/catalog-settings"
    categories = f"{settings}/categories"
    tags = f"{settings}/tags"
    countries = f"{settings}/countries"
    category = client.post(categories, json={"name": "  소설  ", "sort_order": 5}).json()
    tag = client.post(tags, json={"name": "SF"}).json()
    country = next(row for row in client.get(countries).json() if row["name"] == "대한민국")
    assert client.post(countries, json={"name": " 대한민국 "}).status_code == 409
    custom_country = client.post(countries, json={"name": " 뉴질랜드 "})
    assert custom_country.status_code == 201 and custom_country.json()["name"] == "뉴질랜드"
    duplicate = client.post(tags, json={"name": " sf "})
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "BOOKMANAGER_CATALOG_NAME_EXISTS"

    created = client.post(f"{BASE}/books", json={
        "title": "공용 분류", "primary_category_id": category["id"],
        "tag_ids": [tag["id"]], "original_country_id": country["id"], "kdc_code": "810",
    })
    assert created.status_code == 201
    assert created.json()["original_country"] == "대한민국"
    assert created.json()["kdc_name"] == "한국문학"
    legacy = client.post(f"{BASE}/books", json={
        "title": "문자열 입력", "primary_category": "소설", "tags": ["sf"],
    }).json()
    assert legacy["primary_category_id"] == category["id"]
    assert legacy["tag_ids"] == [tag["id"]]
    assert legacy["tags"] == ["sf"]
    assert client.get(tags).json()[0]["book_count"] == 2
    book_path = f"{BASE}/books/{created.json()['id']}"
    legacy_path = f"{BASE}/books/{legacy['id']}"
    assert client.patch(f"{tags}/{tag['id']}", json={"name": "과학소설"}).status_code == 200
    assert client.patch(f"{categories}/{category['id']}", json={"name": "문학"}).status_code == 200
    for path in (book_path, legacy_path):
        renamed = client.get(path).json()
        assert renamed["tags"] == ["과학소설"] and renamed["primary_category"] == "문학"
    assert client.patch(book_path, json={"tag_ids": [tag["id"]], "tags": ["충돌"]}).status_code == 422

    assert client.patch(f"{tags}/{tag['id']}", json={"is_active": False}).status_code == 200
    assert client.get(tags).json() == []
    assert client.get(tags, params={"include_inactive": True}).json()[0]["book_count"] == 2
    assert client.patch(book_path, json={"tag_ids": [tag["id"]]}).status_code == 200
    rejected = client.post(f"{BASE}/books", json={"title": "새 책", "tags": ["과학소설"]})
    assert rejected.status_code == 409
    assert rejected.json()["detail"]["code"] == "BOOKMANAGER_CATALOG_INACTIVE"

    assert client.delete(book_path).status_code == 204
    assert client.get(f"{tags}/{tag['id']}/deletion-eligibility").json() == {
        "can_delete": False, "book_count": 2,
    }
    assert client.delete(f"{tags}/{tag['id']}").status_code == 409
    assert client.patch(book_path, json={"tag_ids": []}).status_code == 200
    assert client.patch(legacy_path, json={"tags": []}).status_code == 200
    assert client.delete(f"{tags}/{tag['id']}").status_code == 204


def test_kdc_parent_disable_preserves_saved_books_and_own_child_state(client):
    kdc = f"{BASE}/catalog-settings/kdc"
    books = f"{BASE}/books"
    rows = client.get(kdc).json()
    by_code = {row["code"]: row for row in rows}
    assert len(rows) == len(by_code) == 887
    assert len([row for row in rows if row["parent_code"] is None]) == 10
    assert by_code["810"]["parent_code"] == "800"
    assert by_code["813"]["parent_code"] == "810"
    first = client.post(books, json={"title": "기존 도서", "kdc_code": "813"}).json()
    assert client.patch(f"{kdc}/800", json={"is_active": False}).status_code == 200
    assert not any(row["code"] in {"810", "813"} for row in client.get(kdc).json())
    inactive = {row["code"]: row for row in client.get(kdc, params={"include_inactive": True}).json()}
    for code in ("810", "813"):
        assert inactive[code]["is_active"] is True and inactive[code]["effective_is_active"] is False
        assert client.post(books, json={"title": "새 도서", "kdc_code": code}).status_code == 409
    assert client.patch(f"{kdc}/813", json={"is_active": True}).json()["effective_is_active"] is False
    assert client.get(f"{books}/{first['id']}").json()["kdc_code"] == "813"
    assert client.patch(f"{books}/{first['id']}", json={"kdc_code": "813"}).status_code == 200
    assert client.post(books, json={"title": "미확인 코드", "kdc_code": "002"}).status_code == 404
    assert client.patch(f"{kdc}/810", json={"is_active": False}).status_code == 200
    assert client.patch(f"{kdc}/800", json={"is_active": True}).status_code == 200
    assert not any(row["code"] in {"810", "813"} for row in client.get(kdc).json())
    assert client.patch(f"{kdc}/810", json={"is_active": True}).json()["effective_is_active"] is True
    assert any(row["code"] == "813" for row in client.get(kdc).json())


def test_catalog_seed_preserves_existing_settings_and_is_repeatable(postgresql_engine, migration_engine_factory):
    create_legacy_schema(postgresql_engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade("20261216_0025"))
    with postgresql_engine.begin() as connection:
        country_id = connection.execute(text(
            "INSERT INTO bookmanager_original_countries (name, name_key, is_active, sort_order) "
            "VALUES ('대한민국', '대한민국', false, 42) RETURNING id"
        )).scalar_one()
        custom_id = connection.execute(text(
            "INSERT INTO bookmanager_original_countries (name, name_key, sort_order) "
            "VALUES ('뉴질랜드', '뉴질랜드', 12) RETURNING id"
        )).scalar_one()
        connection.execute(text(
            "UPDATE bookmanager_kdc_classifications SET is_active = false WHERE code IN ('800', '810')"
        ))
        connection.execute(text(
            "INSERT INTO bookmanager_kdc_classifications (code, name, parent_code, is_active) "
            "VALUES ('812', '기존 표목', '810', false)"
        ))
        connection.execute(text(
            "INSERT INTO bookmanager_books (title, original_country_id, kdc_code) "
            "VALUES ('Existing', :country_id, '810')"
        ), {"country_id": country_id})
        old_kdc = connection.execute(text(
            "SELECT code, name, parent_code, is_active FROM bookmanager_kdc_classifications ORDER BY code"
        )).all()

    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))
    seed = import_module("migrations.versions.20261217_0026_bookmanager_catalog_seed")
    with postgresql_engine.begin() as connection:
        country_query = text(
            "SELECT id, name, name_key, is_active, sort_order FROM bookmanager_original_countries ORDER BY id"
        )
        kdc_query = text(
            "SELECT code, name, parent_code, is_active FROM bookmanager_kdc_classifications ORDER BY code"
        )
        country_rows = connection.execute(country_query).all()
        kdc_rows = connection.execute(kdc_query).all()
        assert len(country_rows) == 17
        assert {row.name for row in country_rows} == {*seed._COUNTRIES, "뉴질랜드"}
        assert (country_id, "대한민국", "대한민국", False, 42) in country_rows
        assert (custom_id, "뉴질랜드", "뉴질랜드", True, 12) in country_rows
        assert len(kdc_rows) == 887
        assert all(row in kdc_rows for row in old_kdc)
        assert ("813", "810", True) in [
            (row.code, row.parent_code, row.is_active) for row in kdc_rows
        ]
        assert connection.execute(text(
            "SELECT original_country_id, kdc_code FROM bookmanager_books WHERE title = 'Existing'"
        )).one() == (country_id, "810")
        seed._seed_catalogs(connection)
        assert connection.execute(country_query).all() == country_rows
        assert connection.execute(kdc_query).all() == kdc_rows


def test_catalog_seed_rejects_conflicting_existing_parent_before_inserting(
    postgresql_engine, migration_engine_factory,
):
    create_legacy_schema(postgresql_engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade("20261216_0025"))
    seed = import_module("migrations.versions.20261217_0026_bookmanager_catalog_seed")
    with postgresql_engine.begin() as connection:
        connection.execute(text(
            "UPDATE bookmanager_kdc_classifications SET parent_code = '900' WHERE code = '810'"
        ))
        with pytest.raises(RuntimeError, match="Existing KDC parent differs"):
            seed._seed_catalogs(connection)
        assert connection.execute(text("SELECT count(*) FROM bookmanager_original_countries")).scalar_one() == 0
        assert connection.execute(text("SELECT count(*) FROM bookmanager_kdc_classifications")).scalar_one() == 13


def test_concurrent_isbn_registration_allows_only_one_book(migrated_engine):
    barrier = Barrier(2)

    def register(isbn):
        with Session(migrated_engine) as session:
            barrier.wait(timeout=5)
            try:
                BookManagerService(session).create_book(BookCreate(title="Concurrent", isbn=isbn))
            except HTTPException as exc:
                assert exc.detail["code"] == "BOOKMANAGER_ISBN_ALREADY_EXISTS"
                return exc.status_code
            return 201

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(register, ["9780306406157", "0-306-40615-2"])) == [201, 409]


def test_revision_preserves_prior_catalog_rows(postgresql_engine, migration_engine_factory):
    create_legacy_schema(postgresql_engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade("20261214_0022"))
    with postgresql_engine.begin() as connection:
        book_id = connection.execute(text(
            "INSERT INTO bookmanager_books (title, unowned_at) "
            "VALUES ('Existing', now()) RETURNING id"
        )).scalar_one()
        before = connection.execute(text(
            "SELECT title, unowned_at FROM bookmanager_books WHERE id = :book_id"
        ), {"book_id": book_id}).one()
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))
    with postgresql_engine.connect() as connection:
        assert connection.execute(text("SELECT version_num FROM public.alembic_version")).scalar_one() == REVISION
        after = connection.execute(text(
            "SELECT title, unowned_at, isbn FROM bookmanager_books WHERE id = :book_id"
        ), {"book_id": book_id}).one()
        assert tuple(after) == (*before, None)
        inspector = inspect(connection)
        assert {
            fk["referred_table"]: fk["options"]["ondelete"]
            for fk in inspector.get_foreign_keys("bookmanager_reading_records")
        } == {"bookmanager_books": "RESTRICT", "bookmanager_profiles": "RESTRICT"}


def test_classification_migration_links_legacy_names_without_rewriting_them(
    postgresql_engine, migration_engine_factory,
):
    create_legacy_schema(postgresql_engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade("20261215_0023"))
    with postgresql_engine.begin() as connection:
        ids = connection.execute(text(
            "INSERT INTO bookmanager_books (title, primary_category) "
            "VALUES ('First', '  Fiction  '), ('Second', 'fiction') RETURNING id"
        )).scalars().all()
        connection.execute(text(
            "INSERT INTO bookmanager_book_tags (book_id, tag_key, name) "
            "VALUES (:first, 'sf', 'SF'), (:second, 'sf', 'sf')"
        ), {"first": ids[0], "second": ids[1]})

    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REVISION))

    with postgresql_engine.connect() as connection:
        books = connection.execute(text(
            "SELECT primary_category, primary_category_id, original_country_id, kdc_code "
            "FROM bookmanager_books ORDER BY id"
        )).all()
        tags = connection.execute(text(
            "SELECT name, tag_id FROM bookmanager_book_tags ORDER BY book_id"
        )).all()
        assert [row.primary_category for row in books] == ["  Fiction  ", "fiction"]
        assert books[0].primary_category_id == books[1].primary_category_id is not None
        assert all(row.original_country_id is None and row.kdc_code is None for row in books)
        assert [row.name for row in tags] == ["SF", "sf"]
        assert tags[0].tag_id == tags[1].tag_id is not None


def test_reading_records_are_profile_scoped_and_protect_removed_book(client):
    profile = client.get(f"{BASE}/profiles").json()[0]
    other = client.post(f"{BASE}/profiles", json={"name": "다른 프로필"}).json()
    book = client.post(f"{BASE}/books", json={"title": "함께 읽는 책"}).json()
    book_path = f"{BASE}/books/{book['id']}"
    base = f"{BASE}/profiles/{profile['id']}/reading-records"
    path = f"{base}/{book['id']}"
    other_path = f"{BASE}/profiles/{other['id']}/reading-records/{book['id']}"
    assert client.get(path).json()["created_at"] is None
    assert client.get(base).json() == []
    assert client.patch(path, json={"is_read": True}).status_code == 422
    assert client.patch(path, json={"rating": 6}).status_code == 422
    read = client.patch(
        path, json={"is_read": True, "read_on": "2026-12-15", "rating": 4, "review": " 메모 "},
    ).json()
    assert read["is_read"] is True and read["read_on"] == "2026-12-15"
    assert read["rating"] == 4 and read["review"] == "메모"
    assert client.get(base).json() == [read]
    assert client.get(other_path).json()["is_read"] is False
    unread = client.patch(path, json={"is_read": False, "rating": None}).json()
    assert unread["rating"] is None and unread["review"] == "메모"
    assert unread["read_on"] == read["read_on"]
    assert client.delete(f"{BASE}/profiles/{profile['id']}").status_code == 204
    assert client.get(path).json() == unread
    assert client.patch(path, json={"review": None}).status_code == 409

    assert client.delete(book_path).status_code == 204
    eligibility = client.get(f"{book_path}/deletion-eligibility").json()
    assert eligibility["reason"] == "BOOKMANAGER_BOOK_HAS_READING_RECORDS"
    assert eligibility["reading_record_count"] == 1
    blocked = client.delete(f"{book_path}/permanent", params={
        "confirm_book_id": book["id"], "expected_unowned_at": eligibility["unowned_at"],
    })
    assert blocked.status_code == 409
    assert client.get(path).json() == unread


def test_book_family_reading_records_include_unrecorded_profiles_without_writes(client, migrated_engine):
    first = client.get(f"{BASE}/profiles").json()[0]
    second = client.post(f"{BASE}/profiles", json={"name": "두 번째"}).json()
    third = client.post(f"{BASE}/profiles", json={"name": "세 번째"}).json()
    book_id = client.post(f"{BASE}/books", json={"title": "공유 도서"}).json()["id"]
    other_book_id = client.post(f"{BASE}/books", json={"title": "다른 도서"}).json()["id"]
    path = f"{BASE}/books/{book_id}/reading-records"
    first_path = f"{BASE}/profiles/{first['id']}/reading-records/{book_id}"
    second_path = f"{BASE}/profiles/{second['id']}/reading-records/{book_id}"
    third_path = f"{BASE}/profiles/{third['id']}/reading-records/{book_id}"

    first_saved = client.patch(first_path, json={
        "is_read": True, "read_on": "2026-12-15", "rating": 5, "review": "첫 서평",
    })
    second_saved = client.patch(second_path, json={
        "is_read": False, "read_on": "2026-12-16", "rating": 3, "review": "두 번째 서평",
    })
    assert first_saved.status_code == second_saved.status_code == 200
    # A record for a different book must not remove or populate the third profile.
    assert client.patch(f"{BASE}/profiles/{third['id']}/reading-records/{other_book_id}", json={
        "is_read": True, "read_on": "2026-12-17", "rating": 4, "review": "다른 책 서평",
    }).status_code == 200

    snapshot = text("SELECT * FROM bookmanager_reading_records ORDER BY profile_id, book_id")
    with migrated_engine.connect() as connection:
        before = connection.execute(snapshot).all()

    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(migrated_engine, "before_cursor_execute", capture)
    try:
        response = client.get(path)
    finally:
        event.remove(migrated_engine, "before_cursor_execute", capture)

    assert response.status_code == 200
    assert response.json() == {"book_id": book_id, "items": [
        {
            "profile_id": first["id"], "profile_name": first["name"], "profile_is_active": True,
            "is_read": True, "rating": 5, "read_on": "2026-12-15", "review": "첫 서평",
        },
        {
            "profile_id": second["id"], "profile_name": second["name"], "profile_is_active": True,
            "is_read": False, "rating": 3, "read_on": "2026-12-16", "review": "두 번째 서평",
        },
        {
            "profile_id": third["id"], "profile_name": third["name"], "profile_is_active": True,
            "is_read": False, "rating": None, "read_on": None, "review": None,
        },
    ]}
    # Allow the fixture's SET TIME ZONE, but only two application SELECTs.
    verbs = [statement.lstrip().split()[0].upper() for statement in statements]
    assert verbs.count("SELECT") == 2
    assert set(verbs) <= {"SELECT", "SET"}
    with migrated_engine.connect() as connection:
        assert connection.execute(snapshot).all() == before

    # The existing per-profile endpoints still return their original DTOs.
    assert client.get(first_path).json() == first_saved.json()
    assert client.get(second_path).json() == second_saved.json()
    assert client.get(f"{BASE}/profiles/{first['id']}/reading-records").json() == [first_saved.json()]
    assert client.get(third_path).json() == {
        "profile_id": third["id"], "book_id": book_id, "is_read": False,
        "read_on": None, "rating": None, "review": None, "created_at": None, "updated_at": None,
    }


def test_book_family_reading_records_inactive_profiles_and_unowned_book(client):
    active = client.get(f"{BASE}/profiles").json()[0]
    inactive = client.post(f"{BASE}/profiles", json={"name": "이전 프로필"}).json()
    inactive_without_record = client.post(f"{BASE}/profiles", json={"name": "기록 없음"}).json()
    book_id = client.post(f"{BASE}/books", json={"title": "제거된 도서"}).json()["id"]
    book_path = f"{BASE}/books/{book_id}"
    path = f"{book_path}/reading-records"
    assert client.patch(f"{BASE}/profiles/{inactive['id']}/reading-records/{book_id}", json={
        "is_read": True, "read_on": "2026-12-15", "rating": 4, "review": "보존할 서평",
    }).status_code == 200
    assert client.delete(f"{BASE}/profiles/{inactive['id']}").status_code == 204
    assert client.delete(f"{BASE}/profiles/{inactive_without_record['id']}").status_code == 204
    assert client.delete(book_path).status_code == 204
    assert client.get(book_path).json()["is_owned"] is False

    active_item = {
        "profile_id": active["id"], "profile_name": active["name"], "profile_is_active": True,
        "is_read": False, "rating": None, "read_on": None, "review": None,
    }
    default = client.get(path)
    assert default.status_code == 200
    assert default.json() == {"book_id": book_id, "items": [active_item]}
    assert client.get(path, params={"include_inactive": False}).json() == default.json()

    included = client.get(path, params={"include_inactive": True})
    assert included.status_code == 200
    assert included.json() == {"book_id": book_id, "items": [
        active_item,
        {
            "profile_id": inactive["id"], "profile_name": inactive["name"], "profile_is_active": False,
            "is_read": True, "rating": 4, "read_on": "2026-12-15", "review": "보존할 서평",
        },
        {
            "profile_id": inactive_without_record["id"], "profile_name": inactive_without_record["name"],
            "profile_is_active": False, "is_read": False, "rating": None, "read_on": None, "review": None,
        },
    ]}


def test_book_family_reading_records_rejects_missing_book(client):
    path = f"{BASE}/books/2147483647/reading-records"
    for include_inactive in (False, True):
        response = client.get(path, params={"include_inactive": include_inactive})
        assert response.status_code == 404
        assert response.json() == {"detail": "Book not found"}


def test_delete_reading_record_updates_statistics_and_preserves_other_profile(client):
    first_id = client.get(f"{BASE}/profiles").json()[0]["id"]
    second_id = client.post(f"{BASE}/profiles", json={"name": "가족"}).json()["id"]
    creation = client.post(f"{BASE}/books", json={"title": "공유 도서", "tags": ["SF"]})
    assert creation.status_code == 201
    book_id = creation.json()["id"]
    book_path = f"{BASE}/books/{book_id}"
    first_profile = f"{BASE}/profiles/{first_id}"
    second_profile = f"{BASE}/profiles/{second_id}"
    first_record = f"{first_profile}/reading-records/{book_id}"
    second_record = f"{second_profile}/reading-records/{book_id}"
    family = f"{BASE}/statistics/family"

    first = client.patch(first_record, json={
        "is_read": True, "read_on": "2026-01-14", "rating": 5, "review": "첫 기록",
    })
    second = client.patch(second_record, json={
        "is_read": True, "read_on": "2026-02-14", "rating": 4, "review": "보존할 기록",
    })
    assert first.status_code == second.status_code == 200
    assert client.get(family).json()["books_read"] == 2
    assert client.get(f"{family}/tags").json()["tagged_books"] == 2
    assert client.delete(book_path).status_code == 204

    deleted = client.delete(first_record)
    assert deleted.status_code == 204 and not deleted.content
    assert client.delete(first_record).status_code == 204
    assert client.get(first_record).json() == {
        "profile_id": first_id, "book_id": book_id, "is_read": False, "read_on": None,
        "rating": None, "review": None, "created_at": None, "updated_at": None,
    }
    assert client.get(f"{first_profile}/reading-records").json() == []
    assert client.get(second_record).json() == second.json()
    assert client.get(f"{first_profile}/statistics").json()["books_read"] == 0
    assert client.get(f"{first_profile}/statistics/tags").json()["items"] == []
    assert client.get(f"{second_profile}/statistics").json()["books_read"] == 1
    annual = client.get(family, params={"year": 2026}).json()
    assert (annual["books_read"], annual["unique_books_read"]) == (1, 1)
    assert annual["by_month"][:2] == [
        {"month": 1, "books_read": 0, "unique_books_read": 0},
        {"month": 2, "books_read": 1, "unique_books_read": 1},
    ]
    assert client.get(f"{family}/tags").json()["tagged_books"] == 1

    eligibility = client.get(f"{book_path}/deletion-eligibility").json()
    assert eligibility["reading_record_count"] == 1
    confirm = {"confirm_book_id": book_id, "expected_unowned_at": eligibility["unowned_at"]}
    blocked = client.delete(f"{book_path}/permanent", params=confirm)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "BOOKMANAGER_BOOK_HAS_READING_RECORDS"

    assert client.delete(second_record).status_code == 204
    eligibility = client.get(f"{book_path}/deletion-eligibility").json()
    assert eligibility["can_delete"] is True and eligibility["reading_record_count"] == 0
    assert client.get(family).json()["books_read"] == 0
    assert client.delete(f"{book_path}/permanent", params=confirm).status_code == 204


def test_delete_reading_record_rejects_missing_parents_and_inactive_profile(client):
    profile_id = client.get(f"{BASE}/profiles").json()[0]["id"]
    assert client.post(f"{BASE}/profiles", json={"name": "활성 유지"}).status_code == 201
    book_id = client.post(f"{BASE}/books", json={"title": "기록 보존"}).json()["id"]
    missing = 2_147_483_647
    profile_path = f"{BASE}/profiles/{profile_id}"
    record_path = f"{profile_path}/reading-records/{book_id}"

    response = client.delete(f"{profile_path}/reading-records/{missing}")
    assert response.status_code == 404
    assert response.json() == {"detail": "Book not found"}
    response = client.delete(f"{BASE}/profiles/{missing}/reading-records/{book_id}")
    assert response.status_code == 404
    assert response.json() == {"detail": "Profile not found"}

    saved = client.patch(record_path, json={"rating": 4, "review": "유지할 메모"})
    assert saved.status_code == 200
    assert client.delete(profile_path).status_code == 204
    blocked = client.delete(record_path)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "BOOKMANAGER_PROFILE_INACTIVE"
    assert client.get(record_path).json() == saved.json()


def test_monthly_and_weighted_tag_statistics_include_removed_books(client):
    profile_id = client.get(f"{BASE}/profiles").json()[0]["id"]
    profile_path = f"{BASE}/profiles/{profile_id}"
    books = [
        client.post(f"{BASE}/books", json={"title": title, "tags": tags}).json()
        for title, tags in [("A", ["SF", "모험"]), ("B", ["sf"]), ("C", [])]
    ]
    for book, day in zip(books, ("2026-12-01", "2026-11-29", "2025-12-04")):
        response = client.patch(f"{profile_path}/reading-records/{book['id']}", json={
            "is_read": True, "read_on": day,
        })
        assert response.status_code == 200
    assert client.delete(f"{BASE}/books/{books[0]['id']}").status_code == 204
    assert client.get(f"{profile_path}/statistics").json()["books_read"] == 3
    annual = client.get(f"{profile_path}/statistics", params={"year": 2026}).json()
    assert annual["books_read"] == 2 and len(annual["by_month"]) == 12
    assert annual["by_month"][10:] == [{"month": 11, "books_read": 1}, {"month": 12, "books_read": 1}]
    tagged = client.get(f"{profile_path}/statistics/tags", params={"year": 2026}).json()
    assert tagged["tagged_books"] == 2
    assert tagged["items"] == [
        {"tag": "SF", "book_count": 2, "weighted_books": 1.5, "percent_tenths": 750},
        {"tag": "모험", "book_count": 1, "weighted_books": 0.5, "percent_tenths": 250},
    ]


def test_family_statistics_count_active_profile_reads_and_distinct_books(client, migrated_engine):
    first = client.get(f"{BASE}/profiles").json()[0]["id"]
    second = client.post(f"{BASE}/profiles", json={"name": "가족 2"}).json()["id"]
    inactive = client.post(f"{BASE}/profiles", json={"name": "가족 3"}).json()["id"]
    books = f"{BASE}/books"
    shared = client.post(books, json={"title": "같이 읽은 책", "tags": ["SF", "모험"]}).json()["id"]
    older = client.post(books, json={"title": "작년에 읽은 책"}).json()["id"]
    excluded = client.post(books, json={"title": "비활성 프로필의 책", "tags": ["제외"]}).json()["id"]
    unread = client.post(books, json={"title": "읽지 않은 책", "tags": ["읽지 않음"]}).json()["id"]

    for profile_id, book_id, read_on, is_read in [
        (first, shared, "2026-01-15", True),
        (second, shared, "2026-02-15", True),
        (second, older, "2025-12-10", True),
        (inactive, excluded, "2026-03-15", True),
        (first, unread, "2026-03-10", False),
    ]:
        response = client.patch(
            f"{BASE}/profiles/{profile_id}/reading-records/{book_id}",
            json={"is_read": is_read, "read_on": read_on},
        )
        assert response.status_code == 200
    assert client.delete(f"{BASE}/profiles/{inactive}").status_code == 204
    assert client.delete(f"{books}/{shared}").status_code == 204

    path = f"{BASE}/statistics/family"
    filters = {"year": 2026, "profile_ids": str(inactive)}
    annual = client.get(path, params=filters).json()
    assert (annual["books_read"], annual["unique_books_read"]) == (2, 1)
    assert annual["by_month"] == [
        {"month": month, "books_read": int(month in {1, 2}), "unique_books_read": int(month in {1, 2})}
        for month in range(1, 13)
    ]
    assert client.get(path).json() == {
        "year": None, "books_read": 3, "unique_books_read": 2, "by_month": [],
    }
    assert client.get(f"{path}/tags", params=filters).json() == {
        "year": 2026,
        "tagged_books": 2,
        "items": [
            {"tag": "SF", "book_count": 2, "weighted_books": 1.0, "percent_tenths": 500},
            {"tag": "모험", "book_count": 2, "weighted_books": 1.0, "percent_tenths": 500},
        ],
    }
    # Personal history remains available without changing its existing contract.
    personal = client.get(f"{BASE}/profiles/{inactive}/statistics").json()
    assert personal == {"profile_id": inactive, "year": None, "books_read": 1, "by_month": []}

    # Set the existing state directly in the test fixture: no reactivation
    # endpoint is introduced by the family statistics change.
    with migrated_engine.begin() as connection:
        connection.execute(text(
            "UPDATE bookmanager_profiles SET deactivated_at = NULL WHERE id = :profile_id"
        ), {"profile_id": inactive})
    restored = client.get(path, params={"year": 2026}).json()
    assert (restored["books_read"], restored["unique_books_read"]) == (3, 2)
    assert client.get(f"{path}/tags", params={"year": 2026}).json()["tagged_books"] == 3


def test_reading_overview_scopes_ownership_and_period_aggregates_independently(client, migrated_engine):
    first = client.get(f"{BASE}/profiles").json()[0]["id"]
    second = client.post(f"{BASE}/profiles", json={"name": "가족"}).json()["id"]
    inactive = client.post(f"{BASE}/profiles", json={"name": "이전 가족"}).json()["id"]
    settings_path = f"{BASE}/catalog-settings"
    fiction = client.post(f"{settings_path}/categories", json={"name": "소설"}).json()["id"]
    history = client.post(f"{settings_path}/categories", json={"name": "역사"}).json()["id"]
    country_ids = {row["name"]: row["id"] for row in client.get(f"{settings_path}/countries").json()}
    korea, japan = country_ids["대한민국"], country_ids["일본"]

    def create(title, **fields):
        response = client.post(f"{BASE}/books", json={"title": title, **fields})
        assert response.status_code == 201
        return response.json()["id"]

    direct = create("직접 지정", primary_category_id=fiction, original_country_id=korea, kdc_code="800",
                    tags=["SF", "모험"])
    shared = create("공유 도서", primary_category_id=fiction, original_country_id=korea, kdc_code="813", tags=["SF"])
    removed = create("미소장 도서", primary_category_id=history, original_country_id=japan, kdc_code="820")
    inactive_only = create("비활성 프로필만 읽은 도서")
    no_class = create("미지정 도서")
    following_year = create("다음 해 도서", kdc_code="005")
    unread = create("안 읽음으로 저장한 도서")
    create("독서 기록 없는 신규 도서")

    updates = [
        (first, direct, "2025-12-31", 5, True),
        (second, direct, "2026-01-01", 3, True),
        (first, shared, "2026-01-01", 5, True),
        (second, shared, "2026-12-31", 1, True),
        (first, removed, "2026-12-31", 4, True),
        (inactive, inactive_only, "2026-06-01", 2, True),
        (first, no_class, "2026-07-01", None, True),
        (first, following_year, "2027-01-01", 2, True),
        (first, unread, "2026-07-02", 1, False),
    ]
    for profile_id, book_id, read_on, rating, is_read in updates:
        assert client.patch(f"{BASE}/profiles/{profile_id}/reading-records/{book_id}", json={
            "is_read": is_read, "read_on": read_on, "rating": rating,
        }).status_code == 200
    assert client.delete(f"{BASE}/profiles/{inactive}").status_code == 204
    assert client.delete(f"{BASE}/books/{removed}").status_code == 204
    for path in (f"categories/{fiction}", f"countries/{korea}", "kdc/800"):
        assert client.patch(f"{settings_path}/{path}", json={"is_active": False}).status_code == 200

    personal_path = f"{BASE}/profiles/{first}/statistics"
    family_path = f"{BASE}/statistics/family"
    params = {"year": 2026}
    personal = client.get(f"{personal_path}/overview", params=params)
    assert personal.status_code == 200
    assert personal.json()["profile_id"] == first
    assert personal.json()["rating_summary"] == {"rated_count": 2, "average_rating": 4.5}
    owned = {"owned_books": 7, "read_owned_books": 4, "unread_owned_books": 3}
    assert personal.json()["ownership_summary"] == owned
    assert personal.json()["kdc"]["unclassified_book_count"] == 1
    assert personal.json()["kdc"]["items"][0] == {
        "code": "800", "name": "문학", "parent_code": None, "direct_book_count": 0, "total_book_count": 2,
    }

    family = client.get(f"{family_path}/overview", params=params)
    assert family.status_code == 200
    assert family.json() == {
        "year": 2026,
        "ownership_summary": owned,
        "rating_summary": {"rated_count": 4, "average_rating": 3.25},
        "categories": [
            {"id": fiction, "name": "소설", "book_count": 3},
            {"id": history, "name": "역사", "book_count": 1},
            {"id": None, "name": None, "book_count": 1},
        ],
        "countries": [
            {"id": korea, "name": "대한민국", "book_count": 3},
            {"id": japan, "name": "일본", "book_count": 1},
            {"id": None, "name": None, "book_count": 1},
        ],
        "kdc": {
            "unclassified_book_count": 1,
            "items": [
                {"code": "800", "name": "문학", "parent_code": None, "direct_book_count": 1, "total_book_count": 4},
                {"code": "810", "name": "한국문학", "parent_code": "800", "direct_book_count": 0, "total_book_count": 2},
                {"code": "813", "name": "소 설", "parent_code": "810", "direct_book_count": 2, "total_book_count": 2},
                {"code": "820", "name": "중국문학", "parent_code": "800", "direct_book_count": 1, "total_book_count": 1},
            ],
        },
    }
    all_time = client.get(f"{family_path}/overview").json()
    assert all_time["year"] is None and all_time["ownership_summary"] == owned
    assert all_time["rating_summary"] == {"rated_count": 6, "average_rating": pytest.approx(20 / 6)}
    kdc_by_code = {item["code"]: item for item in all_time["kdc"]["items"]}
    assert kdc_by_code["005"]["parent_code"] == "000" and kdc_by_code["005"]["direct_book_count"] == 1
    assert kdc_by_code["000"]["direct_book_count"] == 0 and kdc_by_code["000"]["total_book_count"] == 1

    previous = client.get(f"{personal_path}/overview", params={"year": 2025}).json()
    assert previous["ownership_summary"] == owned
    assert previous["rating_summary"] == {"rated_count": 1, "average_rating": 5.0}
    former = client.get(f"{BASE}/profiles/{inactive}/statistics/overview", params=params).json()
    assert former["profile_id"] == inactive
    assert former["ownership_summary"] == {"owned_books": 7, "read_owned_books": 1, "unread_owned_books": 6}
    assert former["rating_summary"] == {"rated_count": 1, "average_rating": 2.0}

    original_personal = client.get(personal_path, params=params).json()
    assert original_personal == {
        "profile_id": first, "year": 2026, "books_read": 3,
        "by_month": [{"month": month, "books_read": int(month in (1, 7, 12))} for month in range(1, 13)],
    }
    original_family = client.get(family_path, params=params).json()
    assert original_family == {
        "year": 2026, "books_read": 5, "unique_books_read": 4,
        "by_month": [
            {
                "month": month, "books_read": {1: 2, 7: 1, 12: 2}.get(month, 0),
                "unique_books_read": {1: 2, 7: 1, 12: 2}.get(month, 0),
            }
            for month in range(1, 13)
        ],
    }
    assert client.get(f"{personal_path}/tags", params=params).json() == {
        "profile_id": first, "year": 2026, "tagged_books": 1,
        "items": [{"tag": "SF", "book_count": 1, "weighted_books": 1.0, "percent_tenths": 1000}],
    }
    assert client.get(f"{family_path}/tags", params=params).json() == {
        "year": 2026, "tagged_books": 3,
        "items": [
            {"tag": "SF", "book_count": 3, "weighted_books": 2.5, "percent_tenths": 833},
            {"tag": "모험", "book_count": 1, "weighted_books": 0.5, "percent_tenths": 167},
        ],
    }

    statements = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement.lstrip().split()[0].upper())

    event.listen(migrated_engine, "before_cursor_execute", capture)
    try:
        assert client.get(f"{family_path}/overview", params=params).json() == family.json()
    finally:
        event.remove(migrated_engine, "before_cursor_execute", capture)
    # Ignore the fixture's SET TIME ZONE. Queries are bounded independently of
    # the number of reading records and KDC nodes and perform no writes.
    assert statements.count("SELECT") == 3
    assert set(statements) <= {"SELECT", "SET"}


def test_reading_overview_empty_unrated_and_legacy_classification(client, migrated_engine):
    profile_id = client.get(f"{BASE}/profiles").json()[0]["id"]
    personal_path = f"{BASE}/profiles/{profile_id}/statistics/overview"
    family_path = f"{BASE}/statistics/family/overview"
    empty = {
        "year": None,
        "ownership_summary": {"owned_books": 0, "read_owned_books": 0, "unread_owned_books": 0},
        "rating_summary": {"rated_count": 0, "average_rating": None},
        "categories": [], "countries": [], "kdc": {"unclassified_book_count": 0, "items": []},
    }
    assert client.get(family_path).json() == empty
    assert client.get(personal_path).json() == {**empty, "profile_id": profile_id}
    missing = client.get(f"{BASE}/profiles/2147483647/statistics/overview")
    assert missing.status_code == 404 and missing.json() == {"detail": "Profile not found"}
    for path in (personal_path, family_path):
        for year in (0, 9999):
            assert client.get(path, params={"year": year}).status_code == 422
        for year in (1, 9998):
            assert client.get(path, params={"year": year}).status_code == 200

    legacy_book, blank_book, unrecorded_book = [
        client.post(f"{BASE}/books", json={"title": title}).json()["id"]
        for title in ("기존 도서", "미분류 도서", "신규 도서")
    ]
    with migrated_engine.begin() as connection:
        connection.execute(text(
            "UPDATE bookmanager_books SET primary_category = '  Legacy  ' WHERE id = :book_id"
        ), {"book_id": legacy_book})
    assert client.get(personal_path).json()["ownership_summary"] == {
        "owned_books": 3, "read_owned_books": 0, "unread_owned_books": 3,
    }
    for book_id in (legacy_book, blank_book):
        assert client.patch(f"{BASE}/profiles/{profile_id}/reading-records/{book_id}", json={
            "is_read": True, "read_on": "2026-04-12",
        }).status_code == 200

    read = client.get(personal_path).json()
    assert read["ownership_summary"] == {"owned_books": 3, "read_owned_books": 2, "unread_owned_books": 1}
    assert read["rating_summary"] == empty["rating_summary"]
    assert read["categories"] == [
        {"id": None, "name": "Legacy", "book_count": 1},
        {"id": None, "name": None, "book_count": 1},
    ]
    assert read["countries"] == [{"id": None, "name": None, "book_count": 2}]
    assert read["kdc"] == {"unclassified_book_count": 2, "items": []}
    assert client.get(family_path, params={"year": 2025}).json() == {
        **empty, "year": 2025, "ownership_summary": read["ownership_summary"],
    }
    assert client.get(f"{BASE}/profiles/{profile_id}/reading-records/{unrecorded_book}").json()["created_at"] is None
    assert len(client.get(f"{BASE}/profiles/{profile_id}/reading-records").json()) == 2


def test_recommendations_are_idempotent_and_independent_of_reading_records(client):
    first = client.get(f"{BASE}/profiles").json()[0]
    second = client.post(f"{BASE}/profiles", json={"name": "가족"}).json()
    book = client.post(f"{BASE}/books", json={"title": "추천 도서"}).json()
    book_id = book["id"]
    first_recommend = f"{BASE}/profiles/{first['id']}/recommendations/{book_id}"
    second_recommend = f"{BASE}/profiles/{second['id']}/recommendations/{book_id}"
    book_recommend = f"{BASE}/books/{book_id}/recommendations"
    first_reading = f"{BASE}/profiles/{first['id']}/reading-records/{book_id}"

    # Recommendation requires neither a reading record nor a rating.
    created = client.put(first_recommend)
    assert created.status_code == 200
    saved = created.json()
    assert saved == {"profile_id": first["id"], "book_id": book_id, "created_at": saved["created_at"]}
    assert saved["created_at"].endswith("Z")
    assert client.put(first_recommend).json() == saved
    other = client.put(second_recommend)
    assert other.status_code == 200
    first_item = {
        "profile_id": first["id"], "profile_name": first["name"],
        "profile_is_active": True, "created_at": saved["created_at"],
    }
    second_item = {
        "profile_id": second["id"], "profile_name": second["name"],
        "profile_is_active": True, "created_at": other.json()["created_at"],
    }
    both = {"book_id": book_id, "recommendation_count": 2, "items": [first_item, second_item]}
    assert client.get(book_recommend).json() == both
    assert client.get(f"{BASE}/profiles/{first['id']}/recommendations").json() == [
        {"book": book, "created_at": saved["created_at"]},
    ]
    assert client.get(first_reading).json()["created_at"] is None
    assert client.get(f"{BASE}/statistics/family").json()["books_read"] == 0

    assert client.patch(first_reading, json={
        "is_read": True, "read_on": "2026-12-15", "rating": 5, "review": "서평",
    }).status_code == 200
    assert client.patch(first_reading, json={"is_read": False, "rating": None, "review": None}).status_code == 200
    assert client.delete(first_reading).status_code == 204
    assert client.get(book_recommend).json() == both
    # The recommendation uses the current profile name, not a snapshot.
    assert client.patch(f"{BASE}/profiles/{second['id']}", json={"name": "새 이름"}).status_code == 200
    second_item["profile_name"] = "새 이름"
    assert client.get(book_recommend).json() == both

    reading = client.patch(first_reading, json={"rating": 2, "review": "보존할 서평"}).json()
    assert client.delete(first_recommend).status_code == 204
    assert client.delete(first_recommend).status_code == 204
    assert client.get(first_reading).json() == reading
    assert client.get(book_recommend).json() == {"book_id": book_id, "recommendation_count": 1, "items": [second_item]}
    assert client.get(f"{BASE}/profiles/{first['id']}/recommendations").json() == []


def test_recommendations_concurrent_registration_retains_one_timestamp(client, migrated_engine):
    profile_id = client.get(f"{BASE}/profiles").json()[0]["id"]
    book_id = client.post(f"{BASE}/books", json={"title": "Concurrent recommendation"}).json()["id"]
    barrier = Barrier(2)

    def recommend():
        with Session(migrated_engine) as session:
            barrier.wait(timeout=5)
            return BookRecommendationService(session).recommend(profile_id, book_id).model_dump()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(recommend) for _ in range(2)]
        first, second = [future.result(timeout=15) for future in futures]
    assert first == second
    with migrated_engine.connect() as connection:
        assert connection.execute(text(
            "SELECT profile_id, book_id, created_at FROM bookmanager_book_recommendations"
        )).all() == [(profile_id, book_id, first["created_at"])]


def test_recommendations_preserve_inactive_and_unowned_records(client):
    first = client.get(f"{BASE}/profiles").json()[0]
    inactive = client.post(f"{BASE}/profiles", json={"name": "이전 프로필"}).json()
    other = client.post(f"{BASE}/profiles", json={"name": "다른 가족"}).json()
    book_id = client.post(f"{BASE}/books", json={"title": "미소장 전환"}).json()["id"]
    book_path = f"{BASE}/books/{book_id}"
    first_path = f"{BASE}/profiles/{first['id']}/recommendations/{book_id}"
    inactive_path = f"{BASE}/profiles/{inactive['id']}/recommendations/{book_id}"
    other_path = f"{BASE}/profiles/{other['id']}/recommendations/{book_id}"
    saved = client.put(first_path).json()
    old = client.put(inactive_path).json()
    assert client.delete(f"{BASE}/profiles/{inactive['id']}").status_code == 204
    for response in (client.put(inactive_path), client.delete(inactive_path)):
        assert response.status_code == 409
        assert response.json()["detail"]["code"] == "BOOKMANAGER_PROFILE_INACTIVE"

    assert client.delete(book_path).status_code == 204
    assert client.put(first_path).json() == saved  # Replay is not a new registration.
    blocked = client.put(other_path)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "BOOKMANAGER_BOOK_MUST_BE_OWNED"
    default = client.get(f"{book_path}/recommendations").json()
    assert default["recommendation_count"] == 1
    assert default["items"][0]["profile_id"] == first["id"]
    included = client.get(f"{book_path}/recommendations", params={"include_inactive": True}).json()
    assert included["recommendation_count"] == 2
    assert included["items"][1] == {
        "profile_id": inactive["id"], "profile_name": inactive["name"],
        "profile_is_active": False, "created_at": old["created_at"],
    }
    personal = client.get(f"{BASE}/profiles/{inactive['id']}/recommendations").json()
    assert personal == [{"book": client.get(book_path).json(), "created_at": old["created_at"]}]
    assert personal[0]["book"]["is_owned"] is False
    assert client.get(f"{BASE}/recommendations").json()["total_count"] == 0

    assert client.patch(f"{book_path}/ownership", json={"is_owned": True}).status_code == 200
    family_item, = client.get(f"{BASE}/recommendations").json()["items"]
    assert family_item["recommendation_count"] == 1
    assert family_item["latest_recommended_at"] == saved["created_at"]
    assert client.get(f"{book_path}/recommendations", params={"include_inactive": True}).json() == included
    assert client.delete(book_path).status_code == 204
    assert client.delete(first_path).status_code == 204  # Cancellation remains allowed when unowned.
    assert client.patch(f"{book_path}/ownership", json={"is_owned": True}).status_code == 200
    assert client.get(f"{BASE}/recommendations").json()["items"] == []  # Inactive-only recommendations are excluded.
    assert client.put(other_path).status_code == 200
    assert client.get(f"{book_path}/recommendations", params={"include_inactive": True}).json()["recommendation_count"] == 2


def test_recommendations_family_ranking_and_pagination(client, migrated_engine):
    first = client.get(f"{BASE}/profiles").json()[0]["id"]
    second = client.post(f"{BASE}/profiles", json={"name": "가족"}).json()["id"]
    inactive = client.post(f"{BASE}/profiles", json={"name": "비활성"}).json()["id"]
    family = f"{BASE}/recommendations"
    assert client.get(family).json() == {"page": 1, "page_size": 20, "total_count": 0, "items": []}
    popular, newer_a, newer_b, older, inactive_only, unowned = [
        client.post(f"{BASE}/books", json={"title": name}).json()["id"]
        for name in ("인기", "동일 시각 A", "동일 시각 B", "오래된", "비활성만", "미소장")
    ]
    recommendations = [
        (first, popular, 1), (second, popular, 2),
        (first, newer_a, 4), (second, newer_b, 4), (first, older, 3),
        (inactive, older, 6), (inactive, inactive_only, 6), (second, unowned, 7),
    ]
    for profile_id, book_id, _ in recommendations:
        assert client.put(f"{BASE}/profiles/{profile_id}/recommendations/{book_id}").status_code == 200
    with migrated_engine.begin() as connection:
        for profile_id, book_id, hour in recommendations:
            connection.execute(text(
                "UPDATE bookmanager_book_recommendations SET created_at = CAST(:created_at AS timestamptz) "
                "WHERE profile_id = :profile_id AND book_id = :book_id"
            ), {"profile_id": profile_id, "book_id": book_id, "created_at": f"2026-12-23T{hour:02}:00:00Z"})
    assert client.delete(f"{BASE}/profiles/{inactive}").status_code == 204
    assert client.delete(f"{BASE}/books/{unowned}").status_code == 204

    page1 = client.get(family, params={"page": 1, "page_size": 2}).json()
    page2 = client.get(family, params={"page": 2, "page_size": 2}).json()
    assert (page1["page"], page2["page"], page1["page_size"], page2["page_size"]) == (1, 2, 2, 2)
    assert page1["total_count"] == page2["total_count"] == 4
    items = page1["items"] + page2["items"]
    assert [item["book"]["id"] for item in items] == [popular, newer_a, newer_b, older]
    assert [item["recommendation_count"] for item in items] == [2, 1, 1, 1]
    assert [item["latest_recommended_at"] for item in items] == [
        "2026-12-23T02:00:00Z", "2026-12-23T04:00:00Z", "2026-12-23T04:00:00Z", "2026-12-23T03:00:00Z",
    ]
    for item in items:
        book_id = item["book"]["id"]
        assert item["book"] == client.get(f"{BASE}/books/{book_id}").json()
        assert item["recommended_by"] == client.get(f"{BASE}/books/{book_id}/recommendations").json()["items"]
    assert client.get(family, params={"page": 3, "page_size": 2}).json() == {
        "page": 3, "page_size": 2, "total_count": 4, "items": [],
    }
    assert client.get(family, params={"page": 0}).status_code == 422
    assert client.get(family, params={"page_size": 51}).status_code == 422


def test_recommendations_permanent_book_deletion_keeps_existing_guards(client, migrated_engine):
    first = client.get(f"{BASE}/profiles").json()[0]["id"]
    second = client.post(f"{BASE}/profiles", json={"name": "가족"}).json()["id"]
    book_id = client.post(f"{BASE}/books", json={"title": "삭제 대상"}).json()["id"]
    other_book = client.post(f"{BASE}/books", json={"title": "보존 대상"}).json()["id"]
    path = f"{BASE}/books/{book_id}"
    for profile_id, target in ((first, book_id), (second, book_id), (first, other_book)):
        assert client.put(f"{BASE}/profiles/{profile_id}/recommendations/{target}").status_code == 200
    assert client.get(f"{path}/deletion-eligibility").json()["reason"] == "BOOKMANAGER_BOOK_MUST_BE_UNOWNED"
    reading = f"{BASE}/profiles/{first}/reading-records/{book_id}"
    assert client.patch(reading, json={"rating": 4}).status_code == 200
    assert client.delete(path).status_code == 204
    eligibility = client.get(f"{path}/deletion-eligibility").json()
    params = {"confirm_book_id": book_id, "expected_unowned_at": eligibility["unowned_at"]}
    blocked = client.delete(f"{path}/permanent", params=params)
    assert blocked.status_code == 409
    assert blocked.json()["detail"]["code"] == "BOOKMANAGER_BOOK_HAS_READING_RECORDS"
    assert client.get(f"{path}/recommendations").json()["recommendation_count"] == 2
    assert client.delete(reading).status_code == 204
    assert client.delete(f"{BASE}/profiles/{second}").status_code == 204
    assert client.get(f"{path}/deletion-eligibility").json()["can_delete"] is True
    stale = client.delete(f"{path}/permanent", params={**params, "expected_unowned_at": "2020-01-01T00:00:00Z"})
    assert stale.status_code == 409
    assert client.get(f"{path}/recommendations", params={"include_inactive": True}).json()["recommendation_count"] == 2
    assert client.delete(f"{path}/permanent", params=params).status_code == 204
    assert client.get(f"{path}/recommendations").status_code == 404
    with migrated_engine.connect() as connection:
        assert connection.execute(text(
            "SELECT profile_id, book_id FROM bookmanager_book_recommendations"
        )).all() == [(first, other_book)]


def test_recommendations_missing_book_or_profile_return_404(client):
    profile_id = client.get(f"{BASE}/profiles").json()[0]["id"]
    book_id = client.post(f"{BASE}/books", json={"title": "도서"}).json()["id"]
    missing = 2_147_483_647
    for target, expected in (
        (f"{BASE}/profiles/{profile_id}/recommendations/{missing}", "Book not found"),
        (f"{BASE}/profiles/{missing}/recommendations/{book_id}", "Profile not found"),
    ):
        for method in (client.put, client.delete):
            response = method(target)
            assert response.status_code == 404 and response.json() == {"detail": expected}
    assert client.get(f"{BASE}/books/{missing}/recommendations").status_code == 404
    assert client.get(f"{BASE}/profiles/{missing}/recommendations").status_code == 404


def test_family_statistics_return_zeroes_for_empty_year(client):
    path = f"{BASE}/statistics/family"
    assert client.get(path, params={"year": 0}).status_code == 422
    assert client.get(path, params={"year": 2026}).json() == {
        "year": 2026, "books_read": 0, "unique_books_read": 0,
        "by_month": [
            {"month": month, "books_read": 0, "unique_books_read": 0} for month in range(1, 13)
        ],
    }
    assert client.get(f"{path}/tags", params={"year": 2026}).json() == {
        "year": 2026, "tagged_books": 0, "items": [],
    }
