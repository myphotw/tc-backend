from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Event
from unittest.mock import Mock
from uuid import UUID

from alembic import command
import pytest
from sqlalchemy import func, inspect, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.kbl.game_watch import persist_observations, poll_games
from app.kbl import game_watch
from app.kbl.fcm import FcmMulticastResult
from app.kbl.mapping import map_game
from app.kbl.models import KblDeviceInstallation, KblGame, KblPushDelivery, KblPushEvent, KblTeam
from app.kbl.push_outbox import begin_batch_send, claim_next_batch, dispatch_next
from app.kbl.services import KblSyncService
from app.kbl.sync_lock import try_kbl_sync_lock
from scripts.db_migrate import build_alembic_config, run_stamp_baseline, run_upgrade
from tests.integration.postgresql.support import create_legacy_schema, run_with_engine_patch
from tests.test_kbl import game, season


pytestmark = pytest.mark.postgresql_integration
PREVIOUS = "20261206_0019"
REVISION = "20261206_0020"
REMINDER_REVISION = "20261213_0021"
REMINDER_LEADS = (60, 30, 15, 10, 5)
NOW = datetime(2026, 12, 6, 8, tzinfo=timezone.utc)
TODAY = date(2026, 12, 6)
GAP = timedelta(minutes=5)
TTL = timedelta(minutes=10)


@pytest.fixture
def legacy_kbl(postgresql_engine, migration_engine_factory):
    engine = postgresql_engine
    create_legacy_schema(engine)
    run_with_engine_patch(migration_engine_factory, run_stamp_baseline)
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(PREVIOUS))
    return engine, migration_engine_factory


@pytest.fixture
def outbox_db(legacy_kbl):
    engine, migrate = legacy_kbl
    run_with_engine_patch(migrate, lambda: run_upgrade(REVISION))
    return engine, sessionmaker(bind=engine, autoflush=False)


@pytest.fixture
def reminder_db(outbox_db, migration_engine_factory):
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REMINDER_REVISION))
    return outbox_db


def _fixture_game(started=0, ended=0):
    return game(gameDate="20261206", isStarted=started, isEnded=ended)


def _poll(db, now, started=0, ended=0):
    return persist_observations(
        db, glkey="REG-1", rows=[map_game(_fixture_game(started, ended), "REG-1")],
        starts_on=TODAY, ends_on=TODAY, now=now, max_gap=GAP, event_ttl=TTL,
    )


def _count(db):
    return db.scalar(select(func.count()).select_from(KblPushEvent))


def _downgrade(engine, revision=PREVIOUS):
    with engine.begin() as connection:
        config = build_alembic_config()
        config.attributes["connection"] = connection
        command.downgrade(config, revision)


def _manual(db, now, started, ended):
    client = Mock()
    client.seasons.return_value = [season()]
    client.teams.return_value = [dict(teamCode="06", teamCodeD=None, teamName="06", teamNameFull="Fixture 06")]
    client.games.return_value = [_fixture_game(started, ended)]
    client.standings.return_value = []
    KblSyncService(db, client, clock=lambda: now).sync()


def test_migration_keeps_existing_game_and_manual_sync_never_enqueues(legacy_kbl):
    engine, migrate = legacy_kbl
    # Insert via SQL on 0019, before the new model columns exist.
    old_game = map_game(_fixture_game(), "REG-1")
    table = KblGame.__table__
    with engine.begin() as connection:
        connection.execute(table.insert().values(**old_game, fetched_at=NOW, updated_at=NOW))
    run_with_engine_patch(migrate, lambda: run_upgrade(REVISION))
    assert {"kbl_push_events", "kbl_push_deliveries"} <= set(inspect(engine).get_table_names())
    with Session(engine) as db:
        row = db.get(KblGame, ("REG-1", "G1"))
        assert row.raw == old_game["raw"] and row.auto_observed_at is row.auto_observed_status is row.auto_seen_live is None
        assert row.auto_scheduled_start_at is row.auto_schedule_revision is None
        assert _count(db) == 0
        _manual(db, NOW + timedelta(seconds=30), 1, 0)
        assert db.get(KblGame, ("REG-1", "G1")).status == "LIVE"
        assert db.get(KblGame, ("REG-1", "G1")).auto_observed_at is None
        assert _count(db) == 0
    _downgrade(engine)
    assert "kbl_push_events" not in inspect(engine).get_table_names()
    with Session(engine) as db:
        assert db.scalar(select(KblGame.status).where(KblGame.gmkey == "G1")) == "LIVE"


