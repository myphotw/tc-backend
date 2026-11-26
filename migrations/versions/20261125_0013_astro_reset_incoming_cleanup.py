"""Persist AstroJournal Reset incoming cleanup beyond UploadJob deletion."""

import sqlalchemy as sa
from alembic import op


revision = "20261125_0013"
down_revision = "20261125_0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "astro_incoming_cleanup_requests",
        sa.Column("upload_job_id", sa.String(36), primary_key=True),
        sa.Column("incoming_path", sa.Text(), nullable=False),
        sa.Column("last_error", sa.Text()),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE astro_incoming_cleanup_requests IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM astro_incoming_cleanup_requests) THEN
                RAISE EXCEPTION 'Drain AstroJournal incoming cleanup requests before downgrade';
            END IF;
        END;
        $$;
    """)
    op.drop_table("astro_incoming_cleanup_requests")
