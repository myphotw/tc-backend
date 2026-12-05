"""Add migration-owned KBL season, team, game, standing and sync history tables."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261205_0017"
down_revision = "20261203_0016"
branch_labels = None
depends_on = None


def _source_columns():
    return (
        sa.Column("raw", JSONB(none_as_null=True), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
    )


def upgrade():
    op.create_table(
        "kbl_seasons",
        sa.Column("glkey", sa.String(64), primary_key=True),
        sa.Column("season_code", sa.String(32), nullable=False),
        sa.Column("season_name", sa.Text(), nullable=False),
        sa.Column("season_grade", sa.Integer(), nullable=False),
        sa.Column("season_category", sa.String(24), nullable=False),
        sa.Column("game_code", sa.String(16), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column("ends_on", sa.Date(), nullable=False),
        *_source_columns(),
    )
    op.create_table(
        "kbl_teams",
        sa.Column("team_code", sa.String(24), primary_key=True),
        sa.Column("team_code_d", sa.String(24)),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("full_name", sa.Text(), nullable=False),
        *_source_columns(),
    )
    op.create_table(
        "kbl_games",
        sa.Column("glkey", sa.String(64), primary_key=True),
        sa.Column("gmkey", sa.String(64), primary_key=True),
        sa.Column("game_date", sa.Date(), nullable=False),
        sa.Column("game_start", sa.Text()),
        sa.Column("game_end", sa.Text()),
        sa.Column("home_team_code", sa.String(24)),
        sa.Column("away_team_code", sa.String(24)),
        sa.Column("home_score", sa.Integer()),
        sa.Column("away_score", sa.Integer()),
        sa.Column("is_started", sa.Integer()),
        sa.Column("is_ended", sa.Integer()),
        sa.Column("playing_quarter", sa.Text()),
        sa.Column("game_time", sa.Text()),
        sa.Column("stadium_name", sa.Text()),
        sa.Column("is_first_team", sa.Boolean()),
        sa.Column("phase", sa.String(16), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        *_source_columns(),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_kbl_games_date_glkey_gmkey", "kbl_games", ["game_date", "glkey", "gmkey"])
    op.create_table(
        "kbl_standings",
        sa.Column("glkey", sa.String(64), sa.ForeignKey("kbl_seasons.glkey"), primary_key=True),
        sa.Column("team_code", sa.String(24), primary_key=True),
        sa.Column("rank", sa.Integer(), nullable=False),
        sa.Column("win", sa.Integer(), nullable=False),
        sa.Column("loss", sa.Integer(), nullable=False),
        sa.Column("draw", sa.Integer(), nullable=False),
        sa.Column("conti_win", sa.Integer()),
        sa.Column("conti_loss", sa.Integer()),
        sa.Column("win_diff", sa.Float()),
        sa.Column("team_name", sa.Text()),
        sa.Column("team_full_name", sa.Text()),
        sa.Column("home_win", sa.Integer()),
        sa.Column("home_loss", sa.Integer()),
        sa.Column("away_win", sa.Integer()),
        sa.Column("away_loss", sa.Integer()),
        sa.Column("last_record", sa.Text()),
        *_source_columns(),
    )
    op.create_table(
        "kbl_sync_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("glkey", sa.String(64)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True)),
        sa.Column("areas", JSONB(none_as_null=True), nullable=False),
    )


def downgrade():
    op.execute("LOCK TABLE kbl_seasons, kbl_teams, kbl_games, kbl_standings, kbl_sync_runs IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM kbl_seasons) OR EXISTS (SELECT 1 FROM kbl_teams)
                OR EXISTS (SELECT 1 FROM kbl_games) OR EXISTS (SELECT 1 FROM kbl_standings)
                OR EXISTS (SELECT 1 FROM kbl_sync_runs) THEN
                RAISE EXCEPTION 'KBL data exists; downgrade would discard it';
            END IF;
        END;
        $$;
    """)
    for table in ("kbl_sync_runs", "kbl_standings", "kbl_games", "kbl_teams", "kbl_seasons"):
        op.drop_table(table)
