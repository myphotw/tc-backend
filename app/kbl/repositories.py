from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import case, func, or_, select, type_coerce
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.kbl.game_updates import FIELDS, changed_payload, previous_states
from app.kbl.mapping import KblMappingError
from app.kbl.models import (
    KBL_INSTALLATION_ID_UNIQUE, KblDeviceInstallation, KblGame, KblSeason, KblStanding, KblSyncRun, KblTeam,
)


class UnknownKblFavoriteTeamCode(ValueError):
    pass


class KblInstallationIdConflict(ValueError):
    pass


class KblStandingCoverageError(KblMappingError):
    """The complete, current regular-season team set could not be confirmed."""


class KblRepository:
    def __init__(self, db: Session):
        self.db = db

    def upsert(self, model, rows, *, fetched_at, only_if_newer=False):
        """The caller owns the transaction; validate a complete response before writing."""
        table = model.__table__
        keys = tuple(column.key for column in table.primary_key)
        if not rows:
            raise KblMappingError("unexpected empty response")
        if len({tuple(row[key] for key in keys) for row in rows}) != len(rows):
            raise KblMappingError("duplicate identifiers in provider response")
        dialect = self.db.get_bind().dialect.name
        insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}[dialect]
        updates = []
        # Season-size inserts remain below driver parameter limits.
        for start in range(0, len(rows), 100):
            values = [dict(row, fetched_at=fetched_at) for row in rows[start:start + 100]]
            if model is KblGame:
                previous = previous_states(self.db, values)
                for row in values:
                    row["updated_at"] = fetched_at
            statement = insert(table).values(values)
            changes = {key: statement.excluded[key] for key in values[0] if key not in keys}
            if model is KblGame:
                changes["updated_at"] = case(
                    (or_(*(table.c[key].is_distinct_from(statement.excluded[key])
                           for key in ("raw", "phase", "is_first_team", *FIELDS))), statement.excluded.updated_at),
                    else_=table.c.updated_at,
                )
            write = statement.on_conflict_do_update(
                index_elements=keys, set_=changes,
                where=table.c.fetched_at < statement.excluded.fetched_at if only_if_newer else None,
            )
            if model is not KblGame:
                self.db.execute(write)
                continue
            # RETURNING excludes stale schedule rows skipped by only_if_newer.
            written = self.db.execute(write.returning(table.c.glkey, table.c.gmkey, table.c.updated_at))
            revisions = {(season, game): revision for season, game, revision in written}
            for row in values:
                key = (row["glkey"], row["gmkey"])
                if key in revisions:
                    payload = changed_payload(previous.get(key), row, revisions[key])
                    if payload is not None:
                        updates.append(payload)
        return updates

    def seasons(self):
        return self.db.scalars(select(KblSeason).order_by(KblSeason.starts_on.desc(), KblSeason.glkey)).all()

    def teams(self):
        return self.db.scalars(select(KblTeam).order_by(KblTeam.team_code)).all()

    def upsert_standings_snapshot(self, glkey, rows, *, fetched_at):
        """Validate the whole official rank response before writing any row."""
        expected = set(self.db.scalars(select(KblTeam.team_code)))
        if not expected:
            raise KblStandingCoverageError("STANDINGS_ROSTER_UNAVAILABLE")

        # The team master has no season membership or inactive flag. Do not
        # infer removals from a partial provider response. Current-season
        # standings and verified regular games must agree with the master.
        known = set(self.db.scalars(select(KblStanding.team_code).where(KblStanding.glkey == glkey)))
        for home, away in self.db.execute(select(
            KblGame.home_team_code, KblGame.away_team_code,
        ).where(
            KblGame.glkey == glkey, KblGame.phase == "REGULAR", KblGame.is_first_team.is_(True),
        ).distinct()):
            known.update(code for code in (home, away) if code and code.strip())
        if not known.issubset(expected):
            raise KblStandingCoverageError("STANDINGS_ROSTER_INCONSISTENT")

        if any(row["glkey"] != glkey for row in rows):
            raise KblMappingError("standing season does not match selected season")
        received = {row["team_code"] for row in rows}
        if len(received) != len(rows):
            raise KblStandingCoverageError("STANDINGS_DUPLICATE_TEAM")
        if received != expected:
            raise KblStandingCoverageError("STANDINGS_TEAM_SET_MISMATCH")

        # Keep explicit provider ranks (including ties) and original team codes.
        # The caller commits or rolls back the entire snapshot together.
        return self.upsert(KblStanding, rows, fetched_at=fetched_at)

    def _favorite_device_select(self, home_team_code, away_team_code):
        table = KblDeviceInstallation.__table__
        fid = table.c.installation_id
        codes = (home_team_code, away_team_code)
        dialect = self.db.get_bind().dialect.name
        if dialect == "postgresql":
            # The model uses generic JSON with a PostgreSQL JSONB variant. Use
            # the JSONB comparator explicitly for exact array membership (@>).
            favorites = type_coerce(table.c.favorite_team_codes, JSONB)
            matches_team = or_(*(favorites.contains([code]) for code in codes))
        elif dialect == "sqlite":
            favorites = func.json_each(table.c.favorite_team_codes).table_valued("value")
            matches_team = select(favorites.c.value).where(favorites.c.value.in_(codes)).exists()
        else:
            raise NotImplementedError("KBL favorite-device lookup requires PostgreSQL or SQLite")
        return (
            select(table.c.device_id, fid)
            .where(table.c.notifications_enabled.is_(True), func.trim(fid) != "", matches_team)
        )

    def favorite_device_installation_ids(self, home_team_code: str, away_team_code: str) -> list[str]:
        """Return a stable snapshot of opted-in FIDs without changing registrations."""
        fid = KblDeviceInstallation.__table__.c.installation_id
        statement = self._favorite_device_select(home_team_code, away_team_code).with_only_columns(fid)
        with self.db.no_autoflush:
            return list(self.db.scalars(statement.distinct().order_by(fid)))

    def favorite_device_targets(self, home_team_code: str, away_team_code: str, *, device_ids=None):
        """Return (device UUID, latest FID) using the same opt-in and favorite filter."""
        device_id = KblDeviceInstallation.__table__.c.device_id
        statement = self._favorite_device_select(home_team_code, away_team_code)
        if device_ids is not None:
            statement = statement.where(device_id.in_(device_ids))
        with self.db.no_autoflush:
            return [tuple(row) for row in self.db.execute(statement.order_by(device_id))]

    def upsert_device_installation(
        self,
        *,
        device_id: UUID,
        installation_id: str,
        favorite_team_codes: list[str],
        notifications_enabled: bool,
        app_version: str,
    ) -> datetime:
        """Validate team codes and replace one device's settings in the caller's transaction."""
        if favorite_team_codes:
            known = set(self.db.scalars(select(KblTeam.team_code).where(
                KblTeam.team_code.in_(favorite_team_codes),
            )))
            if set(favorite_team_codes) - known:
                raise UnknownKblFavoriteTeamCode

        now = datetime.now(timezone.utc)
        table = KblDeviceInstallation.__table__
        dialect = self.db.get_bind().dialect.name
        insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}[dialect]
        changes = dict(
            installation_id=installation_id,
            favorite_team_codes=favorite_team_codes,
            notifications_enabled=notifications_enabled,
            app_version=app_version,
            updated_at=now,
            last_seen_at=now,
        )
        statement = insert(table).values(device_id=device_id, created_at=now, **changes)
        try:
            self.db.execute(statement.on_conflict_do_update(
                index_elements=[table.c.device_id],
                set_={key: statement.excluded[key] for key in changes},
            ))
        except IntegrityError as exc:
            original = exc.orig
            if (
                getattr(getattr(original, "diag", None), "constraint_name", None) == KBL_INSTALLATION_ID_UNIQUE
                or (
                    getattr(original, "sqlite_errorname", None) == "SQLITE_CONSTRAINT_UNIQUE"
                    and original.args == ("UNIQUE constraint failed: kbl_device_installations.installation_id",)
                )
            ):
                raise KblInstallationIdConflict from None
            raise
        return now

    def games(self, *, glkey, from_date, to_date, include_non_regular, limit, offset):
        statement = select(KblGame)
        if glkey is not None:
            statement = statement.where(KblGame.glkey == glkey)
        if from_date is not None:
            statement = statement.where(KblGame.game_date >= from_date)
        if to_date is not None:
            statement = statement.where(KblGame.game_date <= to_date)
        if not include_non_regular:
            statement = statement.where(KblGame.phase == "REGULAR", KblGame.is_first_team.is_(True))
        return self.db.scalars(statement.order_by(
            KblGame.game_date, KblGame.game_start, KblGame.glkey, KblGame.gmkey,
        ).offset(offset).limit(limit)).all()

    def standings(self, glkey):
        if glkey is None:
            glkey = select(KblStanding.glkey).order_by(
                KblStanding.fetched_at.desc(), KblStanding.glkey,
            ).limit(1).scalar_subquery()
        return self.db.scalars(select(KblStanding).where(KblStanding.glkey == glkey).order_by(
            KblStanding.rank, KblStanding.team_code,
        )).all()

    def sync_status(self):
        # Preserve the full-sync status contract; scoped standings attempts have
        # their own trigger marker and must not masquerade as full sync success.
        full_runs = select(KblSyncRun).where(self.standings_refresh_trigger().is_(None))
        latest = self.db.scalar(full_runs.order_by(KblSyncRun.id.desc()).limit(1))
        last_success = self.db.scalar(full_runs.where(KblSyncRun.status == "SUCCESS").order_by(
            KblSyncRun.finished_at.desc(), KblSyncRun.id.desc(),
        ).limit(1))
        return latest, last_success

    @staticmethod
    def standings_refresh_trigger():
        return KblSyncRun.areas["standings"]["trigger"].as_string()

    def scheduled_standings_attempt(self, day):
        return self.db.scalar(select(KblSyncRun.id).where(
            self.standings_refresh_trigger() == "scheduled",
            KblSyncRun.areas["standings"]["scheduled_date"].as_string() == day.isoformat(),
        ).limit(1))

    def latest_standings_attempt(self):
        return self.db.scalar(select(KblSyncRun).where(
            self.standings_refresh_trigger().in_(("scheduled", "manual")),
        ).order_by(KblSyncRun.started_at.desc(), KblSyncRun.id.desc()).limit(1))
