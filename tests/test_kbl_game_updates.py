from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import event
from sqlalchemy.orm import sessionmaker

from app.common.config import settings
from app.kbl import automation_runtime, game_updates
from app.kbl.automation_runtime import Automation
from app.kbl.mapping import map_game
from app.kbl.models import KblDeviceInstallation, KblGame
from app.kbl.repositories import KblRepository
from tests.test_kbl import NOW, game, season, sqlite_engine


def write(sessions, seconds, **fields):
    with sessions.begin() as db:
        return KblRepository(db).upsert(
            KblGame, [map_game(game(**fields), "REG-1")],
            fetched_at=NOW + timedelta(seconds=seconds), only_if_newer=True,
        )


@pytest.mark.parametrize("change,key,expected", [
    ({"scoreH": 0}, "home_score", "0"),
    ({"scoreA": 42}, "away_score", "42"),
    ({"playingQuarter": "Q2"}, "period", "Q2"),
    ({"isEnded": 1}, "game_status", "ENDED"),
])
def test_changes_only_and_stale_write(sqlite_engine, change, key, expected):
    sessions = sessionmaker(sqlite_engine)
    assert not write(sessions, 0)
    start, = write(sessions, 1, isStarted=1)
    assert start["game_status"] == "LIVE"
    assert start["game_id"] == '["REG-1","G1"]'
    assert start["home_team_code"] == "06" and start["home_score"] == ""
    assert start["game_date"] == "2026-12-05" and start["game_start_time"] == "1400"
    assert not write(sessions, 2, isStarted=1)
    assert not write(sessions, 3, isStarted=1, gameTime="0134")
    data, = write(sessions, 4, isStarted=1, **change)
    assert data[key] == expected and data["type"] == "kbl_game_update"
    assert all(isinstance(value, str) for value in data.values())
    assert not write(sessions, 3, isStarted=1)
    assert not write(sessions, 5, isStarted=1, **change)


def test_schedule_and_watch_share_baseline_and_only_queue_after_commit(sqlite_engine, monkeypatch):
    sessions = sessionmaker(sqlite_engine)
    config = settings.model_copy(update={
        "KBL_AUTOMATION_MODE": "active", "KBL_PUSH_DISPATCH_ENABLED": True,
        "KBL_GAME_REMINDERS_ENABLED": False,
    })
    monkeypatch.setattr(automation_runtime, "try_kbl_sync_lock", lambda lock: True)
    service = Automation(sqlite_engine, sessions, Mock(), config, clock=lambda: NOW + timedelta(seconds=2))
    client = Mock()
    client.seasons.return_value = [season()]
    client.games.return_value = [game()]
    service.schedule_step(client, NOW, [])
    assert not service.pending_updates
    client.games.return_value = [game(isStarted=1)]
    service.schedule_step(client, NOW + timedelta(seconds=1), [])
    assert list(service.pending_updates.values())[0]["game_status"] == "LIVE"
    service.pending_updates.clear()
    client.games.return_value = [game(isStarted=1, scoreA=2)]
    plan = SimpleNamespace(scopes=[("REG-1", date(2026, 12, 5))], active=[])
    assert service.watch_step(client, plan, NOW) == 0
    assert list(service.pending_updates.values())[0]["away_score"] == "2"
    service.pending_updates.clear()

    @event.listens_for(sessions, "before_commit")
    def refuse_commit(session):
        raise RuntimeError("simulated commit failure")

    client.games.return_value = [game(isStarted=1, scoreA=4)]
    with pytest.raises(RuntimeError, match="simulated commit failure"):
        service.schedule_step(client, NOW + timedelta(seconds=3), [])
    assert not service.pending_updates
    with sessions() as db:
        assert db.get(KblGame, ("REG-1", "G1")).away_score == 2


def test_silent_delivery_includes_disabled_fid_and_failure_does_not_rollback(sqlite_engine, monkeypatch):
    sessions = sessionmaker(sqlite_engine)
    KblDeviceInstallation.__table__.create(sqlite_engine)
    fids = ["c" + "A" * 21, "d" + "B" * 21]
    with sessions.begin() as db:
        for index, fid in enumerate([*fids, "invalid"]):
            db.add(KblDeviceInstallation(
                device_id=uuid4(), installation_id=fid, favorite_team_codes=[],
                notifications_enabled=index == 0, app_version="test", created_at=NOW,
                updated_at=NOW, last_seen_at=NOW,
            ))
    write(sessions, 0)
    updates = write(sessions, 1, isStarted=1, scoreH=17)
    sender = Mock(side_effect=RuntimeError("simulated FCM failure"))
    monkeypatch.setattr(game_updates, "send_to_installations", sender)
    game_updates.publish_updates(sessions, updates)
    sender.assert_called_once()
    assert set(sender.call_args.args[0]) == set(fids)
    assert sender.call_args.kwargs == {
        "data": updates[0], "android_priority": "normal", "android_ttl_seconds": 180,
    }
    with sessions() as db:
        assert db.get(KblGame, ("REG-1", "G1")).home_score == 17
