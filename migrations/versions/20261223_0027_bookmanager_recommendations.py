"""Add independent BookManager profile recommendations."""

from alembic import op
import sqlalchemy as sa


revision = "20261223_0027"
down_revision = "20261217_0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "bookmanager_book_recommendations",
        sa.Column("profile_id", sa.Integer(), primary_key=True),
        sa.Column("book_id", sa.Integer(), primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.ForeignKeyConstraint(
            ["profile_id"], ["bookmanager_profiles.id"],
            name="fk_bookmanager_book_recommendations_profile", ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["book_id"], ["bookmanager_books.id"],
            name="fk_bookmanager_book_recommendations_book", ondelete="CASCADE",
        ),
    )
    op.create_index(
        "ix_bookmanager_book_recommendations_book", "bookmanager_book_recommendations", ["book_id"],
    )


def downgrade() -> None:
    op.execute("LOCK TABLE bookmanager_book_recommendations IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM bookmanager_book_recommendations) THEN
                RAISE EXCEPTION 'Cannot downgrade BookManager while recommendations exist';
            END IF;
        END;
        $$;
    """)
    op.drop_table("bookmanager_book_recommendations")
