"""Process a bounded number of committed KBL push batches and exit."""

import argparse
from datetime import timedelta
import json
import sys

from sqlalchemy.exc import SQLAlchemyError

from app.common.config import settings
from app.kbl.push_outbox import dispatch_next
from app.kbl.sync_lock import try_legacy_kbl_job_lock


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--max-batches", type=int, default=20)
    args = parser.parse_args(argv)
    if not 1 <= args.max_batches <= 100:
        parser.error("--max-batches must be between 1 and 100")
    if not settings.KBL_PUSH_DISPATCH_ENABLED:
        print("KBL_PUSH_DISPATCH_DISABLED")
        return 0
    from app.common.database import SessionLocal, engine

    processed = 0
    try:
        with engine.begin() as connection:
            if not try_legacy_kbl_job_lock(connection):
                print("KBL_AUTOMATION_OWNS_JOBS")
                return 0
            while processed < args.max_batches and dispatch_next(
                SessionLocal, batch_size=settings.KBL_PUSH_BATCH_SIZE,
                reminders_enabled=settings.KBL_GAME_REMINDERS_ENABLED,
                reminder_max_age=timedelta(seconds=settings.KBL_GAME_MAX_OBSERVATION_GAP_SECONDS),
            ):
                processed += 1
    except SQLAlchemyError:
        print("KBL_PUSH_DISPATCH_DATABASE_ERROR", file=sys.stderr)
        return 1
    print(json.dumps({"processed_batches": processed}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
