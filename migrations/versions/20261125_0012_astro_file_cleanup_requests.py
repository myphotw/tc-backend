"""Persist AstroJournal file cleanup independently of Plate Solve jobs.

Revision ID: 20261125_0012
Revises: 20261028_0011
"""

from alembic import op
import sqlalchemy as sa


revision = "20261125_0012"
down_revision = "20261028_0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "astro_file_cleanup_requests",
        sa.Column("common_file_id", sa.Integer(), nullable=False),
        sa.Column("token", sa.String(36), nullable=False),
        sa.Column("ready", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("original_path", sa.Text()),
        sa.Column("preview_path", sa.Text()),
        sa.Column("thumb_path", sa.Text()),
        sa.Column("last_error", sa.Text()),
        sa.ForeignKeyConstraint(["common_file_id"], ["common_files.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("common_file_id"),
    )


def downgrade() -> None:
    # READY rows can hold the only remaining copy of the paths to unlink.
    op.execute("LOCK TABLE astro_file_cleanup_requests IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM astro_file_cleanup_requests) THEN
                RAISE EXCEPTION 'Drain AstroJournal file cleanup requests before downgrade';
            END IF;
        END;
        $$;
    """)
    op.drop_table("astro_file_cleanup_requests")
