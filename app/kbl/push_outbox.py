"""KBL delivery claims and durable FCM outcomes. Lock event before deliveries."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import json
from math import floor
from uuid import UUID, uuid4

from sqlalchemy import and_, func, or_, select

from app.kbl.fcm import FcmTargetFailure, is_valid_installation_id, send_to_installations
from app.kbl.game_notifications import game_event_data
from app.kbl.models import KblGame, KblPushDelivery, KblPushEvent, KblTeam
from app.kbl.reminders import REMINDER_MINUTES, reminder_text, scheduled_start_utc
from app.kbl.repositories import KblRepository


PUSH_LEASE = timedelta(seconds=180)
MAX_DELIVERY_ATTEMPTS = 3
_DEFINITE_FAILURES = frozenset({
    "FCM_UNREGISTERED", "FCM_SENDER_ID_MISMATCH", "FCM_INVALID_MESSAGE", "FCM_AUTH_FAILED",
    "FCM_PERMISSION_DENIED", "FCM_SDK_UNAVAILABLE", "FCM_NOT_CONFIGURED", "FCM_CREDENTIAL_NOT_FOUND",
    "FCM_CREDENTIAL_UNREADABLE", "FCM_CREDENTIAL_NOT_FILE", "FCM_INVALID_CREDENTIAL",
    "FCM_PROJECT_MISMATCH", "FCM_INITIALIZATION_FAILED",
    "FCM_TRANSPORT_UNSAFE",
})
_OTHER_CODES = frozenset({
    "FCM_QUOTA_EXCEEDED", "FCM_SEND_FAILED", "FCM_TIMEOUT", "FCM_UNAVAILABLE", "FCM_INVALID_BATCH_RESPONSE",
})


@dataclass(frozen=True)
class PushClaim:
    event_id: UUID
    claim_id: UUID


@dataclass(frozen=True)
class PushBatch:
    claim: PushClaim
    device_ids: tuple[UUID, ...]
    fids: tuple[str, ...] = field(repr=False)
    data: dict[str, str] = field(repr=False)
    send_before: datetime
    expires_at: datetime


def _utc(value: datetime) -> datetime:
    # SQLite-only unit tests return naive UTC for timezone-aware columns.
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _deliveries(db, event_id, *conditions):
    return db.scalars(select(KblPushDelivery).where(KblPushDelivery.event_id == event_id, *conditions))


def _clear_claim(delivery):
    delivery.claim_id = delivery.lease_expires_at = None


def _refresh_event(db, event, now):
    db.flush()
    grouped = {
        status: (count, next_attempt)
        for status, count, next_attempt in db.execute(select(
            KblPushDelivery.status, func.count(), func.min(KblPushDelivery.next_attempt_at),
        ).where(KblPushDelivery.event_id == event.id).group_by(KblPushDelivery.status))
    }
    event.success_count = grouped.get("ACCEPTED", (0, None))[0]
    event.failure_count = grouped.get("FAILED", (0, None))[0]
    event.uncertain_count = grouped.get("UNCERTAIN", (0, None))[0]
    event.skipped_count = grouped.get("SKIPPED", (0, None))[0]
    event.claim_id = event.lease_expires_at = None
    next_attempt = grouped.get("PENDING", (0, None))[1]
    if event.superseded_at is not None:
        event.status = "SUPERSEDED"
    elif next_attempt is not None and not _expired(event, now):
        event.status = "PENDING"
        event.available_at = min(_utc(next_attempt), _utc(event.expires_at))
    else:
        event.status = "EXPIRED" if _expired(event, now) else "COMPLETE"


def _expired(event, now):
    return _utc(event.expires_at) - now < timedelta(seconds=1)


def _skip_pending(db, event_id, code):
    for delivery in _deliveries(db, event_id, KblPushDelivery.status.in_(("PENDING", "CLAIMED"))):
        delivery.status, delivery.last_error_code = "SKIPPED", code
        _clear_claim(delivery)


def supersede_game_start(db, glkey: str, gmkey: str, *, now: datetime) -> None:
    _supersede_game_events(db, glkey, gmkey, ("GAME_STARTED",), now)


def supersede_game_reminders(db, glkey: str, gmkey: str, *, now: datetime) -> None:
    _supersede_game_events(db, glkey, gmkey, tuple(REMINDER_MINUTES), now)


def _supersede_game_events(db, glkey, gmkey, kinds, now):
    # Same event-row lock and event-before-delivery order used by the dispatcher.
    events = db.scalars(select(KblPushEvent).where(
        KblPushEvent.glkey == glkey, KblPushEvent.gmkey == gmkey, KblPushEvent.event_type.in_(kinds),
        KblPushEvent.status.in_(("PENDING", "PROCESSING")),
        KblPushEvent.superseded_at.is_(None),
    ).order_by(KblPushEvent.id).with_for_update()).all()
    for event in events:
        event.superseded_at = now
        _skip_pending(db, event.id, "EVENT_SUPERSEDED")
        sending = db.scalar(select(KblPushDelivery.event_id).where(
            KblPushDelivery.event_id == event.id, KblPushDelivery.status == "SENDING",
        ).limit(1))
        if sending is None:
            _refresh_event(db, event, now)
    if events:
        db.flush()


def claim_next_batch(db, *, now: datetime, batch_size: int, reminders_enabled: bool = True) -> tuple[bool, PushClaim | None]:
    """Claim a batch in the current transaction; bool includes cleanup-only work."""
    if not 1 <= batch_size <= 500:
        raise ValueError("INVALID_KBL_PUSH_BATCH_SIZE")
    query = select(KblPushEvent).where(or_(
        and_(KblPushEvent.status == "PENDING", KblPushEvent.available_at <= now),
        and_(KblPushEvent.status == "PROCESSING", KblPushEvent.lease_expires_at <= now),
    ))
    if not reminders_enabled:
        query = query.where(KblPushEvent.event_type.notin_(tuple(REMINDER_MINUTES)))
    event = db.scalar(query.order_by(KblPushEvent.available_at, KblPushEvent.id).limit(1).with_for_update(skip_locked=True))
    if event is None:
        return False, None
    if event.status == "PROCESSING":
        for delivery in _deliveries(db, event.id, KblPushDelivery.status.in_(("CLAIMED", "SENDING"))):
            if delivery.status == "SENDING":
                delivery.status, delivery.last_error_code = "UNCERTAIN", "SEND_OUTCOME_UNKNOWN"
            else:
                delivery.status = "PENDING"
            _clear_claim(delivery)
    if event.superseded_at is not None or _expired(event, now):
        _skip_pending(db, event.id, "EVENT_SUPERSEDED" if event.superseded_at is not None else "EVENT_EXPIRED")
        _refresh_event(db, event, now)
        return True, None

    if event.recipients_selected_at is None:
        for device_id, _ in KblRepository(db).favorite_device_targets(event.home_team_code, event.away_team_code):
            db.add(KblPushDelivery(event_id=event.id, device_id=device_id, status="PENDING",
                                   attempt_count=0, next_attempt_at=now))
        event.recipients_selected_at = now
    db.flush()
    deliveries = db.scalars(select(KblPushDelivery).where(
        KblPushDelivery.event_id == event.id, KblPushDelivery.status == "PENDING",
        KblPushDelivery.next_attempt_at <= now,
    ).order_by(KblPushDelivery.device_id).limit(batch_size)).all()
    if not deliveries:
        _refresh_event(db, event, now)
        return True, None
    claim = PushClaim(event.id, uuid4())
    event.status, event.claim_id, event.lease_expires_at = "PROCESSING", claim.claim_id, now + PUSH_LEASE
    event.attempt_count += 1
    for delivery in deliveries:
        delivery.status, delivery.claim_id = "CLAIMED", claim.claim_id
        delivery.lease_expires_at = event.lease_expires_at
    # The worker uses autoflush=False. Publish both sides of the claim to SQL
    # in this transaction before ownership is checked, without committing it.
    db.flush()
    return True, claim


def _owner_event(db, claim):
    return db.scalar(select(KblPushEvent).where(
        KblPushEvent.id == claim.event_id, KblPushEvent.claim_id == claim.claim_id,
        KblPushEvent.status == "PROCESSING",
    ).with_for_update())


def begin_batch_send(db, claim: PushClaim, *, now: datetime,
                     reminder_max_age: timedelta = timedelta(minutes=5)) -> PushBatch | None:
    """Recheck opt-in and reserve sending. Commit before running any FCM call."""
    event = _owner_event(db, claim)
    if event is None or now >= _utc(event.lease_expires_at) or now < _utc(event.available_at):
        return None
    deliveries = db.scalars(select(KblPushDelivery).where(
        KblPushDelivery.event_id == event.id, KblPushDelivery.claim_id == claim.claim_id,
        KblPushDelivery.status == "CLAIMED",
    ).order_by(KblPushDelivery.device_id)).all()
    if not deliveries:
        return None  # Already transitioned to SENDING by this claim.
    if event.superseded_at is not None or _expired(event, now):
        _skip_pending(db, event.id, "EVENT_SUPERSEDED" if event.superseded_at is not None else "EVENT_EXPIRED")
        _refresh_event(db, event, now)
        return None
    title_body = _notification_text(db, event, now, reminder_max_age)
    if title_body is None:
        event.superseded_at = now
        _skip_pending(db, event.id, "REMINDER_NOT_VERIFIABLE")
        _refresh_event(db, event, now)
        return None
    targets = dict(KblRepository(db).favorite_device_targets(
        event.home_team_code, event.away_team_code, device_ids=[row.device_id for row in deliveries],
    ))
    device_ids, fids = [], []
    event.lease_expires_at = now + PUSH_LEASE
    for delivery in deliveries:
        fid = targets.get(delivery.device_id)
        if fid is None:
            delivery.status, delivery.last_error_code = "SKIPPED", "DEVICE_NOT_ELIGIBLE"
            _clear_claim(delivery)
        elif not is_valid_installation_id(fid):
            delivery.status, delivery.last_error_code = "FAILED", "FCM_INVALID_INSTALLATION_ID"
            _clear_claim(delivery)
        else:
            delivery.status, delivery.started_at = "SENDING", now
            delivery.lease_expires_at = event.lease_expires_at
            delivery.attempt_count += 1
            device_ids.append(delivery.device_id)
            fids.append(fid)
    if not device_ids:
        _refresh_event(db, event, now)
        return None
    # JSON-array encoding makes the composite ID unambiguous even if keys contain separators.
    game_id = json.dumps([event.glkey, event.gmkey], ensure_ascii=False, separators=(",", ":"))
    data = game_event_data(event.event_type, game_id, event.game_date, *title_body)
    # A second start in this transaction must see SENDING, not CLAIMED.
    db.flush()
    expires_at = _utc(event.expires_at)
    return PushBatch(claim, tuple(device_ids), tuple(fids), data, min(expires_at, event.lease_expires_at), expires_at)


def _notification_text(db, event, now, reminder_max_age):
    codes = (event.home_team_code, event.away_team_code)
    is_reminder = event.event_type in REMINDER_MINUTES
    if is_reminder:
        # No game-row lock here: the watcher locks game then event, not the reverse.
        game = db.get(KblGame, (event.glkey, event.gmkey))
        if (
            game is None or game.auto_observed_status != "SCHEDULED" or game.auto_seen_live
            or game.auto_schedule_revision != event.schedule_revision or game.auto_observed_at is None
            or not timedelta(0) <= now - _utc(game.auto_observed_at) <= reminder_max_age
            or game.auto_scheduled_start_at is None
            or _utc(game.auto_scheduled_start_at) != _utc(event.scheduled_start_at)
            or scheduled_start_utc(game.game_date, game.game_start) != _utc(event.scheduled_start_at)
            or (game.is_started, game.is_ended) != (0, 0)
            or (game.home_team_code, game.away_team_code) != codes
        ):
            return None
    names = dict(db.execute(select(KblTeam.team_code, KblTeam.full_name if is_reminder else KblTeam.name).where(
        KblTeam.team_code.in_(codes),
    )).all())
    if is_reminder:
        home, away = (names.get(code) for code in codes)
        if not (home and home.strip() and away and away.strip()):
            return None
        return reminder_text(event.event_type, _utc(event.scheduled_start_at), home, away)
    home, away = (names.get(code) or code for code in codes)
    label = "시작" if event.event_type == "GAME_STARTED" else "종료"
    return f"KBL 경기 {label}", f"{home} vs {away} 경기 {label}"


def _batch_failures(batch, result) -> dict[int, FcmTargetFailure]:
    total = len(batch.device_ids)
    if result is not None:
        failures = {entry.input_index: entry for entry in result.failures}
        if (result.target_count == total and result.failure_count == len(result.failures) == len(failures)
                and result.success_count + result.failure_count == total
                and all(type(index) is int and 0 <= index < total for index in failures)):
            return failures
    return {index: FcmTargetFailure(index, "SEND_OUTCOME_UNKNOWN", delivery_unknown=True) for index in range(total)}


def complete_batch(db, batch: PushBatch, result, *, now: datetime, not_sent: bool = False) -> None:
    event = _owner_event(db, batch.claim)
    if event is None:
        return  # A recovered/new-generation claim owns this event now.
    failures = _batch_failures(batch, result)
    deliveries = {row.device_id: row for row in _deliveries(
        db, event.id, KblPushDelivery.claim_id == batch.claim.claim_id, KblPushDelivery.status == "SENDING",
    )}
    for index, device_id in enumerate(batch.device_ids):
        delivery = deliveries[device_id]
        _clear_claim(delivery)
        error = failures.get(index)
        if not_sent:
            delivery.status, delivery.last_error_code = "SKIPPED", "SEND_WINDOW_EXPIRED"
        elif error is None:
            delivery.status, delivery.accepted_at, delivery.last_error_code = "ACCEPTED", now, None
        else:
            _record_failure(delivery, error, now, _utc(event.expires_at))
            if event.superseded_at is not None and delivery.status == "PENDING":
                delivery.status, delivery.last_error_code = "SKIPPED", "EVENT_SUPERSEDED"
    if _expired(event, now):
        _skip_pending(db, event.id, "EVENT_EXPIRED")
    _refresh_event(db, event, now)


def _record_failure(delivery, failure, now, expires_at):
    code = failure.error_code
    safe_code = code if code in _DEFINITE_FAILURES | _OTHER_CODES else "SEND_OUTCOME_UNKNOWN"
    delivery.last_error_code = safe_code
    if not failure.delivery_unknown and code == "FCM_QUOTA_EXCEEDED" and failure.retry_after_seconds is not None:
        retry_at = now + timedelta(seconds=max(failure.retry_after_seconds, 60 * 2 ** (delivery.attempt_count - 1)))
        if delivery.attempt_count < MAX_DELIVERY_ATTEMPTS and retry_at < expires_at:
            delivery.status, delivery.next_attempt_at = "PENDING", retry_at
        else:
            delivery.status = "FAILED"
    elif not failure.delivery_unknown and code in _DEFINITE_FAILURES:
        delivery.status = "FAILED"
    else:
        delivery.status = "UNCERTAIN"


def dispatch_next(session_factory, *, batch_size: int, clock=lambda: datetime.now(timezone.utc),
                  sender=send_to_installations, reminders_enabled: bool = True,
                  reminder_max_age: timedelta = timedelta(minutes=5),
                  before_send=None) -> bool:
    """Perform at most one batch. No database transaction spans the network call."""
    with session_factory.begin() as db:
        worked, claim = claim_next_batch(db, now=clock(), batch_size=batch_size, reminders_enabled=reminders_enabled)
    if claim is None:
        return worked
    with session_factory.begin() as db:
        batch = begin_batch_send(db, claim, now=clock(), reminder_max_age=reminder_max_age)
    if batch is None:
        return True
    if before_send is not None:
        # On lost leadership leave the committed SENDING reservation to the
        # existing lease/UNCERTAIN policy rather than starting an external call.
        before_send()
    now = clock()
    ttl_seconds = floor((batch.expires_at - now).total_seconds())
    not_sent = now >= batch.send_before or ttl_seconds < 1
    result = None
    if not not_sent:
        try:
            result = sender(batch.fids, data=batch.data, android_ttl_seconds=ttl_seconds)
        except Exception:
            # The call began. Without an authoritative result, never resend.
            pass
    with session_factory.begin() as db:
        complete_batch(db, batch, result, now=clock(), not_sent=not_sent)
    return True
