from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.astrojournal.models.external_filter import AstroExternalFilter


class ExternalFilterRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def create(self, external_filter: AstroExternalFilter) -> AstroExternalFilter:
        self.db.add(external_filter)
        self.db.flush()
        return external_filter

    def get(self, external_filter_id: str, *, lock: bool = False) -> AstroExternalFilter | None:
        statement = select(AstroExternalFilter).where(
            AstroExternalFilter.id == external_filter_id,
            AstroExternalFilter.deleted_at.is_(None),
        )
        if lock:
            statement = statement.with_for_update().execution_options(populate_existing=True)
        return self.db.execute(statement).scalar_one_or_none()

    def list(self) -> list[AstroExternalFilter]:
        statement = (
            select(AstroExternalFilter)
            .where(AstroExternalFilter.deleted_at.is_(None))
            .order_by(AstroExternalFilter.created_at, AstroExternalFilter.id)
        )
        return list(self.db.scalars(statement))
