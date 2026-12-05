from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, StrictInt, computed_field


class RowResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)


class SeasonResponse(RowResponse):
    glkey: str
    season_code: str
    season_name: str
    season_grade: int
    season_category: str
    game_code: str
    starts_on: date
    ends_on: date
    fetched_at: datetime


class TeamResponse(RowResponse):
    team_code: str
    team_code_d: str | None
    name: str
    full_name: str
    fetched_at: datetime


class GameResponse(RowResponse):
    glkey: str
    gmkey: str
    game_date: date
    game_start: str | None
    game_end: str | None
    home_team_code: str | None
    away_team_code: str | None
    home_score: int | None
    away_score: int | None
    is_started: int | None
    is_ended: int | None
    playing_quarter: str | None
    game_time: str | None
    stadium_name: str | None
    is_first_team: bool | None
    phase: Literal["REGULAR", "PLAYOFF", "UNKNOWN"]
    status: Literal["SCHEDULED", "LIVE", "ENDED", "UNKNOWN"]
    fetched_at: datetime
    updated_at: datetime


class StandingResponse(RowResponse):
    glkey: str
    team_code: str
    rank: int
    win: int
    loss: int
    draw: int
    conti_win: int | None
    conti_loss: int | None
    win_diff: float | None
    team_name: str | None
    team_full_name: str | None
    home_win: int | None
    home_loss: int | None
    away_win: int | None
    away_loss: int | None
    last_record: list[StrictInt] | str | None
    fetched_at: datetime

    @computed_field
    @property
    def games_played(self) -> int:
        return self.win + self.loss + self.draw

    @computed_field
    @property
    def win_rate(self) -> float | None:
        decided = self.win + self.loss
        return self.win / decided if decided else None


class SyncAreaResponse(BaseModel):
    status: Literal["SUCCESS", "FAILED", "SKIPPED"]
    count: int | None = None
    error: str | None = None


class SyncRunResponse(RowResponse):
    id: int
    glkey: str | None
    status: Literal["RUNNING", "SUCCESS", "PARTIAL", "FAILED"]
    started_at: datetime
    finished_at: datetime | None
    areas: dict[str, SyncAreaResponse]


class SyncStatusResponse(BaseModel):
    latest_run: SyncRunResponse | None
    last_success: SyncRunResponse | None
