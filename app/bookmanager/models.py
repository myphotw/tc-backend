from __future__ import annotations

from sqlalchemy import (
    CheckConstraint, Column, Date, DateTime, ForeignKey, Identity, Index,
    Boolean, Integer, String, Text, UniqueConstraint, Uuid, false, func, true,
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


class CatalogNameMixin:
    id = Column(Integer, Identity(always=True), primary_key=True)
    name = Column(String(100), nullable=False)
    name_key = Column(String(300), nullable=False, unique=True)
    is_active = Column(Boolean, nullable=False, server_default=true())
    sort_order = Column(Integer, nullable=False, server_default="0")


class PrimaryCategory(CatalogNameMixin, Base):
    __tablename__ = "bookmanager_primary_categories"
    __table_args__ = {"info": migration_managed_schema_info()}


class CatalogTag(CatalogNameMixin, Base):
    __tablename__ = "bookmanager_tags"
    __table_args__ = {"info": migration_managed_schema_info()}


class OriginalCountry(CatalogNameMixin, Base):
    __tablename__ = "bookmanager_original_countries"
    __table_args__ = {"info": migration_managed_schema_info()}


class KdcClassification(Base):
    __tablename__ = "bookmanager_kdc_classifications"
    __table_args__ = {"info": migration_managed_schema_info()}

    code = Column(String(3), primary_key=True)
    name = Column(String(100), nullable=False)
    parent_code = Column(String(3), ForeignKey("bookmanager_kdc_classifications.code", ondelete="RESTRICT"))
    is_active = Column(Boolean, nullable=False, server_default=true())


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
        Index("ix_bookmanager_books_primary_category_id", "primary_category_id"),
        Index("ix_bookmanager_books_original_country_id", "original_country_id"),
        Index("ix_bookmanager_books_kdc_code", "kdc_code"),
        UniqueConstraint("isbn", name="uq_bookmanager_books_isbn"),
        {"info": migration_managed_schema_info()},
    )

    id = Column(Integer, Identity(always=True), primary_key=True)
    title = Column(String(300), nullable=False)
    author = Column(String(300), nullable=False, server_default="")
    publisher = Column(String(200), nullable=False, server_default="")
    isbn = Column(String(13))
    primary_category = Column(String(100))
    primary_category_id = Column(Integer, ForeignKey("bookmanager_primary_categories.id", ondelete="RESTRICT"))
    original_country_id = Column(Integer, ForeignKey("bookmanager_original_countries.id", ondelete="RESTRICT"))
    kdc_code = Column(String(3), ForeignKey("bookmanager_kdc_classifications.code", ondelete="RESTRICT"))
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
    country = relationship(OriginalCountry)
    kdc = relationship(KdcClassification)
    tag_rows = relationship("BookTag", cascade="all, delete-orphan", passive_deletes=True)
    cover = relationship("BookCover", uselist=False, passive_deletes="all")

    @property
    def tags(self) -> list[str]:
        return [tag.name for tag in sorted(self.tag_rows, key=lambda item: item.tag_key)]

    @property
    def tag_ids(self) -> list[int]:
        return [tag.tag_id for tag in sorted(self.tag_rows, key=lambda item: item.tag_key) if tag.tag_id is not None]

    @property
    def original_country(self) -> str | None:
        return self.country.name if self.country is not None else None

    @property
    def kdc_name(self) -> str | None:
        return self.kdc.name if self.kdc is not None else None

    @property
    def is_owned(self) -> bool:
        return self.unowned_at is None

    @property
    def series_name(self) -> str | None:
        return self.series.name if self.series is not None else None


