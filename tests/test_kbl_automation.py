from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import signal
from threading import Event, Thread
from unittest.mock import Mock

import pytest

from app.common.config import settings
from app.kbl import automation_runtime
from app.kbl.automation_runtime import Automation, healthy
from app.kbl.automation_schedule import GameHint, fetch_schedule, overlay_schedule, plan_watch
from app.kbl.clients import KblProviderError
from app.kbl.models import KblGame, KblSeason
from app.kbl.reminders import reminder_windows
from app.kbl.services import KST
from tests.test_kbl import game, season


NOW = datetime(2026, 12, 6, 8, tzinfo=timezone.utc)
TODAY = NOW.astimezone(KST).date()
PREP = timedelta(minutes=65)


@pytest.mark.parametrize("revision", [
    "20261213_0021", "20261214_0022", "20261215_0023", "20261215_0024", "20261216_0025", "20261217_0026",
    "20261223_0027",
])
def test_schema_guard_accepts_compatible_revisions(revision):
    connection = Mock()
    connection.execute.return_value.scalars.return_value.all.return_value = [revision]
    automation_runtime.require_schema(connection)


@pytest.mark.parametrize("revisions", [[], ["20261206_0020"], ["20261213_0021", "20261214_0022"]])
def test_schema_guard_refuses_unknown_or_multiple_revisions(revisions):
    connection = Mock()
    connection.execute.return_value.scalars.return_value.all.return_value = revisions
    with pytest.raises(automation_runtime.IncompatibleSchema):
        automation_runtime.require_schema(connection)


def hint(start=NOW + PREP, *, day=TODAY, raw="SCHEDULED", observed=None, live=False, key="G1"):
    return GameHint("REG-1", key, day, start, raw, observed, live, start if observed else None)


def test_idle_and_preparation_reserve_all_five_before_sixty_minute_boundary():
    g = hint()
    idle = plan_watch([g], NOW - timedelta(seconds=1), PREP)
    assert idle.state == "SCHEDULER_IDLE" and idle.watch_at == NOW
    plan = plan_watch([g], NOW, PREP)
    assert plan.state == "GAME_PREPARATION" and plan.active == (g,)
    windows = list(reminder_windows(g.start, NOW + timedelta(minutes=4)))
    assert [kind for kind, *_ in windows] == [f"GAME_REMINDER_{m}" for m in (60, 30, 15, 10, 5)]
    assert windows[0][1] == g.start - timedelta(minutes=60)
    assert len(list(reminder_windows(g.start, windows[0][1] + timedelta(seconds=1)))) == 4
    assert plan_watch([], NOW, PREP).watch_at is None


def test_open_day_covers_late_and_unscheduled_games_before_their_own_preparation():
    first = hint()
    late = hint(first.start + timedelta(hours=4), key="G2")
    unresolved = hint(None, raw="UNKNOWN", key="G3")
    assert plan_watch([first, late, unresolved], NOW, PREP).active == (first, late, unresolved)
    # Only a confirmed ending closes the day, even if a different reader
    # has already cached a terminal provider row for the second game.
    first = replace(first, observed_state="ENDED")
    late = replace(late, provider_state="ENDED")
    assert plan_watch([first, late], NOW + timedelta(hours=2), PREP).active == (first, late)
    late = replace(late, observed_state="ENDED")
    assert not plan_watch([first, late], NOW + timedelta(hours=5), PREP, open_days={TODAY}).scopes


def test_confirmed_slate_releases_and_next_day_reopens_at_its_own_boundary():
    finished = hint(NOW, raw="ENDED", observed="ENDED", live=True)
    tomorrow = hint(NOW + timedelta(days=1), day=TODAY + timedelta(days=1), key="G2")
    plan = plan_watch([finished, tomorrow], NOW + timedelta(hours=2), PREP, open_days={TODAY})
    assert not plan.scopes
    assert plan.watch_at == tomorrow.start - PREP
    assert plan_watch([finished, tomorrow], plan.watch_at, PREP).active == (tomorrow,)


def test_existing_open_day_does_not_close_on_same_day_delay_but_a_move_revisits_only_old_date():
    early = hint(NOW + timedelta(minutes=10), observed="SCHEDULED")
    delayed = hint(NOW + timedelta(hours=3), observed="SCHEDULED")
    assert plan_watch([delayed], NOW, PREP, open_days={TODAY}).active == (delayed,)
    new_day = TODAY + timedelta(days=1)
    moved = replace(early, day=new_day, start=early.start + timedelta(days=1))
    plan = plan_watch([moved], NOW, PREP, open_days={TODAY})
    assert plan.active == ()
    assert plan.scopes == (("REG-1", TODAY),)
    reconciled = replace(moved, observed_state="UNKNOWN")
    assert plan_watch([reconciled], NOW, PREP).watch_at == moved.start - PREP


