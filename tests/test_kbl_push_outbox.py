from datetime import date, datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import UUID

import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from app.kbl.fcm import FcmMulticastResult, FcmTargetFailure
from app.kbl.models import KblDeviceInstallation, KblGame, KblPushDelivery, KblPushEvent, KblTeam
from app.kbl.push_outbox import (
    PUSH_LEASE, begin_batch_send, claim_next_batch, complete_batch, dispatch_next, supersede_game_start,
)


NOW = datetime(2026, 12, 6, 8, tzinfo=timezone.utc)
EVENT_ID = UUID(int=90)


def _fid(n):
    return f"c{n:021d}"


@pytest.fixture
def outbox():
    engine = create_engine("sqlite://")
    tables = tuple(model.__table__ for model in (KblGame, KblTeam, KblDeviceInstallation, KblPushEvent, KblPushDelivery))
    KblGame.metadata.create_all(engine, tables=tables)
    factory = sessionmaker(bind=engine, autoflush=False)
    try:
        with factory.begin() as db:
            db.add(KblGame(glkey="REG-1", gmkey="G1", game_date=date(2026, 12, 6), phase="REGULAR",
                           status="LIVE", raw={}, fetched_at=NOW, updated_at=NOW))
            db.flush()
            db.add(KblPushEvent(
                id=EVENT_ID, glkey="REG-1", gmkey="G1", event_type="GAME_STARTED", game_date=date(2026, 12, 6),
                home_team_code="06", away_team_code="16", detected_at=NOW, expires_at=NOW + timedelta(minutes=10),
                available_at=NOW, status="PENDING", attempt_count=0, success_count=0, failure_count=0,
                uncertain_count=0, skipped_count=0,
            ))
            for n in range(1, 5):
                db.add(KblDeviceInstallation(
                    device_id=UUID(int=n), installation_id=_fid(n), favorite_team_codes=["06" if n % 2 else "16"],
                    notifications_enabled=True, app_version="1.0", created_at=NOW, updated_at=NOW, last_seen_at=NOW,
                ))
        yield factory, engine
    finally:
        engine.dispose()


def _states(factory):
    with factory() as db:
        return {row.device_id.int: (row.status, row.attempt_count, row.last_error_code) for row in db.scalars(
            select(KblPushDelivery).order_by(KblPushDelivery.device_id),
        )}


def test_partial_success_retries_only_confirmed_rejection_and_never_resends_success(outbox):
    factory, engine = outbox
    checkouts = set()
    event.listen(engine, "checkout", lambda _conn, record, _proxy: checkouts.add(record))
    event.listen(engine, "checkin", lambda _conn, record: checkouts.discard(record))
    calls = []

    def send(fids, *, data, android_ttl_seconds):
        assert not checkouts
        assert set(data) == {"type", "game_id", "game_date", "title", "body"}
        assert android_ttl_seconds == (600 if not calls else 510)
        calls.append(fids)
        if len(calls) == 1:
            return FcmMulticastResult(4, 1, 3, (
                FcmTargetFailure(1, "FCM_QUOTA_EXCEEDED", retry_after_seconds=90),
                FcmTargetFailure(2, "FCM_UNREGISTERED"), FcmTargetFailure(3, "FCM_TIMEOUT"),
            ))
        return FcmMulticastResult(1, 1, 0, ())

    assert dispatch_next(factory, batch_size=500, clock=lambda: NOW, sender=send)
    assert _states(factory) == {
        1: ("ACCEPTED", 1, None), 2: ("PENDING", 1, "FCM_QUOTA_EXCEEDED"),
        3: ("FAILED", 1, "FCM_UNREGISTERED"), 4: ("UNCERTAIN", 1, "FCM_TIMEOUT"),
    }
    assert not dispatch_next(factory, batch_size=500, clock=lambda: NOW + timedelta(seconds=89), sender=send)
    assert dispatch_next(factory, batch_size=500, clock=lambda: NOW + timedelta(seconds=90), sender=send)
    assert calls == [tuple(_fid(n) for n in range(1, 5)), (_fid(2),)]
    with factory() as db:
        pushed = db.get(KblPushEvent, EVENT_ID)
        assert (pushed.status, pushed.success_count, pushed.failure_count, pushed.uncertain_count) == (
            "COMPLETE", 2, 1, 1,
        )


