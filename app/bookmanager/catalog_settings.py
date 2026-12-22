from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone

from fastapi import HTTPException
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.bookmanager.models import Book, BookTag, CatalogTag, KdcClassification, OriginalCountry, PrimaryCategory
from app.bookmanager.schemas import (
    CatalogDeletionEligibility, CatalogKind, CatalogNameCreate, CatalogNamePatch,
    CatalogNameResponse, KdcResponse,
)


_CATALOG_LOCK_KEY = 0x424D434154414C
_CATALOGS = {
    "categories": (PrimaryCategory, Book.primary_category_id),
    "tags": (CatalogTag, BookTag.tag_id),
    "countries": (OriginalCountry, Book.original_country_id),
}
BOOK_CLASSIFICATION_FIELDS = {
    "primary_category", "primary_category_id", "tags", "tag_ids", "original_country_id", "kdc_code",
}


def lock_catalog(db: Session) -> None:
    """Order catalog mutations and book assignment before either locks a book."""
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _CATALOG_LOCK_KEY})


def _conflict(code: str, message: str) -> HTTPException:
    return HTTPException(409, detail={"code": code, "message": message})


class BookCatalogSettings:
    def __init__(self, db: Session) -> None:
        self.db = db

    def list_entries(self, kind: CatalogKind, *, include_inactive: bool) -> list[CatalogNameResponse]:
        model, reference = _CATALOGS[kind]
        counts = (
            select(reference.label("entry_id"), func.count().label("book_count"))
            .where(reference.is_not(None)).group_by(reference).subquery()
        )
        query = (
            select(model, func.coalesce(counts.c.book_count, 0))
            .select_from(model)
            .outerjoin(counts, counts.c.entry_id == model.id)
            .order_by(model.sort_order, model.name_key, model.id)
        )
        if not include_inactive:
            query = query.where(model.is_active.is_(True))
        return [self._entry_response(entry, count) for entry, count in self.db.execute(query)]

    def create_entry(self, kind: CatalogKind, payload: CatalogNameCreate) -> CatalogNameResponse:
        with self.db.begin():
            lock_catalog(self.db)
            model, _ = _CATALOGS[kind]
            self._require_available_name(model, payload.name)
            entry = model(**payload.model_dump(), name_key=payload.name.casefold())
            self.db.add(entry)
            self.db.flush()
            return self._entry_response(entry, 0)

    def update_entry(self, kind: CatalogKind, entry_id: int, payload: CatalogNamePatch) -> CatalogNameResponse:
        with self.db.begin():
            lock_catalog(self.db)
            model, _ = _CATALOGS[kind]
            entry = self._get_entry(kind, entry_id)
            if payload.name is not None and payload.name != entry.name:
                self._require_available_name(model, payload.name, excluding=entry.id)
                new_key = payload.name.casefold()
                # Keep legacy string-based clients and existing tag statistics
                # synchronized with the same stable master ID on rename.
                if kind == "categories":
                    self.db.execute(update(Book).where(Book.primary_category_id == entry.id).values(
                        primary_category=payload.name,
                    ))
                elif kind == "tags":
                    self.db.execute(update(BookTag).where(BookTag.tag_id == entry.id).values(
                        name=payload.name, tag_key=new_key,
                    ))
                entry.name, entry.name_key = payload.name, new_key
            if payload.is_active is not None:
                entry.is_active = payload.is_active
            if payload.sort_order is not None:
                entry.sort_order = payload.sort_order
            self.db.flush()
            return self._entry_response(entry, self._usage_count(kind, entry_id))

    def deletion_eligibility(self, kind: CatalogKind, entry_id: int) -> CatalogDeletionEligibility:
        self._get_entry(kind, entry_id)
        count = self._usage_count(kind, entry_id)
        return CatalogDeletionEligibility(can_delete=count == 0, book_count=count)

    def delete_entry(self, kind: CatalogKind, entry_id: int) -> None:
        with self.db.begin():
            lock_catalog(self.db)
            entry = self._get_entry(kind, entry_id)
            if self._usage_count(kind, entry_id):
                raise _conflict("BOOKMANAGER_CATALOG_IN_USE", "Unlink existing books or deactivate this entry")
            self.db.delete(entry)

    def list_kdc(self, *, include_inactive: bool) -> list[KdcResponse]:
        query = select(KdcClassification).order_by(KdcClassification.code)
        entries = {entry.code: entry for entry in self.db.scalars(query)}
        rows = (self._kdc_response(entry, entries.get) for entry in entries.values())
        return [row for row in rows if include_inactive or row.effective_is_active]

    def set_kdc_active(self, code: str, is_active: bool) -> KdcResponse:
        with self.db.begin():
            lock_catalog(self.db)
            entry = self._get_kdc(code)
            entry.is_active = is_active
            return self._kdc_response(entry, self._find_kdc)

    def assign(self, book: Book, changes: dict) -> None:
        """Apply explicit assignment fields; caller holds the catalog lock."""
        if "primary_category_id" in changes:
            entry_id = changes["primary_category_id"]
            entry = self._get_entry("categories", entry_id) if entry_id is not None else None
            if entry is not None:
                self._require_active(entry.is_active, retained=book.primary_category_id == entry.id)
            book.primary_category_id = entry_id
            if (
                entry is None
                or book.primary_category is None
                or book.primary_category.strip().casefold() != entry.name_key
            ):
                book.primary_category = entry.name if entry is not None else None
        elif "primary_category" in changes:
            name = changes["primary_category"]
            entry = self._resolve_legacy("categories", name) if name else None
            if entry is not None:
                self._require_active(entry.is_active, retained=book.primary_category_id == entry.id)
            book.primary_category_id = entry.id if entry is not None else None
            book.primary_category = name

        if "original_country_id" in changes:
            entry_id = changes["original_country_id"]
            country = self._get_entry("countries", entry_id) if entry_id is not None else None
            if country is not None:
                self._require_active(country.is_active, retained=book.original_country_id == country.id)
            book.country = country

        if "kdc_code" in changes:
            code = changes["kdc_code"]
            if code is None:
                book.kdc = None
            else:
                entry = self._get_kdc(code)
                self._require_active(
                    self._kdc_response(entry, self._find_kdc).effective_is_active, retained=book.kdc_code == code,
                )
                book.kdc = entry

        if "tags" in changes or "tag_ids" in changes:
            self._replace_book_tags(book, changes)

    def _replace_book_tags(self, book: Book, changes: dict) -> None:
        current = {tag.tag_key: tag for tag in book.tag_rows}
        keep_ids = {tag.tag_id for tag in current.values()}
        if "tag_ids" in changes:
            pairs = [
                (entry, current[entry.name_key].name if entry.name_key in current else entry.name)
                for entry in (self._get_entry("tags", item_id) for item_id in dict.fromkeys(changes["tag_ids"]))
            ]
        else:
            pairs = [(self._resolve_legacy("tags", name), name) for name in changes["tags"]]
        remaining = {}
        for entry, name in pairs:
            self._require_active(entry.is_active, retained=entry.id in keep_ids)
            remaining[entry.name_key] = (entry.id, name)
        if {key: (tag.tag_id, tag.name) for key, tag in current.items()} == remaining:
            return
        for key, tag in current.items():
            values = remaining.pop(key, None)
            if values is None:
                book.tag_rows.remove(tag)
            else:
                tag.tag_id, tag.name = values
        book.tag_rows.extend(
            BookTag(tag_key=key, tag_id=tag_id, name=name)
            for key, (tag_id, name) in remaining.items()
        )
        if book.id is not None:
            book.updated_at = datetime.now(timezone.utc)

    def _resolve_legacy(self, kind: CatalogKind, name: str):
        model, _ = _CATALOGS[kind]
        key = name.casefold()
        entry = self.db.scalar(select(model).where(model.name_key == key))
        if entry is None:
            entry = model(name=name, name_key=key)
            self.db.add(entry)
            self.db.flush()
        return entry

    def _get_entry(self, kind: CatalogKind, entry_id: int):
        model, _ = _CATALOGS[kind]
        entry = self.db.get(model, entry_id)
        if entry is None:
            raise HTTPException(404, detail="Catalog entry not found")
        return entry

    def _usage_count(self, kind: CatalogKind, entry_id: int) -> int:
        _, reference = _CATALOGS[kind]
        return self.db.scalar(select(func.count()).where(reference == entry_id))

    def _require_available_name(self, model, name: str, *, excluding: int | None = None) -> None:
        query = select(model.id).where(model.name_key == name.casefold())
        if excluding is not None:
            query = query.where(model.id != excluding)
        if self.db.scalar(query) is not None:
            raise _conflict("BOOKMANAGER_CATALOG_NAME_EXISTS", "A catalog entry with this name already exists")

    def _find_kdc(self, code: str) -> KdcClassification | None:
        return self.db.get(KdcClassification, code)

    def _get_kdc(self, code: str) -> KdcClassification:
        entry = self._find_kdc(code)
        if entry is None:
            raise HTTPException(404, detail="KDC code not found")
        return entry

    @staticmethod
    def _require_active(active: bool, *, retained: bool) -> None:
        if not active and not retained:
            raise _conflict("BOOKMANAGER_CATALOG_INACTIVE", "An inactive catalog entry cannot be newly assigned")

    @staticmethod
    def _entry_response(entry, book_count: int) -> CatalogNameResponse:
        return CatalogNameResponse(
            id=entry.id, name=entry.name, is_active=entry.is_active,
            sort_order=entry.sort_order, book_count=book_count,
        )

    @staticmethod
    def _kdc_response(
        entry: KdcClassification, find: Callable[[str], KdcClassification | None],
    ) -> KdcResponse:
        effective = entry.is_active
        visited = {entry.code}
        parent_code = entry.parent_code
        while effective and parent_code is not None:
            if parent_code in visited:
                effective = False
                break
            visited.add(parent_code)
            parent = find(parent_code)
            if parent is None:
                effective = False
                break
            effective = parent.is_active
            parent_code = parent.parent_code
        return KdcResponse(
            code=entry.code, name=entry.name, parent_code=entry.parent_code, is_active=entry.is_active,
            effective_is_active=effective,
        )