def test_observation_outbox_are_atomic_and_manual_update_cannot_swallow_transition(outbox_db):
    engine, factory = outbox_db
    with factory.begin() as db:
        assert _poll(db, NOW) == 0
    with factory() as db:
        _manual(db, NOW + timedelta(seconds=20), 1, 0)
        assert _count(db) == 0
        assert db.get(KblGame, ("REG-1", "G1")).auto_observed_status == "SCHEDULED"

    with pytest.raises(IntegrityError), factory.begin() as db:
        assert _poll(db, NOW + timedelta(seconds=60), 1, 0) == 1
        # A DB failure in the game-write transaction also rolls back the outbox INSERT.
        db.execute(update(KblGame).where(KblGame.gmkey == "G1").values(game_date=None))
    with factory.begin() as db:
        assert _count(db) == 0
        assert db.get(KblGame, ("REG-1", "G1")).auto_observed_status == "SCHEDULED"
        assert _poll(db, NOW + timedelta(seconds=60), 1, 0) == 1
    with factory.begin() as db:
        assert _poll(db, NOW + timedelta(seconds=90), 1, 0) == 0
        assert _poll(db, NOW + timedelta(seconds=120), 1, 1) == 1
    with factory() as db:
        assert _count(db) == 2
    with pytest.raises(DBAPIError, match="KBL push observation or delivery data exists"):
        _downgrade(engine)


def test_competing_writers_and_dispatchers_do_not_duplicate_events_or_deliveries(outbox_db):
    engine, factory = outbox_db
    with factory.begin() as db:
        assert _poll(db, NOW) == 0
        db.add(KblDeviceInstallation(
            device_id=UUID(int=5), installation_id="c0123456789abcdefghijk", favorite_team_codes=["06", "16"],
            notifications_enabled=True, app_version="1.0", created_at=NOW, updated_at=NOW, last_seen_at=NOW,
        ))

    def competitor_watch():
        with engine.begin() as lock:
            return try_kbl_sync_lock(lock)

    def competitor_dispatch():
        with factory.begin() as db:
            return claim_next_batch(db, now=NOW + timedelta(seconds=90), batch_size=50)

    with ThreadPoolExecutor(max_workers=1) as worker:
        with engine.begin() as owner:
            assert try_kbl_sync_lock(owner)
            with factory.begin() as db:
                assert _poll(db, NOW + timedelta(seconds=60), 1, 0) == 1
                assert worker.submit(competitor_watch).result(timeout=8) is False
                assert worker.submit(competitor_dispatch).result(timeout=8) == (False, None)
        with factory.begin() as db:
            found, claim = claim_next_batch(db, now=NOW + timedelta(seconds=90), batch_size=50)
            assert found and claim is not None
            assert worker.submit(competitor_dispatch).result(timeout=8) == (False, None)
        assert worker.submit(competitor_dispatch).result(timeout=8) == (False, None)
    with factory() as db:
        assert _count(db) == 1
        deliveries = db.scalars(select(KblPushDelivery)).all()
        assert len(deliveries) == 1 and deliveries[0].status == "CLAIMED"
        event_id, device_id = deliveries[0].event_id, deliveries[0].device_id
    with pytest.raises(IntegrityError), factory.begin() as db:
        db.add(KblPushDelivery(event_id=event_id, device_id=device_id, status="PENDING",
                               attempt_count=0, next_attempt_at=NOW))


