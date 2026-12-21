from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Event
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app.common.config import settings
from app.kbl.automation_runtime import (
    Automation, AutomationBusy, AutomationOwnershipLost, IncompatibleSchema, REQUIRED_REVISION, own_automation,
)
from app.kbl.automation_schedule import next_outbox_at
from app.kbl.clients import KblProviderError
from app.kbl.game_watch import persist_observations
from app.kbl.mapping import map_game, map_season
from app.kbl.models import KblGame, KblPushDelivery, KblPushEvent, KblSeason
from app.kbl.repositories import KblRepository
from app.kbl.sync_lock import try_kbl_sync_lock, try_legacy_kbl_job_lock
from scripts.db_migrate import run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch
from tests.test_kbl import game, season


pytestmark = pytest.mark.postgresql_integration
NOW = datetime(2026, 12, 6, 8, tzinfo=timezone.utc)
TODAY = date(2026, 12, 6)


@pytest.fixture
def automation_db(postgresql_engine, migration_engine_factory):
    create_legacy_schema(postgresql_engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REQUIRED_REVISION))
    return postgresql_engine, sessionmaker(bind=postgresql_engine)


def test_automation_refuses_older_revision(postgresql_engine, migration_engine_factory):
    create_legacy_schema(postgresql_engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade("20261206_0020"))
    with pytest.raises(IncompatibleSchema), own_automation(postgresql_engine, compare=False):
        pytest.fail("older database unexpectedly accepted")


def test_active_owner_excludes_other_instances_and_legacy_jobs_and_can_recover(automation_db):
    engine, _ = automation_db
    with engine.begin() as legacy:
        assert try_legacy_kbl_job_lock(legacy)
        with own_automation(engine, compare=True) as comparison:
            comparison.verify()
        with pytest.raises(AutomationBusy), own_automation(engine, compare=False):
            pytest.fail("started while a DSM one-shot owns the old path")
    with own_automation(engine, compare=False) as owner:
        owner.verify()
        with engine.begin() as legacy:
            assert not try_legacy_kbl_job_lock(legacy)
        with pytest.raises(AutomationBusy), own_automation(engine, compare=False):
            pytest.fail("second active owner")
        owner.connection.invalidate()  # Simulate losing the session, not merely its transaction.
        with pytest.raises(AutomationOwnershipLost):
            owner.verify()
        with own_automation(engine, compare=False) as recovered:
            recovered.verify()
    with engine.begin() as legacy:
        assert try_legacy_kbl_job_lock(legacy)