class BookCover(Base):
    __tablename__ = "bookmanager_book_covers"
    __table_args__ = (
        UniqueConstraint("book_id", name="uq_bookmanager_book_covers_book"),
        {"info": migration_managed_schema_info()},
    )

    cover_id = Column(Uuid, primary_key=True)
    book_id = Column(
        Integer,
        ForeignKey("bookmanager_books.id", name="fk_bookmanager_book_covers_book", ondelete="RESTRICT"),
        nullable=False,
    )
    original_sha256 = Column(String(64), nullable=False)
    original_path = Column(String(100), nullable=False)
    original_mime_type = Column(String(20), nullable=False)
    original_size_bytes = Column(Integer, nullable=False)
    original_width = Column(Integer, nullable=False)
    original_height = Column(Integer, nullable=False)
    thumbnail_path = Column(String(100), nullable=False)
    thumbnail_mime_type = Column(String(20), nullable=False)
    thumbnail_size_bytes = Column(Integer, nullable=False)
    thumbnail_width = Column(Integer, nullable=False)
    thumbnail_height = Column(Integer, nullable=False)
    large_path = Column(String(100), nullable=False)
    large_mime_type = Column(String(20), nullable=False)
    large_size_bytes = Column(Integer, nullable=False)
    large_width = Column(Integer, nullable=False)
    large_height = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now(),
    )


class BookCoverCleanup(Base):
    __tablename__ = "bookmanager_book_cover_cleanup"
    __table_args__ = (
        Index("ix_bookmanager_book_cover_cleanup_available_at", "available_at"),
        {"info": migration_managed_schema_info()},
    )

    # No book FK: deletion must leave a durable task after the book disappears.
    cover_id = Column(Uuid, primary_key=True)
    original_mime_type = Column(String(20), nullable=False)
    available_at = Column(DateTime(timezone=True), nullable=False)


class BookTag(Base):
    __tablename__ = "bookmanager_book_tags"
    __table_args__ = (
        UniqueConstraint("book_id", "tag_id", name="uq_bookmanager_book_tags_book_tag"),
        Index("ix_bookmanager_book_tags_tag_id", "tag_id"),
        {"info": migration_managed_schema_info()},
    )

    book_id = Column(
        Integer,
        ForeignKey("bookmanager_books.id", name="fk_bookmanager_book_tags_book", ondelete="CASCADE"),
        primary_key=True,
    )
    tag_key = Column(String(300), primary_key=True)
    name = Column(String(100), nullable=False)
    tag_id = Column(Integer, ForeignKey("bookmanager_tags.id", ondelete="RESTRICT"))


class BookReadingRecord(Base):
    __tablename__ = "bookmanager_reading_records"
    __table_args__ = (
        CheckConstraint(
            "rating IS NULL OR rating BETWEEN 1 AND 5",
            name="ck_bookmanager_reading_records_rating",
        ),
        CheckConstraint(
            "NOT is_read OR read_on IS NOT NULL",
            name="ck_bookmanager_reading_records_read_on",
        ),
        Index("ix_bookmanager_reading_records_book", "book_id"),
        Index("ix_bookmanager_reading_records_profile_read_on", "profile_id", "read_on"),
        {"info": migration_managed_schema_info()},
    )

    profile_id = Column(
        Integer,
        ForeignKey(
            "bookmanager_profiles.id",
            name="fk_bookmanager_reading_records_profile",
            ondelete="RESTRICT",
        ),
        primary_key=True,
    )
    book_id = Column(
        Integer,
        ForeignKey(
            "bookmanager_books.id",
            name="fk_bookmanager_reading_records_book",
            ondelete="RESTRICT",
        ),
        primary_key=True,
    )
    is_read = Column(Boolean, nullable=False, server_default=false())
    read_on = Column(Date)
    rating = Column(Integer)
    review = Column(Text)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now(),
    )


class BookRecommendation(Base):
    __tablename__ = "bookmanager_book_recommendations"
    __table_args__ = (
        Index("ix_bookmanager_book_recommendations_book", "book_id"),
        {"info": migration_managed_schema_info()},
    )

    profile_id = Column(
        Integer,
        ForeignKey("bookmanager_profiles.id", name="fk_bookmanager_book_recommendations_profile", ondelete="RESTRICT"),
        primary_key=True,
    )
    book_id = Column(
        Integer,
        ForeignKey("bookmanager_books.id", name="fk_bookmanager_book_recommendations_book", ondelete="CASCADE"),
        primary_key=True,
    )
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