def test_overnight_live_game_can_end_but_old_scheduled_game_does_not_alert(outbox_db):
    _, factory = outbox_db
    before_midnight = NOW.replace(hour=14, minute=59)
    after_midnight = before_midnight + timedelta(minutes=2)
    with factory.begin() as db:
        _poll(db, before_midnight, 1, 0)
        second = map_game(_fixture_game() | {"gmkey": "G2"}, "REG-1")
        persist_observations(db, glkey="REG-1", rows=[map_game(_fixture_game(1, 0), "REG-1"), second],
                             starts_on=TODAY, ends_on=TODAY, now=before_midnight + timedelta(seconds=1),
                             max_gap=GAP, event_ttl=TTL)
    client = Mock()
    client.seasons.return_value = [season()]
    client.games.return_value = [_fixture_game(1, 1), _fixture_game(1, 1) | {"gmkey": "G2"}]
    with factory() as db:
        assert poll_games(db, client, max_gap=GAP, event_ttl=TTL, clock=lambda: after_midnight)["queued"] == 1
    with factory() as db:
        event = db.scalars(select(KblPushEvent)).one()
        assert (event.gmkey, event.event_type) == ("G1", "GAME_ENDED")


def test_unknown_is_persisted_without_rearming_start_after_live_history(outbox_db):
    _, factory = outbox_db
    for seconds, started, ended, observed, expected in (
        (0, 1, 0, "LIVE", 0), (30, None, 0, "UNKNOWN", 0), (60, 0, 0, "SCHEDULED", 0),
        (90, 1, 0, "LIVE", 0), (120, 1, 1, "ENDED", 1), (150, None, 1, "ENDED", 0),
    ):
        with factory.begin() as db:
            assert _poll(db, NOW + timedelta(seconds=seconds), started, ended) == expected
        with factory() as db:
            game = db.get(KblGame, ("REG-1", "G1"))
            assert game.auto_observed_status == observed and game.auto_seen_live is True
    with factory() as db:
        assert db.scalars(select(KblPushEvent.event_type)).all() == ["GAME_ENDED"]


def _seed_started(factory):
    with factory.begin() as db:
        assert _poll(db, NOW) == 0
        db.add(KblDeviceInstallation(
            device_id=UUID(int=9), installation_id="c0123456789abcdefghijk", favorite_team_codes=["06"],
            notifications_enabled=True, app_version="1.0", created_at=NOW, updated_at=NOW, last_seen_at=NOW,
        ))
    with factory.begin() as db:
        assert _poll(db, NOW + timedelta(seconds=30), 1, 0) == 1


def _assert_end_dispatch(factory, ending):
    sender = Mock(return_value=FcmMulticastResult(1, 1, 0, ()))
    assert dispatch_next(factory, batch_size=50, clock=lambda: ending, sender=sender)
    assert sender.call_args.kwargs["data"]["type"] == "GAME_ENDED"
    assert not dispatch_next(factory, batch_size=50, clock=lambda: ending, sender=sender)
    sender.assert_called_once()


def test_confirmed_end_supersedes_pending_start_atomically(reminder_db):
    _, factory = reminder_db
    _seed_started(factory)
    ending = NOW + timedelta(seconds=90)
    with factory.begin() as db:
        assert _poll(db, ending, 1, 1) == 1
        events = dict(db.execute(select(KblPushEvent.event_type, KblPushEvent.status)).all())
        assert events == {"GAME_STARTED": "SUPERSEDED", "GAME_ENDED": "PENDING"}
    _assert_end_dispatch(factory, ending)


