"""Add built-in filters and shared external filter links for equipment."""

import sqlalchemy as sa
from alembic import op


revision = "20261203_0015"
down_revision = "20261203_0014"
branch_labels = None
depends_on = None

BUILTINS = "astro_equipment_builtin_filters"
LINKS = "astro_equipment_external_filter_links"


def _common_columns():
    return (
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("equipment_id", sa.String(36), sa.ForeignKey("astro_equipment.id"), nullable=False),
        sa.Column("create_request_id", sa.String(36), nullable=False, unique=True),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("deleted_at", sa.DateTime(timezone=True)),
    )


def upgrade() -> None:
    op.create_table(
        BUILTINS, *_common_columns(),
        sa.Column("filter_type", sa.Text(), nullable=False),
        sa.Column("product_name", sa.String(200), nullable=False),
    )
    op.create_table(
        LINKS, *_common_columns(),
        sa.Column(
            "external_filter_id", sa.String(36), sa.ForeignKey("astro_external_filters.id"), nullable=False,
        ),
    )
    op.create_index("ix_astro_equipment_builtin_filters_equipment", BUILTINS, ["equipment_id"])
    op.create_index("ix_astro_equipment_external_filter_links_equipment", LINKS, ["equipment_id"])
    op.create_index("ix_astro_equipment_external_filter_links_filter", LINKS, ["external_filter_id"])
    op.create_index(
        "uq_astro_equipment_builtin_filters_active", BUILTINS, ["equipment_id", "filter_type", "product_name"],
        unique=True, postgresql_where=sa.text("deleted_at IS NULL"),
    )
    op.create_index(
        "uq_astro_equipment_external_filter_links_active", LINKS, ["equipment_id", "external_filter_id"],
        unique=True, postgresql_where=sa.text("deleted_at IS NULL"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE astro_equipment_builtin_filters, astro_equipment_external_filter_links IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM astro_equipment_builtin_filters)
               OR EXISTS (SELECT 1 FROM astro_equipment_external_filter_links) THEN
                RAISE EXCEPTION 'Equipment filter data exists; downgrade would discard it';
            END IF;
        END;
        $$;
    """)
    op.drop_table(LINKS)
    op.drop_table(BUILTINS)
