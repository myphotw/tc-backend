"""Add BookManager profiles, series and the book catalog."""

import sqlalchemy as sa
from alembic import op


revision = "20261214_0022"
down_revision = "20261213_0021"
branch_labels = None
depends_on = None


def upgrade() -> None:
    profiles = op.create_table(
        "bookmanager_profiles",
        sa.Column("id", sa.Integer(), sa.Identity(always=True), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("deactivated_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.bulk_insert(profiles, [{"name": "기본 프로필"}])

    op.create_table(
        "bookmanager_series",
        sa.Column("id", sa.Integer(), sa.Identity(always=True), primary_key=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )

    op.create_table(
        "bookmanager_books",
        sa.Column("id", sa.Integer(), sa.Identity(always=True), primary_key=True),
        sa.Column("title", sa.String(300), nullable=False),
        sa.Column("author", sa.String(300), nullable=False, server_default=""),
        sa.Column("publisher", sa.String(200), nullable=False, server_default=""),
        sa.Column("primary_category", sa.String(100)),
        sa.Column("published_at", sa.Date()),
        sa.Column("storage_location", sa.String(200)),
        sa.Column("shelf_number", sa.String(100)),
        sa.Column("shelf_compartment", sa.String(100)),
        sa.Column("series_id", sa.Integer()),
        sa.Column("series_part", sa.String(10)),
        sa.Column("series_volume", sa.Integer()),
        sa.Column("unowned_at", sa.DateTime(timezone=True)),
        sa.Column("registered_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["series_id"], ["bookmanager_series.id"],
            name="fk_bookmanager_books_series_id", ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "series_part IS NULL OR series_part IN ('main', 'side_story')",
            name="ck_bookmanager_books_series_part",
        ),
        sa.CheckConstraint(
            "series_volume IS NULL OR series_volume > 0",
            name="ck_bookmanager_books_series_volume",
        ),
        sa.CheckConstraint(
            "series_id IS NOT NULL OR (series_part IS NULL AND series_volume IS NULL)",
            name="ck_bookmanager_books_series_fields",
        ),
    )
    op.create_index(
        "ix_bookmanager_books_ownership_registered",
        "bookmanager_books", ["unowned_at", "registered_at", "id"],
    )
    op.create_index(
        "ix_bookmanager_books_series_order",
        "bookmanager_books", ["series_id", "series_part", "series_volume", "id"],
    )


def downgrade() -> None:
    op.drop_table("bookmanager_books")
    op.drop_table("bookmanager_series")
    op.drop_table("bookmanager_profiles")
