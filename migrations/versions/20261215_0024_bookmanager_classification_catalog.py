"""Add BookManager public classification catalogs and preserve legacy strings."""

from alembic import context, op
import sqlalchemy as sa


revision = "20261215_0024"
down_revision = "20261215_0023"
branch_labels = None
depends_on = None


# KDC 6th edition, published classification table hosted by the MCST:
# https://www.mcst.go.kr/slibrary/contents/2023/06/05/9ff388c8-77db-4f56-93f7-7ac1ebddf9ad.pdf#page=1
# Class summaries and only the three verified divisions used by the app sample.
_KDC_GROUPS = (
    ("000", "총류"), ("100", "철학"), ("200", "종교"), ("300", "사회과학"),
    ("400", "자연과학"), ("500", "기술과학"), ("600", "예술"), ("700", "언어"),
    ("800", "문학"), ("900", "역사"),
)
_KDC_DETAILS = (("810", "한국문학", "800"), ("820", "중국문학", "800"), ("910", "아시아", "900"))


def _create_names(table_name: str) -> sa.Table:
    return op.create_table(
        table_name,
        sa.Column("id", sa.Integer(), sa.Identity(always=True), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("name_key", sa.String(300), nullable=False, unique=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
    )


def _add_fk(table: str, column: str, column_type, target: str, target_column: str) -> None:
    op.add_column(table, sa.Column(column, column_type, nullable=True))
    op.create_foreign_key(
        f"fk_{table}_{column}", table, target, [column], [target_column], ondelete="RESTRICT",
    )
    op.create_index(f"ix_{table}_{column}", table, [column])


def _backfill(categories: sa.Table, tags: sa.Table) -> None:
    bind = op.get_bind()
    books = sa.table(
        "bookmanager_books", sa.column("id"), sa.column("primary_category"), sa.column("primary_category_id"),
    )
    book_tags = sa.table(
        "bookmanager_book_tags", sa.column("book_id"), sa.column("tag_key"),
        sa.column("name"), sa.column("tag_id"),
    )

    def resolve(target: sa.Table, ids: dict[str, int], name: str, key: str) -> int:
        if key not in ids:
            ids[key] = bind.execute(
                target.insert().values(name=name, name_key=key).returning(target.c.id)
            ).scalar_one()
        return ids[key]

    category_ids: dict[str, int] = {}
    for book_id, original in bind.execute(
        sa.select(books.c.id, books.c.primary_category).where(books.c.primary_category.is_not(None))
        .order_by(books.c.id)
    ):
        name = original.strip()
        if name:
            entry_id = resolve(categories, category_ids, name, name.casefold())
            bind.execute(books.update().where(books.c.id == book_id).values(primary_category_id=entry_id))

    tag_ids: dict[str, int] = {}
    for book_id, existing_key, original in bind.execute(
        sa.select(book_tags.c.book_id, book_tags.c.tag_key, book_tags.c.name)
        .order_by(book_tags.c.book_id, book_tags.c.tag_key)
    ):
        name = original.strip()
        if not name:
            continue
        key = name.casefold()
        if existing_key != key:
            raise RuntimeError("A legacy BookManager tag key does not match its name; review data before retrying")
        entry_id = resolve(tags, tag_ids, name, key)
        bind.execute(
            book_tags.update().where(book_tags.c.book_id == book_id, book_tags.c.tag_key == existing_key)
            .values(tag_id=entry_id)
        )


def upgrade() -> None:
    if context.is_offline_mode():
        raise RuntimeError("The BookManager catalog backfill requires an online migration")
    categories = _create_names("bookmanager_primary_categories")
    tags = _create_names("bookmanager_tags")
    _create_names("bookmanager_original_countries")
    kdc = op.create_table(
        "bookmanager_kdc_classifications",
        sa.Column("code", sa.String(3), primary_key=True),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("parent_code", sa.String(3), sa.ForeignKey("bookmanager_kdc_classifications.code", ondelete="RESTRICT")),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.bulk_insert(kdc, [dict(code=code, name=name, parent_code=None) for code, name in _KDC_GROUPS])
    op.bulk_insert(kdc, [dict(code=code, name=name, parent_code=parent) for code, name, parent in _KDC_DETAILS])
    _add_fk("bookmanager_books", "primary_category_id", sa.Integer(), categories.name, "id")
    _add_fk("bookmanager_books", "original_country_id", sa.Integer(), "bookmanager_original_countries", "id")
    _add_fk("bookmanager_books", "kdc_code", sa.String(3), kdc.name, "code")
    _add_fk("bookmanager_book_tags", "tag_id", sa.Integer(), tags.name, "id")
    op.create_unique_constraint("uq_bookmanager_book_tags_book_tag", "bookmanager_book_tags", ["book_id", "tag_id"])
    _backfill(categories, tags)


def downgrade() -> None:
    raise RuntimeError("Downgrade would discard shared BookManager classifications; use roll-forward or a reviewed restore")
