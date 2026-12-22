"""Extend BookManager country defaults and the KDC 6th edition tree."""

import csv
import re
from pathlib import Path

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert


revision = "20261217_0026"
down_revision = "20261216_0025"
branch_labels = None
depends_on = None

_COUNTRIES = (
    "대한민국", "일본", "중국", "대만", "미국", "영국", "프랑스", "독일",
    "러시아", "이탈리아", "스페인", "캐나다", "호주", "인도", "스웨덴", "네덜란드",
)
# Fixed snapshot of the National Library of Korea's public KDC 6 tree.
# See migrations/data/README.md. No network requests during migration.
_KDC_PATH = Path(__file__).resolve().parent.parent / "data" / "kdc6_20261217.csv"
_CATALOG_LOCK_KEY = 0x424D434154414C  # Same lock as BookManager catalog writes.


def _load_kdc() -> list[dict]:
    entries = {}
    with _KDC_PATH.open(encoding="utf-8", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames != ["code", "parent_code", "name"]:
            raise RuntimeError("Unexpected KDC seed columns")
        for row in reader:
            code, parent, name = row["code"], row["parent_code"] or None, row["name"]
            if (
                None in row or row["parent_code"] is None or not code or not re.fullmatch(r"[0-9]{3}", code)
                or not name or not name.strip() or len(name) > 100 or code in entries
            ):
                raise RuntimeError("Invalid or duplicate KDC seed entry")
            expected_parent = (
                None if code.endswith("00")
                else code[0] + "00" if code.endswith("0")
                else code[:2] + "0"
            )
            if parent != expected_parent:
                raise RuntimeError(f"Incorrect KDC parent for code {code}")
            entries[code] = dict(code=code, name=name, parent_code=parent)
    if (
        len(entries) != 887
        or sum(row["parent_code"] is None for row in entries.values()) != 10
        or sum(code.endswith("0") and not code.endswith("00") for code in entries) != 87
        or any(row["parent_code"] is not None and row["parent_code"] not in entries for row in entries.values())
    ):
        raise RuntimeError("Incomplete KDC 6 seed tree")
    # A parent precedes its children in three-digit code order.
    return [entries[code] for code in sorted(entries)]


def _seed_catalogs(bind) -> None:
    entries = _load_kdc()
    countries = sa.table(
        "bookmanager_original_countries", sa.column("name"), sa.column("name_key"),
        schema="public",
    )
    kdc = sa.table(
        "bookmanager_kdc_classifications", sa.column("code"), sa.column("name"),
        sa.column("parent_code"), schema="public",
    )
    bind.execute(sa.text("SELECT pg_advisory_xact_lock(:key)"), {"key": _CATALOG_LOCK_KEY})
    existing = dict(bind.execute(sa.select(kdc.c.code, kdc.c.parent_code)).tuples().all())
    for row in entries:
        code = row["code"]
        if code in existing and existing[code] != row["parent_code"]:
            raise RuntimeError(f"Existing KDC parent differs for code {code}; review before migrating")

    bind.execute(insert(countries).values([
        dict(name=name, name_key=name.casefold()) for name in _COUNTRIES
    ]).on_conflict_do_nothing(index_elements=["name_key"]))
    # Insert each level before its children; existing names, activation flags
    # and book references are deliberately not updated.
    for suffix, exclude_suffix in (("00", None), ("0", "00"), ("", "0")):
        level = [
            row for row in entries
            if row["code"].endswith(suffix)
            and (exclude_suffix is None or not row["code"].endswith(exclude_suffix))
        ]
        bind.execute(insert(kdc).values(level).on_conflict_do_nothing(index_elements=["code"]))


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("BookManager catalog seed requires an online migration")
    _seed_catalogs(op.get_bind())


def downgrade() -> None:
    raise RuntimeError("Downgrade could discard BookManager catalog settings or references; use roll-forward")
