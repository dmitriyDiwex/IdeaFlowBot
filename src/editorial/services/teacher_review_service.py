"""Transactional teacher-review rules; Telegram adapters perform moderator authorization.

Each method owns its session/transaction. Public DTOs deliberately omit author data.
Writes are serialized per channel, not across the network. DB constraints remain the
last line of defence. No messages or posts are sent by this service.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from zoneinfo import ZoneInfo

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.editorial.models.channel import Channel
from src.editorial.models.teacher_review import (
    Teacher,
    TeacherReview,
    TeacherReviewComplaint,
    TeacherReviewEvent,
    TeacherReviewQuota,
    TeacherReviewRequest,
)
from src.editorial.services.teacher_names import (
    normalize_teacher_name,
    teacher_name_distance,
    validate_teacher_name,
)

MAX_REVIEW_LENGTH = 8000
DAILY_SUBMISSION_LIMIT = 20
MOSCOW = ZoneInfo("Europe/Moscow")


class TeacherReviewError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class TeacherInfo:
    id: int
    full_name: str


@dataclass(frozen=True, slots=True)
class PublicTeacherReview:
    id: int
    teacher_id: int
    full_name: str
    body_text: str
    published_at: datetime


@dataclass(frozen=True, slots=True)
class TeacherReviewRequestInfo:
    id: int
    channel_id: int
    author_id: int
    author_username: str | None
    full_name: str
    teacher_id: int | None
    review_id: int | None
    kind: str
    body_text: str
    status: str
    created_at: datetime
    is_new_teacher: bool
    published_text: str | None
    is_deleted: bool
    is_hidden: bool


@dataclass(frozen=True, slots=True)
class TeacherReviewModerationCard:
    request: TeacherReviewRequestInfo
    similar_teachers: tuple[TeacherInfo, ...]


@dataclass(frozen=True, slots=True)
class TeacherReviewBanOperation:
    request_id: int
    author_id: int
    tg_channel_id: int
    moderator_id: int
    completed: bool


@dataclass(frozen=True, slots=True)
class TeacherReviewComplaintCard:
    id: int
    review_id: int
    status: str
    full_name: str
    body_text: str
    author_id: int
    author_username: str | None
    reporter_id: int
    is_hidden: bool
    is_deleted: bool


def _utc(value: datetime) -> datetime:
    # SQLite drops timezone info; persisted datetimes in this module are UTC.
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class TeacherReviewService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        ban_check: Callable[[int, int], Awaitable[bool]] | None = None,
        clock: Callable[[], datetime] | None = None,
    ):
        self.sessions = sessions
        self.ban_check = ban_check
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _now(self) -> datetime:
        value = self.clock()
        if value.tzinfo is None:
            raise ValueError("Teacher-review clock must return a timezone-aware datetime.")
        return value.astimezone(timezone.utc)

    async def _channel_lock(self, session: AsyncSession, channel_id: int) -> Channel:
        if session.get_bind().dialect.name == "sqlite":
            # SQLite has no FOR UPDATE; acquire its write lock before reading.
            await session.execute(
                update(Channel).where(Channel.id == channel_id).values(updated_at=Channel.updated_at)
            )
        channel = await session.scalar(select(Channel).where(Channel.id == channel_id).with_for_update())
        if channel is None:
            raise TeacherReviewError("not_found", "Подслушка не найдена.")
        return channel

    async def _is_banned(self, user_id: int, channel: Channel) -> bool:
        if self.ban_check is not None:
            return await self.ban_check(user_id, channel.tg_channel_id)
        from src.core_database.database import CrudBannedUser

        return await CrudBannedUser.is_user_banned(user_id, channel.tg_channel_id)

    @staticmethod
    def _open_ban_intents(channel_id: int, author_id: int | None = None):
        completed = select(TeacherReviewEvent.request_id).where(
            TeacherReviewEvent.channel_id == channel_id,
            TeacherReviewEvent.action == "banned",
            TeacherReviewEvent.request_id.is_not(None),
        )
        statement = (
            select(TeacherReviewEvent)
            .join(
                TeacherReviewRequest,
                TeacherReviewRequest.id == TeacherReviewEvent.request_id,
            )
            .where(
                TeacherReviewEvent.channel_id == channel_id,
                TeacherReviewEvent.action == "ban_requested",
                TeacherReviewEvent.request_id.not_in(completed),
            )
        )
        if author_id is not None:
            statement = statement.where(TeacherReviewRequest.author_id == author_id)
        return statement.order_by(TeacherReviewEvent.id)

    async def _require_unbanned(self, user_id: int, channel: Channel, session: AsyncSession) -> None:
        intent = await session.scalar(self._open_ban_intents(channel.id, user_id).limit(1))
        if intent is not None or await self._is_banned(user_id, channel):
            raise TeacherReviewError("banned", "Отправка сообщений в эту предложку для вас заблокирована.")

    @staticmethod
    async def _teacher(
        session: AsyncSession,
        channel_id: int,
        *,
        teacher_id: int | None = None,
        normalized_name: str | None = None,
    ) -> Teacher | None:
        statement = select(Teacher).where(Teacher.channel_id == channel_id)
        statement = (
            statement.where(Teacher.id == teacher_id)
            if teacher_id is not None
            else statement.where(Teacher.normalized_name == normalized_name)
        )
        return await session.scalar(statement)

    async def _info(self, session: AsyncSession, row: TeacherReviewRequest) -> TeacherReviewRequestInfo:
        teacher = await self._teacher(
            session, row.channel_id, teacher_id=row.teacher_id, normalized_name=row.normalized_name
        )
        review = await session.get(TeacherReview, row.review_id) if row.review_id is not None else None
        return TeacherReviewRequestInfo(
            id=row.id,
            channel_id=row.channel_id,
            author_id=row.author_id,
            author_username=row.author_username,
            full_name=teacher.full_name if teacher else row.proposed_full_name,
            teacher_id=teacher.id if teacher else None,
            review_id=row.review_id,
            kind=row.kind,
            body_text=row.body_text,
            status=row.status,
            created_at=_utc(row.created_at),
            is_new_teacher=teacher is None,
            published_text=review.published_text if review and not review.deleted_at else None,
            is_deleted=bool(review and review.deleted_at),
            is_hidden=bool(review and review.hidden_at),
        )

    @staticmethod
    def _event(
        session: AsyncSession, row: TeacherReviewRequest, actor_id: int, action: str, now: datetime
    ) -> None:
        session.add(
            TeacherReviewEvent(
                channel_id=row.channel_id,
                request_id=row.id,
                review_id=row.review_id,
                actor_id=actor_id,
                action=action,
                created_at=now,
            )
        )

    async def _quota(self, session: AsyncSession, channel_id: int, author_id: int, now: datetime) -> None:
        insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        statement = insert(TeacherReviewQuota).values(
            channel_id=channel_id,
            author_id=author_id,
            day=now.astimezone(MOSCOW).date(),
            submission_count=1,
        )
        count = await session.scalar(
            statement.on_conflict_do_update(
                index_elements=[
                    TeacherReviewQuota.channel_id,
                    TeacherReviewQuota.author_id,
                    TeacherReviewQuota.day,
                ],
                set_={"submission_count": TeacherReviewQuota.submission_count + 1},
                where=TeacherReviewQuota.submission_count < DAILY_SUBMISSION_LIMIT,
            ).returning(TeacherReviewQuota.submission_count)
        )
        if count is None:
            raise TeacherReviewError(
                "daily_limit", "Можно отправить не более 20 отзывов и изменений в день в эту предложку."
            )

    async def submit(
        self,
        *,
        channel_id: int,
        author_id: int,
        body_text: str,
        idempotency_key: str,
        teacher_id: int | None = None,
        full_name: str | None = None,
        review_id: int | None = None,
        author_username: str | None = None,
    ) -> TeacherReviewRequestInfo:
        body_text = body_text.strip()
        if author_id <= 0:
            raise ValueError("Author ID must be positive.")
        if not 1 <= len(body_text) <= MAX_REVIEW_LENGTH:
            raise TeacherReviewError("invalid_text", "Напишите отзыв длиной от 1 до 8000 символов.")
        if not 1 <= len(idempotency_key) <= 64:
            raise ValueError("Confirmation key must contain 1–64 characters.")
        if (teacher_id is None) == (full_name is None) or (review_id is not None and teacher_id is None):
            raise ValueError("Specify either a teacher ID or a new full name; updates require a teacher ID.")
        if full_name is not None:
            full_name, normalized_name = validate_teacher_name(full_name)
        else:
            normalized_name = None
        fingerprint = sha256(
            json.dumps([teacher_id, normalized_name, review_id, body_text], ensure_ascii=False).encode()
        ).hexdigest()
        async with self.sessions() as session, session.begin():
            channel = await self._channel_lock(session, channel_id)
            previous = await session.scalar(
                select(TeacherReviewRequest).where(
                    TeacherReviewRequest.channel_id == channel_id,
                    TeacherReviewRequest.author_id == author_id,
                    TeacherReviewRequest.idempotency_key == idempotency_key,
                )
            )
            if previous is not None:
                if previous.payload_hash != fingerprint:
                    raise TeacherReviewError(
                        "confirmation_conflict", "Это подтверждение уже использовано для другого текста."
                    )
                return await self._info(session, previous)
            await self._require_unbanned(author_id, channel, session)
            teacher = await self._teacher(
                session, channel_id, teacher_id=teacher_id, normalized_name=normalized_name
            )
            if teacher_id is not None and teacher is None:
                raise TeacherReviewError("not_found", "Преподаватель не найден.")
            if full_name is not None and teacher is not None:
                raise TeacherReviewError(
                    "teacher_exists", "Преподаватель уже есть в каталоге, попробуйте найти ещё раз."
                )
            if teacher is not None:
                normalized_name = teacher.normalized_name
            pending = await session.scalar(
                select(TeacherReviewRequest.id).where(
                    TeacherReviewRequest.channel_id == channel_id,
                    TeacherReviewRequest.author_id == author_id,
                    TeacherReviewRequest.normalized_name == normalized_name,
                    TeacherReviewRequest.status == "pending",
                )
            )
            if pending is not None:
                raise TeacherReviewError(
                    "pending_exists", "Ваш отзыв или изменение на этого преподавателя уже ожидает проверки."
                )
            existing = None
            if teacher is not None:
                existing = await session.scalar(
                    select(TeacherReview).where(
                        TeacherReview.channel_id == channel_id,
                        TeacherReview.teacher_id == teacher.id,
                        TeacherReview.author_id == author_id,
                    )
                )
            if review_id is not None:
                if (
                    existing is None
                    or existing.id != review_id
                    or existing.deleted_at
                    or not existing.published_text
                ):
                    raise TeacherReviewError("not_found", "Ваш опубликованный отзыв не найден.")
            elif existing is not None and existing.published_text and not existing.deleted_at:
                raise TeacherReviewError(
                    "review_exists", "Вы уже оставили отзыв. Предложите изменение в разделе «Мои отзывы»."
                )
            now = self._now()
            await self._quota(session, channel_id, author_id, now)
            username = (author_username or "").strip().lstrip("@") or None
            if username is not None and len(username) > 64:
                raise ValueError("Username is too long.")
            row = TeacherReviewRequest(
                channel_id=channel_id,
                author_id=author_id,
                author_username=username,
                teacher_id=teacher_id,
                proposed_full_name=full_name,
                normalized_name=normalized_name,
                review_id=review_id,
                kind="update" if review_id is not None else "create",
                body_text=body_text,
                status="pending",
                idempotency_key=idempotency_key,
                payload_hash=fingerprint,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
            await session.flush()
            self._event(session, row, author_id, "submitted", now)
            return await self._info(session, row)

    @staticmethod
    async def _request(session: AsyncSession, channel_id: int, request_id: int) -> TeacherReviewRequest:
        row = await session.scalar(
            select(TeacherReviewRequest).where(
                TeacherReviewRequest.id == request_id,
                TeacherReviewRequest.channel_id == channel_id,
            )
        )
        if row is None:
            raise TeacherReviewError("not_found", "Заявка не найдена.")
        return row

    def _finish(
        self,
        session: AsyncSession,
        row: TeacherReviewRequest,
        status: str,
        actor_id: int,
        now: datetime,
        *,
        moderator: bool = True,
    ) -> None:
        row.status, row.decided_at, row.updated_at = status, now, now
        if moderator:
            row.moderator_id = actor_id
        self._event(session, row, actor_id, status, now)

    async def approve(
        self, *, channel_id: int, request_id: int, moderator_id: int
    ) -> TeacherReviewRequestInfo:
        async with self.sessions() as session, session.begin():
            channel = await self._channel_lock(session, channel_id)
            row = await self._request(session, channel_id, request_id)
            if row.status != "pending":
                return await self._info(session, row)
            await self._require_unbanned(row.author_id, channel, session)
            now = self._now()
            teacher = await self._teacher(session, channel_id, normalized_name=row.normalized_name)
            if teacher is None:
                teacher = Teacher(
                    channel_id=channel_id,
                    full_name=row.proposed_full_name,
                    normalized_name=row.normalized_name,
                    created_at=now,
                    updated_at=now,
                )
                session.add(teacher)
                await session.flush()
            review = await session.scalar(
                select(TeacherReview).where(
                    TeacherReview.channel_id == channel_id,
                    TeacherReview.teacher_id == teacher.id,
                    TeacherReview.author_id == row.author_id,
                )
            )
            if row.kind == "update" and (review is None or review.id != row.review_id or review.deleted_at):
                self._finish(session, row, "superseded", moderator_id, now)
                await session.flush()
                return await self._info(session, row)
            if (
                row.kind == "create"
                and review is not None
                and review.published_text
                and not review.deleted_at
            ):
                self._finish(session, row, "superseded", moderator_id, now)
                await session.flush()
                return await self._info(session, row)
            if review is None:
                review = TeacherReview(
                    channel_id=channel_id,
                    teacher_id=teacher.id,
                    author_id=row.author_id,
                    created_at=now,
                    updated_at=now,
                )
                session.add(review)
                await session.flush()
            if review.published_at is None:
                review.published_at = now
            review.published_text = row.body_text
            review.deleted_at = None
            # A moderator-hidden review stays hidden; editing cannot bypass hiding.
            review.updated_at = now
            row.teacher_id, row.review_id = teacher.id, review.id
            self._finish(session, row, "approved", moderator_id, now)
            await session.flush()
            return await self._info(session, row)

    async def reject(
        self, *, channel_id: int, request_id: int, moderator_id: int
    ) -> TeacherReviewRequestInfo:
        async with self.sessions() as session, session.begin():
            await self._channel_lock(session, channel_id)
            row = await self._request(session, channel_id, request_id)
            if row.status == "pending":
                self._finish(session, row, "rejected", moderator_id, self._now())
                await session.flush()
            return await self._info(session, row)

    async def withdraw(self, *, channel_id: int, request_id: int, author_id: int) -> TeacherReviewRequestInfo:
        async with self.sessions() as session, session.begin():
            await self._channel_lock(session, channel_id)
            row = await self._request(session, channel_id, request_id)
            if row.author_id != author_id:
                raise TeacherReviewError("not_found", "Заявка не найдена.")
            if row.status == "pending":
                self._finish(session, row, "withdrawn", author_id, self._now(), moderator=False)
                await session.flush()
            return await self._info(session, row)

    async def delete_own_review(self, *, channel_id: int, review_id: int, author_id: int) -> None:
        async with self.sessions() as session, session.begin():
            await self._channel_lock(session, channel_id)
            row = await session.scalar(
                select(TeacherReview).where(
                    TeacherReview.id == review_id,
                    TeacherReview.channel_id == channel_id,
                    TeacherReview.author_id == author_id,
                )
            )
            if row is None:
                raise TeacherReviewError("not_found", "Отзыв не найден.")
            if row.deleted_at:
                return
            now = self._now()
            row.deleted_at, row.updated_at = now, now
            pending = await session.scalars(
                select(TeacherReviewRequest).where(
                    TeacherReviewRequest.channel_id == channel_id,
                    TeacherReviewRequest.author_id == author_id,
                    TeacherReviewRequest.normalized_name
                    == (await session.get(Teacher, row.teacher_id)).normalized_name,
                    TeacherReviewRequest.status == "pending",
                )
            )
            for request in pending:
                self._finish(session, request, "withdrawn", author_id, now, moderator=False)
            session.add(
                TeacherReviewEvent(
                    channel_id=channel_id,
                    review_id=review_id,
                    actor_id=author_id,
                    action="deleted",
                    created_at=now,
                )
            )

    async def search_teachers(self, *, channel_id: int, query: str, limit: int = 20) -> list[TeacherInfo]:
        words = normalize_teacher_name(query).split()
        if not words:
            return []
        async with self.sessions() as session:
            statement = select(Teacher).where(Teacher.channel_id == channel_id)
            for word in words:
                statement = statement.where(Teacher.normalized_name.contains(word, autoescape=True))
            rows = await session.scalars(
                statement.order_by(Teacher.normalized_name, Teacher.id).limit(max(1, min(limit, 50)))
            )
            return [TeacherInfo(row.id, row.full_name) for row in rows]

    async def get_teacher(self, *, channel_id: int, teacher_id: int) -> TeacherInfo:
        async with self.sessions() as session:
            row = await self._teacher(session, channel_id, teacher_id=teacher_id)
            if row is None:
                raise TeacherReviewError("not_found", "Преподаватель не найден.")
            return TeacherInfo(row.id, row.full_name)

    async def check_new_teacher_name(self, *, channel_id: int, full_name: str) -> str:
        try:
            display, normalized = validate_teacher_name(full_name)
        except ValueError as exc:
            raise TeacherReviewError("invalid_name", str(exc)) from exc
        async with self.sessions() as session:
            if await self._teacher(session, channel_id, normalized_name=normalized) is not None:
                raise TeacherReviewError(
                    "teacher_exists", "Преподаватель уже есть в каталоге, попробуйте найти ещё раз."
                )
        return display

    async def my_request(
        self, *, channel_id: int, author_id: int, request_id: int
    ) -> TeacherReviewRequestInfo:
        async with self.sessions() as session:
            row = await self._request(session, channel_id, request_id)
            if row.author_id != author_id:
                raise TeacherReviewError("not_found", "Заявка не найдена.")
            return await self._info(session, row)

    async def _similar(
        self, session: AsyncSession, channel_id: int, full_name: str
    ) -> tuple[TeacherInfo, ...]:
        normalized = normalize_teacher_name(full_name)
        # A close typo has almost the same length; compare only this channel.
        rows = await session.scalars(
            select(Teacher).where(
                Teacher.channel_id == channel_id,
                func.length(Teacher.normalized_name).between(len(normalized) - 2, len(normalized) + 2),
            )
        )
        matches = []
        for row in rows:
            distance = teacher_name_distance(normalized, row.normalized_name)
            if distance is not None and distance > 0:
                matches.append((distance, row.normalized_name, row.id, row.full_name))
        matches.sort()
        return tuple(TeacherInfo(id_, name) for _, _, id_, name in matches[:5])

    async def moderation_card(self, *, channel_id: int, request_id: int) -> TeacherReviewModerationCard:
        """Internal moderator API; the Telegram adapter must authorize its caller."""
        async with self.sessions() as session:
            row = await self._request(session, channel_id, request_id)
            info = await self._info(session, row)
            similar = await self._similar(session, channel_id, info.full_name) if info.is_new_teacher else ()
            return TeacherReviewModerationCard(info, similar)

    async def pending_ids(self, *, channel_id: int, after_id: int = 0, limit: int = 20) -> list[int]:
        async with self.sessions() as session:
            return list(
                await session.scalars(
                    select(TeacherReviewRequest.id)
                    .where(
                        TeacherReviewRequest.channel_id == channel_id,
                        TeacherReviewRequest.status == "pending",
                        TeacherReviewRequest.id > after_id,
                    )
                    .order_by(TeacherReviewRequest.id)
                    .limit(max(1, min(limit, 50)))
                )
            )

    async def pending_count(self, *, channel_id: int) -> int:
        async with self.sessions() as session:
            return await session.scalar(
                select(func.count())
                .select_from(TeacherReviewRequest)
                .where(
                    TeacherReviewRequest.channel_id == channel_id,
                    TeacherReviewRequest.status == "pending",
                )
            )

    async def my_requests(
        self,
        *,
        channel_id: int,
        author_id: int,
        before_id: int | None = None,
        limit: int = 20,
        latest_only: bool = False,
        upper_id: int | None = None,
    ) -> list[TeacherReviewRequestInfo]:
        async with self.sessions() as session:
            statement = select(TeacherReviewRequest).where(
                TeacherReviewRequest.channel_id == channel_id,
                TeacherReviewRequest.author_id == author_id,
            )
            if latest_only:
                latest = (
                    select(func.max(TeacherReviewRequest.id))
                    .where(
                        TeacherReviewRequest.channel_id == channel_id,
                        TeacherReviewRequest.author_id == author_id,
                    )
                    .group_by(TeacherReviewRequest.normalized_name)
                )
                statement = statement.where(TeacherReviewRequest.id.in_(latest))
            if before_id is not None:
                statement = statement.where(TeacherReviewRequest.id < before_id)
            if upper_id is not None:
                statement = statement.where(TeacherReviewRequest.id <= upper_id)
            rows = await session.scalars(
                statement.order_by(TeacherReviewRequest.id.desc()).limit(max(1, min(limit, 50)))
            )
            return [await self._info(session, row) for row in rows]

    async def public_reviews(
        self,
        *,
        channel_id: int,
        teacher_id: int,
        before_id: int | None = None,
        limit: int = 5,
        upper_id: int | None = None,
    ) -> list[PublicTeacherReview]:
        """Stable review IDs order first publication; edits retain their position."""
        async with self.sessions() as session:
            statement = (
                select(TeacherReview, Teacher.full_name)
                .join(Teacher, Teacher.id == TeacherReview.teacher_id)
                .where(
                    TeacherReview.channel_id == channel_id,
                    TeacherReview.teacher_id == teacher_id,
                    TeacherReview.published_text.is_not(None),
                    TeacherReview.deleted_at.is_(None),
                    TeacherReview.hidden_at.is_(None),
                )
            )
            if before_id is not None:
                statement = statement.where(TeacherReview.id < before_id)
            if upper_id is not None:
                statement = statement.where(TeacherReview.id <= upper_id)
            rows = await session.execute(
                statement.order_by(TeacherReview.id.desc()).limit(max(1, min(limit, 50)))
            )
            return [
                PublicTeacherReview(row.id, row.teacher_id, name, row.published_text, _utc(row.published_at))
                for row, name in rows
            ]

    async def public_review(self, *, channel_id: int, review_id: int) -> PublicTeacherReview:
        async with self.sessions() as session:
            result = (
                await session.execute(
                    select(TeacherReview, Teacher.full_name)
                    .join(
                        Teacher,
                        Teacher.id == TeacherReview.teacher_id,
                    )
                    .where(
                        TeacherReview.channel_id == channel_id,
                        TeacherReview.id == review_id,
                        TeacherReview.published_text.is_not(None),
                        TeacherReview.deleted_at.is_(None),
                        TeacherReview.hidden_at.is_(None),
                    )
                )
            ).first()
            if result is None:
                raise TeacherReviewError("not_found", "Отзыв больше недоступен.")
            row, name = result
            return PublicTeacherReview(
                row.id, row.teacher_id, name, row.published_text, _utc(row.published_at)
            )

    async def adjacent_public_review(
        self, *, channel_id: int, teacher_id: int, review_id: int, newer: bool, upper_id: int | None = None
    ) -> int | None:
        async with self.sessions() as session:
            statement = select(TeacherReview.id).where(
                TeacherReview.channel_id == channel_id,
                TeacherReview.teacher_id == teacher_id,
                TeacherReview.published_text.is_not(None),
                TeacherReview.deleted_at.is_(None),
                TeacherReview.hidden_at.is_(None),
                TeacherReview.id > review_id if newer else TeacherReview.id < review_id,
            )
            if upper_id is not None:
                statement = statement.where(TeacherReview.id <= upper_id)
            statement = statement.order_by(
                TeacherReview.id.asc() if newer else TeacherReview.id.desc()
            ).limit(1)
            return await session.scalar(statement)

    async def complain(self, *, channel_id: int, review_id: int, reporter_id: int) -> int:
        async with self.sessions() as session, session.begin():
            channel = await self._channel_lock(session, channel_id)
            await self._require_unbanned(reporter_id, channel, session)
            row = await session.scalar(
                select(TeacherReview).where(
                    TeacherReview.id == review_id,
                    TeacherReview.channel_id == channel_id,
                    TeacherReview.published_text.is_not(None),
                    TeacherReview.deleted_at.is_(None),
                    TeacherReview.hidden_at.is_(None),
                )
            )
            if row is None:
                raise TeacherReviewError("not_found", "Отзыв не найден.")
            complaint = await session.scalar(
                select(TeacherReviewComplaint).where(
                    TeacherReviewComplaint.review_id == review_id,
                    TeacherReviewComplaint.reporter_id == reporter_id,
                )
            )
            if complaint is None:
                now = self._now()
                complaint = TeacherReviewComplaint(
                    channel_id=channel_id,
                    review_id=review_id,
                    reporter_id=reporter_id,
                    status="pending",
                    created_at=now,
                    updated_at=now,
                )
                session.add(complaint)
                await session.flush()
            return complaint.id

    async def request_local_ban(
        self, *, channel_id: int, request_id: int, moderator_id: int
    ) -> TeacherReviewBanOperation | None:
        """Persist intent before writing the legacy ban repository."""
        async with self.sessions() as session, session.begin():
            channel = await self._channel_lock(session, channel_id)
            row = await self._request(session, channel_id, request_id)
            intent = await session.scalar(
                select(TeacherReviewEvent)
                .where(
                    TeacherReviewEvent.request_id == row.id,
                    TeacherReviewEvent.action == "ban_requested",
                )
                .order_by(TeacherReviewEvent.id)
                .limit(1)
            )
            completed = await session.scalar(
                select(TeacherReviewEvent.id)
                .where(
                    TeacherReviewEvent.request_id == row.id,
                    TeacherReviewEvent.action == "banned",
                )
                .limit(1)
            )
            if intent is None:
                if row.status != "pending":
                    return None
                self._event(session, row, moderator_id, "ban_requested", self._now())
            return TeacherReviewBanOperation(
                row.id,
                row.author_id,
                channel.tg_channel_id,
                intent.actor_id if intent else moderator_id,
                completed is not None,
            )

    async def complete_local_ban(self, *, channel_id: int, request_id: int) -> None:
        async with self.sessions() as session, session.begin():
            await self._channel_lock(session, channel_id)
            row = await self._request(session, channel_id, request_id)
            intent = await session.scalar(
                select(TeacherReviewEvent)
                .where(
                    TeacherReviewEvent.request_id == row.id,
                    TeacherReviewEvent.action == "ban_requested",
                )
                .order_by(TeacherReviewEvent.id)
                .limit(1)
            )
            if intent is None:
                raise TeacherReviewError("not_found", "Операция бана не найдена.")
            completed = await session.scalar(
                select(TeacherReviewEvent.id)
                .where(
                    TeacherReviewEvent.request_id == row.id,
                    TeacherReviewEvent.action == "banned",
                )
                .limit(1)
            )
            if completed is not None:
                return
            now = self._now()
            if row.status == "pending":
                self._finish(session, row, "rejected", intent.actor_id, now)
            self._event(session, row, intent.actor_id, "banned", now)

    async def pending_local_bans(
        self, *, channel_id: int, limit: int = 20
    ) -> list[TeacherReviewBanOperation]:
        async with self.sessions() as session:
            channel = await session.get(Channel, channel_id)
            if channel is None:
                return []
            intents = await session.scalars(self._open_ban_intents(channel_id).limit(limit))
            result = []
            for intent in intents:
                row = await session.get(TeacherReviewRequest, intent.request_id)
                result.append(
                    TeacherReviewBanOperation(
                        row.id, row.author_id, channel.tg_channel_id, intent.actor_id, False
                    )
                )
            return result

    async def complaint_count(self, *, channel_id: int) -> int:
        async with self.sessions() as session:
            return await session.scalar(
                select(func.count())
                .select_from(TeacherReviewComplaint)
                .where(
                    TeacherReviewComplaint.channel_id == channel_id,
                    TeacherReviewComplaint.status == "pending",
                )
            )

    async def pending_complaint_ids(self, *, channel_id: int, after_id: int = 0, limit: int = 1) -> list[int]:
        async with self.sessions() as session:
            return list(
                await session.scalars(
                    select(TeacherReviewComplaint.id)
                    .where(
                        TeacherReviewComplaint.channel_id == channel_id,
                        TeacherReviewComplaint.status == "pending",
                        TeacherReviewComplaint.id > after_id,
                    )
                    .order_by(TeacherReviewComplaint.id)
                    .limit(limit)
                )
            )

    async def complaint_card(self, *, channel_id: int, complaint_id: int) -> TeacherReviewComplaintCard:
        async with self.sessions() as session:
            complaint = await session.scalar(
                select(TeacherReviewComplaint).where(
                    TeacherReviewComplaint.channel_id == channel_id,
                    TeacherReviewComplaint.id == complaint_id,
                )
            )
            if complaint is None:
                raise TeacherReviewError("not_found", "Жалоба не найдена.")
            review = await session.get(TeacherReview, complaint.review_id)
            teacher = await session.get(Teacher, review.teacher_id)
            username = await session.scalar(
                select(TeacherReviewRequest.author_username)
                .where(
                    TeacherReviewRequest.review_id == review.id,
                    TeacherReviewRequest.status == "approved",
                )
                .order_by(TeacherReviewRequest.id.desc())
                .limit(1)
            )
            return TeacherReviewComplaintCard(
                complaint.id,
                review.id,
                complaint.status,
                teacher.full_name,
                review.published_text or "",
                review.author_id,
                username,
                complaint.reporter_id,
                review.hidden_at is not None,
                review.deleted_at is not None,
            )

    async def close_complaint(
        self, *, channel_id: int, complaint_id: int, moderator_id: int, hide_review: bool = False
    ) -> None:
        async with self.sessions() as session, session.begin():
            await self._channel_lock(session, channel_id)
            complaint = await session.scalar(
                select(TeacherReviewComplaint).where(
                    TeacherReviewComplaint.channel_id == channel_id,
                    TeacherReviewComplaint.id == complaint_id,
                )
            )
            if complaint is None:
                raise TeacherReviewError("not_found", "Жалоба не найдена.")
            if complaint.status != "pending":
                return
            now = self._now()
            if hide_review:
                review = await session.get(TeacherReview, complaint.review_id)
                review.hidden_at, review.updated_at = now, now
                # A single hiding decision resolves all outstanding reports on this review.
                await session.execute(
                    update(TeacherReviewComplaint)
                    .where(
                        TeacherReviewComplaint.channel_id == channel_id,
                        TeacherReviewComplaint.review_id == review.id,
                        TeacherReviewComplaint.status == "pending",
                    )
                    .values(status="closed", moderator_id=moderator_id, closed_at=now, updated_at=now)
                )
            else:
                complaint.status, complaint.moderator_id = "closed", moderator_id
                complaint.closed_at, complaint.updated_at = now, now
            session.add(
                TeacherReviewEvent(
                    channel_id=channel_id,
                    review_id=complaint.review_id,
                    actor_id=moderator_id,
                    action="complaint_hide" if hide_review else "complaint_closed",
                    created_at=now,
                )
            )
