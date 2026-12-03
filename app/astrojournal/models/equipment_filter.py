from uuid import uuid4

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Text, text
from sqlalchemy.sql import func

from app.common.model_base import Base
from app.common.schema_sync import migration_managed_schema_info


class _EquipmentFilterRow:
    id = Column(String(36), primary_key=True, default=lambda: str(uuid4()))
    equipment_id = Column(String(36), ForeignKey("astro_equipment.id"), nullable=False)
    # Client-generated mutation identity; the resource ID remains server-generated.
    create_request_id = Column(String(36), nullable=False, unique=True)
    revision = Column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    deleted_at = Column(DateTime(timezone=True))


class AstroEquipmentBuiltInFilter(_EquipmentFilterRow, Base):
    __tablename__ = "astro_equipment_builtin_filters"
    __table_args__ = (
        Index("ix_astro_equipment_builtin_filters_equipment", "equipment_id"),
        Index(
            "uq_astro_equipment_builtin_filters_active",
            "equipment_id", "filter_type", "product_name",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
        {"info": migration_managed_schema_info()},
    )

    filter_type = Column(Text, nullable=False)
    product_name = Column(String(200), nullable=False)


class AstroEquipmentExternalFilterLink(_EquipmentFilterRow, Base):
    __tablename__ = "astro_equipment_external_filter_links"
    __table_args__ = (
        Index("ix_astro_equipment_external_filter_links_equipment", "equipment_id"),
        Index("ix_astro_equipment_external_filter_links_filter", "external_filter_id"),
        Index(
            "uq_astro_equipment_external_filter_links_active",
            "equipment_id", "external_filter_id",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
            sqlite_where=text("deleted_at IS NULL"),
        ),
        {"info": migration_managed_schema_info()},
    )

    external_filter_id = Column(String(36), ForeignKey("astro_external_filters.id"), nullable=False)