def test_send_rechecks_fid_opt_out_favorites_and_removed_registration(outbox):
    factory, _ = outbox
    with factory.begin() as db:
        _, claim = claim_next_batch(db, now=NOW, batch_size=500)
    with factory.begin() as db:
        db.get(KblDeviceInstallation, UUID(int=1)).installation_id = _fid(11)
        db.get(KblDeviceInstallation, UUID(int=2)).notifications_enabled = False
        db.get(KblDeviceInstallation, UUID(int=3)).favorite_team_codes = ["99"]
        db.delete(db.get(KblDeviceInstallation, UUID(int=4)))
    with factory.begin() as db:
        batch = begin_batch_send(db, claim, now=NOW)
        assert batch.device_ids == (UUID(int=1),) and batch.fids == (_fid(11),)
        assert _fid(11) not in repr(batch)
    with factory.begin() as db:
        assert begin_batch_send(db, claim, now=NOW) is None  # Not callable twice for the same claim.
        complete_batch(db, batch, FcmMulticastResult(1, 1, 0, ()), now=NOW)
    assert _states(factory) == {1: ("ACCEPTED", 1, None), **{
        n: ("SKIPPED", 0, "DEVICE_NOT_ELIGIBLE") for n in (2, 3, 4)
    }}


def test_restart_reclaims_only_pre_send_and_does_not_reuse_old_claim(outbox):
    factory, _ = outbox
    with factory.begin() as db:
        worked, stale = claim_next_batch(db, now=NOW, batch_size=1)
        assert worked and stale is not None
    after = NOW + PUSH_LEASE
    with factory.begin() as db:
        assert claim_next_batch(db, now=after - timedelta(microseconds=1), batch_size=1) == (False, None)
        worked, recovered = claim_next_batch(db, now=after, batch_size=1)
        assert worked and recovered is not None
        assert recovered != stale

        # Inspect persisted columns, not the ORM identity map's pending values.
        event_claim = select(KblPushEvent.status, KblPushEvent.claim_id).where(KblPushEvent.id == EVENT_ID)
        delivery_claim = select(KblPushDelivery.status, KblPushDelivery.claim_id, KblPushDelivery.attempt_count).where(
            KblPushDelivery.event_id == EVENT_ID, KblPushDelivery.device_id == UUID(int=1),
        )
        assert db.execute(event_claim).one() == ("PROCESSING", recovered.claim_id)
        assert db.execute(delivery_claim).one() == ("CLAIMED", recovered.claim_id, 0)
        assert begin_batch_send(db, stale, now=after) is None
        assert db.execute(event_claim).one() == ("PROCESSING", recovered.claim_id)
        assert db.execute(delivery_claim).one() == ("CLAIMED", recovered.claim_id, 0)

        batch = begin_batch_send(db, recovered, now=after)
        assert batch.device_ids == (UUID(int=1),)
        assert db.execute(delivery_claim).one() == ("SENDING", recovered.claim_id, 1)
        assert begin_batch_send(db, recovered, now=after) is None
    assert _states(factory)[1] == ("SENDING", 1, None)

    sender = Mock(return_value=FcmMulticastResult(3, 3, 0, ()))
    restart = after + PUSH_LEASE
    assert dispatch_next(factory, batch_size=500, clock=lambda: restart, sender=sender)
    assert sender.call_args.args == (tuple(_fid(n) for n in (2, 3, 4)),)
    with factory.begin() as db:
        complete_batch(db, batch, FcmMulticastResult(1, 1, 0, ()), now=restart)
    assert _states(factory)[1] == ("UNCERTAIN", 1, "SEND_OUTCOME_UNKNOWN")


def test_expired_unsent_event_does_not_initialize_fcm(outbox):
    factory, _ = outbox
    send = Mock()
    assert dispatch_next(factory, batch_size=500, clock=lambda: NOW + timedelta(minutes=10), sender=send)
    send.assert_not_called()
    assert _states(factory) == {}
    with factory() as db:
        assert db.get(KblPushEvent, EVENT_ID).status == "EXPIRED"


def test_live_claim_cannot_start_send_at_event_expiry(outbox):
    factory, _ = outbox
    expiry = NOW + timedelta(minutes=10)
    with factory.begin() as db:
        worked, claim = claim_next_batch(db, now=expiry - timedelta(seconds=1), batch_size=1)
        assert worked and claim is not None
        assert begin_batch_send(db, claim, now=expiry) is None

    with factory() as db:
        pushed = db.get(KblPushEvent, EVENT_ID)
        assert pushed.status == "EXPIRED"
        assert pushed.claim_id is None and pushed.lease_expires_at is None
    assert _states(factory) == {n: ("SKIPPED", 0, "EVENT_EXPIRED") for n in range(1, 5)}


