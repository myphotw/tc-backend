from sqlalchemy import case, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.kbl.mapping import KblMappingError
from app.kbl.models import KblGame, KblSeason, KblStanding, KblSyncRun, KblTeam


class KblRepository:
    def __init__(self, db: Session):
        self.db = db

    def upsert(self, model, rows, *, fetched_at):
        """The caller owns the transaction; validate a complete response before writing."""
        table = model.__table__
        keys = tuple(column.key for column in table.primary_key)
        if not rows:
            raise KblMappingError("unexpected empty response")
        if len({tuple(row[key] for key in keys) for row in rows}) != len(rows):
            raise KblMappingError("duplicate identifiers in provider response")
        dialect = self.db.get_bind().dialect.name
        insert = {"postgresql": pg_insert, "sqlite": sqlite_insert}[dialect]
        # Season-size inserts remain below driver parameter limits.
        for start in range(0, len(rows), 100):
            values = [dict(row, fetched_at=fetched_at) for row in rows[start:start + 100]]
            if model is KblGame:
                for row in values:
                    row["updated_at"] = fetched_at
            statement = insert(table).values(values)
            changes = {key: statement.excluded[key] for key in values[0] if key not in keys}
            if model is KblGame:
                changes["updated_at"] = case(
                    (or_(*(table.c[key].is_distinct_from(statement.excluded[key])
                           for key in ("raw", "phase", "is_first_team"))), statement.excluded.updated_at),
                    else_=table.c.updated_at,
                )
            self.db.execute(statement.on_conflict_do_update(index_elements=keys, set_=changes))

    def seasons(self):
        return self.db.scalars(select(KblSeason).order_by(KblSeason.starts_on.desc(), KblSeason.glkey)).all()

    def teams(self):
        return self.db.scalars(select(KblTeam).order_by(KblTeam.team_code)).all()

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
        latest = self.db.scalar(select(KblSyncRun).order_by(KblSyncRun.id.desc()).limit(1))
        last_success = self.db.scalar(select(KblSyncRun).where(KblSyncRun.status == "SUCCESS").order_by(
            KblSyncRun.finished_at.desc(), KblSyncRun.id.desc(),
        ).limit(1))
        return latest, last_success