@pytest.mark.parametrize("state", ["SCHEDULED", "LIVE", "UNKNOWN"])
def test_delay_and_overtime_at_kst_midnight_are_not_a_terminal_state(state):
    after_midnight = datetime(2026, 12, 6, 15, 10, tzinfo=timezone.utc)
    g = hint(NOW, raw=state, observed=state, live=state != "SCHEDULED")
    assert g.day < after_midnight.astimezone(KST).date()
    assert plan_watch([g], after_midnight, PREP).active == (g,)
    assert plan_watch([hint(NOW, raw="ENDED", observed="ENDED")], after_midnight, PREP).active == ()


def test_rescheduled_game_recomputes_watch_start_from_new_provider_time():
    g = hint(NOW + timedelta(minutes=70), observed="SCHEDULED")
    moved = hint(NOW + timedelta(minutes=85), observed="SCHEDULED")
    assert plan_watch([g], NOW, PREP).watch_at == NOW + timedelta(minutes=5)
    assert plan_watch([moved], NOW, PREP).watch_at == NOW + timedelta(minutes=20)
    # A cache refresh can move the game far away, but an already prepared
    # schedule must still get one Watch pass to cancel the old reminders.
    moved_during_preparation = replace(moved, observed_start=NOW + timedelta(minutes=10))
    assert plan_watch([moved_during_preparation], NOW, PREP).active == (moved_during_preparation,)


def test_schedule_distinguishes_empty_missing_and_stale_without_full_sync():
    client = Mock()
    client.seasons.return_value = [season()]
    client.games.return_value = []
    snapshot = fetch_schedule(client, NOW, 7)
    assert snapshot.freshness(NOW, timedelta(hours=6)) == "NO_GAMES"
    assert snapshot.freshness(NOW + timedelta(hours=7), timedelta(hours=6)) == "STALE"
    assert fetch_schedule(client, NOW, 7, [hint()]).freshness(NOW, timedelta(hours=6)) == "PARTIAL"
    client.teams.assert_not_called()
    client.standings.assert_not_called()
    client.games.side_effect = KblProviderError("PROVIDER_TIMEOUT")
    with pytest.raises(KblProviderError):
        fetch_schedule(client, NOW, 7)


@pytest.mark.parametrize("category", ["D1", "EA"])
def test_schedule_ignores_unlisted_non_regular_games_and_excludes_them_from_watch(category):
    client = Mock()
    client.seasons.return_value = [season()]
    regular = game(gameDate="20261206", gameStart="1800")
    non_regular = game("UNLISTED", "G2", gameDate="20261206", gameStart="1800", seasonCategory=category)
    client.games.return_value = [regular, non_regular]

    snapshot = fetch_schedule(client, NOW, 7)

    assert snapshot.freshness(NOW, timedelta(hours=6)) == "FRESH"
    assert [row["gmkey"] for row in snapshot.games] == ["G1"]
    plan = plan_watch(overlay_schedule([], snapshot), NOW, PREP)
    assert [row.key for row in plan.active] == [("REG-1", "G1")]
    assert plan.scopes == (("REG-1", TODAY),)

    client.games.return_value = [non_regular]
    assert fetch_schedule(client, NOW, 7).freshness(NOW, timedelta(hours=6)) == "NO_GAMES"


@pytest.mark.parametrize("category", ["D1", "EA"])
def test_schedule_reports_no_games_for_non_regular_game_with_selected_glkey(category):
    client = Mock()
    client.seasons.return_value = [season()]
    client.games.return_value = [game(gameDate="20261206", seasonCategory=category)]

    snapshot = fetch_schedule(client, NOW, 7)

    assert snapshot.freshness(NOW, timedelta(hours=6)) == "NO_GAMES"
    assert snapshot.games == ()


def test_schedule_stays_fresh_for_regular_and_non_regular_games_with_same_glkey():
    client = Mock()
    client.seasons.return_value = [season()]
    client.games.return_value = [
        game(gameDate="20261206"),
        game(gmkey="G2", gameDate="20261206", seasonCategory="D1"),
        game(gmkey="G3", gameDate="20261206", seasonCategory="EA"),
    ]

    snapshot = fetch_schedule(client, NOW, 7)

    assert snapshot.freshness(NOW, timedelta(hours=6)) == "FRESH"
    assert [(row["glkey"], row["gmkey"]) for row in snapshot.games] == [("REG-1", "G1")]


