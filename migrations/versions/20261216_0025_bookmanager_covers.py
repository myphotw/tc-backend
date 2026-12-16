"""Add BookManager cover metadata and durable storage cleanup."""

from alembic import op
import sqlalchemy as sa


revision = "20261216_0025"
down_revision = "20261215_0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    assets = []
    for variant in ("original", "thumbnail", "large"):
        assets.extend((
            sa.Column(f"{variant}_path", sa.String(100), nullable=False),
            sa.Column(f"{variant}_mime_type", sa.String(20), nullable=False),
            sa.Column(f"{variant}_size_bytes", sa.Integer(), nullable=False),
            sa.Column(f"{variant}_width", sa.Integer(), nullable=False),
            sa.Column(f"{variant}_height", sa.Integer(), nullable=False),
        ))
    op.create_table(
        "bookmanager_book_covers",
        sa.Column("cover_id", sa.Uuid(), primary_key=True),
        sa.Column("book_id", sa.Integer(), nullable=False),
        sa.Column("original_sha256", sa.String(64), nullable=False),
        *assets,
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["book_id"], ["bookmanager_books.id"], name="fk_bookmanager_book_covers_book", ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("book_id", name="uq_bookmanager_book_covers_book"),
    )
    op.create_table(
        "bookmanager_book_cover_cleanup",
        sa.Column("cover_id", sa.Uuid(), primary_key=True),
        sa.Column("original_mime_type", sa.String(20), nullable=False),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_bookmanager_book_cover_cleanup_available_at", "bookmanager_book_cover_cleanup", ["available_at"],
    )


def downgrade() -> None:
    # Avoid dropping the only references to original files or pending cleanup.
    op.execute("LOCK TABLE bookmanager_book_covers, bookmanager_book_cover_cleanup IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM bookmanager_book_covers)
                OR EXISTS (SELECT 1 FROM bookmanager_book_cover_cleanup) THEN
                RAISE EXCEPTION 'Cannot downgrade BookManager while covers or cover cleanup tasks exist';
            END IF;
        END;
        $$;
    """)
    op.drop_table("bookmanager_book_cover_cleanup")
    op.drop_table("bookmanager_book_covers")
