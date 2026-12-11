"""Shared PostgreSQL lock for manual and automatic KBL game writers."""

from sqlalchemy import text
from sqlalchemy.engine import Connection


KBL_SYNC_LOCK = 0x54434B424C53594E


def try_kbl_sync_lock(connection: Connection) -> bool:
    return bool(connection.execute(
        text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": KBL_SYNC_LOCK},
    ).scalar_one())