def test_detector_serializes_with_claim_and_second_dispatcher(outbox_db, monkeypatch):
    engine, factory = outbox_db
    _seed_started(factory)
    ending = NOW + timedelta(seconds=90)
    reached_start_lock = Event()
    real_supersede = game_watch.supersede_game_start

    def mark_lock_attempt(*args, **kwargs):
        reached_start_lock.set()
        return real_supersede(*args, **kwargs)

    monkeypatch.setattr(game_watch, "supersede_game_start", mark_lock_attempt)

    def watch_end():
        with engine.begin() as lock, factory.begin() as db:
            assert try_kbl_sync_lock(lock)
            return _poll(db, ending, 1, 1)

    def other_dispatcher():
        with factory.begin() as db:
            return claim_next_batch(db, now=ending, batch_size=50)

    with ThreadPoolExecutor(max_workers=2) as workers:
        with factory.begin() as db:
            worked, claim = claim_next_batch(db, now=ending, batch_size=50)
            assert worked and claim is not None
            detector = workers.submit(watch_end)
            assert reached_start_lock.wait(timeout=8)
            # Start is row-locked; the ending transaction has not committed.
            assert workers.submit(other_dispatcher).result(timeout=8) == (False, None)
        assert detector.result(timeout=8) == 1

    with factory.begin() as db:
        assert begin_batch_send(db, claim, now=ending) is None
        stale = db.get(KblPushDelivery, (claim.event_id, UUID(int=9)))
        assert (stale.status, stale.claim_id, stale.attempt_count) == ("SKIPPED", None, 0)
    _assert_end_dispatch(factory, ending)


def _seed_reminder_recipients(factory):
    with factory.begin() as db:
        db.add_all(
            KblTeam(team_code=code, name=full.split()[1], full_name=full, raw={}, fetched_at=NOW)
            for code, full in (("06", "서울 SK 나이츠"), ("16", "부산 KCC 이지스"))
        )
        db.add(KblDeviceInstallation(
            device_id=UUID(int=9), installation_id="c0123456789abcdefghijk", favorite_team_codes=["06"],
            notifications_enabled=True, app_version="1.0", created_at=NOW, updated_at=NOW, last_seen_at=NOW,
        ))


def _reminder_poll(db, now, *, wire="1710", started=0, ended=0, omitted=False):
    row = _fixture_game(started, ended) | {"gameStart": wire}
    return persist_observations(
        db, glkey="REG-1", rows=[] if omitted else [map_game(row, "REG-1")],
        starts_on=TODAY, ends_on=TODAY, now=now, max_gap=GAP, event_ttl=TTL, reminders_enabled=True,
    )


def _scheduled_events(db):
    return {
        (row.event_type, row.schedule_revision): row
        for row in db.scalars(select(KblPushEvent).where(KblPushEvent.schedule_revision > 0))
    }


def test_0021_round_trip_preserves_0020_event_and_delivery_data(outbox_db, migration_engine_factory):
    engine, factory = outbox_db
    _seed_reminder_recipients(factory)
    with factory.begin() as db:
        assert _reminder_poll(db, NOW) == 2  # Both kinds supported in 0020.
    sender = Mock(return_value=FcmMulticastResult(1, 1, 0, ()))
    assert dispatch_next(factory, batch_size=50, clock=lambda: NOW, sender=sender)
    sender.assert_called_once()

    def snapshot():
        with engine.connect() as connection:
            return (
                connection.execute(select(KblPushEvent.__table__).order_by(KblPushEvent.id)).all(),
                connection.execute(select(KblPushDelivery.__table__).order_by(KblPushDelivery.event_id)).all(),
            )

    before = snapshot()
    run_with_engine_patch(migration_engine_factory, lambda: run_upgrade(REMINDER_REVISION))
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == REMINDER_REVISION
    assert snapshot() == before
    _downgrade(engine, REVISION)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == REVISION
    assert snapshot() == before
    with pytest.raises(IntegrityError, match="ck_kbl_push_event_type"), factory.begin() as db:
        _reminder_poll(db, NOW + timedelta(seconds=30), wire="1830")
    assert snapshot() == before


