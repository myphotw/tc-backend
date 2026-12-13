"""Shared PostgreSQL lock for manual and automatic KBL game writers."""

from sqlalchemy import text
from sqlalchemy.engine import Connection


KBL_SYNC_LOCK = 0x54434B424C53594E
KBL_AUTOMATION_LOCK = 0x54434B424C415554
KBL_COMPARISON_LOCK = 0x54434B424C434D50


def try_kbl_sync_lock(connection: Connection) -> bool:
    return bool(connection.execute(
        text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": KBL_SYNC_LOCK},
    ).scalar_one())


def try_legacy_kbl_job_lock(connection: Connection) -> bool:
    """Legacy one-shots can coexist, but never with the active automation owner."""
    return bool(connection.execute(
        text("SELECT pg_try_advisory_xact_lock_shared(:key)"), {"key": KBL_AUTOMATION_LOCK},
    ).scalar_one())
