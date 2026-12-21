"""KBL schedule discovery, KST game-day planning, and read-only Outbox wake times."""

from collections import defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from sqlalchemy import case, func, or_, select

from app.kbl.game_watch import map_observation_rows, observed_status, valid_team_pair
from app.kbl.mapping import KblMappingError, is_non_regular_category, is_regular, map_season
from app.kbl.models import KblGame, KblPushDelivery, KblPushEvent
from app.kbl.reminders import REMINDER_MINUTES, scheduled_start_utc
from app.kbl.services import KST


@dataclass(frozen=True)
class GameHint:
    glkey: str
    gmkey: str
    day: date
    start: datetime | None
    provider_state: str
    observed_state: str | None = None
    seen_live: bool = False
    observed_start: datetime | None = None
    fetched_at: datetime | None = None

    @property
    def key(self):
        return self.glkey, self.gmkey

    @property
    def unfinished(self):
        if self.observed_state == "ENDED":
            return False
        # A schedule-only refresh is not the transition observer. Let Watch
        # consume an observed game's terminal update before going idle.
        return self.provider_state != "ENDED" or self.observed_state is not None


@dataclass(frozen=True)
class WatchPlan:
    state: str
    watch_at: datetime | None
    next_start: datetime | None
    active: tuple[GameHint, ...]
    reconcile: tuple[tuple[str, date], ...] = ()

    @property
    def scopes(self):
        return tuple(sorted({(g.glkey, g.day) for g in self.active}.union(self.reconcile)))


def plan_watch(games, now: datetime, preparation: timedelta, *, open_days=frozenset()) -> WatchPlan:
    """Once a KST game day opens, watch its entire slate until Watch confirms every result."""
    today = now.astimezone(KST).date()
    by_day = defaultdict(list)
    for game in games:
        by_day[game.day].append(game)

    active = []
    upcoming = []
    next_wakes = []
    reconcile = set()
    for day, slate in sorted(by_day.items()):
        # Only the transition observer's confirmed terminal state closes a
        # game day. A schedule-cache status (even ENDED) is not enough.
        if all(g.observed_state == "ENDED" for g in slate):
            continue
        previously_watched = any(
            g.observed_state in ("SCHEDULED", "LIVE", "UNKNOWN") or g.seen_live
            for g in slate if g.observed_state != "ENDED"
        )
        played = any(g.seen_live or g.observed_state in ("LIVE", "ENDED") or g.provider_state == "LIVE"
                     for g in slate)
        if day < today and day not in open_days and not previously_watched and not played:
            continue  # Do not start watching an untouched historical slate.

        starts = []
        for game in slate:
            if game.start is not None:
                starts.append(game.start)
                if (game.unfinished and not game.seen_live
                        and game.provider_state not in ("LIVE", "ENDED") and game.start >= now):
                    upcoming.append(game.start)
            if game.observed_start is not None:
                old_day = game.observed_start.astimezone(KST).date()
                if old_day == day:
                    # A cached time change must not close an already opened
                    # slate before Watch can invalidate its old reminders.
                    starts.append(game.observed_start)
                elif game.observed_state == "SCHEDULED" and now >= game.observed_start - preparation:
                    # A move to another date only revisits the old date to
                    # invalidate its former reservation, not to open the new day.
                    reconcile.add((game.glkey, old_day))
        first_watch = min(starts) - preparation if starts else None
        if day in open_days or played or (first_watch is not None and first_watch <= now):
            active.extend(slate)
        elif first_watch is not None:
            next_wakes.append(first_watch)
    next_start = min(upcoming, default=None)
    if active or reconcile:
        running = any(
            g.provider_state in ("LIVE", "ENDED") or g.seen_live or g.observed_state == "ENDED"
            or ((g.start or g.observed_start) is not None and (g.start or g.observed_start) <= now)
            for g in active
        )
        return WatchPlan("GAME_WATCH_ACTIVE" if running else "GAME_PREPARATION", now, next_start,
                         tuple(active), tuple(sorted(reconcile)))
    return WatchPlan("SCHEDULER_IDLE", min(next_wakes, default=None), next_start, ())


def read_games(db, today: date, horizon_days: int, *, open_days=frozenset()):
    columns = (
        KblGame.glkey, KblGame.gmkey, KblGame.game_date, KblGame.game_start, KblGame.is_started,
        KblGame.is_ended, KblGame.auto_observed_status, KblGame.auto_seen_live,
        KblGame.auto_scheduled_start_at, KblGame.fetched_at,
    )
    tracked_days = select(KblGame.game_date).where(
        KblGame.phase == "REGULAR", KblGame.is_first_team.is_(True),
        KblGame.auto_observed_status.is_distinct_from("ENDED"),
        # Also recover a prolonged delay if it was actually being observed
        # at or after its last verified tip-off, even without a LIVE flag.
        or_(KblGame.auto_seen_live.is_(True), KblGame.auto_observed_at >= KblGame.auto_scheduled_start_at),
    )
    rows = db.execute(select(*columns).where(
        KblGame.phase == "REGULAR", KblGame.is_first_team.is_(True),
        or_(
            KblGame.game_date.between(today - timedelta(days=1), today + timedelta(days=horizon_days)),
            KblGame.game_date.in_(tracked_days),
            KblGame.game_date.in_(open_days),
        ),
    ))
    return [
        GameHint(glkey, gmkey, day, scheduled_start_utc(day, wire), observed_status(started, ended),
                 state, bool(seen), prior, fetched_at)
        for glkey, gmkey, day, wire, started, ended, state, seen, prior, fetched_at in rows
    ]