def test_watch_contention_recovers_schedule_write_without_refetch_or_score_regression(automation_db):
    engine, factory = automation_db
    scheduled = game(gameDate="20261206", gameStart="1700")
    live = scheduled | {"isStarted": 1, "scoreH": 21}
    tomorrow = game(gmkey="G2", gameDate="20261207", gameStart="1800")
    with factory.begin() as db:
        assert persist_observations(
            db, glkey="REG-1", rows=[map_game(scheduled, "REG-1")], starts_on=TODAY, ends_on=TODAY,
            now=NOW - timedelta(seconds=10), max_gap=timedelta(minutes=5), event_ttl=timedelta(minutes=10),
        ) == 0

    config = settings.model_copy(update={
        "KBL_AUTOMATION_MODE": "active", "KBL_AUTOMATION_WATCH_SECONDS": 10,
        "KBL_GAME_REMINDERS_ENABLED": False, "KBL_PUSH_DISPATCH_ENABLED": True,
    })
    schedule_client, watch_client = Mock(), Mock()
    schedule_client.seasons.return_value = [season()]
    schedule_client.games.return_value = [scheduled, tomorrow]
    entered, release = Event(), Event()

    def fetch_live(*_):
        entered.set()  # Watch already holds the PostgreSQL writer lock.
        assert release.wait(10)
        return [live]

    watch_client.games.side_effect = fetch_live
    observed_at = NOW + timedelta(seconds=10)
    clock = Mock(return_value=observed_at)
    with own_automation(engine, compare=False) as owner:
        service = Automation(engine, factory, owner, config, clock=clock)
        games, plan = service.read_plan(NOW)
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(service.watch_step, watch_client, plan, NOW)
            try:
                assert entered.wait(5)
                with pytest.raises(AutomationBusy) as busy:
                    service.schedule_step(schedule_client, NOW, games)
                snapshot = busy.value.snapshot
                assert snapshot.checked_at == NOW
                with factory() as db:
                    assert db.get(KblGame, ("REG-1", "G2")) is None
            finally:
                release.set()
            assert future.result(timeout=5) == 1

        clock.return_value = NOW + timedelta(seconds=65)
        games, _ = service.read_plan(clock())
        service.schedule_step(schedule_client, clock(), games, snapshot=snapshot)
        schedule_client.seasons.assert_called_once_with()
        schedule_client.games.assert_called_once_with(TODAY, TODAY + timedelta(days=config.KBL_AUTOMATION_HORIZON_DAYS))
        assert service.pending_updates['["REG-1","G1"]']["game_status"] == "LIVE"
        with factory() as db:
            current = db.get(KblGame, ("REG-1", "G1"))
            assert current.is_started == 1 and current.home_score == 21
            assert current.auto_observed_status == "LIVE" and current.fetched_at == observed_at
            assert db.get(KblGame, ("REG-1", "G2")).fetched_at == NOW
            assert db.get(KblSeason, "REG-1").fetched_at == NOW
            assert db.scalars(select(KblPushEvent.event_type)).all() == ["GAME_STARTED"]
            assert next_outbox_at(db, reminders_enabled=False) == observed_at

        # A new Watch observation is not allowed to fetch while another
        # connection holds the same transaction lock, and recovers when it ends.
        watch_client.games.side_effect = None
        watch_client.games.return_value = [live]
        plan = service.read_plan(clock())[1]
        with engine.begin() as lock:
            assert try_kbl_sync_lock(lock)
            with pytest.raises(AutomationBusy):
                service.watch_step(watch_client, plan, clock())
            assert watch_client.games.call_count == 1
        assert service.watch_step(watch_client, plan, clock()) == 0
        with factory() as db:
            assert db.scalars(select(KblPushEvent.event_type)).all() == ["GAME_STARTED"]


def test_outbox_wakes_at_future_reminder_retry_and_processing_lease(automation_db):
    _, factory = automation_db
    game_row = map_game(game(gameDate="20261206", gameStart="1810"), "REG-1")
    with factory.begin() as db:
        assert persist_observations(
            db, glkey="REG-1", rows=[game_row], starts_on=TODAY, ends_on=TODAY, now=NOW,
            max_gap=timedelta(minutes=5), event_ttl=timedelta(minutes=10), reminders_enabled=True,
        ) == 5
    with factory.begin() as db:
        event = db.scalar(select(KblPushEvent).where(KblPushEvent.event_type == "GAME_REMINDER_60"))
        due = NOW + timedelta(minutes=10)
        assert next_outbox_at(db, reminders_enabled=True) == due
        assert next_outbox_at(db, reminders_enabled=False) is None
        db.add(KblPushDelivery(event_id=event.id, device_id=uuid4(), status="PENDING", attempt_count=1,
                               next_attempt_at=due + timedelta(minutes=2)))
        db.flush()
        assert next_outbox_at(db, reminders_enabled=True) == due + timedelta(minutes=2)
        event.status = "PROCESSING"
        event.lease_expires_at = due + timedelta(minutes=3)
        db.flush()
        assert next_outbox_at(db, reminders_enabled=True) == event.lease_expires_at


