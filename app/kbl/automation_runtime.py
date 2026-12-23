"""KBL loops supervised by one PostgreSQL session-lock owner."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from random import uniform
import signal
from threading import Event, Lock, Thread
from time import monotonic, time

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.kbl.automation_schedule import fetch_schedule, next_outbox_at, overlay_schedule, plan_watch, read_games
from app.kbl.clients import KblClient, KblProviderError
from app.kbl.game_updates import publish_updates
from app.kbl.game_watch import map_observation_rows, persist_observations
from app.kbl.mapping import KblMappingError
from app.kbl.models import KblGame, KblSeason
from app.kbl.push_outbox import dispatch_next
from app.kbl.repositories import KblRepository
from app.kbl.services import KST
from app.kbl.standings_refresh import StandingsOwnershipLost, refresh_standings, scheduled_day
from app.kbl.sync_lock import KBL_AUTOMATION_LOCK, KBL_COMPARISON_LOCK, try_kbl_sync_lock


REQUIRED_REVISION = "20261213_0021"
# These BookManager revisions leave the KBL schema unchanged.
COMPATIBLE_REVISIONS = frozenset({
    REQUIRED_REVISION, "20261214_0022", "20261215_0023", "20261215_0024", "20261216_0025", "20261217_0026",
    "20261223_0027",
})
HEARTBEAT_PATH = Path("/tmp/kbl-automation-health.json")
HEARTBEAT_MAX_AGE = 240
OWNER_CHECK_SECONDS = 5
DRAIN_SECONDS = 90  # Compose allows more time than the supervisor's join budget.
LOOP_NAMES = ("schedule", "watch", "outbox")


class AutomationOwnershipLost(RuntimeError):
    pass


class AutomationBusy(RuntimeError):
    def __init__(self, snapshot=None):
        super().__init__()
        self.snapshot = snapshot


class IncompatibleSchema(RuntimeError):
    pass


def utcnow():
    return datetime.now(timezone.utc)


def log(status, **fields):
    print(json.dumps({"status": status, **fields}, default=str), flush=True)


def report_error(loop, exc):
    reason = exc.code if isinstance(exc, KblProviderError) else type(exc).__name__
    log("AUTOMATION_ERROR", loop=loop, reason=reason)


def require_schema(connection):
    revisions = connection.execute(text("SELECT version_num FROM public.alembic_version")).scalars().all()
    if len(revisions) != 1 or revisions[0] not in COMPATIBLE_REVISIONS:
        raise IncompatibleSchema()


class AutomationOwner:
    def __init__(self, connection, key):
        self.connection = connection
        self.key = key
        self.pid = None
        self.lost = Event()
        self.mutex = Lock()

    def acquire(self):
        with self.connection.begin():
            require_schema(self.connection)
            pid, acquired = self.connection.execute(text(
                "SELECT pg_backend_pid(), pg_try_advisory_lock(:key)"
            ), {"key": self.key}).one()
        if acquired:
            self.pid = pid
        return bool(acquired)

    def verify(self):
        with self.mutex:
            if self.lost.is_set():
                raise AutomationOwnershipLost()
            try:
                if self.connection.invalidated:
                    raise AutomationOwnershipLost()
                # A pooled connection must never silently reconnect and act
                # as the original owner. Check both the PID and the held key.
                row = self.connection.execute(text("""
                    SELECT pg_backend_pid(), EXISTS (
                        SELECT 1 FROM pg_locks
                        WHERE locktype = 'advisory' AND pid = pg_backend_pid()
                          AND classid::bigint = :upper AND objid::bigint = :lower
                          AND objsubid = 1 AND mode = 'ExclusiveLock' AND granted
                    )
                """), {"upper": self.key >> 32, "lower": self.key & 0xFFFFFFFF}).one()
                self.connection.commit()
                if tuple(row) != (self.pid, True):
                    raise AutomationOwnershipLost()
            except (SQLAlchemyError, AutomationOwnershipLost):
                self.lost.set()
                raise AutomationOwnershipLost() from None


@contextmanager
def own_automation(engine, compare: bool):
    with engine.connect() as connection:
        owner = AutomationOwner(connection, KBL_COMPARISON_LOCK if compare else KBL_AUTOMATION_LOCK)
        try:
            if not owner.acquire():
                raise AutomationBusy()
            yield owner
        finally:
            # This is a session lock. Physically discard its socket, instead
            # of returning a potentially locked session to SQLAlchemy's pool.
            connection.invalidate()


def healthy(path=HEARTBEAT_PATH, *, now=None):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        now = time() if now is None else now
        return state["ready"] is True and all(
            0 <= now - state["heartbeats"][name] <= HEARTBEAT_MAX_AGE
            for name in (*LOOP_NAMES, "owner")
        )
    except (OSError, ValueError, KeyError, TypeError):
        return False


class Automation:
    def __init__(self, engine, sessions, owner, config, *, clock=utcnow, client_factory=KblClient,
                 dispatch=dispatch_next, heartbeat_path=HEARTBEAT_PATH):
        self.engine = engine
        self.sessions = sessions
        self.owner = owner
        self.config = config
        self.clock = clock
        self.client_factory = client_factory
        self.dispatch = dispatch
        self.heartbeat_path = heartbeat_path
        self.compare = config.KBL_AUTOMATION_MODE == "compare"
        self.preparation = timedelta(minutes=config.KBL_AUTOMATION_PREP_MINUTES)
        # Aim for at least two observations within the configured trust interval.
        self.watch_interval = min(config.KBL_AUTOMATION_WATCH_SECONDS,
                                  max(15, config.KBL_GAME_MAX_OBSERVATION_GAP_SECONDS / 2))
        self.max_gap = timedelta(seconds=config.KBL_GAME_MAX_OBSERVATION_GAP_SECONDS)
        self.stop = Event()
        self.fatal = Event()
        self.watch_wake = Event()
        self.push_wake = Event()
        self.update_lock = Lock()
        self.pending_updates = {}
        self.beats = {}
        self.failed_loops = set()
        self.beat_lock = Lock()
        self.provider_resume_at = None
        self.open_watch_days = frozenset()

    def request_stop(self):
        self.stop.set()
        self.watch_wake.set()
        self.push_wake.set()

    def beat(self, name):
        with self.beat_lock:
            self.beats[name] = time()

    def write_health(self, ready):
        with self.beat_lock:
            record = {"ready": ready, "mode": self.config.KBL_AUTOMATION_MODE,
                      "heartbeats": dict(self.beats), "errors": sorted(self.failed_loops)}
        tmp = self.heartbeat_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(record), encoding="utf-8")
        tmp.replace(self.heartbeat_path)

    def run(self):
        self.write_health(False)
        threads = [
            Thread(target=self._worker, args=(name, method), daemon=True, name=f"kbl-{name}")
            for name, method in (("schedule", self.schedule_loop), ("watch", self.watch_loop),
                                 ("outbox", self.outbox_loop))
        ]
        # A standings-only failure must not make the existing game/FCM
        # supervisor unhealthy or stop its three critical loops.
        standings_thread = Thread(target=self._standings_worker, daemon=True, name="kbl-standings")
        all_threads = [*threads, standings_thread]
        previous_handlers = {sig: signal.signal(sig, lambda *_: self.request_stop())
                             for sig in (signal.SIGTERM, signal.SIGINT)}
        failed = False
        try:
            for worker in all_threads:
                worker.start()
            log("AUTOMATION_RECOVERED", mode=self.config.KBL_AUTOMATION_MODE)
            while not self.stop.is_set():
                self.owner.verify()
                self.beat("owner")
                with self.beat_lock:
                    stale = any(time() - self.beats.get(name, time()) > HEARTBEAT_MAX_AGE for name in LOOP_NAMES)
                if stale or not all(worker.is_alive() for worker in threads):
                    failed = True
                    log("AUTOMATION_ERROR", reason="LOOP_STALLED")
                    break
                with self.beat_lock:
                    ready = not self.failed_loops
                self.write_health(ready)
                self.stop.wait(OWNER_CHECK_SECONDS)
        except AutomationOwnershipLost as exc:
            failed = True
            report_error("owner", exc)
        finally:
            self.request_stop()
            deadline = monotonic() + DRAIN_SECONDS
            for worker in all_threads:
                if worker.ident is not None:
                    worker.join(max(0, deadline - monotonic()))
            if any(worker.is_alive() for worker in all_threads):
                failed = True
                log("AUTOMATION_ERROR", reason="DRAIN_TIMEOUT")
            self.write_health(False)
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
        return 1 if failed or self.fatal.is_set() or self.owner.lost.is_set() else 0

    def _worker(self, name, loop):
        self.beat(name)
        try:
            loop()
        except Exception as exc:
            self.fatal.set()
            if isinstance(exc, AutomationOwnershipLost):
                self.owner.lost.set()
            with self.beat_lock:
                self.failed_loops.add(name)
            report_error(name, exc)
            self.request_stop()

    def result(self, name, error=None):
        with self.beat_lock:
            recovered = error is None and name in self.failed_loops
            if error is None:
                self.failed_loops.discard(name)
            else:
                self.failed_loops.add(name)
                if isinstance(error, KblProviderError) and error.code == "PROVIDER_RATE_LIMITED":
                    self.provider_resume_at = self.clock() + timedelta(
                        seconds=self.config.KBL_AUTOMATION_NEAR_REFRESH_SECONDS,
                    )
        if recovered:
            log("AUTOMATION_RECOVERED", loop=name)
        elif error is not None:
            report_error(name, error)
        self.beat(name)

    def read_plan(self, now):
        with self.beat_lock:
            open_days = self.open_watch_days
        with self.sessions() as db:
            games = read_games(db, now.astimezone(KST).date(), self.config.KBL_AUTOMATION_HORIZON_DAYS,
                               open_days=open_days)
        return games, plan_watch(games, now, self.preparation, open_days=open_days)

    def plan_with_snapshot(self, games, snapshot, now):
        with self.beat_lock:
            open_days = self.open_watch_days
        return plan_watch(overlay_schedule(games, snapshot), now, self.preparation, open_days=open_days)

    def provider_paused_until(self, now):
        with self.beat_lock:
            return self.provider_resume_at if self.provider_resume_at and now < self.provider_resume_at else None

    def queue_updates(self, updates):
        # Keep network I/O off the collectors and outside the shared writer lock.
        # If the dispatcher is busy, only the latest scoreboard per game matters.
        if self.compare or not self.config.KBL_PUSH_DISPATCH_ENABLED or not updates:
            return
        with self.update_lock:
            for data in updates:
                key = data["game_id"]
                previous = self.pending_updates.get(key)
                if previous is None or datetime.fromisoformat(data["updated_at"]) > datetime.fromisoformat(previous["updated_at"]):
                    self.pending_updates[key] = data
        self.push_wake.set()

    def schedule_step(self, client, now, games, *, snapshot=None):
        if snapshot is None:
            snapshot = fetch_schedule(
                client, now, self.config.KBL_AUTOMATION_HORIZON_DAYS, games, before_request=self.owner.verify,
            )
        else:
            snapshot = snapshot.with_known_games(games)
        if not self.compare:
            updates = []
            with self.engine.begin() as lock, self.sessions.begin() as db:
                if not try_kbl_sync_lock(lock):
                    raise AutomationBusy(snapshot)
                self.owner.verify()
                repo = KblRepository(db)
                if snapshot.seasons:
                    repo.upsert(KblSeason, list(snapshot.seasons), fetched_at=snapshot.checked_at, only_if_newer=True)
                if snapshot.games:
                    updates = repo.upsert(KblGame, list(snapshot.games), fetched_at=snapshot.checked_at, only_if_newer=True)
            self.watch_wake.set()
            self.queue_updates(updates)
        return snapshot

    def schedule_loop(self):
        snapshot = None
        pending_snapshot = None
        refresh_at = None
        refresh_failed = False
        last_complete_refresh = None
        last_report = None
        client = self.client_factory()
        try:
            while not self.stop.is_set():
                self.beat("schedule")
                now = self.clock()
                try:
                    games, plan = self.read_plan(now)
                    if snapshot and self.compare:
                        plan = self.plan_with_snapshot(games, snapshot, now)
                    interval = self.refresh_interval(plan, now, snapshot)
                    schedule_due = refresh_at is None or now >= refresh_at
                    if snapshot and not refresh_failed:
                        due_by_age = snapshot.checked_at + timedelta(seconds=interval)
                        refresh_at = min(refresh_at or due_by_age, due_by_age)
                        schedule_due |= snapshot.freshness(now, timedelta(seconds=interval)) == "STALE"
                    if pending_snapshot is not None and not pending_snapshot.reusable_at(
                        now, timedelta(seconds=self.config.KBL_AUTOMATION_NEAR_REFRESH_SECONDS),
                    ):
                        pending_snapshot = None
                    # The provider cooldown applies only to network requests,
                    # not a retry of an already validated response's DB write.
                    paused_until = self.provider_paused_until(now) if pending_snapshot is None else None
                    if paused_until:
                        refresh_at = max(refresh_at or paused_until, paused_until)
                    if schedule_due and not paused_until:
                        if pending_snapshot is None:
                            log("SCHEDULE_REFRESH", mode=self.config.KBL_AUTOMATION_MODE)
                        else:
                            log("SCHEDULE_WRITE_RETRY", mode=self.config.KBL_AUTOMATION_MODE,
                                snapshot_checked_at=pending_snapshot.checked_at)
                        snapshot = self.schedule_step(client, now, games, snapshot=pending_snapshot)
                        pending_snapshot = None
                        now = self.clock()
                        if not snapshot.partial:
                            last_complete_refresh = snapshot.checked_at
                        plan = self.plan_with_snapshot(games, snapshot, now)
                        interval = self.refresh_interval(plan, now, snapshot)
                        refresh_at = snapshot.checked_at + timedelta(seconds=interval)
                        refresh_failed = False
                    with self.sessions() as db:
                        outbox = next_outbox_at(db, reminders_enabled=self.config.KBL_GAME_REMINDERS_ENABLED)
                    status = ("FAILED" if refresh_failed else snapshot.freshness(now, timedelta(seconds=interval))
                              if snapshot else "UNCOLLECTED")
                    report = (plan.state, plan.next_start, outbox, status, refresh_at)
                    if report != last_report:
                        log(plan.state if plan.scopes or outbox is None else "OUTBOX_WAITING",
                            mode=self.config.KBL_AUTOMATION_MODE, schedule_state=status,
                            next_game_kst=plan.next_start.astimezone(KST) if plan.next_start else None,
                            next_watch_at=plan.watch_at, next_outbox_at=outbox,
                            last_schedule_success=last_complete_refresh,
                            next_schedule_at=refresh_at)
                        last_report = report
                    if not refresh_failed:
                        self.result("schedule")
                except AutomationBusy as exc:
                    pending_snapshot = exc.snapshot
                    # Measure from the actual failure, independently of Watch's
                    # cadence. Jitter each attempt to avoid re-entering its phase.
                    base = self.config.KBL_AUTOMATION_RECHECK_SECONDS
                    delay = base + uniform(1, min(15, base))
                    refresh_at = self.clock() + timedelta(seconds=delay)
                    refresh_failed = True
                    log("AUTOMATION_BUSY", loop="schedule", reason="KBL_SYNC_LOCK",
                        retry_at=refresh_at, retry_in_seconds=delay,
                        snapshot_cached=pending_snapshot is not None)
                except (SQLAlchemyError, KblProviderError, KblMappingError) as exc:
                    # Transient errors are not evidence of an empty or ended schedule.
                    pending_snapshot = None
                    refresh_at = now + timedelta(seconds=self.config.KBL_AUTOMATION_NEAR_REFRESH_SECONDS)
                    refresh_failed = True
                    self.result("schedule", exc)
                self.stop.wait(self.wait_seconds(refresh_at))
        finally:
            client.close()

    def refresh_interval(self, plan, now, snapshot):
        if (plan.scopes or (plan.next_start and plan.next_start - now <= timedelta(days=1))
                or (snapshot and snapshot.partial)):
            return self.config.KBL_AUTOMATION_NEAR_REFRESH_SECONDS
        return self.config.KBL_AUTOMATION_IDLE_REFRESH_SECONDS

    def standings_step(self, client, now):
        if self.compare or scheduled_day(now) is None:
            return None
        return refresh_standings(
            self.engine, client, trigger="scheduled", clock=self.clock,
            before_request=self.owner.verify,
        )

    def _standings_worker(self):
        while not self.stop.is_set():
            try:
                self.standings_loop()
            except AutomationOwnershipLost:
                self.owner.lost.set()
                self.request_stop()
                return
            except Exception as exc:
                report_error("standings", exc)
                self.stop.wait(min(30, self.config.KBL_AUTOMATION_RECHECK_SECONDS))

    def standings_loop(self):
        # Independent from game detection, schedule collection and the outbox.
        # The comparison worker does not open a writer or call standings.
        handled_day = None
        client = None if self.compare else self.client_factory()
        try:
            while not self.stop.is_set():
                self.beat("standings")
                now = self.clock()
                day = scheduled_day(now)
                if not self.compare and day is not None and day != handled_day:
                    try:
                        result = self.standings_step(client, now)
                        if result is not None and result.status not in ("BUSY", "COOLDOWN", "NOT_DUE"):
                            handled_day = day
                            log("STANDINGS_REFRESH", outcome=result.status, scheduled_date=day,
                                reason=result.reason, count=len(result.rows))
                    except (SQLAlchemyError, StandingsOwnershipLost) as exc:
                        # Retry the DB/lock check; the durable claim prevents
                        # repeating a provider request already attempted today.
                        report_error("standings", exc)
                self.beat("standings")
                self.stop.wait(min(30, self.config.KBL_AUTOMATION_RECHECK_SECONDS))
        finally:
            if client is not None:
                client.close()

    def wait_seconds(self, at):
        return self.config.KBL_AUTOMATION_RECHECK_SECONDS if at is None else min(
            self.config.KBL_AUTOMATION_RECHECK_SECONDS, max(0, (at - self.clock()).total_seconds()),
        )

    def watch_step(self, client, plan, now):
        scopes = plan.scopes
        updates = []
        with self.engine.begin() as lock:
            if not try_kbl_sync_lock(lock):
                raise AutomationBusy()
            # Fetch the entire slate for each opened day, not just the
            # games whose individual tip-off times are already close.
            responses = {}
            grouped = []
            for key, day in scopes:
                if day not in responses:
                    self.owner.verify()
                    responses[day] = client.games(day, day)
                grouped.append((key, day, map_observation_rows(responses[day], key, day, day)))
            # The scope is a concrete KST date. A response finishing after
            # midnight still belongs to that date and can confirm its result.
            observed = self.clock()
            if observed < now:
                return None  # Do not commit observations across a backwards clock step.
            known = {(g.glkey, g.gmkey) for g in plan.active if
                     g.seen_live or g.observed_state in ("SCHEDULED", "LIVE", "UNKNOWN")}
            queued = 0
            self.owner.verify()
            with self.sessions.begin() as db:
                for key, day, rows in grouped:
                    received = {row["gmkey"] for row in rows}
                    elsewhere = {row["gmkey"] for other, _, other_rows in grouped if other == key
                                 for row in other_rows} - received
                    queued += persist_observations(
                        db, glkey=key, rows=rows, starts_on=day, ends_on=day, now=observed, max_gap=self.max_gap,
                        event_ttl=timedelta(seconds=self.config.KBL_PUSH_EVENT_TTL_SECONDS),
                        reminders_enabled=self.config.KBL_GAME_REMINDERS_ENABLED,
                        tracked_games=frozenset(gmkey for glkey, gmkey in known if glkey == key),
                        present_elsewhere=frozenset(elsewhere), updates=updates,
                    )
        self.queue_updates(updates)
        return queued

    def watch_loop(self):
        client = None if self.compare else self.client_factory()
        try:
            while not self.stop.is_set():
                self.watch_wake.clear()
                self.beat("watch")
                if self.compare or not self.config.KBL_GAME_WATCH_ENABLED:
                    self.stop.wait(self.config.KBL_AUTOMATION_RECHECK_SECONDS)
                    continue
                started = self.clock()
                paused_until = self.provider_paused_until(started)
                if paused_until:
                    self.stop.wait(self.wait_seconds(paused_until))
                    continue
                try:
                    _, plan = self.read_plan(started)
                    with self.beat_lock:
                        self.open_watch_days = frozenset(game.day for game in plan.active)
                    if not plan.scopes:
                        self.result("watch")
                        self.watch_wake.wait(self.wait_seconds(plan.watch_at))
                        continue
                    if self.stop.is_set():
                        break
                    queued = self.watch_step(client, plan, started)
                    if queued is not None:
                        log("GAME_WATCH_ACTIVE", games=len(plan.active), queued=queued)
                        # Cancellation and rescheduling also change queue wake times.
                        self.push_wake.set()
                    self.result("watch")
                except AutomationBusy:
                    now = self.clock()
                    retry_at = max(started + timedelta(seconds=self.watch_interval), now + timedelta(seconds=0.5))
                    log("AUTOMATION_BUSY", loop="watch", reason="KBL_SYNC_LOCK",
                        retry_at=retry_at, retry_in_seconds=(retry_at - now).total_seconds())
                    self.result("watch")
                except (SQLAlchemyError, KblProviderError, KblMappingError) as exc:
                    self.result("watch", exc)
                remaining = (started + timedelta(seconds=self.watch_interval) - self.clock()).total_seconds()
                self.watch_wake.wait(max(0.5, remaining))
        finally:
            if client is not None:
                client.close()

    def outbox_loop(self):
        while not self.stop.is_set():
            self.push_wake.clear()
            self.beat("outbox")
            if self.compare or not self.config.KBL_PUSH_DISPATCH_ENABLED:
                self.stop.wait(self.config.KBL_AUTOMATION_RECHECK_SECONDS)
                continue
            due = None
            try:
                with self.sessions() as db:
                    due = next_outbox_at(db, reminders_enabled=self.config.KBL_GAME_REMINDERS_ENABLED)
                if not self.stop.is_set() and due is not None and due <= self.clock():
                    self.owner.verify()
                    if self.dispatch(
                        self.sessions, batch_size=self.config.KBL_PUSH_BATCH_SIZE,
                        reminders_enabled=self.config.KBL_GAME_REMINDERS_ENABLED,
                        reminder_max_age=self.max_gap, before_send=self.owner.verify,
                    ):
                        log("PUSH_DISPATCH_ACTIVE")
                        self.result("outbox")
                        continue
                if not self.stop.is_set():
                    with self.update_lock:
                        batch = list(self.pending_updates.values())
                        self.pending_updates.clear()
                    publish_updates(self.sessions, batch, before_send=self.owner.verify)
                self.result("outbox")
            except SQLAlchemyError as exc:
                due = None
                self.result("outbox", exc)
            delay = self.config.KBL_AUTOMATION_OUTBOX_IDLE_RECHECK_SECONDS
            if due is not None:
                delay = min(delay, max(0.5, (due - self.clock()).total_seconds()))
            # Keep heartbeats current without turning an idle wait into DB polling.
            deadline = monotonic() + delay
            while not self.stop.is_set() and monotonic() < deadline:
                if self.push_wake.wait(max(0, min(30, deadline - monotonic()))):
                    break
                self.beat("outbox")