@pytest.mark.parametrize("glkey,category", [
    ("UNLISTED", "R"), ("UNLISTED", "UNKNOWN"), ("UNLISTED", None),
    ("REG-1", "UNKNOWN"), ("REG-1", None), (None, "D1"),
])
def test_schedule_stays_partial_for_unconfirmed_season_classification(glkey, category):
    client = Mock()
    client.seasons.return_value = [season()]
    row = game(glkey, gameDate="20261206", seasonCategory=category)
    if glkey is None:
        del row["glkey"]
    if category is None:
        del row["seasonCategory"]
    client.games.return_value = [row]

    snapshot = fetch_schedule(client, NOW, 7)

    assert snapshot.freshness(NOW, timedelta(hours=6)) == "PARTIAL"
    assert snapshot.games == ()


def test_schedule_stays_partial_when_regular_db_game_is_missing_among_non_regular_games():
    client = Mock()
    client.seasons.return_value = [season()]
    client.games.return_value = [
        game(gameDate="20261206"),
        game("UNLISTED-D1", "G2", gameDate="20261206", seasonCategory="D1"),
        game("UNLISTED-EA", "G2", gameDate="20261206", seasonCategory="EA"),
    ]

    snapshot = fetch_schedule(client, NOW, 7, [hint(), hint(key="G2")])

    assert snapshot.freshness(NOW, timedelta(hours=6)) == "PARTIAL"
    assert [(row["glkey"], row["gmkey"]) for row in snapshot.games] == [("REG-1", "G1")]


def test_comparison_can_read_provider_but_never_opens_writer_or_dispatches():
    client = Mock()
    client.seasons.return_value = [season()]
    client.games.return_value = [game(gameDate="20261206", gameStart="1800")]
    engine, sessions = Mock(), Mock()
    config = settings.model_copy(update={
        "KBL_AUTOMATION_MODE": "compare", "KBL_GAME_WATCH_ENABLED": True,
        "KBL_PUSH_DISPATCH_ENABLED": True, "KBL_GAME_REMINDERS_ENABLED": True,
    })
    dispatch, client_factory = Mock(), Mock()
    service = Automation(engine, sessions, Mock(), config, dispatch=dispatch, client_factory=client_factory)
    assert service.schedule_step(client, NOW, []).games[0]["game_start"] == "1800"
    engine.begin.assert_not_called()
    sessions.begin.assert_not_called()
    service.stop.wait = Mock(side_effect=lambda _: service.request_stop())
    service.watch_loop()
    service.stop.clear()
    service.outbox_loop()
    service.stop.clear()
    service.standings_loop()
    assert service.stop.wait.call_count == 3
    client_factory.assert_not_called()
    dispatch.assert_not_called()
    sessions.assert_not_called()


def test_schedule_refresh_prefers_fifteen_minutes_for_open_or_near_day():
    config = settings.model_copy(update={
        "KBL_AUTOMATION_IDLE_REFRESH_SECONDS": 21600, "KBL_AUTOMATION_NEAR_REFRESH_SECONDS": 900,
    })
    service = Automation(Mock(), Mock(), Mock(), config)
    assert service.refresh_interval(plan_watch([], NOW, PREP), NOW, None) == 21600
    assert service.refresh_interval(plan_watch([hint()], NOW, PREP), NOW, None) == 900
    near = hint(NOW + timedelta(hours=23))
    assert service.refresh_interval(plan_watch([near], NOW, PREP), NOW, None) == 900
    far = hint(NOW + timedelta(days=2), day=TODAY + timedelta(days=2))
    assert service.refresh_interval(plan_watch([far], NOW, PREP), NOW, None) == 21600


