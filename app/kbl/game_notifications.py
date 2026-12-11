"""Internal, data-only FCM dispatch for explicit KBL game events."""

from datetime import date, datetime
from typing import Literal

from sqlalchemy.orm import Session

from app.kbl.fcm import FcmMulticastResult, send_to_installations
from app.kbl.repositories import KblRepository


def send_game_event_to_favorite_devices(
    db: Session,
    *,
    event_type: Literal["GAME_STARTED", "GAME_ENDED"],
    game_id: str,
    game_date: date,
    home_team_code: str,
    away_team_code: str,
    title: str,
    body: str,
) -> FcmMulticastResult:
    """Dispatch to the current favorite-team snapshot; caller owns the DB session."""
    if (
        event_type not in ("GAME_STARTED", "GAME_ENDED")
        or not isinstance(game_date, date)
        or isinstance(game_date, datetime)
        or any(not isinstance(value, str) or not value.strip() for value in (
            game_id, title, body, home_team_code, away_team_code,
        ))
        or any(len(code) > 24 or code != code.strip() for code in (home_team_code, away_team_code))
        or home_team_code == away_team_code
    ):
        raise ValueError("INVALID_KBL_GAME_EVENT")

    fids = KblRepository(db).favorite_device_installation_ids(home_team_code, away_team_code)
    return send_to_installations(fids, data=game_event_data(event_type, game_id, game_date, title, body))


def game_event_data(event_type: str, game_id: str, game_date: date, title: str, body: str) -> dict[str, str]:
    """Shared Android data-only payload for direct and durable dispatch."""
    return {
        "type": event_type,
        "game_id": game_id,
        "game_date": game_date.isoformat(),
        "title": title,
        "body": body,
    }
