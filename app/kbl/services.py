from datetime import datetime, timedelta, timezone

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.kbl.clients import KblClient, KblProviderError
from app.kbl.mapping import KblMappingError, active_regular_season, map_game, map_season, map_standing, map_team
from app.kbl.models import KblGame, KblSeason, KblStanding, KblSyncRun, KblTeam
from app.kbl.repositories import KblRepository
from app.kbl.sync_lock import try_kbl_standings_xact_lock


KST = timezone(timedelta(hours=9), "KST")


class KblSyncService:
    def __init__(self, db: Session, client: KblClient, *, clock=None):
        self.db = db
        self.client = client
        self.repo = KblRepository(db)
        self.game_updates = []
        self.clock = clock if clock is not None else lambda: datetime.now(timezone.utc)

    def sync(self):
        self.game_updates.clear()
        now = self.clock()
        run = KblSyncRun(status="RUNNING", started_at=now, areas={})
        self.db.add(run)
        self.db.commit()

        seasons = self._stage(run, "seasons", KblSeason, self.client.seasons, map_season)
        self._stage(run, "teams", KblTeam, self.client.teams, map_team)
        try:
            if seasons is None:
                raise KblMappingError("fresh season list unavailable")
            season = active_regular_season(seasons, now.astimezone(KST).date())
        except KblMappingError as exc:
            self._record(run, "season_selection", "FAILED", error=str(exc))
            for area in ("games", "standings"):
                self._record(run, area, "SKIPPED", error="active regular season unavailable")
        else:
            glkey = season["glkey"]
            starts_on, ends_on = season["starts_on"], season["ends_on"]
            run.glkey = glkey
            self._record(run, "season_selection", "SUCCESS")
            self.db.commit()

            def game_row(raw):
                row = map_game(raw, glkey)
                if not starts_on <= row["game_date"] <= ends_on:
                    raise KblMappingError("game outside requested season dates")
                return row

            self._stage(
                run, "games", KblGame, lambda: self.client.games(starts_on, ends_on), game_row,
            )
            # This endpoint has no verified season query argument. Only associate
            # it with the unambiguous active regular season, never a historical override.
            self._stage(
                run, "standings", KblStanding, self.client.standings,
                lambda raw: map_standing(raw, glkey),
            )

        states = [item["status"] for item in run.areas.values()]
        run.status = (
            "SUCCESS" if all(state == "SUCCESS" for state in states)
            else "PARTIAL" if "SUCCESS" in states else "FAILED"
        )
        run.finished_at = self.clock()
        self.db.commit()
        return run

    def _stage(self, run, name, model, fetch, mapper):
        try:
            # The legacy full sync must not race a dedicated standings refresh.
            # Do not change the locks or behavior of any other collection stage.
            if model is KblStanding and self.db.get_bind().dialect.name == "postgresql":
                if not try_kbl_standings_xact_lock(self.db.connection()):
                    raise KblMappingError("STANDINGS_REFRESH_BUSY")
            rows = [mapper(row) for row in fetch()]
            if model is KblStanding:
                updates = self.repo.upsert_standings_snapshot(run.glkey, rows, fetched_at=self.clock())
            else:
                updates = self.repo.upsert(model, rows, fetched_at=self.clock())
            self._record(run, name, "SUCCESS", count=len(rows))
            self.db.commit()
            self.game_updates.extend(updates)
            return rows
        except (KblProviderError, KblMappingError, SQLAlchemyError) as exc:
            self.db.rollback()
            error = "DATABASE_WRITE_FAILED" if isinstance(exc, SQLAlchemyError) else str(exc)
            self._record(run, name, "FAILED", error=error)
            self.db.commit()
            return None

    @staticmethod
    def _record(run, area, status, **details):
        run.areas = {**run.areas, area: {"status": status, **details}}
