from contextlib import nullcontext
from datetime import date, datetime, timezone
from unittest.mock import Mock
from uuid import UUID

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.kbl import game_notifications
from app.kbl.fcm import FcmMulticastResult, FcmTargetFailure
from app.kbl.models import KblDeviceInstallation
from app.kbl.repositories import KblRepository


def _fid(number: int) -> str:
    return f"c{number:021d}"


@pytest.fixture
def device_db():
    engine = create_engine("sqlite://")
    KblDeviceInstallation.__table__.create(engine)
    now = datetime(2026, 12, 6, tzinfo=timezone.utc)
    try:
        with Session(engine) as db:
            # Both teams in one setting should match that device only once.
            rows = [
                (8, _fid(8), ["16"], True),
                (1, _fid(1), ["06", "16"], True),
                (2, _fid(2), ["06"], False),
                (3, _fid(3), ["160", "6"], True),
                (4, _fid(4), [], True),
                (5, "", ["06"], True),
                (6, "   ", ["16"], True),
            ]
            db.add_all(KblDeviceInstallation(
                device_id=UUID(int=number), installation_id=fid, favorite_team_codes=favorites,
                notifications_enabled=enabled, app_version="1.0.0", created_at=now, updated_at=now, last_seen_at=now,
            ) for number, fid, favorites, enabled in rows)
            db.commit()
            yield db
    finally:
        engine.dispose()


def _snapshot(db):
    table = KblDeviceInstallation.__table__
    return db.execute(select(table).order_by(table.c.device_id)).all()


def _event(**overrides):
    return {
        "event_type": "GAME_STARTED",
        "game_id": "REG-1:G1",
        "game_date": date(2026, 12, 6),
        "home_team_code": "06",
        "away_team_code": "16",
        "title": "Game alert",
        "body": "Fixture body",
    } | overrides


@pytest.mark.parametrize("event_type", ["GAME_STARTED", "GAME_ENDED"])
def test_dispatch_selects_only_favorites_and_sends_android_data(device_db, monkeypatch, event_type):
    before = _snapshot(device_db)
    summary = FcmMulticastResult(2, 1, 1, (FcmTargetFailure(1, "FCM_UNREGISTERED"),))
    sender = Mock(return_value=summary)
    monkeypatch.setattr(game_notifications, "send_to_installations", sender)

    assert game_notifications.send_game_event_to_favorite_devices(device_db, **_event(event_type=event_type)) is summary

    sender.assert_called_once_with([_fid(1), _fid(8)], data={
        "type": event_type,
        "game_id": "REG-1:G1",
        "game_date": "2026-12-06",
        "title": "Game alert",
        "body": "Fixture body",
    })  # No title/body arguments for the FCM notification envelope.
    assert _snapshot(device_db) == before  # Includes the failed FID and every other device.
    assert not device_db.new and not device_db.dirty and not device_db.deleted


def test_no_matching_favorites_returns_empty_without_loading_sdk(device_db, monkeypatch):
    load_sdk = Mock(side_effect=AssertionError("must not initialize Firebase without targets"))
    monkeypatch.setattr("app.kbl.fcm._load_sdk", load_sdk)

    result = game_notifications.send_game_event_to_favorite_devices(device_db, **_event(
        home_team_code="44", away_team_code="55",
    ))

    assert result == FcmMulticastResult(0, 0, 0, ())
    load_sdk.assert_not_called()


@pytest.mark.parametrize("overrides", [
    {"event_type": "GAME_CANCELLED"},
    {"game_id": " "},
    {"game_date": "2026-12-06"},
    {"game_date": datetime(2026, 12, 6)},
    {"home_team_code": None},
    {"home_team_code": " 06"},
    {"away_team_code": "06"},
    {"title": " "},
    {"body": ""},
])
def test_invalid_event_rejected_before_lookup_or_send(monkeypatch, overrides):
    db = Mock()
    sender = Mock()
    monkeypatch.setattr(game_notifications, "send_to_installations", sender)

    with pytest.raises(ValueError, match="^INVALID_KBL_GAME_EVENT$"):
        game_notifications.send_game_event_to_favorite_devices(db, **_event(**overrides))

    assert not db.mock_calls
    sender.assert_not_called()


def test_postgresql_lookup_uses_jsonb_membership_and_stable_deduplication():
    db = Mock()
    db.get_bind.return_value.dialect.name = "postgresql"
    db.no_autoflush = nullcontext()
    db.scalars.return_value = [_fid(1)]

    assert KblRepository(db).favorite_device_installation_ids("06", "16") == [_fid(1)]

    statement, = db.scalars.call_args.args
    compiled = statement.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert sql.count(" @> ") == 2 and "LIKE" not in sql
    assert ["06"] in compiled.params.values() and ["16"] in compiled.params.values()
    assert "SELECT DISTINCT" in sql and "ORDER BY kbl_device_installations.installation_id" in sql
    db.commit.assert_not_called()