@pytest.mark.parametrize("remaining,ttl", [(1.9, 1), (0.9, None), (0, None), (-1, None)])
def test_dispatch_calculates_ttl_after_send_reservation(outbox, remaining, ttl):
    factory, _ = outbox
    expiry = NOW + timedelta(minutes=10)
    reserved = expiry - timedelta(seconds=2)
    last = expiry - timedelta(seconds=remaining)
    send = Mock(return_value=FcmMulticastResult(4, 4, 0, ()))
    clock = Mock(side_effect=[reserved, reserved, last, last])
    assert dispatch_next(factory, batch_size=50, clock=clock, sender=send)
    if ttl is None:
        send.assert_not_called()
        with factory() as db:
            assert db.get(KblPushEvent, EVENT_ID).status == "EXPIRED"
    else:
        assert send.call_args.kwargs["android_ttl_seconds"] == ttl


def test_supersession_preserves_accepted_and_sending_and_cancels_rest(outbox):
    factory, _ = outbox
    send = Mock(return_value=FcmMulticastResult(1, 1, 0, ()))
    assert dispatch_next(factory, batch_size=1, clock=lambda: NOW, sender=send)
    with factory.begin() as db:
        _, claim = claim_next_batch(db, now=NOW, batch_size=1)
        batch = begin_batch_send(db, claim, now=NOW)
        assert batch.device_ids == (UUID(int=2),)
    with factory.begin() as db:
        supersede_game_start(db, "REG-1", "G1", now=NOW)
        assert db.get(KblPushEvent, EVENT_ID).claim_id == claim.claim_id
    assert _states(factory) == {
        1: ("ACCEPTED", 1, None), 2: ("SENDING", 1, None),
        3: ("SKIPPED", 0, "EVENT_SUPERSEDED"), 4: ("SKIPPED", 0, "EVENT_SUPERSEDED"),
    }
    with factory.begin() as db:
        quota = FcmTargetFailure(0, "FCM_QUOTA_EXCEEDED", retry_after_seconds=60)
        complete_batch(db, batch, FcmMulticastResult(1, 0, 1, (quota,)), now=NOW)
    assert _states(factory)[1] == ("ACCEPTED", 1, None)
    assert _states(factory)[2] == ("SKIPPED", 1, "EVENT_SUPERSEDED")
    with factory() as db:
        assert db.get(KblPushEvent, EVENT_ID).status == "SUPERSEDED"
    assert not dispatch_next(factory, batch_size=50, clock=lambda: NOW + timedelta(minutes=2), sender=send)


def test_dispatch_chunks_preserve_device_order_and_dont_expand_snapshot(outbox):
    factory, _ = outbox
    send = Mock(return_value=FcmMulticastResult(2, 2, 0, ()))
    assert dispatch_next(factory, batch_size=2, clock=lambda: NOW, sender=send)
    with factory.begin() as db:
        db.add(KblDeviceInstallation(device_id=UUID(int=5), installation_id=_fid(5), favorite_team_codes=["06"],
                                     notifications_enabled=True, app_version="1.0", created_at=NOW,
                                     updated_at=NOW, last_seen_at=NOW))
    assert dispatch_next(factory, batch_size=2, clock=lambda: NOW, sender=send)
    assert not dispatch_next(factory, batch_size=2, clock=lambda: NOW, sender=send)
    assert [call.args[0] for call in send.call_args_list] == [(_fid(1), _fid(2)), (_fid(3), _fid(4))]


def test_retry_limit_and_batch_exception_are_terminal_without_duplicates(outbox):
    factory, _ = outbox
    quota = FcmTargetFailure(0, "FCM_QUOTA_EXCEEDED", retry_after_seconds=60)
    send = Mock(side_effect=[FcmMulticastResult(1, 0, 1, (quota,))] * 3 + [RuntimeError("private details")])
    for seconds in (0, 60, 180):
        assert dispatch_next(factory, batch_size=1, clock=lambda: NOW + timedelta(seconds=seconds), sender=send)
    # At seconds=60 the pending first UUID is due and is selected first again.
    assert _states(factory)[1] == ("FAILED", 3, "FCM_QUOTA_EXCEEDED")
    assert dispatch_next(factory, batch_size=500, clock=lambda: NOW + timedelta(seconds=180), sender=send)
    assert _states(factory)[2] == ("UNCERTAIN", 1, "SEND_OUTCOME_UNKNOWN")
