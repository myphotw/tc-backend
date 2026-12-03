"""Store historical filter selections on AstroJournal observation records."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261203_0016"
down_revision = "20261203_0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "astro_observation_records",
        sa.Column("capture_filters", JSONB(none_as_null=True), nullable=True),
    )


def downgrade() -> None:
    # Even an empty JSON array explicitly records that no filters were used.
    op.execute("LOCK TABLE astro_observation_records IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM astro_observation_records WHERE capture_filters IS NOT NULL
            ) THEN
                RAISE EXCEPTION 'Capture filter data exists; downgrade would discard it';
            END IF;
        END;
        $$;
    """)
    op.drop_column("astro_observation_records", "capture_filters")