@pytest.mark.parametrize("near_refresh,expected_fetches,provider_paused", [
    (900, 1, False), (900, 1, True), (120, 2, False),
])
def test_schedule_busy_retries_writes_with_jitter_and_refetches_only_after_expiry(
    monkeypatch, near_refresh, expected_fetches, provider_paused,
):
    config = settings.model_copy(update={
        "KBL_AUTOMATION_MODE": "active", "KBL_AUTOMATION_WATCH_SECONDS": 10,
        "KBL_AUTOMATION_RECHECK_SECONDS": 60, "KBL_AUTOMATION_NEAR_REFRESH_SECONDS": near_refresh,
    })
    clock = Mock(return_value=NOW)
    client, engine, sessions = Mock(), Mock(), Mock()
    client.seasons.return_value = [season()]

    def fetch_games(*_):
        clock.return_value += timedelta(seconds=12)  # Time spent in the provider request.
        return [game(gameDate="20261206", gameStart="1805")]

    client.games.side_effect = fetch_games
    engine.begin.return_value = nullcontext(None)
    sessions.begin.return_value = sessions.return_value = nullcontext(None)
    service = Automation(engine, sessions, Mock(), config, clock=clock, client_factory=lambda: client)
    repo = Mock()
    repo.upsert.return_value = []
    monkeypatch.setattr(automation_runtime, "KblRepository", lambda _: repo)
    monkeypatch.setattr(automation_runtime, "try_kbl_sync_lock", Mock(side_effect=[False, False, True]))
    monkeypatch.setattr(automation_runtime, "uniform", Mock(side_effect=[3, 7]))
    monkeypatch.setattr(automation_runtime, "next_outbox_at", lambda *_, **__: None)
    monkeypatch.setattr(service, "read_plan", lambda now: ([hint()], plan_watch([hint()], now, PREP)))
    reports = []

    def record(status, **fields):
        reports.append((status, fields))
        if provider_paused and status == "AUTOMATION_BUSY":
            # A different collector hit a provider rate limit. It should
            # inhibit further HTTP requests, not the pending DB write.
            service.provider_resume_at = NOW + timedelta(minutes=15)
        if fields.get("schedule_state") == "FRESH":
            service.request_stop()

    monkeypatch.setattr(automation_runtime, "log", record)
    waits = []

    def wait(seconds):
        waits.append(seconds)
        assert len(waits) < 10
        clock.return_value += timedelta(seconds=seconds)

    monkeypatch.setattr(service.stop, "wait", wait)
    service.schedule_loop()

    assert client.seasons.call_count == client.games.call_count == expected_fetches
    assert sum(status == "SCHEDULE_REFRESH" for status, _ in reports) == expected_fetches
    assert sum(status == "SCHEDULE_WRITE_RETRY" for status, _ in reports) == 3 - expected_fetches
    busy = [fields for status, fields in reports if status == "AUTOMATION_BUSY"]
    assert [fields["loop"] for fields in busy] == ["schedule", "schedule"]
    assert all(fields["snapshot_cached"] for fields in busy)
    assert [fields["retry_in_seconds"] for fields in busy] == [63, 67]
    assert [fields["retry_at"] for fields in busy] == [
        NOW + timedelta(seconds=75), NOW + timedelta(seconds=142),
    ]
    original_fetch_at = NOW if expected_fetches == 1 else NOW + timedelta(seconds=142)
    assert [call.args[0] for call in repo.upsert.call_args_list] == [KblSeason, KblGame]
    assert all(call.kwargs == {"fetched_at": original_fetch_at, "only_if_newer": True}
               for call in repo.upsert.call_args_list)
    completed, = [fields for _, fields in reports if fields.get("schedule_state") == "FRESH"]
    assert completed["last_schedule_success"] == original_fetch_at
    assert completed["next_schedule_at"] == original_fetch_at + timedelta(seconds=near_refresh)


def test_deferred_schedule_snapshot_rejects_midnight_clock_rollback_and_newly_missing_game():
    now = NOW.replace(hour=14, minute=59)
    client = Mock()
    client.seasons.return_value = [season()]
    client.games.return_value = [game(gameDate="20261206")]
    snapshot = fetch_schedule(client, now, 7)
    max_age = timedelta(minutes=15)
    assert snapshot.reusable_at(now + timedelta(seconds=30), max_age)
    assert not snapshot.reusable_at(now + timedelta(seconds=30), timedelta(seconds=30))
    assert not snapshot.reusable_at(now + timedelta(minutes=1), max_age)
    assert not snapshot.reusable_at(now - timedelta(seconds=1), max_age)
    assert not snapshot.partial
    assert snapshot.with_known_games([hint(key="G2")]).partial


