from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.astrojournal.models.equipment import AstroEquipment
from app.astrojournal.models.equipment_filter import (
    AstroEquipmentBuiltInFilter,
    AstroEquipmentExternalFilterLink,
)
from app.astrojournal.models.external_filter import AstroExternalFilter


BuiltIn = AstroEquipmentBuiltInFilter
Link = AstroEquipmentExternalFilterLink


class EquipmentFilterRepository:
    def __init__(self, db: Session) -> None:
        self.db = db

    def equipment(self, equipment_id: str, *, lock: bool = False) -> AstroEquipment | None:
        query = select(AstroEquipment).where(
            AstroEquipment.id == equipment_id, AstroEquipment.deleted_at.is_(None),
        )
        return self.one(query, lock=lock)

    def one(self, query, *, lock: bool = False):
        if lock:
            query = query.with_for_update().execution_options(populate_existing=True)
        return self.db.scalars(query).one_or_none()

    def by_id(self, model, row_id: str, *, equipment_id: str | None = None, lock: bool = False):
        query = select(model).where(model.id == row_id)
        if equipment_id is not None:
            query = query.where(model.equipment_id == equipment_id)
        return self.one(query, lock=lock)

    def by_request(self, model, request_id: str):
        return self.one(select(model).where(model.create_request_id == request_id))

    def find_active_builtin(
        self, equipment_id: str, filter_type: str, product_name: str, *, except_id: str | None = None,
    ) -> BuiltIn | None:
        query = select(BuiltIn).where(
            BuiltIn.equipment_id == equipment_id,
            BuiltIn.filter_type == filter_type,
            BuiltIn.product_name == product_name,
            BuiltIn.deleted_at.is_(None),
        )
        if except_id is not None:
            query = query.where(BuiltIn.id != except_id)
        return self.one(query)

    def find_active_link(self, equipment_id: str, external_filter_id: str) -> Link | None:
        return self.one(select(Link).where(
            Link.equipment_id == equipment_id,
            Link.external_filter_id == external_filter_id,
            Link.deleted_at.is_(None),
        ))

    def active_builtins(self, equipment_id: str, *, lock: bool = False) -> list[BuiltIn]:
        return self._active(BuiltIn, BuiltIn.equipment_id == equipment_id, lock=lock)

    def active_links_for_equipment(self, equipment_id: str, *, lock: bool = False) -> list[Link]:
        return self._active(Link, Link.equipment_id == equipment_id, lock=lock)

    def active_links_for_filter(self, external_filter_id: str) -> list[Link]:
        return self._active(Link, Link.external_filter_id == external_filter_id, lock=True)

    def _active(self, model, condition, *, lock: bool):
        query = select(model).where(condition, model.deleted_at.is_(None))
        if lock:
            query = query.order_by(model.id).with_for_update().execution_options(populate_existing=True)
        else:
            query = query.order_by(model.created_at, model.id)
        return list(self.db.scalars(query))

    def available_external(self, equipment_id: str):
        query = (
            select(Link, AstroExternalFilter)
            .join(AstroExternalFilter, Link.external_filter_id == AstroExternalFilter.id)
            .where(
                Link.equipment_id == equipment_id,
                Link.deleted_at.is_(None),
                AstroExternalFilter.deleted_at.is_(None),
            )
            .order_by(Link.created_at, Link.id)
        )
        return self.db.execute(query).all()

    def add(self, row) -> None:
        self.db.add(row)
        self.db.flush()