def test_0021_downgrade_refuses_even_terminal_new_reminder_rows(reminder_db):
    engine, factory = reminder_db
    with factory.begin() as db:
        assert _reminder_poll(db, NOW, wire="1800") == 5
        assert _reminder_poll(db, NOW + timedelta(seconds=30), started=1, wire="1800") == 1
        assert all(event.status == "SUPERSEDED" for event in _scheduled_events(db).values())
    with pytest.raises(DBAPIError, match="Expanded KBL reminder data exists; refusing downgrade"):
        _downgrade(engine, REVISION)
    with factory() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == REMINDER_REVISION
        assert set(_scheduled_events(db)) == {(f"GAME_REMINDER_{lead}", 1) for lead in REMINDER_LEADS}
        assert all(event.status == "SUPERSEDED" for event in _scheduled_events(db).values())


@pytest.mark.parametrize("send_sixty", [True, False])
def test_all_five_reminders_start_at_their_boundary_and_use_window_ttl(reminder_db, send_sixty):
    _, factory = reminder_db
    _seed_reminder_recipients(factory)
    tipoff = NOW + timedelta(hours=1)  # 18:00 KST.
    with factory.begin() as db:
        assert _reminder_poll(db, NOW - timedelta(seconds=1), wire="1800") == 5
    sender = Mock(return_value=FcmMulticastResult(1, 1, 0, ()))
    assert not dispatch_next(factory, batch_size=50, clock=lambda: NOW - timedelta(seconds=1), sender=sender)
    assert not dispatch_next(factory, batch_size=50, clock=lambda: NOW, sender=sender, reminders_enabled=False)
    sender.assert_not_called()
    for lead, cutoff in zip(REMINDER_LEADS, (*REMINDER_LEADS[1:], 0)):
        available = tipoff - timedelta(minutes=lead)
        expires = tipoff - timedelta(minutes=cutoff)
        kind = f"GAME_REMINDER_{lead}"
        with factory.begin() as db:
            assert _reminder_poll(db, available, wire="1800") == 0
            event = _scheduled_events(db)[kind, 1]
            assert (event.available_at, event.expires_at) == (available, expires)
        if lead == 60 and not send_sixty:
            continue
        if lead == 30 and not send_sixty:
            assert dispatch_next(factory, batch_size=50, clock=lambda: available, sender=sender)
            sender.assert_not_called()  # The expired 60-minute event was handled first.
        assert dispatch_next(factory, batch_size=50, clock=lambda: available, sender=sender)
        assert sender.call_args.kwargs["data"]["type"] == kind
        assert sender.call_args.kwargs["android_ttl_seconds"] == (lead - cutoff) * 60
        assert not dispatch_next(factory, batch_size=50, clock=lambda: available, sender=sender)
    assert sender.call_count == (5 if send_sixty else 4)
    with factory() as db:
        events = _scheduled_events(db)
        assert len(events) == 5
        assert events["GAME_REMINDER_60", 1].status == ("COMPLETE" if send_sixty else "EXPIRED")


