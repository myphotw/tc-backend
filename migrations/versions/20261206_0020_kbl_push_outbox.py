"""Add independent KBL game observation state and durable push outbox."""

from alembic import op
import sqlalchemy as sa


revision = "20261206_0020"
down_revision = "20261206_0019"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("kbl_games", sa.Column("auto_observed_status", sa.String(16)))
    op.add_column("kbl_games", sa.Column("auto_observed_at", sa.DateTime(timezone=True)))
    op.add_column("kbl_games", sa.Column("auto_seen_live", sa.Boolean()))
    op.add_column("kbl_games", sa.Column("auto_scheduled_start_at", sa.DateTime(timezone=True)))
    op.add_column("kbl_games", sa.Column("auto_schedule_revision", sa.Integer()))
    op.create_table(
        "kbl_push_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("glkey", sa.String(64), nullable=False),
        sa.Column("gmkey", sa.String(64), nullable=False),
        sa.Column("event_type", sa.String(16), nullable=False),
        sa.Column("schedule_revision", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("scheduled_start_at", sa.DateTime(timezone=True)),
        sa.Column("game_date", sa.Date(), nullable=False),
        sa.Column("home_team_code", sa.String(24), nullable=False),
        sa.Column("away_team_code", sa.String(24), nullable=False),
        sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("recipients_selected_at", sa.DateTime(timezone=True)),
        sa.Column("superseded_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("success_count", sa.Integer(), nullable=False),
        sa.Column("failure_count", sa.Integer(), nullable=False),
        sa.Column("uncertain_count", sa.Integer(), nullable=False),
        sa.Column("skipped_count", sa.Integer(), nullable=False),
        sa.Column("claim_id", sa.Uuid()),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(["glkey", "gmkey"], ["kbl_games.glkey", "kbl_games.gmkey"]),
        sa.UniqueConstraint("glkey", "gmkey", "event_type", "schedule_revision", name="uq_kbl_push_game_event"),
        sa.CheckConstraint(
            "(event_type IN ('GAME_STARTED', 'GAME_ENDED') AND schedule_revision = 0 AND scheduled_start_at IS NULL)"
            " OR (event_type IN ('GAME_REMINDER_10', 'GAME_REMINDER_5') AND schedule_revision > 0"
            " AND scheduled_start_at IS NOT NULL)",
            name="ck_kbl_push_event_type",
        ),
    )
    op.create_index("ix_kbl_push_event_ready", "kbl_push_events", ["status", "available_at", "lease_expires_at"])
    op.create_table(
        "kbl_push_deliveries",
        sa.Column("event_id", sa.Uuid(), sa.ForeignKey("kbl_push_events.id"), primary_key=True),
        sa.Column("device_id", sa.Uuid(), primary_key=True),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempt_count", sa.Integer(), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_error_code", sa.String(64)),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("accepted_at", sa.DateTime(timezone=True)),
        sa.Column("claim_id", sa.Uuid()),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_kbl_push_delivery_ready", "kbl_push_deliveries", ["event_id", "status", "next_attempt_at"])


def downgrade():
    op.execute("LOCK TABLE kbl_games, kbl_push_events, kbl_push_deliveries IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM kbl_push_events) OR EXISTS (SELECT 1 FROM kbl_push_deliveries)
                OR EXISTS (SELECT 1 FROM kbl_games WHERE auto_observed_at IS NOT NULL
                           OR auto_seen_live IS NOT NULL OR auto_schedule_revision IS NOT NULL
                           OR auto_scheduled_start_at IS NOT NULL) THEN
                RAISE EXCEPTION 'KBL push observation or delivery data exists; refusing downgrade';
            END IF;
        END;
        $$
    """)
    op.drop_table("kbl_push_deliveries")
    op.drop_table("kbl_push_events")
    op.drop_column("kbl_games", "auto_schedule_revision")
    op.drop_column("kbl_games", "auto_scheduled_start_at")
    op.drop_column("kbl_games", "auto_seen_live")
    op.drop_column("kbl_games", "auto_observed_at")
    op.drop_column("kbl_games", "auto_observed_status")
