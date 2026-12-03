from __future__ import annotations

import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.astrojournal.models.external_filter import AstroExternalFilter
from app.astrojournal.schemas.external_filter import ExternalFilterCreate, ExternalFilterUpdate
from app.astrojournal.services.external_filter_service import ExternalFilterService
from app.common.model_registry import Base
from app.common.schema_sync import bootstrap_metadata_projection
from app.common.services.changes_service import ChangesService


class AstroExternalFilterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(self.engine)
        self.db = Session(self.engine)
        self.addCleanup(self.engine.dispose)
        self.addCleanup(self.db.close)
        self.filters = ExternalFilterService(self.db)

    def test_official_names_round_trip_without_internal_codes(self) -> None:
        ids = set()
        for name in ("IR-cut", "Hα/OIII", "SII/OIII"):
            created = self.filters.create(ExternalFilterCreate(filter_type=name, product_name="  제품명  "))
            ids.add(created.id)
            self.assertEqual(created.revision, 1)
            self.assertEqual(created.product_name, "제품명")
            self.assertEqual(self.filters.get(str(created.id)), created)
            self.assertEqual(self.db.get(AstroExternalFilter, str(created.id)).filter_type, name)
        self.assertEqual(len(ids), 3)
        self.assertEqual({item.id for item in self.filters.list()}, ids)

    def test_rejects_noncanonical_types_and_invalid_or_extra_fields(self) -> None:
        for name in ("IR", "HO", "SO", "SHO", "IR-cut Filter", "Hα/OIII Dual-Band"):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                ExternalFilterCreate(filter_type=name, product_name="product")
        for extras in ({"product_name": "   "}, {"id": str(uuid4())}, {"bands": []}):
            values = {"filter_type": "IR-cut", "product_name": "product", **extras}
            with self.subTest(extras=extras), self.assertRaises(ValidationError):
                ExternalFilterCreate.model_validate(values)
        for fields in ({}, {"filter_type": None}, {"product_name": None}, {"filter_type": "SHO"}):
            with self.subTest(fields=fields), self.assertRaises(ValidationError):
                ExternalFilterUpdate.model_validate({"expected_revision": 1, **fields})

    def test_partial_updates_conflicts_soft_delete_and_feed(self) -> None:
        created = self.filters.create(ExternalFilterCreate(filter_type="Hα/OIII", product_name="before"))
        filter_id = str(created.id)
        updated = self.filters.update(filter_id, ExternalFilterUpdate(expected_revision=1, product_name="after"))
        self.assertEqual((updated.revision, updated.filter_type, updated.product_name), (2, "Hα/OIII", "after"))
        updated = self.filters.update(filter_id, ExternalFilterUpdate(expected_revision=2, filter_type="SII/OIII"))
        self.assertEqual((updated.revision, updated.filter_type, updated.product_name), (3, "SII/OIII", "after"))

        for mutate in (
            lambda: self.filters.update(filter_id, ExternalFilterUpdate(expected_revision=1, product_name="stale")),
            lambda: self.filters.soft_delete(filter_id, expected_revision=1),
        ):
            with self.assertRaises(HTTPException) as conflict:
                mutate()
            self.assertEqual(conflict.exception.status_code, 409)
            self.assertEqual(conflict.exception.detail, {
                "code": "REVISION_CONFLICT", "external_filter_id": filter_id,
                "expected_revision": 1, "current_revision": 3,
            })

        deleted = self.filters.soft_delete(filter_id, expected_revision=3)
        self.assertEqual(deleted.revision, 4)
        self.assertTrue(deleted.deleted)
        self.assertEqual(self.filters.list(), [])
        with self.assertRaises(HTTPException) as not_found:
            self.filters.get(filter_id)
        self.assertEqual(not_found.exception.status_code, 404)
        row = self.db.get(AstroExternalFilter, filter_id)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual((row.filter_type, row.product_name), ("SII/OIII", "after"))

        feed = ChangesService(self.db)
        first = feed.list_changes(service_name="AstroJournal", limit=2)
        second = feed.list_changes(service_name="AstroJournal", cursor=first.next_cursor)
        self.assertTrue(first.has_more)
        self.assertFalse(second.has_more)
        self.assertEqual(
            [(event.resource_type, event.resource_id, event.operation, event.revision, event.tombstone)
             for event in first.items + second.items],
            [("ExternalFilter", filter_id, operation, revision, tombstone)
             for operation, revision, tombstone in (
                 ("CREATE", 1, False), ("UPDATE", 2, False), ("UPDATE", 3, False), ("DELETE", 4, True),
             )],
        )
        self.assertEqual(feed.list_changes(service_name="MemoryKeeper").items, [])

    def test_event_failure_rolls_back_the_filter_and_event_together(self) -> None:
        payload = ExternalFilterCreate(filter_type="IR-cut", product_name="original")
        row = self.filters.create(payload)
        filter_id = str(row.id)
        append = self.filters.changes.append

        def append_then_fail(**kwargs):
            append(**kwargs)
            raise RuntimeError("simulated failure after event flush")

        for mutate in (
            lambda: self.filters.create(payload),
            lambda: self.filters.update(filter_id, ExternalFilterUpdate(expected_revision=1, product_name="new")),
            lambda: self.filters.soft_delete(filter_id, expected_revision=1),
        ):
            with patch.object(self.filters.changes, "append", side_effect=append_then_fail):
                with self.assertRaisesRegex(RuntimeError, "simulated failure"):
                    mutate()
            self.assertEqual(self.filters.list(), [row])
            self.assertEqual([event.operation for event in ChangesService(self.db).list_changes().items], ["CREATE"])

    def test_bootstrap_excludes_the_migration_owned_table(self) -> None:
        name = AstroExternalFilter.__tablename__
        self.assertIn(name, Base.metadata.tables)
        self.assertNotIn(name, bootstrap_metadata_projection(Base.metadata).tables)
