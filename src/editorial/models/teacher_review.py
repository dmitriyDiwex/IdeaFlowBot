"""Teacher reviews are independent of editorial post reviews and publishing."""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from src.editorial.db.base import BaseIdMixin, EditorialBase, TimestampMixin


class Teacher(EditorialBase, BaseIdMixin, TimestampMixin):
    __tablename__ = "teachers"
    __table_args__ = (
        UniqueConstraint("channel_id", "normalized_name", name="uq_teachers_channel_name"),
        UniqueConstraint("id", "channel_id", name="uq_teachers_id_channel"),
    )

    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    full_name: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_name: Mapped[str] = mapped_column(String(255), nullable=False)


class TeacherReview(EditorialBase, BaseIdMixin, TimestampMixin):
    __tablename__ = "teacher_reviews"
    __table_args__ = (
        ForeignKeyConstraint(
            ["teacher_id", "channel_id"],
            ["teachers.id", "teachers.channel_id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("channel_id", "teacher_id", "author_id", name="uq_teacher_reviews_author"),
        UniqueConstraint("id", "channel_id", "author_id", name="uq_teacher_reviews_id_owner"),
        UniqueConstraint("id", "channel_id", name="uq_teacher_reviews_id_channel"),
        CheckConstraint("author_id > 0", name="teacher_review_author_positive"),
        CheckConstraint(
            "published_text IS NULL OR length(published_text) BETWEEN 1 AND 8000",
            name="teacher_review_text_length",
        ),
        CheckConstraint(
            "(published_text IS NULL) = (published_at IS NULL)", name="teacher_review_publication_pair"
        ),
        Index("ix_teacher_reviews_public", "channel_id", "teacher_id", "id"),
        Index("ix_teacher_reviews_owner", "channel_id", "author_id", "id"),
    )

    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    teacher_id: Mapped[int] = mapped_column(Integer, nullable=False)
    author_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    published_text: Mapped[str | None] = mapped_column(Text)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TeacherReviewRequest(EditorialBase, BaseIdMixin, TimestampMixin):
    __tablename__ = "teacher_review_requests"
    __table_args__ = (
        ForeignKeyConstraint(
            ["teacher_id", "channel_id"], ["teachers.id", "teachers.channel_id"], ondelete="CASCADE"
        ),
        ForeignKeyConstraint(
            ["review_id", "channel_id", "author_id"],
            ["teacher_reviews.id", "teacher_reviews.channel_id", "teacher_reviews.author_id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "channel_id", "author_id", "idempotency_key", name="uq_teacher_requests_confirmation"
        ),
        CheckConstraint("author_id > 0", name="teacher_request_author_positive"),
        CheckConstraint("length(body_text) BETWEEN 1 AND 8000", name="teacher_request_text_length"),
        CheckConstraint(
            "teacher_id IS NOT NULL OR proposed_full_name IS NOT NULL", name="teacher_request_target"
        ),
        CheckConstraint("kind IN ('create', 'update')", name="teacher_request_kind"),
        CheckConstraint("kind != 'update' OR review_id IS NOT NULL", name="teacher_request_update_target"),
        CheckConstraint(
            "status IN ('pending', 'approved', 'rejected', 'withdrawn', 'superseded')",
            name="teacher_request_status",
        ),
        Index("ix_teacher_requests_queue", "channel_id", "status", "id"),
        Index("ix_teacher_requests_owner", "channel_id", "author_id", "id"),
        Index(
            "uq_teacher_requests_pending_name",
            "channel_id",
            "author_id",
            "normalized_name",
            unique=True,
            postgresql_where=text("status = 'pending'"),
            sqlite_where=text("status = 'pending'"),
        ),
        Index(
            "uq_teacher_requests_pending_teacher",
            "channel_id",
            "author_id",
            "teacher_id",
            unique=True,
            postgresql_where=text("status = 'pending' AND teacher_id IS NOT NULL"),
            sqlite_where=text("status = 'pending' AND teacher_id IS NOT NULL"),
        ),
        Index(
            "uq_teacher_requests_pending_review",
            "review_id",
            unique=True,
            postgresql_where=text("status = 'pending' AND review_id IS NOT NULL"),
            sqlite_where=text("status = 'pending' AND review_id IS NOT NULL"),
        ),
    )

    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    author_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    author_username: Mapped[str | None] = mapped_column(String(64))
    teacher_id: Mapped[int | None] = mapped_column(Integer)
    proposed_full_name: Mapped[str | None] = mapped_column(String(255))
    normalized_name: Mapped[str] = mapped_column(String(255), nullable=False)
    review_id: Mapped[int | None] = mapped_column(Integer)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    moderator_id: Mapped[int | None] = mapped_column(BigInteger)


class TeacherReviewEvent(EditorialBase, BaseIdMixin):
    __tablename__ = "teacher_review_events"
    __table_args__ = (Index("ix_teacher_review_events_request", "request_id", "id"),)

    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    request_id: Mapped[int | None] = mapped_column(
        ForeignKey("teacher_review_requests.id", ondelete="CASCADE")
    )
    review_id: Mapped[int | None] = mapped_column(ForeignKey("teacher_reviews.id", ondelete="CASCADE"))
    actor_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TeacherReviewQuota(EditorialBase):
    __tablename__ = "teacher_review_quotas"
    __table_args__ = (
        CheckConstraint("submission_count BETWEEN 1 AND 20", name="teacher_review_quota_range"),
        CheckConstraint("author_id > 0", name="teacher_review_quota_author_positive"),
    )

    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), primary_key=True)
    author_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    submission_count: Mapped[int] = mapped_column(Integer, nullable=False)


class TeacherReviewComplaint(EditorialBase, BaseIdMixin, TimestampMixin):
    __tablename__ = "teacher_review_complaints"
    __table_args__ = (
        ForeignKeyConstraint(
            ["review_id", "channel_id"],
            ["teacher_reviews.id", "teacher_reviews.channel_id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("review_id", "reporter_id", name="uq_teacher_review_complaint_reporter"),
        CheckConstraint("reporter_id > 0", name="teacher_review_complaint_reporter_positive"),
        CheckConstraint("status IN ('pending', 'closed')", name="teacher_review_complaint_status"),
        Index("ix_teacher_complaints_queue", "channel_id", "status", "id"),
    )

    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    review_id: Mapped[int] = mapped_column(Integer, nullable=False)
    reporter_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    moderator_id: Mapped[int | None] = mapped_column(BigInteger)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TeacherReviewDialog(EditorialBase, TimestampMixin):
    __tablename__ = "teacher_review_dialogs"

    bot_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), nullable=False)
    state: Mapped[str] = mapped_column(String(40), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    token: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class TeacherReviewNotification(EditorialBase, TimestampMixin):
    __tablename__ = "teacher_review_notifications"
    __table_args__ = (
        CheckConstraint(
            "state IN ('claimed', 'sending', 'sent', 'failed', 'uncertain', 'skipped')",
            name="teacher_review_notification_state",
        ),
    )

    channel_id: Mapped[int] = mapped_column(ForeignKey("channels.id", ondelete="CASCADE"), primary_key=True)
    day: Mapped[date] = mapped_column(Date, primary_key=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    last_pending_count: Mapped[int | None] = mapped_column(Integer)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    lease_token: Mapped[str | None] = mapped_column(String(64))
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_text: Mapped[str | None] = mapped_column(Text)
