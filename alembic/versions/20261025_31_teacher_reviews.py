"""Isolated teacher-review catalogue and moderation requests."""

from alembic import op
import sqlalchemy as sa

revision = "20261025_31"
down_revision = "20261020_30"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "teachers",
        sa.Column("channel_id", sa.Integer(), nullable=False),
        sa.Column("full_name", sa.String(length=255), nullable=False),
        sa.Column("normalized_name", sa.String(length=255), nullable=False),
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["channel_id"], ["channels.id"], name=op.f("fk_teachers_channel_id_channels"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_teachers")),
        sa.UniqueConstraint("channel_id", "normalized_name", name="uq_teachers_channel_name"),
        sa.UniqueConstraint("id", "channel_id", name="uq_teachers_id_channel"),
    )
    op.create_table(
        "teacher_reviews",
        sa.Column("channel_id", sa.Integer(), nullable=False),
        sa.Column("teacher_id", sa.Integer(), nullable=False),
        sa.Column("author_id", sa.BigInteger(), nullable=False),
        sa.Column("published_text", sa.Text(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("hidden_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "(published_text IS NULL) = (published_at IS NULL)",
            name=op.f("ck_teacher_reviews_teacher_review_publication_pair"),
        ),
        sa.CheckConstraint("author_id > 0", name=op.f("ck_teacher_reviews_teacher_review_author_positive")),
        sa.CheckConstraint(
            "published_text IS NULL OR length(published_text) BETWEEN 1 AND 8000",
            name=op.f("ck_teacher_reviews_teacher_review_text_length"),
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_teacher_reviews_channel_id_channels"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["teacher_id", "channel_id"],
            ["teachers.id", "teachers.channel_id"],
            name=op.f("fk_teacher_reviews_teacher_id_teachers"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_teacher_reviews")),
        sa.UniqueConstraint("channel_id", "teacher_id", "author_id", name="uq_teacher_reviews_author"),
        sa.UniqueConstraint("id", "channel_id", "author_id", name="uq_teacher_reviews_id_owner"),
        sa.UniqueConstraint("id", "channel_id", name="uq_teacher_reviews_id_channel"),
    )
    op.create_index(
        "ix_teacher_reviews_owner", "teacher_reviews", ["channel_id", "author_id", "id"], unique=False
    )
    op.create_index(
        "ix_teacher_reviews_public", "teacher_reviews", ["channel_id", "teacher_id", "id"], unique=False
    )
    op.create_table(
        "teacher_review_requests",
        sa.Column("channel_id", sa.Integer(), nullable=False),
        sa.Column("author_id", sa.BigInteger(), nullable=False),
        sa.Column("author_username", sa.String(length=64), nullable=True),
        sa.Column("teacher_id", sa.Integer(), nullable=True),
        sa.Column("proposed_full_name", sa.String(length=255), nullable=True),
        sa.Column("normalized_name", sa.String(length=255), nullable=False),
        sa.Column("review_id", sa.Integer(), nullable=True),
        sa.Column("kind", sa.String(length=16), nullable=False),
        sa.Column("body_text", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("idempotency_key", sa.String(length=64), nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("moderator_id", sa.BigInteger(), nullable=True),
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "kind != 'update' OR review_id IS NOT NULL",
            name=op.f("ck_teacher_review_requests_teacher_request_update_target"),
        ),
        sa.CheckConstraint(
            "kind IN ('create', 'update')", name=op.f("ck_teacher_review_requests_teacher_request_kind")
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'withdrawn', 'superseded')",
            name=op.f("ck_teacher_review_requests_teacher_request_status"),
        ),
        sa.CheckConstraint(
            "author_id > 0", name=op.f("ck_teacher_review_requests_teacher_request_author_positive")
        ),
        sa.CheckConstraint(
            "length(body_text) BETWEEN 1 AND 8000",
            name=op.f("ck_teacher_review_requests_teacher_request_text_length"),
        ),
        sa.CheckConstraint(
            "teacher_id IS NOT NULL OR proposed_full_name IS NOT NULL",
            name=op.f("ck_teacher_review_requests_teacher_request_target"),
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_teacher_review_requests_channel_id_channels"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["review_id", "channel_id", "author_id"],
            ["teacher_reviews.id", "teacher_reviews.channel_id", "teacher_reviews.author_id"],
            name=op.f("fk_teacher_review_requests_review_id_teacher_reviews"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["teacher_id", "channel_id"],
            ["teachers.id", "teachers.channel_id"],
            name=op.f("fk_teacher_review_requests_teacher_id_teachers"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_teacher_review_requests")),
        sa.UniqueConstraint(
            "channel_id", "author_id", "idempotency_key", name="uq_teacher_requests_confirmation"
        ),
    )
    op.create_index(
        "ix_teacher_requests_owner",
        "teacher_review_requests",
        ["channel_id", "author_id", "id"],
        unique=False,
    )
    op.create_index(
        "ix_teacher_requests_queue", "teacher_review_requests", ["channel_id", "status", "id"], unique=False
    )
    op.create_index(
        "uq_teacher_requests_pending_name",
        "teacher_review_requests",
        ["channel_id", "author_id", "normalized_name"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
        sqlite_where=sa.text("status = 'pending'"),
    )
    op.create_index(
        "uq_teacher_requests_pending_review",
        "teacher_review_requests",
        ["review_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending' AND review_id IS NOT NULL"),
        sqlite_where=sa.text("status = 'pending' AND review_id IS NOT NULL"),
    )
    op.create_index(
        "uq_teacher_requests_pending_teacher",
        "teacher_review_requests",
        ["channel_id", "author_id", "teacher_id"],
        unique=True,
        postgresql_where=sa.text("status = 'pending' AND teacher_id IS NOT NULL"),
        sqlite_where=sa.text("status = 'pending' AND teacher_id IS NOT NULL"),
    )
    op.create_table(
        "teacher_review_events",
        sa.Column("channel_id", sa.Integer(), nullable=False),
        sa.Column("request_id", sa.Integer(), nullable=True),
        sa.Column("review_id", sa.Integer(), nullable=True),
        sa.Column("actor_id", sa.BigInteger(), nullable=False),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("id", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_teacher_review_events_channel_id_channels"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["request_id"],
            ["teacher_review_requests.id"],
            name=op.f("fk_teacher_review_events_request_id_teacher_review_requests"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["review_id"],
            ["teacher_reviews.id"],
            name=op.f("fk_teacher_review_events_review_id_teacher_reviews"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_teacher_review_events")),
    )
    op.create_index(
        "ix_teacher_review_events_request", "teacher_review_events", ["request_id", "id"], unique=False
    )
    op.create_table(
        "teacher_review_quotas",
        sa.Column("channel_id", sa.Integer(), nullable=False),
        sa.Column("author_id", sa.BigInteger(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("submission_count", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "author_id > 0", name=op.f("ck_teacher_review_quotas_teacher_review_quota_author_positive")
        ),
        sa.CheckConstraint(
            "submission_count BETWEEN 1 AND 20",
            name=op.f("ck_teacher_review_quotas_teacher_review_quota_range"),
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_teacher_review_quotas_channel_id_channels"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("channel_id", "author_id", "day", name=op.f("pk_teacher_review_quotas")),
    )
    op.create_table(
        "teacher_review_complaints",
        sa.Column("channel_id", sa.Integer(), nullable=False),
        sa.Column("review_id", sa.Integer(), nullable=False),
        sa.Column("reporter_id", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("moderator_id", sa.BigInteger(), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "status IN ('pending', 'closed')",
            name=op.f("ck_teacher_review_complaints_teacher_review_complaint_status"),
        ),
        sa.CheckConstraint(
            "reporter_id > 0",
            name=op.f("ck_teacher_review_complaints_teacher_review_complaint_reporter_positive"),
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_teacher_review_complaints_channel_id_channels"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["review_id", "channel_id"],
            ["teacher_reviews.id", "teacher_reviews.channel_id"],
            name=op.f("fk_teacher_review_complaints_review_id_teacher_reviews"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_teacher_review_complaints")),
        sa.UniqueConstraint("review_id", "reporter_id", name="uq_teacher_review_complaint_reporter"),
    )
    op.create_index(
        "ix_teacher_complaints_queue",
        "teacher_review_complaints",
        ["channel_id", "status", "id"],
        unique=False,
    )
    op.create_table(
        "teacher_review_dialogs",
        sa.Column("bot_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("channel_id", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(length=40), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("token", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_teacher_review_dialogs_channel_id_channels"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("bot_id", "user_id", name=op.f("pk_teacher_review_dialogs")),
    )
    op.create_table(
        "teacher_review_notifications",
        sa.Column("channel_id", sa.Integer(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("chat_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.BigInteger(), nullable=True),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("lease_token", sa.String(length=64), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_text", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "state IN ('claimed', 'sending', 'sent', 'failed', 'uncertain')",
            name=op.f("ck_teacher_review_notifications_teacher_review_notification_state"),
        ),
        sa.ForeignKeyConstraint(
            ["channel_id"],
            ["channels.id"],
            name=op.f("fk_teacher_review_notifications_channel_id_channels"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("channel_id", "day", name=op.f("pk_teacher_review_notifications")),
    )


def downgrade():
    op.drop_table("teacher_review_notifications")
    op.drop_table("teacher_review_dialogs")
    op.drop_table("teacher_review_complaints")
    op.drop_table("teacher_review_quotas")
    op.drop_table("teacher_review_events")
    op.drop_table("teacher_review_requests")
    op.drop_table("teacher_reviews")
    op.drop_table("teachers")
