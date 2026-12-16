"""Retry durable BookManager cover cleanup tasks on the configured backend."""

from __future__ import annotations

import argparse

from app.bookmanager.cover_service import BookCoverService
from app.common.database import SessionLocal


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect or retry BookManager cover cleanup")
    parser.add_argument("--limit", type=int, default=100)
    parser.add_argument("--execute", action="store_true", help="Remove unreferenced files; default is count only")
    args = parser.parse_args()
    if not 1 <= args.limit <= 1000:
        parser.error("--limit must be in 1..1000")

    with SessionLocal() as db:
        service = BookCoverService(db)
        with db.begin():
            pending = service.pending_cleanup_ids(limit=args.limit)
        if not args.execute:
            print(f"eligible_tasks_in_batch={len(pending)} dry_run=true")
            return 0
        completed = sum(service.try_cleanup(cover_id) for cover_id in pending)
        print(f"tasks={len(pending)} completed_or_already_gone={completed} pending={len(pending) - completed}")
        return int(completed != len(pending))


if __name__ == "__main__":
    raise SystemExit(main())
