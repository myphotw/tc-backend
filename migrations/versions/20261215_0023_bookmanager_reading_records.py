"""Add BookManager ISBN, book tags, and profile reading records."""

import sqlalchemy as sa
from alembic import op


revision = "20261215_0023"
down_revision = "20261214_0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("bookmanager_books", sa.Column("isbn", sa.String(13), nullable=True))
    op.create_unique_constraint("uq_bookmanager_books_isbn", "bookmanager_books", ["isbn"])

    op.create_table(
        "bookmanager_book_tags",
        sa.Column("book_id", sa.Integer(), primary_key=True),
        sa.Column("tag_key", sa.String(300), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.ForeignKeyConstraint(
            ["book_id"], ["bookmanager_books.id"],
            name="fk_bookmanager_book_tags_book", ondelete="CASCADE",
        ),
    )
    op.create_table(
        "bookmanager_reading_records",
        sa.Column("profile_id", sa.Integer(), primary_key=True),
        sa.Column("book_id", sa.Integer(), primary_key=True),
        sa.Column("is_read", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("read_on", sa.Date()),
        sa.Column("rating", sa.Integer()),
        sa.Column("review", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["profile_id"], ["bookmanager_profiles.id"],
            name="fk_bookmanager_reading_records_profile", ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["book_id"], ["bookmanager_books.id"],
            name="fk_bookmanager_reading_records_book", ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "rating IS NULL OR rating BETWEEN 1 AND 5",
            name="ck_bookmanager_reading_records_rating",
        ),
        sa.CheckConstraint(
            "NOT is_read OR read_on IS NOT NULL",
            name="ck_bookmanager_reading_records_read_on",
        ),
    )
    op.create_index(
        "ix_bookmanager_reading_records_book", "bookmanager_reading_records", ["book_id"],
    )
    op.create_index(
        "ix_bookmanager_reading_records_profile_read_on",
        "bookmanager_reading_records", ["profile_id", "read_on"],
    )


def downgrade() -> None:
    # A rollback is intentionally limited to an unused expansion.
    op.execute(
        "LOCK TABLE bookmanager_books, bookmanager_book_tags, "
        "bookmanager_reading_records IN ACCESS EXCLUSIVE MODE"
    )
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM bookmanager_books WHERE isbn IS NOT NULL)
                OR EXISTS (SELECT 1 FROM bookmanager_book_tags)
                OR EXISTS (SELECT 1 FROM bookmanager_reading_records) THEN
                RAISE EXCEPTION 'Cannot downgrade BookManager after using ISBN, tags, or reading records';
            END IF;
        END;
        $$;
    """)
    op.drop_table("bookmanager_reading_records")
    op.drop_table("bookmanager_book_tags")
    op.drop_constraint("uq_bookmanager_books_isbn", "bookmanager_books", type_="unique")
    op.drop_column("bookmanager_books", "isbn")
