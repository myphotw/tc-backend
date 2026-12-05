from sqlalchemy import Boolean, Column, Date, DateTime, Float, ForeignKey, Index, Integer, JSON, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from app.common.model_base import Base
from app.common.schema_sync import migration_managed_schema_info


def json_document():
    return JSON(none_as_null=True).with_variant(JSONB(none_as_null=True), "postgresql")


class KblSeason(Base):
    __tablename__ = "kbl_seasons"
    __table_args__ = {"info": migration_managed_schema_info()}

    glkey = Column(String(64), primary_key=True)
    season_code = Column(String(32), nullable=False)
    season_name = Column(Text, nullable=False)
    season_grade = Column(Integer, nullable=False)
    season_category = Column(String(24), nullable=False)
    game_code = Column(String(16), nullable=False)
    starts_on = Column(Date, nullable=False)
    ends_on = Column(Date, nullable=False)
    raw = Column(json_document(), nullable=False)
    fetched_at = Column(DateTime(timezone=True), nullable=False)


class KblTeam(Base):
    __tablename__ = "kbl_teams"
    __table_args__ = {"info": migration_managed_schema_info()}

    team_code = Column(String(24), primary_key=True)
    team_code_d = Column(String(24))
    name = Column(Text, nullable=False)
    full_name = Column(Text, nullable=False)
    raw = Column(json_document(), nullable=False)
    fetched_at = Column(DateTime(timezone=True), nullable=False)


class KblGame(Base):
    __tablename__ = "kbl_games"
    __table_args__ = (
        Index("ix_kbl_games_date_glkey_gmkey", "game_date", "glkey", "gmkey"),
        {"info": migration_managed_schema_info()},
    )

    glkey = Column(String(64), primary_key=True)
    gmkey = Column(String(64), primary_key=True)
    game_date = Column(Date, nullable=False)
    game_start = Column(Text)
    game_end = Column(Text)
    home_team_code = Column(String(24))
    away_team_code = Column(String(24))
    home_score = Column(Integer)
    away_score = Column(Integer)
    is_started = Column(Integer)
    is_ended = Column(Integer)
    playing_quarter = Column(Text)
    game_time = Column(Text)
    stadium_name = Column(Text)
    is_first_team = Column(Boolean)
    phase = Column(String(16), nullable=False)
    status = Column(String(16), nullable=False)
    raw = Column(json_document(), nullable=False)
    fetched_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)


class KblStanding(Base):
    __tablename__ = "kbl_standings"
    __table_args__ = {"info": migration_managed_schema_info()}

    glkey = Column(String(64), ForeignKey("kbl_seasons.glkey"), primary_key=True)
    team_code = Column(String(24), primary_key=True)
    rank = Column(Integer, nullable=False)
    win = Column(Integer, nullable=False)
    loss = Column(Integer, nullable=False)
    draw = Column(Integer, nullable=False)
    conti_win = Column(Integer)
    conti_loss = Column(Integer)
    win_diff = Column(Float)
    team_name = Column(Text)
    team_full_name = Column(Text)
    home_win = Column(Integer)
    home_loss = Column(Integer)
    away_win = Column(Integer)
    away_loss = Column(Integer)
    last_record = Column(json_document())
    raw = Column(json_document(), nullable=False)
    fetched_at = Column(DateTime(timezone=True), nullable=False)


class KblSyncRun(Base):
    __tablename__ = "kbl_sync_runs"
    __table_args__ = {"info": migration_managed_schema_info()}

    id = Column(Integer, primary_key=True)
    glkey = Column(String(64))
    status = Column(String(16), nullable=False)
    started_at = Column(DateTime(timezone=True), nullable=False)
    finished_at = Column(DateTime(timezone=True))
    areas = Column(json_document(), nullable=False)
