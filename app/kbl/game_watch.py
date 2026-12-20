"""Poll and record KBL transitions; this module never sends FCM."""

from datetime import date, datetime, time, timedelta, timezone
from uuid import uuid4

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.kbl.clients import KblClient
from app.kbl.mapping import KblMappingError, active_regular_season, map_game, map_season
from app.kbl.models import KblGame, KblPushEvent
from app.kbl.push_outbox import supersede_game_reminders, supersede_game_start
from app.kbl.reminders import reminder_windows, scheduled_start_utc, valid_provider_game_date
from app.kbl.repositories import KblRepository
from app.kbl.services import KST


def observation_range(season: dict, today: date, *, include_tomorrow: bool = False) -> tuple[date, date]:
    end = today + timedelta(days=int(include_tomorrow))
    return max(season["starts_on"], today - timedelta(days=1)), min(season["ends_on"], end)


def observed_status(started: int | None, ended: int | None) -> str:
    if type(started) is not int or type(ended) is not int:
        return "UNKNOWN"
    return {(0, 0): "SCHEDULED", (1, 0): "LIVE", (1, 1): "ENDED"}.get((started, ended), "UNKNOWN")


def decide_observation(previous, previous_at, current, now, max_gap, *, seen_live=False):
    """Return (state, observed_at, event kind), without modifying gallery status."""
    if previous == "ENDED" or (previous == "LIVE" and current == "SCHEDULED"):
        return previous, previous_at, None
    if previous_at is not None and now <= previous_at:
        return previous, previous_at, None
    if previous_at is None or now - previous_at > max_gap:
        return current, now, None
    if previous not in ("SCHEDULED", "LIVE") or current == "UNKNOWN":
        return current, now, None
    event = {
        ("SCHEDULED", "LIVE"): "GAME_STARTED",
        ("LIVE", "ENDED"): "GAME_ENDED",
        ("SCHEDULED", "ENDED"): "GAME_ENDED",
    }.get((previous, current))
    if seen_live and event == "GAME_STARTED":
        event = None
    return current, now, event


def valid_team_pair(home, away) -> bool:
    return home != away and all(
        isinstance(code, str) and bool(code) and len(code) <= 24 and code == code.strip()
        for code in (home, away)
    )


def persist_observations(
    db: Session, *, glkey: str, rows: list[dict], starts_on: date, ends_on: date,
    now: datetime, max_gap: timedelta, event_ttl: timedelta, reminders_enabled: bool = False,
    tracked_games: frozenset[str] = frozenset(),
    present_elsewhere: frozenset[str] = frozenset(),
    updates: list | None = None,
) -> int:
    """Persist a validated poll in the caller's transaction and shared writer lock."""
    today = now.astimezone(KST).date()
    start_boundary = datetime.combine(starts_on, time.min, tzinfo=KST)
    end_boundary = datetime.combine(ends_on + timedelta(days=1), time.min, tzinfo=KST)
    previous = {
        game.gmkey: (game.auto_observed_status, game.auto_observed_at, game.auto_seen_live,
                     game.auto_scheduled_start_at, game.auto_schedule_revision)
        for game in db.scalars(select(KblGame).where(
            KblGame.glkey == glkey, or_(
                KblGame.game_date.between(starts_on, ends_on),
                KblGame.gmkey.in_([row["gmkey"] for row in rows]),
                (KblGame.auto_scheduled_start_at >= start_boundary) & (KblGame.auto_scheduled_start_at < end_boundary),
            ),
            KblGame.auto_observed_at.is_not(None),
        ))
    }
    if rows:
        changes = KblRepository(db).upsert(KblGame, rows, fetched_at=now)
        if updates is not None:
            updates.extend(changes)
    event_count = 0
    for row in rows:
        gmkey = row["gmkey"]
        old_status, old_at, seen_live, old_start, revision = previous.pop(gmkey, (None,) * 5)
        home, away = row["home_team_code"], row["away_team_code"]
        current = observed_status(row["is_started"], row["is_ended"]) if valid_team_pair(home, away) else "UNKNOWN"
        state, observed_at, event_type = decide_observation(old_status, old_at, current, now, max_gap,
                                                           seen_live=bool(seen_live))
        seen_live = bool(seen_live) or state in ("LIVE", "ENDED")
        _update_observation(db, glkey, gmkey, state, observed_at, seen_live)
        if old_at is None or now > old_at:
            start = None
            if current == "SCHEDULED" and not seen_live:
                start = scheduled_start_utc(row["game_date"], row["game_start"])
            if revision is not None and start != old_start:
                supersede_game_reminders(db, glkey, gmkey, now=now)
            if start is not None:
                if start != old_start:
                    revision = (revision or 0) + 1
                    db.execute(update(KblGame).where(KblGame.glkey == glkey, KblGame.gmkey == gmkey).values(
                        auto_scheduled_start_at=start, auto_schedule_revision=revision,
                    ))
                if reminders_enabled and row["game_date"] >= today:
                    for kind, available_at, expires_at in reminder_windows(start, now):
                        event_count += _enqueue_event(db, row, kind, now, available_at, expires_at,
                                                      revision=revision, scheduled_start_at=start)
        # Yesterday's rows are fetched for overnight play, not historical alerts.
        if event_type and (row["game_date"] == today or (
            row["game_date"] < today and (old_status == "LIVE" or gmkey in tracked_games)
        )):
            inserted = _enqueue_event(db, row, event_type, now, now, now + event_ttl)
            event_count += inserted
            if inserted and event_type == "GAME_ENDED":
                supersede_game_start(db, glkey, gmkey, now=now)

    for gmkey, (old_status, old_at, seen_live, _, revision) in previous.items():
        # An omitted game is not evidence of a transition; break continuity.
        if gmkey not in present_elsewhere and old_status not in ("UNKNOWN", "ENDED") and now > old_at:
            _update_observation(db, glkey, gmkey, "UNKNOWN", now, seen_live)
            if revision is not None:
                supersede_game_reminders(db, glkey, gmkey, now=now)
    return event_count