def test_watch_lock_busy_is_logged_without_provider_call_or_changing_ten_second_interval(monkeypatch):
    config = settings.model_copy(update={
        "KBL_AUTOMATION_MODE": "active", "KBL_GAME_WATCH_ENABLED": True,
        "KBL_AUTOMATION_WATCH_SECONDS": 10, "KBL_AUTOMATION_RECHECK_SECONDS": 60,
    })
    client, engine = Mock(), Mock()
    engine.begin.return_value = nullcontext(None)
    service = Automation(engine, Mock(), Mock(), config, clock=lambda: NOW, client_factory=lambda: client)
    monkeypatch.setattr(service, "read_plan", lambda _: ([], plan_watch([hint()], NOW, PREP)))
    monkeypatch.setattr(automation_runtime, "try_kbl_sync_lock", lambda _: False)
    logs = Mock()
    monkeypatch.setattr(automation_runtime, "log", logs)
    wait = Mock(side_effect=lambda _: service.request_stop())
    monkeypatch.setattr(service.watch_wake, "wait", wait)

    service.watch_loop()

    client.games.assert_not_called()
    logs.assert_called_once_with("AUTOMATION_BUSY", loop="watch", reason="KBL_SYNC_LOCK",
                                 retry_at=NOW + timedelta(seconds=10), retry_in_seconds=10)
    wait.assert_called_once_with(10)


def test_outbox_progresses_while_watch_is_blocked(monkeypatch):
    entered, release, sent = Event(), Event(), Event()
    config = settings.model_copy(update={
        "KBL_AUTOMATION_MODE": "active", "KBL_GAME_WATCH_ENABLED": True,
        "KBL_PUSH_DISPATCH_ENABLED": True,
    })
    def wait_on_provider(*args):
        entered.set()
        assert release.wait(5)
        return 0

    def dispatch(*args, **kwargs):
        assert not release.is_set()
        sent.set()
        service.request_stop()
        return True

    service = Automation(Mock(), lambda: nullcontext(None), Mock(), config, clock=lambda: NOW,
                         client_factory=Mock(), dispatch=dispatch)
    monkeypatch.setattr(service, "read_plan", lambda _: ([], plan_watch([hint()], NOW, PREP)))
    monkeypatch.setattr(service, "watch_step", wait_on_provider)
    monkeypatch.setattr(automation_runtime, "next_outbox_at", lambda *_, **__: NOW)
    watch = Thread(target=service.watch_loop, daemon=True)
    sender = Thread(target=service.outbox_loop, daemon=True)
    watch.start()
    try:
        assert entered.wait(3)
        sender.start()
        assert sent.wait(3)
    finally:
        release.set()
        service.request_stop()
        watch.join(3)
        if sender.ident is not None:
            sender.join(3)
    assert not watch.is_alive() and not sender.is_alive()


@pytest.mark.parametrize("watch_seconds", [10, 60])
def test_watch_waits_configured_interval_from_tick_start_during_game(monkeypatch, watch_seconds):
    config = settings.model_copy(update={
        "KBL_AUTOMATION_MODE": "active", "KBL_GAME_WATCH_ENABLED": True,
        "KBL_AUTOMATION_WATCH_SECONDS": watch_seconds, "KBL_AUTOMATION_RECHECK_SECONDS": 30,
    })
    service = Automation(Mock(), Mock(), Mock(), config, clock=lambda: NOW, client_factory=Mock())
    monkeypatch.setattr(service, "read_plan", lambda _: ([], plan_watch([hint()], NOW, PREP)))
    step = Mock(return_value=0)
    monkeypatch.setattr(service, "watch_step", step)
    wait = Mock(side_effect=lambda _: service.request_stop())
    monkeypatch.setattr(service.watch_wake, "wait", wait)
    service.watch_loop()
    step.assert_called_once()
    wait.assert_called_once_with(watch_seconds)


def test_sigterm_handler_stops_all_loops_and_marks_heartbeat_not_ready(monkeypatch, tmp_path):
    registered = {}
    path = tmp_path / "health.json"
    owner = Mock()
    owner.lost.is_set.return_value = False
    service = Automation(Mock(), Mock(), owner, settings, heartbeat_path=path)

    def register(sig, handler):
        registered[sig] = handler
        return signal.SIG_DFL

    def stop_from_supervisor():
        registered[signal.SIGTERM](signal.SIGTERM, None)

    monkeypatch.setattr(automation_runtime.signal, "signal", register)
    owner.verify.side_effect = stop_from_supervisor
    for name in ("schedule", "watch", "outbox", "standings"):
        monkeypatch.setattr(service, f"{name}_loop", service.stop.wait)
    assert service.run() == 0
    assert service.stop.is_set()
    assert not healthy(path)
