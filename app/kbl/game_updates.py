"""Best-effort scoreboard sync. Never creates a user-visible push event."""

from datetime import timezone
import json
import logging

from sqlalchemy import select, tuple_

from app.kbl.fcm import is_valid_installation_id, send_to_installations
from app.kbl.models import KblDeviceInstallation, KblGame


FIELDS = ("home_score", "away_score", "status", "playing_quarter")
logger = logging.getLogger(__name__)


def previous_states(db, rows):
    keys = [(row["glkey"], row["gmkey"]) for row in rows]
    statement = select(
        KblGame.glkey, KblGame.gmkey, *(getattr(KblGame, key) for key in FIELDS),
    ).where(tuple_(KblGame.glkey, KblGame.gmkey).in_(keys))
    return {(season, game): tuple(values) for season, game, *values in db.execute(statement)}


def changed_payload(previous, row, revision):
    # Initial schedule imports are a baseline, except when joining a live game.
    if previous is None and row["status"] != "LIVE":
        return None
    if previous == tuple(row[field] for field in FIELDS):
        return None
    if row["phase"] != "REGULAR" or row["is_first_team"] is not True:
        return None
    home, away = row["home_team_code"], row["away_team_code"]
    if not home or not away or home == away:
        return None
    if revision.tzinfo is None:  # SQLite
        revision = revision.replace(tzinfo=timezone.utc)
    return {
        "type": "kbl_game_update",
        "game_id": json.dumps([row["glkey"], row["gmkey"]], ensure_ascii=False, separators=(",", ":")),
        "game_date": row["game_date"].isoformat(),
        "home_team_code": home,
        "away_team_code": away,
        "home_score": "" if row["home_score"] is None else str(row["home_score"]),
        "away_score": "" if row["away_score"] is None else str(row["away_score"]),
        "game_status": row["status"],
        "period": row["playing_quarter"] or "",
        "game_start_time": row["game_start"] or "",
        "updated_at": revision.astimezone(timezone.utc).isoformat(),
    }


def publish_updates(sessions, updates, *, before_send=None):
    """Called only after commit. No replay or registration changes on invalid FIDs."""
    if not updates:
        return
    try:
        with sessions() as db:
            ids = db.scalars(select(KblDeviceInstallation.installation_id).distinct())
            targets = [fid for fid in ids if is_valid_installation_id(fid)]
    except Exception:
        logger.warning("KBL game update target lookup failed")
        return
    if not targets:
        return
    for data in updates:
        if before_send:
            before_send()
        try:
            result = send_to_installations(targets, data=data, android_priority="normal", android_ttl_seconds=180)
            if result.failure_count:
                logger.warning("KBL game update failures count=%d", result.failure_count)
        except Exception:
            logger.warning("KBL game update dispatch failed")