@pytest.mark.parametrize("send_ten", [True, False])
def test_reminder_windows_are_independent_and_wait_until_available(reminder_db, send_ten):
    _, factory = reminder_db
    before = NOW - timedelta(minutes=1)  # 16:59 KST; tip-off at 17:10.
    five = NOW + timedelta(minutes=5)
    _seed_reminder_recipients(factory)
    with factory.begin() as db:
        assert _reminder_poll(db, before) == 2
        assert _reminder_poll(db, before + timedelta(seconds=30)) == 0
        events = _scheduled_events(db)
        assert (events["GAME_REMINDER_10", 1].available_at, events["GAME_REMINDER_10", 1].expires_at) == (NOW, five)
        assert (events["GAME_REMINDER_5", 1].available_at, events["GAME_REMINDER_5", 1].expires_at) == (
            five, NOW + timedelta(minutes=10),
        )
    sender = Mock(return_value=FcmMulticastResult(1, 1, 0, ()))
    assert not dispatch_next(factory, batch_size=50, clock=lambda: before, sender=sender)
    assert not dispatch_next(factory, batch_size=50, clock=lambda: NOW, sender=sender, reminders_enabled=False)
    if send_ten:
        assert dispatch_next(factory, batch_size=50, clock=lambda: NOW, sender=sender)
        assert sender.call_args.kwargs["data"]["title"] == "응원팀 경기 10분 전"
        assert sender.call_args.kwargs["android_ttl_seconds"] == 300
    with factory.begin() as db:
        assert _reminder_poll(db, five) == 0
    if not send_ten:
        assert dispatch_next(factory, batch_size=50, clock=lambda: five, sender=sender)  # Expire the 10-minute item.
        sender.assert_not_called()
    assert dispatch_next(factory, batch_size=50, clock=lambda: five, sender=sender)
    assert sender.call_args.kwargs["data"]["type"] == "GAME_REMINDER_5"
    assert "서울 SK 나이츠 vs 부산 KCC 이지스" in sender.call_args.kwargs["data"]["body"]
    assert "오후 5시 10분" in sender.call_args.kwargs["data"]["body"]
    assert sender.call_args.kwargs["android_ttl_seconds"] == 300
    with factory() as db:
        events = _scheduled_events(db)
        assert events["GAME_REMINDER_10", 1].status == ("COMPLETE" if send_ten else "EXPIRED")
        assert events["GAME_REMINDER_5", 1].status == "COMPLETE"


def test_schedule_change_rolls_back_atomically_and_rejects_old_claim(reminder_db):
    _, factory = reminder_db
    _seed_reminder_recipients(factory)
    with factory.begin() as db:
        assert _reminder_poll(db, NOW, wire="1800") == 5
        _, claim = claim_next_batch(db, now=NOW, batch_size=50)
    changed = NOW + timedelta(seconds=30)
    with pytest.raises(IntegrityError), factory.begin() as db:
        assert _reminder_poll(db, changed, wire="1830") == 5
        db.execute(update(KblGame).where(KblGame.gmkey == "G1").values(game_date=None))
    with factory.begin() as db:
        assert db.get(KblPushEvent, claim.event_id).claim_id == claim.claim_id
        assert _reminder_poll(db, changed, wire="1830") == 5
    with factory.begin() as db:
        assert begin_batch_send(db, claim, now=changed) is None
        events = _scheduled_events(db)
        for lead in REMINDER_LEADS:
            kind = f"GAME_REMINDER_{lead}"
            assert events[kind, 1].status == "SUPERSEDED"
            assert events[kind, 2].status == "PENDING"
        old = db.get(KblPushDelivery, (claim.event_id, UUID(int=9)))
        assert old.status == "SKIPPED" and old.claim_id is None


def test_rescheduling_keeps_accepted_ten_and_supersedes_old_five(reminder_db):
    _, factory = reminder_db
    _seed_reminder_recipients(factory)
    with factory.begin() as db:
        assert _reminder_poll(db, NOW) == 2
    sender = Mock(return_value=FcmMulticastResult(1, 1, 0, ()))
    assert dispatch_next(factory, batch_size=50, clock=lambda: NOW, sender=sender)
    with factory.begin() as db:
        assert _reminder_poll(db, NOW + timedelta(minutes=1), wire="1830") == 5
        events = _scheduled_events(db)
        assert events["GAME_REMINDER_10", 1].success_count == 1
        assert events["GAME_REMINDER_5", 1].status == "SUPERSEDED"
        assert events["GAME_REMINDER_10", 2].status == events["GAME_REMINDER_5", 2].status == "PENDING"
        assert db.get(KblPushDelivery, (events["GAME_REMINDER_10", 1].id, UUID(int=9))).status == "ACCEPTED"


