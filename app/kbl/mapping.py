"""Verified KBL wire fields → normalized rows. Keep every original object."""

from datetime import date, datetime
from math import isfinite


class KblMappingError(ValueError):
    pass


def _text(row, key, *, required=False, length=None):
    value = row.get(key)
    if value is None and not required:
        return None
    if (
        not isinstance(value, str)
        or (required and not value.strip())
        or (length is not None and len(value) > length)
    ):
        raise KblMappingError(f"invalid {key}")
    return value


def _integer(row, key, *, required=False, minimum=0):
    value = row.get(key)
    if (value is None or value == "") and not required:
        return None
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            value = int(value)
        except ValueError:
            raise KblMappingError(f"invalid {key}") from None
    if type(value) is not int or not minimum <= value <= 2_147_483_647:
        raise KblMappingError(f"invalid {key}")
    return value


def _date(row, key):
    value = _text(row, key, required=True)
    if len(value) != 8 or not value.isascii() or not value.isdecimal():
        raise KblMappingError(f"invalid {key}")
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        raise KblMappingError(f"invalid {key}") from None


def _present(row, *keys):
    for key in keys:
        if key not in row:
            raise KblMappingError(f"missing {key}")


def map_season(row):
    starts_on, ends_on = _date(row, "gamedateStart"), _date(row, "gamedateEnd")
    if starts_on > ends_on:
        raise KblMappingError("inverted season dates")
    season_code = row.get("seasonCode")
    if type(season_code) is int:
        season_code = str(season_code)
    if not isinstance(season_code, str) or not season_code.strip() or len(season_code) > 32:
        raise KblMappingError("invalid seasonCode")
    return dict(
        glkey=_text(row, "glkey", required=True, length=64),
        season_code=season_code,
        season_name=_text(row, "seasonName", required=True),
        season_grade=_integer(row, "seasonGrade", required=True),
        season_category=_text(row, "seasonCategory", required=True, length=24),
        game_code=_text(row, "gameCode", required=True, length=16),
        starts_on=starts_on, ends_on=ends_on, raw=row,
    )


def is_regular(grade, game_code, category):
    return (grade, game_code, category) == (1, "01", "R")


def is_non_regular_category(category):
    return category in ("D1", "EA")


def active_regular_season(seasons, today: date):
    matches = [
        season for season in seasons
        if season["starts_on"] <= today <= season["ends_on"]
        and is_regular(season["season_grade"], season["game_code"], season["season_category"])
    ]
    if len(matches) != 1:
        raise KblMappingError("no active regular season" if not matches else "ambiguous active regular season")
    return matches[0]


def map_team(row):
    _present(row, "teamCodeD")
    return dict(
        team_code=_text(row, "teamCode", required=True, length=24),
        team_code_d=_text(row, "teamCodeD", length=24),
        name=_text(row, "teamName", required=True),
        full_name=_text(row, "teamNameFull", required=True),
        raw=row,
    )


def game_state(started, ended):
    if ended == 1:
        return "ENDED"
    if (started, ended) == (1, 0):
        return "LIVE"
    if (started, ended) == (0, 0):
        return "SCHEDULED"
    return "UNKNOWN"


def _flag(value):
    return value if type(value) is int and -2_147_483_648 <= value <= 2_147_483_647 else None


def classify_game(glkey, grade, game_code, category, selected_glkey):
    if is_regular(grade, game_code, category):
        return True, "REGULAR" if glkey == selected_glkey else "UNKNOWN"
    if is_non_regular_category(category):
        return False, "UNKNOWN"
    # No verified playoff/other-competition mapping. Never infer it from grade alone.
    return None, "UNKNOWN"


def map_game(row, selected_glkey):
    _present(row, "tcodeH", "tcodeA", "scoreH", "scoreA", "isStarted", "isEnded",
             "gameStart", "gameEnd", "gameTime", "playingQuarter", "stadiumname")
    glkey = _text(row, "glkey", required=True, length=64)
    first_team, phase = classify_game(
        glkey, _integer(row, "seasonGrade"), _text(row, "gameCode"),
        _text(row, "seasonCategory"), selected_glkey,
    )
    started, ended = _flag(row["isStarted"]), _flag(row["isEnded"])
    return dict(
        glkey=glkey, gmkey=_text(row, "gmkey", required=True, length=64),
        game_date=_date(row, "gameDate"), game_start=_text(row, "gameStart"), game_end=_text(row, "gameEnd"),
        home_team_code=_text(row, "tcodeH", length=24), away_team_code=_text(row, "tcodeA", length=24),
        home_score=_integer(row, "scoreH"), away_score=_integer(row, "scoreA"),
        is_started=started, is_ended=ended, playing_quarter=_text(row, "playingQuarter"),
        game_time=_text(row, "gameTime"), stadium_name=_text(row, "stadiumname"),
        is_first_team=first_team, phase=phase, status=game_state(started, ended), raw=row,
    )


def map_standing(row, selected_glkey):
    if row.get("glkey") is not None and row["glkey"] != selected_glkey:
        raise KblMappingError("standing season does not match selected season")
    _present(row, "contiWin", "contiLoss", "winDiff", "tname", "tnameF",
             "hwin", "hloss", "awin", "aloss", "lastRecord")
    last_record = row["lastRecord"]
    if last_record is not None and not isinstance(last_record, str):
        if not isinstance(last_record, list) or any(type(value) is not int for value in last_record):
            raise KblMappingError("invalid lastRecord")
    win_diff = row["winDiff"]
    if win_diff is None or win_diff == "":
        win_diff = None
    else:
        try:
            if isinstance(win_diff, bool):
                raise ValueError
            win_diff = float(win_diff)
            if not isfinite(win_diff):
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise KblMappingError("invalid winDiff") from None
    return dict(
        glkey=selected_glkey, team_code=_text(row, "tcode", required=True, length=24),
        rank=_integer(row, "rank", required=True, minimum=1),
        win=_integer(row, "win", required=True), loss=_integer(row, "loss", required=True),
        draw=_integer(row, "draw", required=True), conti_win=_integer(row, "contiWin"),
        conti_loss=_integer(row, "contiLoss"), win_diff=win_diff,
        team_name=_text(row, "tname"), team_full_name=_text(row, "tnameF"),
        home_win=_integer(row, "hwin"), home_loss=_integer(row, "hloss"),
        away_win=_integer(row, "awin"), away_loss=_integer(row, "aloss"),
        last_record=last_record, raw=row,
    )
