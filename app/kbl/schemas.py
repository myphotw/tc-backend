from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel, ConfigDict, Field, StrictBool, StrictInt, StringConstraints, computed_field, field_validator,
)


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


TeamCode = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=24)]
# The new-format Android FID is 22 base64url characters with a 0x7 header nibble.
InstallationId = Annotated[
    str, StringConstraints(strict=True, min_length=22, max_length=22, pattern=r"^[c-f][A-Za-z0-9_-]{21}$"),
]
AppVersion = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=64)]


class DeviceInstallationRequest(BaseModel):
    device_id: UUID
    installation_id: InstallationId
    favorite_team_codes: list[TeamCode] = Field(max_length=100)
    notifications_enabled: StrictBool
    app_version: AppVersion

    @field_validator("favorite_team_codes")
    @classmethod
    def check_unique_team_codes(cls, codes: list[str]) -> list[str]:
        if len(codes) != len(set(codes)):
            raise ValueError("favorite_team_codes must not contain duplicates")
        return codes


class DeviceInstallationResponse(BaseModel):
    success: Literal[True]
    updated_at: datetime