def test_rescheduling_during_send_preserves_inflight_delivery(reminder_db):
    _, factory = reminder_db
    _seed_reminder_recipients(factory)
    with factory.begin() as db:
        assert _reminder_poll(db, NOW) == 2

    def reschedule_while_sending(*args, **kwargs):
        changed = NOW + timedelta(seconds=30)
        with factory.begin() as db:
            assert _reminder_poll(db, changed, wire="1830") == 5
            events = _scheduled_events(db)
            ten = events["GAME_REMINDER_10", 1]
            assert ten.status == "PROCESSING" and ten.superseded_at == changed
            assert db.get(KblPushDelivery, (ten.id, UUID(int=9))).status == "SENDING"
            assert events["GAME_REMINDER_5", 1].status == "SUPERSEDED"
        return FcmMulticastResult(1, 1, 0, ())

    sender = Mock(side_effect=reschedule_while_sending)
    # Dispatch catches sender exceptions; the persisted result checks that the callback succeeded.
    assert dispatch_next(factory, batch_size=50, clock=lambda: NOW, sender=sender)
    sender.assert_called_once()
    with factory() as db:
        ten = _scheduled_events(db)["GAME_REMINDER_10", 1]
        assert ten.success_count == 1
        assert db.get(KblPushDelivery, (ten.id, UUID(int=9))).status == "ACCEPTED"


@pytest.mark.parametrize("invalid", [
    {"started": None}, {"wire": ""}, {"omitted": True}, {"started": 1}, {"started": 1, "ended": 1},
])
def test_unverifiable_schedule_or_early_start_cancels_reminders(reminder_db, invalid):
    _, factory = reminder_db
    _seed_reminder_recipients(factory)
    late = NOW + timedelta(minutes=1)  # The 10-minute threshold was missed.
    with factory.begin() as db:
        assert _reminder_poll(db, late) == 1
        assert set(_scheduled_events(db)) == {("GAME_REMINDER_5", 1)}
    with factory.begin() as db:
        assert _reminder_poll(db, late + timedelta(seconds=30), **invalid) == int(invalid.get("started") == 1)
        assert _scheduled_events(db)["GAME_REMINDER_5", 1].status == "SUPERSEDED"


def test_reminder_reschedule_serializes_with_two_dispatchers(reminder_db, monkeypatch):
    engine, factory = reminder_db
    _seed_reminder_recipients(factory)
    with factory.begin() as db:
        assert _reminder_poll(db, NOW, wire="1800") == 5
    changed = NOW + timedelta(seconds=30)
    ready = Event()
    supersede = game_watch.supersede_game_reminders

    def notify_before_lock(*args, **kwargs):
        ready.set()
        return supersede(*args, **kwargs)

    def reschedule():
        with engine.begin() as lock, factory.begin() as db:
            assert try_kbl_sync_lock(lock)
            return _reminder_poll(db, changed, wire="1830")

    def dispatch_competitor():
        with factory.begin() as db:
            return claim_next_batch(db, now=changed, batch_size=50)

    monkeypatch.setattr(game_watch, "supersede_game_reminders", notify_before_lock)
    with ThreadPoolExecutor(max_workers=2) as workers:
        with factory.begin() as db:
            _, claim = claim_next_batch(db, now=NOW, batch_size=50)
            assert claim is not None
            change = workers.submit(reschedule)
            assert ready.wait(timeout=8)
            assert workers.submit(dispatch_competitor).result(timeout=8) == (False, None)
        assert change.result(timeout=8) == 5
    with factory.begin() as db:
        assert begin_batch_send(db, claim, now=changed) is None
        assert _scheduled_events(db)["GAME_REMINDER_60", 2].status == "PENDING"


def test_stale_observation_cannot_send_a_queued_reminder(reminder_db):
    _, factory = reminder_db
    _seed_reminder_recipients(factory)
    with factory.begin() as db:
        assert _reminder_poll(db, NOW - timedelta(minutes=4)) == 2
    sender = Mock()
    assert dispatch_next(
        factory, batch_size=50, clock=lambda: NOW, sender=sender, reminder_max_age=timedelta(minutes=3),
    )
    sender.assert_not_called()
    with factory() as db:
        assert _scheduled_events(db)["GAME_REMINDER_10", 1].status == "SUPERSEDED"
        assert _scheduled_events(db)["GAME_REMINDER_5", 1].status == "PENDING"
