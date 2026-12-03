"""Add the shared AstroJournal external-filter master."""

import sqlalchemy as sa
from alembic import op


revision = "20261203_0014"
down_revision = "20261125_0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "astro_external_filters",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("filter_type", sa.Text(), nullable=False),
        sa.Column("product_name", sa.String(200), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_astro_external_filters_active_order", "astro_external_filters", ["deleted_at", "created_at", "id"],
    )


def downgrade() -> None:
    # Never discard registered filters or retained tombstones during rollback.
    op.execute("LOCK TABLE astro_external_filters IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM astro_external_filters) THEN
                RAISE EXCEPTION 'External filter data exists; downgrade would discard it';
            END IF;
        END;
        $$;
    """)
    op.drop_index("ix_astro_external_filters_active_order", table_name="astro_external_filters")
    op.drop_table("astro_external_filters")
