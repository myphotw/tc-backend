from sqlalchemy import (
    Boolean, CheckConstraint, Column, Date, DateTime, Float, ForeignKey, ForeignKeyConstraint,
    Index, Integer, JSON, String, Text, UniqueConstraint, Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB

from app.common.model_base import Base
from app.common.schema_sync import migration_managed_schema_info


KBL_INSTALLATION_ID_UNIQUE = "uq_kbl_device_installations_installation_id"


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
    auto_observed_status = Column(String(16))
    auto_observed_at = Column(DateTime(timezone=True))
    auto_seen_live = Column(Boolean)
    auto_scheduled_start_at = Column(DateTime(timezone=True))
    auto_schedule_revision = Column(Integer)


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


class KblDeviceInstallation(Base):
    __tablename__ = "kbl_device_installations"
    __table_args__ = (
        UniqueConstraint("installation_id", name=KBL_INSTALLATION_ID_UNIQUE),
        {"info": migration_managed_schema_info()},
    )

    device_id = Column(Uuid, primary_key=True)
    installation_id = Column(String(22), nullable=False)
    favorite_team_codes = Column(json_document(), nullable=False)
    notifications_enabled = Column(Boolean, nullable=False)
    app_version = Column(String(64), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False)
    last_seen_at = Column(DateTime(timezone=True), nullable=False)


class KblPushEvent(Base):
    __tablename__ = "kbl_push_events"
    __table_args__ = (
        ForeignKeyConstraint(["glkey", "gmkey"], ["kbl_games.glkey", "kbl_games.gmkey"]),
        UniqueConstraint("glkey", "gmkey", "event_type", "schedule_revision", name="uq_kbl_push_game_event"),
        CheckConstraint(
            "(event_type IN ('GAME_STARTED', 'GAME_ENDED') AND schedule_revision = 0 AND scheduled_start_at IS NULL)"
            " OR (event_type IN ('GAME_REMINDER_60', 'GAME_REMINDER_30', 'GAME_REMINDER_15',"
            " 'GAME_REMINDER_10', 'GAME_REMINDER_5') AND schedule_revision > 0 AND scheduled_start_at IS NOT NULL)",
            name="ck_kbl_push_event_type",
        ),
        Index("ix_kbl_push_event_ready", "status", "available_at", "lease_expires_at"),
        {"info": migration_managed_schema_info()},
    )

    id = Column(Uuid, primary_key=True)
    glkey = Column(String(64), nullable=False)
    gmkey = Column(String(64), nullable=False)
    event_type = Column(String(16), nullable=False)
    schedule_revision = Column(Integer, nullable=False, server_default="0")
    scheduled_start_at = Column(DateTime(timezone=True))
    game_date = Column(Date, nullable=False)
    home_team_code = Column(String(24), nullable=False)
    away_team_code = Column(String(24), nullable=False)
    detected_at = Column(DateTime(timezone=True), nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    available_at = Column(DateTime(timezone=True), nullable=False)
    recipients_selected_at = Column(DateTime(timezone=True))
    superseded_at = Column(DateTime(timezone=True))
    status = Column(String(16), nullable=False)
    attempt_count = Column(Integer, nullable=False)
    success_count = Column(Integer, nullable=False)
    failure_count = Column(Integer, nullable=False)
    uncertain_count = Column(Integer, nullable=False)
    skipped_count = Column(Integer, nullable=False)
    claim_id = Column(Uuid)
    lease_expires_at = Column(DateTime(timezone=True))


class KblPushDelivery(Base):
    __tablename__ = "kbl_push_deliveries"
    __table_args__ = (
        Index("ix_kbl_push_delivery_ready", "event_id", "status", "next_attempt_at"),
        {"info": migration_managed_schema_info()},
    )

    event_id = Column(Uuid, ForeignKey("kbl_push_events.id"), primary_key=True)
    # A historical result must survive removal of the device registration.
    device_id = Column(Uuid, primary_key=True)
    status = Column(String(16), nullable=False)
    attempt_count = Column(Integer, nullable=False)
    next_attempt_at = Column(DateTime(timezone=True), nullable=False)
    last_error_code = Column(String(64))
    started_at = Column(DateTime(timezone=True))
    accepted_at = Column(DateTime(timezone=True))
    claim_id = Column(Uuid)
    lease_expires_at = Column(DateTime(timezone=True))
