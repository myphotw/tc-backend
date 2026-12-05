"""One-shot KBL synchronization. Apply the KBL migration before running."""

import argparse
import json
import sys

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.common.database import SessionLocal, engine
from app.kbl.clients import KblClient
from app.kbl.services import KblSyncService


KBL_SYNC_LOCK = 0x54434B424C53594E


def main(argv=None):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    client = KblClient()
    try:
        # This connection's transaction holds only the advisory lock; each
        # dataset commits independently in the other session.
        with engine.begin() as lock, SessionLocal() as db:
            acquired = lock.execute(
                text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": KBL_SYNC_LOCK},
            ).scalar_one()
            if not acquired:
                print("KBL_SYNC_ALREADY_RUNNING", file=sys.stderr)
                return 1
            run = KblSyncService(db, client).sync()
            print(json.dumps({"id": run.id, "glkey": run.glkey, "status": run.status, "areas": run.areas}))
            return 0 if run.status == "SUCCESS" else 1
    except SQLAlchemyError:
        print("KBL_SYNC_DATABASE_ERROR: verify migration and database access", file=sys.stderr)
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
