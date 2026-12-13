"""Allow 60-, 30-, and 15-minute KBL reminder events."""

from alembic import op


revision = "20261213_0021"
down_revision = "20261206_0020"
branch_labels = None
depends_on = None

TABLE = "kbl_push_events"
CONSTRAINT = "ck_kbl_push_event_type"
OLD_REMINDERS = "'GAME_REMINDER_10', 'GAME_REMINDER_5'"
NEW_REMINDERS = "'GAME_REMINDER_60', 'GAME_REMINDER_30', 'GAME_REMINDER_15'"


def _replace_event_check(reminders: str) -> None:
    op.drop_constraint(CONSTRAINT, TABLE, type_="check")
    op.create_check_constraint(
        CONSTRAINT, TABLE,
        "(event_type IN ('GAME_STARTED', 'GAME_ENDED') AND schedule_revision = 0 AND scheduled_start_at IS NULL)"
        f" OR (event_type IN ({reminders}) AND schedule_revision > 0 AND scheduled_start_at IS NOT NULL)",
    )


def upgrade() -> None:
    _replace_event_check(f"{OLD_REMINDERS}, {NEW_REMINDERS}")


def downgrade() -> None:
    # Block inserts between the data check and restoring the old constraint.
    op.execute("LOCK TABLE kbl_push_events IN ACCESS EXCLUSIVE MODE")
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM kbl_push_events WHERE event_type IN ({NEW_REMINDERS})) THEN
                RAISE EXCEPTION 'Expanded KBL reminder data exists; refusing downgrade';
            END IF;
        END;
        $$;
    """)
    _replace_event_check(OLD_REMINDERS)
