"""Durable 05:00 Moscow reminders. Ambiguous sends are never blindly repeated."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from uuid import uuid4

from loguru import logger
from sqlalchemy import func, select, update
from telebot.asyncio_helper import ApiTelegramException

from src.editorial.models.teacher_review import TeacherReviewNotification, TeacherReviewRequest
from src.editorial.services.teacher_review_service import MOSCOW, TeacherReviewService, _utc
from src.teacher_review_markups import moderation_markup


@dataclass(frozen=True, slots=True)
class NotificationClaim:
    channel_id: int
    day: date
    chat_id: int
    token: str
    count: int
    message_id: int | None = None


def notification_text(count: int) -> str:
    return f"🎓 Отзывы на преподавателей\nОжидают проверки: {count}"


def notification_markup():
    return moderation_markup([[("Открыть очередь отзывов", "queue:0")]])


class TeacherReviewNotifications:
    def __init__(self, service: TeacherReviewService, *, timeout_seconds: float = 15):
        self.service = service
        self.sessions = service.sessions
        self.timeout_seconds = timeout_seconds
        self.lease_seconds = max(45, timeout_seconds * 3)

    @staticmethod
    async def _count(session, channel_id):
        return await session.scalar(
            select(func.count())
            .select_from(TeacherReviewRequest)
            .where(
                TeacherReviewRequest.channel_id == channel_id,
                TeacherReviewRequest.status == "pending",
            )
        )

    async def _claim_send(self, channel_id: int, chat_id: int) -> NotificationClaim | None:
        now = self.service._now()
        local = now.astimezone(MOSCOW)
        if local.hour < 5:
            return None
        async with self.sessions() as session, session.begin():
            channel = await self.service._channel_lock(session, channel_id)
            if not channel.is_active:
                return None
            row = await session.get(TeacherReviewNotification, (channel_id, local.date()))
            if row is not None:
                if row.state == "sending":
                    if row.lease_until is None or _utc(row.lease_until) <= now:
                        row.state, row.error_text, row.updated_at = "uncertain", "delivery_uncertain", now
                    return None
                if row.state not in {"claimed", "failed"} or row.chat_id != chat_id:
                    return None
                if row.lease_until is not None and _utc(row.lease_until) > now:
                    return None
            count = await self._count(session, channel_id)
            if row is None:
                row = TeacherReviewNotification(
                    channel_id=channel_id,
                    day=local.date(),
                    chat_id=chat_id,
                    state="skipped",
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            if not count:
                # Remember the empty 05:00 check; afternoon arrivals wait until tomorrow.
                row.state, row.last_pending_count, row.updated_at = "skipped", 0, now
                row.lease_token, row.lease_until = None, None
                return None
            token = uuid4().hex
            row.state, row.lease_token, row.updated_at = "claimed", token, now
            row.lease_until = now + timedelta(seconds=self.lease_seconds)
            row.error_text = None
            return NotificationClaim(channel_id, row.day, chat_id, token, count)

    async def _mark_sending(self, claim: NotificationClaim) -> bool:
        now = self.service._now()
        async with self.sessions() as session, session.begin():
            result = await session.scalar(
                update(TeacherReviewNotification)
                .where(
                    TeacherReviewNotification.channel_id == claim.channel_id,
                    TeacherReviewNotification.day == claim.day,
                    TeacherReviewNotification.lease_token == claim.token,
                    TeacherReviewNotification.state == "claimed",
                    TeacherReviewNotification.lease_until > now,
                )
                .values(
                    state="sending", updated_at=now, lease_until=now + timedelta(seconds=self.lease_seconds)
                )
                .returning(TeacherReviewNotification.channel_id)
            )
            return result is not None

    async def _finish_send(
        self,
        claim: NotificationClaim,
        state: str,
        *,
        message_id: int | None = None,
        error: str | None = None,
        retry_seconds: int | None = None,
    ) -> None:
        now = self.service._now()
        async with self.sessions() as session, session.begin():
            await session.execute(
                update(TeacherReviewNotification)
                .where(
                    TeacherReviewNotification.channel_id == claim.channel_id,
                    TeacherReviewNotification.day == claim.day,
                    TeacherReviewNotification.lease_token == claim.token,
                    TeacherReviewNotification.state.in_(["sending", "uncertain"]),
                )
                .values(
                    state=state,
                    message_id=message_id,
                    error_text=error,
                    updated_at=now,
                    last_pending_count=claim.count if state == "sent" else None,
                    lease_token=None,
                    lease_until=now + timedelta(seconds=retry_seconds) if retry_seconds else None,
                )
            )

    async def tick(self, *, bot, channel_id: int, chat_id: int) -> None:
        claim = await self._claim_send(channel_id, chat_id)
        if claim is not None and await self._mark_sending(claim):
            try:
                message = await asyncio.wait_for(
                    bot.send_message(
                        chat_id=chat_id,
                        text=notification_text(claim.count),
                        reply_markup=notification_markup(),
                        parse_mode=None,
                        disable_web_page_preview=True,
                    ),
                    timeout=self.timeout_seconds,
                )
            except asyncio.CancelledError:
                try:
                    await asyncio.shield(self._finish_send(claim, "uncertain", error="delivery_cancelled"))
                except Exception:
                    logger.warning("Could not persist cancelled teacher-review reminder")
                raise
            except ApiTelegramException as exc:
                if exc.error_code == 429:
                    retry = int((exc.result_json.get("parameters") or {}).get("retry_after", 60))
                    await self._finish_send(
                        claim, "failed", error="rate_limited", retry_seconds=max(60, retry)
                    )
                elif exc.error_code in {400, 403}:
                    now = self.service._now()
                    midnight = (now.astimezone(MOSCOW) + timedelta(days=1)).replace(
                        hour=0, minute=0, second=0, microsecond=0
                    )
                    await self._finish_send(
                        claim,
                        "failed",
                        error="delivery_rejected",
                        retry_seconds=max(1, int((midnight - now).total_seconds())),
                    )
                else:
                    await self._finish_send(claim, "uncertain", error="delivery_uncertain")
            except Exception:
                await self._finish_send(claim, "uncertain", error="delivery_uncertain")
            else:
                message_id = getattr(message, "message_id", None)
                if isinstance(message_id, int) and message_id > 0:
                    await self._finish_send(claim, "sent", message_id=message_id)
                else:
                    await self._finish_send(claim, "uncertain", error="missing_message_id")
        await self.refresh_latest(bot=bot, channel_id=channel_id, chat_id=chat_id)

    async def _claim_refresh(self, channel_id: int, chat_id: int) -> NotificationClaim | None:
        now = self.service._now()
        async with self.sessions() as session, session.begin():
            await self.service._channel_lock(session, channel_id)
            row = await session.scalar(
                select(TeacherReviewNotification)
                .where(
                    TeacherReviewNotification.channel_id == channel_id,
                    TeacherReviewNotification.state == "sent",
                )
                .order_by(TeacherReviewNotification.day.desc())
                .limit(1)
            )
            if (
                row is None
                or row.message_id is None
                or row.chat_id != chat_id
                or row.error_text == "message_unavailable"
            ):
                return None
            count = await self._count(session, channel_id)
            if count == row.last_pending_count or (row.lease_until and _utc(row.lease_until) > now):
                return None
            token = uuid4().hex
            row.lease_token, row.lease_until = token, now + timedelta(seconds=self.lease_seconds)
            row.updated_at = now
            return NotificationClaim(channel_id, row.day, chat_id, token, count, row.message_id)

    async def _finish_refresh(
        self, claim: NotificationClaim, *, error: str | None = None, retry_seconds: int = 60
    ) -> None:
        now = self.service._now()
        values = dict(
            error_text=error,
            lease_token=None,
            updated_at=now,
            lease_until=(
                now + timedelta(seconds=max(60, retry_seconds)) if error == "refresh_failed" else None
            ),
        )
        if error is None:
            values["last_pending_count"] = claim.count
        async with self.sessions() as session, session.begin():
            await session.execute(
                update(TeacherReviewNotification)
                .where(
                    TeacherReviewNotification.channel_id == claim.channel_id,
                    TeacherReviewNotification.day == claim.day,
                    TeacherReviewNotification.lease_token == claim.token,
                    TeacherReviewNotification.state == "sent",
                )
                .values(**values)
            )

    async def refresh_latest(self, *, bot, channel_id: int, chat_id: int) -> None:
        claim = await self._claim_refresh(channel_id, chat_id)
        if claim is None:
            return
        error = None
        retry_seconds = 60
        try:
            await asyncio.wait_for(
                bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=claim.message_id,
                    text=notification_text(claim.count),
                    reply_markup=notification_markup(),
                    parse_mode=None,
                    disable_web_page_preview=True,
                ),
                timeout=self.timeout_seconds,
            )
        except ApiTelegramException as exc:
            description = str(exc).lower()
            if exc.error_code == 429:
                retry_seconds = max(60, int((exc.result_json.get("parameters") or {}).get("retry_after", 60)))
            if exc.error_code == 400 and "message is not modified" in description:
                pass
            elif exc.error_code == 400 and any(
                part in description
                for part in (
                    "message to edit not found",
                    "message can't be edited",
                    "message_id_invalid",
                )
            ):
                error = "message_unavailable"
            else:
                error = "refresh_failed"
        except Exception:
            error = "refresh_failed"
        await self._finish_refresh(claim, error=error, retry_seconds=retry_seconds)
