"""Collect only current regular-season standings, with durable attempt fencing."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from math import ceil
from typing import Literal

from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.kbl.clients import KblProviderError
from app.kbl.mapping import KblMappingError, active_regular_season, map_standing
from app.kbl.models import KblSeason, KblStanding, KblSyncRun
from app.kbl.repositories import KblRepository, KblStandingCoverageError
from app.kbl.schemas import StandingResponse
from app.kbl.services import KST
from app.kbl.sync_lock import KBL_STANDINGS_LOCK


REFRESH_COOLDOWN = timedelta(minutes=5)
MAX_SEASON_AGE = timedelta(hours=24)
Trigger = Literal["scheduled", "manual"]


class StandingsOwnershipLost(RuntimeError):
    pass


@dataclass(frozen=True)
class RefreshResult:
    status: str
    rows: tuple[StandingResponse, ...] = ()
    reason: str | None = None
    retry_after: int | None = None


def scheduled_day(now):
    """23:00–23:59 KST; no replay of missed previous calendar days."""
    local = now.astimezone(KST)
    return local.date() if local.hour == 23 else None


def _utc(value):
    # SQLite fixtures store naive UTC; PostgreSQL TIMESTAMPTZ is aware.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _select_season(db, now):
    today = now.astimezone(KST).date()
    seasons = [{
        "glkey": row.glkey, "starts_on": row.starts_on, "ends_on": row.ends_on,
        "season_grade": row.season_grade, "game_code": row.game_code,
        "season_category": row.season_category, "fetched_at": row.fetched_at,
    } for row in db.scalars(select(KblSeason).where(
        KblSeason.starts_on <= today, KblSeason.ends_on >= today,
    ))]
    season = active_regular_season(seasons, today)
    age = now - _utc(season["fetched_at"])
    if age < timedelta(0) or age > MAX_SEASON_AGE:
        raise KblMappingError("stale current regular season metadata")
    return season["glkey"]


def _area(trigger, day, status, **details):
    return {"standings": {
        "trigger": trigger, "scheduled_date": day.isoformat() if day else None,
        "status": status, **details,
    }}


def _verify_lock(db, connection, pid):
    if connection.invalidated:
        raise StandingsOwnershipLost()
    # Verify the original DB session, not just an SQLAlchemy Connection
    # object that might have reconnected after provider I/O.
    current = db.execute(text("""
        SELECT pg_backend_pid(), EXISTS (
            SELECT 1 FROM pg_locks
            WHERE locktype = 'advisory' AND pid = pg_backend_pid()
              AND classid::bigint = :upper AND objid::bigint = :lower
              AND objsubid = 1 AND mode = 'ExclusiveLock' AND granted
        )
    """), {"upper": KBL_STANDINGS_LOCK >> 32, "lower": KBL_STANDINGS_LOCK & 0xFFFFFFFF}).one()
    if tuple(current) != (pid, True):
        raise StandingsOwnershipLost()


def refresh_standings(engine, client, *, trigger: Trigger, clock=None, before_request=None):
    """A dedicated session owns the lock across short, separate transactions.

    Commit the attempt before any HTTP call. A crash may leave RUNNING, but
    the same scheduled day is fenced and manual attempts are still throttled.
    Do not hold a DB transaction during provider I/O.
    """
    clock = clock or (lambda: datetime.now(timezone.utc))
    with engine.connect() as connection:
        try:
            with connection.begin():
                pid, acquired = connection.execute(text(
                    "SELECT pg_backend_pid(), pg_try_advisory_lock(:key)"
                ), {"key": KBL_STANDINGS_LOCK}).one()
            if not acquired:
                return RefreshResult("BUSY")
            with Session(bind=connection) as db:
                return _refresh_owned(db, connection, pid, client, trigger, clock, before_request)
        finally:
            # Never return a session-lock-bearing socket to the pool, even
            # when acquisition or the commit outcome is uncertain.
            connection.invalidate()


def _refresh_owned(db, connection, pid, client, trigger, clock, before_request):
    now = clock()
    day = scheduled_day(now) if trigger == "scheduled" else None
    if trigger == "scheduled" and day is None:
        return RefreshResult("NOT_DUE")
    with db.begin():
        _verify_lock(db, connection, pid)
        repo = KblRepository(db)
        if day is not None and repo.scheduled_standings_attempt(day) is not None:
            return RefreshResult("ALREADY_ATTEMPTED")
        recent = repo.latest_standings_attempt()
        if recent is not None:
            last = max(_utc(recent.started_at), _utc(recent.finished_at or recent.started_at))
            remaining = (last + REFRESH_COOLDOWN - now).total_seconds()
            if remaining > 0:
                return RefreshResult("COOLDOWN", retry_after=ceil(remaining))
        run = KblSyncRun(
            started_at=now, status="RUNNING", areas=_area(trigger, day, "SKIPPED"),
        )
        db.add(run)
        db.flush()
        run_id = run.id
        try:
            glkey = _select_season(db, now)
        except KblMappingError:
            # A missing/ambiguous/stale season never permits an unscoped call.
            run.status = "FAILED"
            run.finished_at = clock()
            run.areas = _area(trigger, day, "FAILED", error="ACTIVE_REGULAR_SEASON_UNAVAILABLE")
            return RefreshResult("FAILED", reason="ACTIVE_REGULAR_SEASON_UNAVAILABLE")
        run.glkey = glkey

    reason = None
    try:
        if before_request is not None:
            before_request()
        rows = [map_standing(raw, glkey) for raw in client.standings()]
        fetched_at = clock()
        if fetched_at < now:
            raise KblMappingError("clock moved backwards during standings request")
        if before_request is not None:
            before_request()
        with db.begin():
            _verify_lock(db, connection, pid)
            # Recheck season selection in case the schedule writer updated
            # season metadata during the request or KST crossed midnight.
            if _select_season(db, fetched_at) != glkey:
                raise KblMappingError("active regular season changed during request")
            repo = KblRepository(db)
            repo.upsert_standings_snapshot(glkey, rows, fetched_at=fetched_at)
            run = db.get(KblSyncRun, run_id)
            run.status = "SUCCESS"
            run.finished_at = fetched_at
            run.areas = _area(trigger, day, "SUCCESS", count=len(rows))
            result = tuple(StandingResponse.model_validate(row) for row in repo.standings(glkey))
        return RefreshResult("SUCCESS", rows=result)
    except KblProviderError as exc:
        reason = exc.code
    except KblStandingCoverageError as exc:
        reason = str(exc)
    except KblMappingError:
        reason = "INVALID_STANDINGS_OR_SEASON_CHANGED"
    except SQLAlchemyError:
        reason = "DATABASE_WRITE_FAILED"
    # The failed write rolled back. Record failure only if this connection
    # still owns the lock; otherwise leave the committed attempt fenced.
    with db.begin():
        _verify_lock(db, connection, pid)
        run = db.get(KblSyncRun, run_id)
        run.status = "FAILED"
        run.finished_at = clock()
        run.areas = _area(trigger, day, "FAILED", error=reason)
    return RefreshResult("FAILED", reason=reason)
