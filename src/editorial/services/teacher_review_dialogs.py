"""Persistent private-chat routing, with optimistic transitions for stale buttons."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from src.editorial.models.channel import Channel
from src.editorial.models.teacher_review import TeacherReviewDialog
from src.editorial.services.teacher_review_service import TeacherReviewError


class StaleTeacherReviewDialog(ValueError):
    pass


@dataclass(frozen=True, slots=True)
class ReviewDialog:
    bot_id: int
    user_id: int
    channel_id: int
    state: str
    payload: dict
    token: str
    expires_at: datetime


class TeacherReviewDialogs:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], *, clock: Callable | None = None):
        self.sessions = sessions
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def now(self) -> datetime:
        value = self.clock()
        if value.tzinfo is None:
            raise ValueError("Dialog clock must be timezone-aware")
        return value.astimezone(timezone.utc)

    @staticmethod
    def _view(row: TeacherReviewDialog) -> ReviewDialog:
        expires = row.expires_at
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
        return ReviewDialog(
            row.bot_id, row.user_id, row.channel_id, row.state, dict(row.payload), row.token, expires
        )

    async def channel_id(self, tg_channel_id: int) -> int:
        async with self.sessions() as session:
            value = await session.scalar(select(Channel.id).where(Channel.tg_channel_id == tg_channel_id))
            if value is None:
                raise TeacherReviewError(
                    "catalog_not_ready", "Каталог этой подслушки ещё не готов. Попробуйте позже."
                )
            return value

    async def get(self, bot_id: int, user_id: int) -> ReviewDialog | None:
        async with self.sessions() as session:
            row = await session.get(TeacherReviewDialog, (bot_id, user_id))
            return self._view(row) if row is not None else None

    async def save(
        self,
        *,
        bot_id: int,
        user_id: int,
        channel_id: int,
        state: str,
        payload: dict,
        previous: ReviewDialog | None = None,
        replace: bool = False,
    ) -> ReviewDialog:
        now = self.now()
        values = dict(
            bot_id=bot_id,
            user_id=user_id,
            channel_id=channel_id,
            state=state,
            payload=dict(payload),
            token=uuid4().hex[:16],
            expires_at=now + timedelta(minutes=30),
            updated_at=now,
        )
        async with self.sessions() as session, session.begin():
            if replace or previous is None:
                insert = pg_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
                statement = insert(TeacherReviewDialog).values(**values, created_at=now)
                if replace:
                    statement = statement.on_conflict_do_update(
                        index_elements=[TeacherReviewDialog.bot_id, TeacherReviewDialog.user_id],
                        set_={
                            key: value for key, value in values.items() if key not in {"bot_id", "user_id"}
                        },
                    )
                else:
                    statement = statement.on_conflict_do_nothing(
                        index_elements=[TeacherReviewDialog.bot_id, TeacherReviewDialog.user_id],
                    )
            else:
                statement = (
                    update(TeacherReviewDialog)
                    .where(
                        TeacherReviewDialog.bot_id == bot_id,
                        TeacherReviewDialog.user_id == user_id,
                        TeacherReviewDialog.channel_id == previous.channel_id,
                        TeacherReviewDialog.token == previous.token,
                    )
                    .values(
                        **{key: value for key, value in values.items() if key not in {"bot_id", "user_id"}}
                    )
                )
            row = await session.scalar(statement.returning(TeacherReviewDialog))
            if row is None:
                raise StaleTeacherReviewDialog("Этот экран уже изменился. Используйте последние кнопки.")
            return self._view(row)
