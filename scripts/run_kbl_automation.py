"""Run the opt-in KBL scheduler or check its container-local heartbeat."""

import argparse

from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool

from app.kbl.automation_runtime import (
    Automation, AutomationBusy, IncompatibleSchema, REQUIRED_REVISION, healthy, log, own_automation,
)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--healthcheck", action="store_true")
    args = parser.parse_args(argv)
    if args.healthcheck:
        return 0 if healthy() else 1
    try:
        from app.common.config import settings
        from app.common.database import DATABASE_URL, SessionLocal, engine

        lock_engine = create_engine(DATABASE_URL, poolclass=NullPool, connect_args={
            "connect_timeout": 5, "keepalives": 1, "keepalives_idle": 10,
            "keepalives_interval": 5, "keepalives_count": 3, "options": "-cstatement_timeout=10000",
        })
        try:
            with own_automation(lock_engine, settings.KBL_AUTOMATION_MODE == "compare") as owner:
                return Automation(engine, SessionLocal, owner, settings).run()
        finally:
            lock_engine.dispose()
    except IncompatibleSchema:
        log("AUTOMATION_ERROR", reason="DB_REVISION_REQUIRED", required=REQUIRED_REVISION)
    except AutomationBusy:
        log("AUTOMATION_ERROR", reason="INSTANCE_OR_LEGACY_JOB_ACTIVE")
    except SQLAlchemyError:
        log("AUTOMATION_ERROR", reason="DB_CONNECTION_OR_REVISION_UNAVAILABLE", required=REQUIRED_REVISION)
    except Exception as exc:
        # Settings and DB exceptions can contain credentials or a DSN.
        log("AUTOMATION_ERROR", reason=type(exc).__name__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