def test_watch_catches_previous_season_end_and_outbox_stays_due_after_watch_idles(automation_db):
    engine, factory = automation_db
    before_midnight = NOW.replace(hour=14, minute=59)
    after_midnight = before_midnight + timedelta(minutes=2)
    yesterday_game = game(gameDate="20261206", gameStart="2300", isStarted=1)
    with factory.begin() as db:
        KblRepository(db).upsert(KblSeason, [
            map_season(season(gamedateEnd="20261206")),
            map_season(season("REG-2", gamedateStart="20261207")),
        ], fetched_at=before_midnight)
        assert persist_observations(
            db, glkey="REG-1", rows=[map_game(yesterday_game, "REG-1")],
            starts_on=TODAY, ends_on=TODAY, now=before_midnight, max_gap=timedelta(minutes=5),
            event_ttl=timedelta(minutes=10), reminders_enabled=True,
        ) == 0
    client = Mock()
    client.games.return_value = [yesterday_game | {"isEnded": 1}]
    config = settings.model_copy(update={"KBL_AUTOMATION_MODE": "active", "KBL_GAME_REMINDERS_ENABLED": True})
    with own_automation(engine, compare=False) as owner:
        scheduler = Automation(engine, factory, owner, config, clock=lambda: after_midnight)
        _, plan = scheduler.read_plan(before_midnight)
        assert [(g.glkey, g.gmkey) for g in plan.active] == [("REG-1", "G1")]
        assert scheduler.watch_step(client, plan, before_midnight) == 1
        assert scheduler.read_plan(after_midnight)[1].active == ()
    client.games.assert_called_once_with(TODAY, TODAY)
    with factory() as db:
        assert next_outbox_at(db, reminders_enabled=True) == after_midnight
        assert db.scalar(select(KblPushEvent.event_type)) == "GAME_ENDED"


def test_midday_restart_restores_full_slate_and_last_finish_leaves_end_event_due(automation_db):
    engine, factory = automation_db
    first, late = (
        game(gmkey=key, gameDate="20261206", gameStart=start)
        for key, start in (("EARLY", "1810"), ("LATE", "2200"))
    )
    with factory.begin() as db:
        # The full-day Watch response must discover the late match even
        # though it is not yet in the DB schedule used to open the day.
        KblRepository(db).upsert(KblGame, [map_game(first, "REG-1")], fetched_at=NOW)
    config = settings.model_copy(update={"KBL_AUTOMATION_MODE": "active", "KBL_GAME_REMINDERS_ENABLED": True})
    clock = Mock(return_value=NOW + timedelta(minutes=5))  # T-65 of the first game.
    client = Mock()
    client.games.return_value = [first, late]
    with own_automation(engine, compare=False) as owner:
        scheduler = Automation(engine, factory, owner, config, clock=clock)
        idle = scheduler.read_plan(NOW)[1]
        assert idle.watch_at == clock() and not idle.scopes
        assert scheduler.watch_step(client, scheduler.read_plan(clock())[1], clock()) == 10
    first_ended = first | {"isStarted": 1, "isEnded": 1}
    with factory.begin() as db:
        # Persist an observation of the early finish, leaving the late
        # game scheduled with hours before its own preparation window.
        assert persist_observations(
            db, glkey="REG-1", rows=[map_game(first_ended, "REG-1"), map_game(late, "REG-1")],
            starts_on=TODAY, ends_on=TODAY, now=NOW + timedelta(hours=1, minutes=40),
            max_gap=timedelta(minutes=5), event_ttl=timedelta(minutes=10), reminders_enabled=True,
        ) == 0
    with own_automation(engine, compare=False) as owner:
        scheduler = Automation(engine, factory, owner, config, clock=clock)
        clock.return_value = NOW + timedelta(hours=1, minutes=41)
        restored = scheduler.read_plan(clock())[1]
        assert {g.gmkey for g in restored.active} == {"EARLY", "LATE"}
        clock.return_value = NOW + timedelta(hours=5)
        client.games.return_value = [first_ended, late | {"isStarted": 1}]
        assert scheduler.watch_step(client, scheduler.read_plan(clock())[1], clock()) == 0
        clock.return_value += timedelta(minutes=1)
        client.games.return_value = [first_ended, late | {"isStarted": 1, "isEnded": 1}]
        assert scheduler.watch_step(client, scheduler.read_plan(clock())[1], clock()) == 1
        assert not scheduler.read_plan(clock())[1].scopes
    with factory() as db:
        assert next_outbox_at(db, reminders_enabled=True) == clock()
        assert db.scalar(select(KblPushEvent.event_type).where(
            KblPushEvent.gmkey == "LATE", KblPushEvent.event_type == "GAME_ENDED",
        )) == "GAME_ENDED"