def _enqueue_event(db, row, kind, now, available_at, expires_at, *, revision=0, scheduled_start_at=None):
    return db.scalar(insert(KblPushEvent).values(
        id=uuid4(), glkey=row["glkey"], gmkey=row["gmkey"], event_type=kind, game_date=row["game_date"],
        home_team_code=row["home_team_code"], away_team_code=row["away_team_code"], detected_at=now,
        expires_at=expires_at, available_at=available_at, schedule_revision=revision,
        scheduled_start_at=scheduled_start_at, status="PENDING", attempt_count=0, success_count=0,
        failure_count=0, uncertain_count=0, skipped_count=0,
    ).on_conflict_do_nothing(constraint="uq_kbl_push_game_event").returning(KblPushEvent.id)) is not None


def _update_observation(db, glkey, gmkey, state, observed_at, seen_live):
    db.execute(update(KblGame).where(KblGame.glkey == glkey, KblGame.gmkey == gmkey).values(
        auto_observed_status=state, auto_observed_at=observed_at, auto_seen_live=seen_live,
    ))


def map_observation_rows(raw_rows, glkey, starts_on, ends_on):
    rows = []
    for raw in raw_rows:
        if raw.get("glkey") != glkey:
            continue
        if not valid_provider_game_date(raw.get("gameDate")):
            # Let the missing-observation path invalidate any old reminder.
            continue
        # The regular mapper is unchanged for manual sync. The watcher treats a
        # missing flag as unknown and keeps the actual unmodified raw object.
        game_start = raw.get("gameStart")
        row = map_game({"isStarted": None, "isEnded": None} | raw | {
            "gameStart": game_start if isinstance(game_start, str) else None,
        }, glkey)
        if row["phase"] != "REGULAR" or row["is_first_team"] is not True:
            continue
        if not starts_on <= row["game_date"] <= ends_on:
            raise KblMappingError("game outside requested observation dates")
        row["raw"] = raw
        rows.append(row)
    return rows


def poll_games(
    db: Session, client: KblClient, *, max_gap: timedelta, event_ttl: timedelta,
    clock=lambda: datetime.now(timezone.utc),
    reminders_enabled: bool = False,
    updates: list | None = None,
) -> dict:
    today = clock().astimezone(KST).date()
    season = active_regular_season([map_season(row) for row in client.seasons()], today)
    glkey = season["glkey"]
    starts_on, ends_on = observation_range(season, today, include_tomorrow=reminders_enabled)
    rows = map_observation_rows(client.games(starts_on, ends_on), glkey, starts_on, ends_on)
    now = clock()
    if now.astimezone(KST).date() != today:
        return {"status": "DATE_ROLLOVER", "observed": 0, "queued": 0}
    changes = []
    with db.begin():
        queued = persist_observations(
            db, glkey=glkey, rows=rows, starts_on=starts_on, ends_on=ends_on,
            now=now, max_gap=max_gap, event_ttl=event_ttl,
            reminders_enabled=reminders_enabled, updates=changes,
        )
    if updates is not None:
        updates.extend(changes)
    return {"status": "OK", "observed": len(rows), "queued": queued}