@dataclass(frozen=True)
class ScheduleSnapshot:
    starts_on: date
    ends_on: date
    checked_at: datetime
    seasons: tuple[dict, ...]
    games: tuple[dict, ...]
    partial: bool

    def freshness(self, now: datetime, max_age: timedelta) -> str:
        today = now.astimezone(KST).date()
        if not self.starts_on <= today < self.ends_on or now - self.checked_at > max_age:
            return "STALE"
        if self.partial:
            return "PARTIAL"
        return "FRESH" if any(row["game_date"] == today for row in self.games) else "NO_GAMES"

    def reusable_at(self, now: datetime, max_age: timedelta) -> bool:
        # A deferred write must not extend the lifetime or KST date range of
        # the original provider response, including across a clock rollback.
        return (self.starts_on == now.astimezone(KST).date()
                and timedelta(0) <= now - self.checked_at < max_age)

    def with_known_games(self, known_games):
        if self.partial:
            return self
        keys = {(g["glkey"], g["gmkey"]) for g in self.games}
        if any(g.unfinished and self.starts_on <= g.day <= self.ends_on and g.key not in keys
               for g in known_games):
            return replace(self, partial=True)
        return self


def fetch_schedule(client, now, horizon_days, known_games=(), *, before_request=None):
    """One bounded schedule probe, no team/standing calls, no DB changes."""
    today = now.astimezone(KST).date()
    end = today + timedelta(days=horizon_days)
    if before_request is not None:
        before_request()
    seasons = tuple(map_season(row) for row in client.seasons())
    all_season_keys = {s["glkey"] for s in seasons}
    if not seasons or len(all_season_keys) != len(seasons):
        raise KblMappingError("missing or duplicate season metadata")
    eligible = [
        s for s in seasons
        if is_regular(s["season_grade"], s["game_code"], s["season_category"])
        and s["starts_on"] <= end and s["ends_on"] >= today
    ]
    if any(
        a["starts_on"] <= b["ends_on"] and b["starts_on"] <= a["ends_on"]
        for i, a in enumerate(eligible) for b in eligible[i + 1:]
    ):
        raise KblMappingError("ambiguous regular season for schedule")
    if before_request is not None:
        before_request()
    raw = client.games(today, end)
    season_keys = {s["glkey"] for s in eligible}
    partial = False
    eligible_row_count = 0
    for row in raw:
        glkey = row.get("glkey")
        if not isinstance(glkey, str) or not glkey.strip():
            partial = True
        elif is_non_regular_category(row.get("seasonCategory")):
            continue  # Watch excludes these rows even when the glkey matches.
        elif glkey in season_keys:
            eligible_row_count += 1
        elif glkey not in all_season_keys:
            partial = True
    games = tuple(
        row for season in eligible for row in map_observation_rows(
            raw, season["glkey"], today, end,
        )
    )
    keys = {(g["glkey"], g["gmkey"]) for g in games}
    if len(keys) != len(games):
        raise KblMappingError("duplicate schedule game")
    # Watch's mapper omits rows with an invalid date or no confirmed regular-season classification.
    partial |= eligible_row_count != len(games)
    partial |= any(
        not valid_team_pair(g["home_team_code"], g["away_team_code"])
        or observed_status(g["is_started"], g["is_ended"]) == "UNKNOWN"
        or (observed_status(g["is_started"], g["is_ended"]) == "SCHEDULED"
            and scheduled_start_utc(g["game_date"], g["game_start"]) is None)
        for g in games
    )
    return ScheduleSnapshot(today, end, now, seasons, games, partial).with_known_games(known_games)


def overlay_schedule(games, snapshot):
    """Preview the supplier schedule without making the comparison worker a writer."""
    hints = {game.key: game for game in games}
    for row in snapshot.games:
        key = row["glkey"], row["gmkey"]
        old = hints.get(key)
        if old and old.fetched_at is not None and old.fetched_at >= snapshot.checked_at:
            continue
        hints[key] = GameHint(
            *key, row["game_date"], scheduled_start_utc(row["game_date"], row["game_start"]),
            observed_status(row["is_started"], row["is_ended"]),
            old.observed_state if old else None, old.seen_live if old else False,
            old.observed_start if old else None, snapshot.checked_at,
        )
    return list(hints.values())


def next_outbox_at(db, *, reminders_enabled: bool):
    event = KblPushEvent
    delivery = KblPushDelivery
    retry = select(func.min(delivery.next_attempt_at)).where(
        delivery.event_id == event.id, delivery.status == "PENDING",
    ).correlate(event).scalar_subquery()
    # available_at is the claim gate; the earliest retry cannot open it early.
    # PROCESSING rows are only claimable when the existing lease expires.
    due = case(
        (event.status == "PROCESSING", event.lease_expires_at),
        else_=func.greatest(
            event.available_at,
            func.least(func.coalesce(retry, event.available_at), event.expires_at),
        ),
    )
    query = select(func.min(due)).where(event.status.in_(("PENDING", "PROCESSING")))
    if not reminders_enabled:
        query = query.where(event.event_type.notin_(tuple(REMINDER_MINUTES)))
    return db.scalar(query)