def test_api_failure_and_omission_keep_the_game_day_open(automation_db):
    engine, factory = automation_db
    row = map_game(game(gameDate="20261206", gameStart="1810"), "REG-1")
    with factory.begin() as db:
        persist_observations(
            db, glkey="REG-1", rows=[row], starts_on=TODAY, ends_on=TODAY, now=NOW,
            max_gap=timedelta(minutes=5), event_ttl=timedelta(minutes=10), reminders_enabled=True,
        )
    config = settings.model_copy(update={"KBL_AUTOMATION_MODE": "active", "KBL_GAME_REMINDERS_ENABLED": True})
    clock = Mock(return_value=NOW + timedelta(minutes=6))
    client = Mock()
    with own_automation(engine, compare=False) as owner:
        scheduler = Automation(engine, factory, owner, config, clock=clock)
        plan = scheduler.read_plan(clock())[1]
        client.games.side_effect = KblProviderError("PROVIDER_TIMEOUT")
        with pytest.raises(KblProviderError):
            scheduler.watch_step(client, plan, clock())
        with factory() as db:
            assert db.get(KblGame, ("REG-1", "G1")).auto_observed_status == "SCHEDULED"
        client.games.side_effect = None
        client.games.return_value = []
        assert scheduler.watch_step(client, plan, clock()) == 0
        assert scheduler.read_plan(clock())[1].scopes == (("REG-1", TODAY),)
    with factory() as db:
        assert db.get(KblGame, ("REG-1", "G1")).auto_observed_status == "UNKNOWN"
        assert set(db.scalars(select(KblPushEvent.status))) == {"SUPERSEDED"}


def test_moved_game_cancels_old_day_reminders_without_opening_new_day_early(automation_db):
    engine, factory = automation_db
    old = game(gameDate="20261206", gameStart="1810")
    moved = old | {"gameDate": "20261207", "gameStart": "1800"}
    changed_at = NOW + timedelta(minutes=7)
    with factory.begin() as db:
        assert persist_observations(
            db, glkey="REG-1", rows=[map_game(old, "REG-1")], starts_on=TODAY, ends_on=TODAY, now=NOW,
            max_gap=timedelta(minutes=5), event_ttl=timedelta(minutes=10), reminders_enabled=True,
        ) == 5
        KblRepository(db).upsert(KblGame, [map_game(moved, "REG-1")], fetched_at=changed_at)
    config = settings.model_copy(update={"KBL_AUTOMATION_MODE": "active", "KBL_GAME_REMINDERS_ENABLED": True})
    client = Mock()
    client.games.return_value = []
    with own_automation(engine, compare=False) as owner:
        scheduler = Automation(engine, factory, owner, config, clock=lambda: changed_at)
        _, plan = scheduler.read_plan(changed_at)
        assert not plan.active and plan.scopes == (("REG-1", TODAY),)
        assert scheduler.watch_step(client, plan, changed_at) == 0
        waiting = scheduler.read_plan(changed_at)[1]
        assert not waiting.scopes
        assert waiting.watch_at == NOW + timedelta(days=1, minutes=-5)
    client.games.assert_called_once_with(TODAY, TODAY)
    with factory() as db:
        assert set(db.scalars(select(KblPushEvent.status))) == {"SUPERSEDED"}
