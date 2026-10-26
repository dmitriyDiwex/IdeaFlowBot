"""Track reminder counters and empty daily checks without changing earlier migrations."""

from alembic import op
import sqlalchemy as sa

revision = "20261025_32"
down_revision = "20261025_31"
branch_labels = None
depends_on = None

CONSTRAINT = "ck_teacher_review_notifications_teacher_review_notification_state"


def upgrade():
    with op.batch_alter_table("teacher_review_notifications") as batch:
        batch.add_column(sa.Column("last_pending_count", sa.Integer(), nullable=True))
        batch.drop_constraint(op.f(CONSTRAINT), type_="check")
        batch.create_check_constraint(
            op.f(CONSTRAINT), "state IN ('claimed', 'sending', 'sent', 'failed', 'uncertain', 'skipped')"
        )


def downgrade():
    # Preserve delivery records while mapping the new terminal state to a known one.
    op.execute(
        "UPDATE teacher_review_notifications SET state = 'failed', "
        "error_text = 'empty_daily_check' WHERE state = 'skipped'"
    )
    with op.batch_alter_table("teacher_review_notifications") as batch:
        batch.drop_constraint(op.f(CONSTRAINT), type_="check")
        batch.create_check_constraint(
            op.f(CONSTRAINT), "state IN ('claimed', 'sending', 'sent', 'failed', 'uncertain')"
        )
        batch.drop_column("last_pending_count")
