"""One-shot KBL synchronization. Apply the KBL migration before running."""

import argparse
import json
import sys

from sqlalchemy.exc import SQLAlchemyError

from app.common.config import settings
from app.common.database import SessionLocal, engine
from app.kbl.game_updates import publish_updates
from app.kbl.clients import KblClient
from app.kbl.services import KblSyncService
from app.kbl.sync_lock import try_kbl_sync_lock


def main(argv=None):
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    client = KblClient()
    try:
        # This connection's transaction holds only the advisory lock; each
        # dataset commits independently in the other session.
        with engine.begin() as lock, SessionLocal() as db:
            if not try_kbl_sync_lock(lock):
                print("KBL_SYNC_ALREADY_RUNNING", file=sys.stderr)
                return 1
            sync = KblSyncService(db, client)
            run = sync.sync()
            print(json.dumps({"id": run.id, "glkey": run.glkey, "status": run.status, "areas": run.areas}))
            result = 0 if run.status == "SUCCESS" else 1
        if settings.KBL_PUSH_DISPATCH_ENABLED:
            publish_updates(SessionLocal, sync.game_updates)
        return result
    except SQLAlchemyError:
        print("KBL_SYNC_DATABASE_ERROR: verify migration and database access", file=sys.stderr)
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
