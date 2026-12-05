"""Store KBL recent results as JSONB without parsing legacy text as JSON."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB


revision = "20261205_0018"
down_revision = "20261205_0017"
branch_labels = None
depends_on = None


def upgrade():
    op.alter_column(
        "kbl_standings", "last_record",
        existing_type=sa.Text(), type_=JSONB(none_as_null=True), existing_nullable=True,
        postgresql_using="CASE WHEN last_record IS NULL THEN NULL ELSE to_jsonb(last_record) END",
    )


def downgrade():
    op.alter_column(
        "kbl_standings", "last_record",
        existing_type=JSONB(none_as_null=True), type_=sa.Text(), existing_nullable=True,
        postgresql_using=(
            "CASE WHEN last_record IS NULL THEN NULL "
            "WHEN jsonb_typeof(last_record) = 'string' THEN last_record #>> '{}' "
            "ELSE CAST(last_record AS text) END"
        ),
    )
