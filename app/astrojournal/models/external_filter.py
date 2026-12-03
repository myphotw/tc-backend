from __future__ import annotations

from uuid import uuid4

from sqlalchemy import Column, DateTime, Index, Integer, String, Text, text
from sqlalchemy.sql import func

from app.common.model_base import Base
from app.common.schema_sync import migration_managed_schema_info


class AstroExternalFilter(Base):
    """Shared AstroJournal filter master, independent of Equipment and records."""

    __tablename__ = "astro_external_filters"
    __table_args__ = (
        Index("ix_astro_external_filters_active_order", "deleted_at", "created_at", "id"),
        {"info": migration_managed_schema_info()},
    )

    id = Column(String(36), primary_key=True, default=lambda: str(uuid4()))
    filter_type = Column(Text, nullable=False)
    product_name = Column(String(200), nullable=False)
    revision = Column(Integer, nullable=False, default=1, server_default=text("1"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now(),
    )
    deleted_at = Column(DateTime(timezone=True), nullable=True)
