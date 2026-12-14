from __future__ import annotations

from sqlalchemy import (
    CheckConstraint, Column, Date, DateTime, ForeignKey, Identity, Index,
    Integer, String, func,
)
from sqlalchemy.orm import relationship

from app.common.model_base import Base
from app.common.schema_sync import migration_managed_schema_info


class Profile(Base):
    __tablename__ = "bookmanager_profiles"
    __table_args__ = {"info": migration_managed_schema_info()}

    id = Column(Integer, Identity(always=True), primary_key=True)
    name = Column(String(100), nullable=False)
    deactivated_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), nullable=False,
        server_default=func.now(), onupdate=func.now(),
    )

    @property
    def is_active(self) -> bool:
        return self.deactivated_at is None


class Series(Base):
    __tablename__ = "bookmanager_series"
    __table_args__ = {"info": migration_managed_schema_info()}

    id = Column(Integer, Identity(always=True), primary_key=True)
    name = Column(String(200), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class Book(Base):
    __tablename__ = "bookmanager_books"
    __table_args__ = (
        CheckConstraint(
            "series_part IS NULL OR series_part IN ('main', 'side_story')",
            name="ck_bookmanager_books_series_part",
        ),
        CheckConstraint(
            "series_volume IS NULL OR series_volume > 0",
            name="ck_bookmanager_books_series_volume",
        ),
        CheckConstraint(
            "series_id IS NOT NULL OR (series_part IS NULL AND series_volume IS NULL)",
            name="ck_bookmanager_books_series_fields",
        ),
        Index("ix_bookmanager_books_ownership_registered", "unowned_at", "registered_at", "id"),
        Index("ix_bookmanager_books_series_order", "series_id", "series_part", "series_volume", "id"),
        {"info": migration_managed_schema_info()},
    )

    id = Column(Integer, Identity(always=True), primary_key=True)
    title = Column(String(300), nullable=False)
    author = Column(String(300), nullable=False, server_default="")
    publisher = Column(String(200), nullable=False, server_default="")
    primary_category = Column(String(100))
    published_at = Column(Date)
    storage_location = Column(String(200))
    shelf_number = Column(String(100))
    shelf_compartment = Column(String(100))
    series_id = Column(
        Integer,
        ForeignKey("bookmanager_series.id", name="fk_bookmanager_books_series_id", ondelete="RESTRICT"),
    )
    series_part = Column(String(10))
    series_volume = Column(Integer)
    unowned_at = Column(DateTime(timezone=True))
    registered_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), nullable=False,
        server_default=func.now(), onupdate=func.now(),
    )

    series = relationship(Series)

    @property
    def is_owned(self) -> bool:
        return self.unowned_at is None

    @property
    def series_name(self) -> str | None:
        return self.series.name if self.series is not None else None
