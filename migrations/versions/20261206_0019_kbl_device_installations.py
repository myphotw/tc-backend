"""Add Today's KBL device registrations and notification preferences."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261206_0019"
down_revision = "20261205_0018"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "kbl_device_installations",
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("installation_id", sa.String(22), nullable=False),
        sa.Column("favorite_team_codes", JSONB(none_as_null=True), nullable=False),
        sa.Column("notifications_enabled", sa.Boolean(), nullable=False),
        sa.Column("app_version", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("device_id"),
        sa.UniqueConstraint("installation_id", name="uq_kbl_device_installations_installation_id"),
    )


def downgrade():
    op.execute("LOCK TABLE kbl_device_installations IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM kbl_device_installations) THEN
                RAISE EXCEPTION 'KBL device installation data exists; refusing downgrade';
            END IF;
        END;
        $$
    """)
    op.drop_table("kbl_device_installations")
