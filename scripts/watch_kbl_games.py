"""One KBL observation poll. Queues visible events and publishes silent updates after commit."""

import argparse
from datetime import timedelta
import json
import sys

from sqlalchemy.exc import SQLAlchemyError

from app.common.config import settings
from app.kbl.clients import KblClient, KblProviderError
from app.kbl.game_updates import publish_updates
from app.kbl.game_watch import poll_games
from app.kbl.mapping import KblMappingError
from app.kbl.sync_lock import try_kbl_sync_lock, try_legacy_kbl_job_lock


def main(argv=None) -> int:
    argparse.ArgumentParser(description=__doc__).parse_args(argv)
    if not settings.KBL_GAME_WATCH_ENABLED:
        print("KBL_GAME_WATCH_DISABLED")
        return 0
    from app.common.database import SessionLocal, engine

    client = KblClient()
    try:
        with engine.begin() as connection, SessionLocal() as db:
            if not try_legacy_kbl_job_lock(connection):
                print("KBL_AUTOMATION_OWNS_JOBS")
                return 0
            if not try_kbl_sync_lock(connection):
                print("KBL_SYNC_ALREADY_RUNNING")
                return 0
            updates = []
            result = poll_games(
                db, client, max_gap=timedelta(seconds=settings.KBL_GAME_MAX_OBSERVATION_GAP_SECONDS),
                event_ttl=timedelta(seconds=settings.KBL_PUSH_EVENT_TTL_SECONDS),
                reminders_enabled=settings.KBL_GAME_REMINDERS_ENABLED, updates=updates,
            )
        if settings.KBL_PUSH_DISPATCH_ENABLED:
            publish_updates(SessionLocal, updates)
        print(json.dumps(result))
        return 0
    except KblProviderError as exc:
        print(f"KBL_GAME_WATCH_{exc.code}", file=sys.stderr)
    except KblMappingError:
        print("KBL_GAME_WATCH_INVALID_OBSERVATION", file=sys.stderr)
    except SQLAlchemyError:
        print("KBL_GAME_WATCH_DATABASE_ERROR", file=sys.stderr)
    finally:
        client.close()
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
