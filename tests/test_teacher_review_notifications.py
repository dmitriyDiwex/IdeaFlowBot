import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telebot.asyncio_helper import ApiTelegramException

from src.editorial.models.teacher_review import TeacherReviewNotification
from src.editorial.services.teacher_review_notifications import TeacherReviewNotifications
from test_teacher_reviews import review_db, submit


def telegram_error(code, description="Error", **parameters):
    return ApiTelegramException(
        "Telegram", None, {"error_code": code, "description": description, "parameters": parameters}
    )


@pytest.fixture
def reminders(review_db):
    review_db.clock.now = datetime(2026, 10, 25, 2, tzinfo=timezone.utc)  # 05:00 Moscow
    bot = SimpleNamespace(
        send_message=AsyncMock(return_value=SimpleNamespace(message_id=77)), edit_message_text=AsyncMock()
    )
    service = TeacherReviewNotifications(review_db.service)
    return SimpleNamespace(db=review_db, bot=bot, service=service)


async def tick(reminders, *, channel=1, chat=-10055):
    await reminders.service.tick(bot=reminders.bot, channel_id=channel, chat_id=chat)


async def refresh(reminders, *, chat=-10055):
    await reminders.service.refresh_latest(bot=reminders.bot, channel_id=1, chat_id=chat)


async def state(reminders, day=None):
    day = day or reminders.db.clock.now.astimezone(timezone(timedelta(hours=3))).date()
    async with reminders.db.sessions() as session:
        return await session.get(TeacherReviewNotification, (1, day))


async def test_0500_moscow_once_daily_and_no_early_notification(reminders):
    await submit(reminders.db)
    reminders.db.clock.now -= timedelta(seconds=1)
    await tick(reminders)
    reminders.bot.send_message.assert_not_awaited()
    reminders.db.clock.now += timedelta(seconds=1)
    await tick(reminders)
    await tick(reminders)
    reminders.service = TeacherReviewNotifications(reminders.db.service)
    await tick(reminders)
    reminders.bot.send_message.assert_awaited_once()
    assert "Ожидают проверки: 1" in reminders.bot.send_message.await_args.kwargs["text"]
    assert (
        reminders.bot.send_message.await_args.kwargs["reply_markup"].keyboard[0][0].callback_data
        == "trm:queue:0"
    )
    assert (await state(reminders)).state == "sent"


async def test_empty_at_0500_is_remembered_and_afternoon_arrivals_wait_until_tomorrow(reminders):
    await tick(reminders)
    assert (await state(reminders)).state == "skipped"
    await submit(reminders.db)
    reminders.db.clock.now += timedelta(hours=5)
    await tick(reminders)
    reminders.bot.send_message.assert_not_awaited()
    reminders.db.clock.now += timedelta(days=1)
    await tick(reminders)
    reminders.bot.send_message.assert_awaited_once()


async def test_missing_0500_check_catches_up_after_restart_same_day(reminders):
    await submit(reminders.db)
    reminders.db.clock.now += timedelta(hours=8)
    await tick(reminders)
    reminders.bot.send_message.assert_awaited_once()


async def test_concurrent_processes_claim_only_one_send(reminders):
    await submit(reminders.db)
    await asyncio.gather(*(tick(reminders) for _ in range(8)))
    reminders.bot.send_message.assert_awaited_once()


async def test_counter_updates_to_zero_and_on_new_arrivals_without_extra_messages(reminders):
    first = await submit(reminders.db)
    await tick(reminders)
    await reminders.db.service.reject(channel_id=1, request_id=first.id, moderator_id=900)
    await refresh(reminders)
    assert "Ожидают проверки: 0" in reminders.bot.edit_message_text.await_args.kwargs["text"]
    await refresh(reminders)
    assert reminders.bot.edit_message_text.await_count == 1
    await submit(reminders.db, author=456)
    await refresh(reminders)
    assert "Ожидают проверки: 1" in reminders.bot.edit_message_text.await_args.kwargs["text"]
    assert reminders.bot.edit_message_text.await_args.kwargs["message_id"] == 77
    reminders.bot.send_message.assert_awaited_once()


async def test_last_notification_counter_can_update_before_next_0500(reminders):
    row = await submit(reminders.db)
    await tick(reminders)
    reminders.db.clock.now += timedelta(hours=20)  # Next day, 01:00 Moscow
    await reminders.db.service.withdraw(channel_id=1, author_id=123, request_id=row.id)
    await tick(reminders)
    reminders.bot.send_message.assert_awaited_once()
    assert "Ожидают проверки: 0" in reminders.bot.edit_message_text.await_args.kwargs["text"]


@pytest.mark.parametrize(
    "failure",
    [
        TimeoutError("unknown outcome"),
        ConnectionError("lost response"),
        telegram_error(500, "Internal Server Error"),
    ],
)
async def test_ambiguous_send_is_not_retried_same_day(reminders, failure):
    await submit(reminders.db)
    reminders.bot.send_message.side_effect = failure
    await tick(reminders)
    assert (await state(reminders)).state == "uncertain"
    reminders.bot.send_message.side_effect = None
    reminders.db.clock.now += timedelta(hours=4)
    await tick(reminders)
    reminders.bot.send_message.assert_awaited_once()
    reminders.db.clock.now += timedelta(days=1)
    await tick(reminders)
    assert reminders.bot.send_message.await_count == 2


async def test_429_retries_after_retry_after_and_sends_one_successful_message(reminders):
    await submit(reminders.db)
    reminders.bot.send_message.side_effect = [
        telegram_error(429, "Too Many Requests", retry_after=120),
        SimpleNamespace(message_id=78),
    ]
    await tick(reminders)
    assert (await state(reminders)).state == "failed"
    reminders.db.clock.now += timedelta(seconds=60)
    await tick(reminders)
    assert reminders.bot.send_message.await_count == 1
    reminders.db.clock.now += timedelta(seconds=61)
    await tick(reminders)
    assert reminders.bot.send_message.await_count == 2 and (await state(reminders)).state == "sent"


async def test_pending_queue_empty_before_rate_limit_retry_skips_message(reminders):
    row = await submit(reminders.db)
    reminders.bot.send_message.side_effect = telegram_error(429, retry_after=60)
    await tick(reminders)
    await reminders.db.service.reject(channel_id=1, request_id=row.id, moderator_id=900)
    reminders.db.clock.now += timedelta(seconds=61)
    await tick(reminders)
    reminders.bot.send_message.assert_awaited_once()
    assert (await state(reminders)).state == "skipped"


async def test_definite_forbidden_does_not_repeat_send_during_day(reminders):
    await submit(reminders.db)
    reminders.bot.send_message.side_effect = telegram_error(403, "Forbidden")
    await tick(reminders)
    reminders.db.clock.now += timedelta(hours=6)
    await tick(reminders)
    reminders.bot.send_message.assert_awaited_once()


async def test_crash_before_dispatch_reclaims_expired_claim_safely(reminders):
    await submit(reminders.db)
    abandoned = await reminders.service._claim_send(1, -10055)
    reminders.db.clock.now += timedelta(seconds=46)
    await tick(reminders)
    assert not await reminders.service._mark_sending(abandoned)
    reminders.bot.send_message.assert_awaited_once()


async def test_crash_after_dispatch_makes_stale_lease_uncertain(reminders):
    await submit(reminders.db)
    abandoned = await reminders.service._claim_send(1, -10055)
    assert await reminders.service._mark_sending(abandoned)
    reminders.db.clock.now += timedelta(seconds=46)
    await tick(reminders)
    assert (await state(reminders)).state == "uncertain"
    reminders.bot.send_message.assert_not_awaited()


async def test_successful_send_followed_by_failed_database_commit_is_not_repeated(reminders, monkeypatch):
    await submit(reminders.db)
    original = reminders.service._finish_send
    monkeypatch.setattr(
        reminders.service, "_finish_send", AsyncMock(side_effect=ConnectionError("database offline"))
    )
    with pytest.raises(ConnectionError):
        await tick(reminders)
    monkeypatch.setattr(reminders.service, "_finish_send", original)
    reminders.db.clock.now += timedelta(seconds=46)
    await tick(reminders)
    reminders.bot.send_message.assert_awaited_once()
    assert (await state(reminders)).state == "uncertain"


async def test_shutdown_during_send_preserves_uncertainty(reminders):
    await submit(reminders.db)
    started = asyncio.Event()

    async def blocked(**_):
        started.set()
        await asyncio.Event().wait()

    reminders.bot.send_message.side_effect = blocked
    task = asyncio.create_task(tick(reminders))
    await asyncio.wait_for(started.wait(), timeout=2)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await state(reminders)).state == "uncertain"
    await tick(reminders)
    reminders.bot.send_message.assert_awaited_once()


async def test_deleted_notification_is_not_recreated_and_older_message_is_not_updated(reminders):
    row = await submit(reminders.db)
    await tick(reminders)
    reminders.db.clock.now += timedelta(days=1)
    await tick(reminders)
    await reminders.db.service.reject(channel_id=1, request_id=row.id, moderator_id=900)
    reminders.bot.edit_message_text.side_effect = telegram_error(
        400, "Bad Request: message to edit not found"
    )
    await refresh(reminders)
    assert (await state(reminders)).error_text == "message_unavailable"
    await submit(reminders.db, author=456)
    await refresh(reminders)
    assert reminders.bot.send_message.await_count == 2
    reminders.bot.edit_message_text.assert_awaited_once()


async def test_failed_counter_edit_retries_edit_only_and_keeps_decision(reminders):
    row = await submit(reminders.db)
    await tick(reminders)
    await reminders.db.service.reject(channel_id=1, request_id=row.id, moderator_id=900)
    reminders.bot.edit_message_text.side_effect = ConnectionError("network")
    await refresh(reminders)
    assert (
        await reminders.db.service.my_request(channel_id=1, author_id=123, request_id=row.id)
    ).status == "rejected"
    reminders.bot.edit_message_text.side_effect = None
    reminders.db.clock.now += timedelta(seconds=61)
    await refresh(reminders)
    assert reminders.bot.edit_message_text.await_count == 2
    reminders.bot.send_message.assert_awaited_once()


async def test_message_not_modified_updates_cached_counter(reminders):
    row = await submit(reminders.db)
    await tick(reminders)
    await reminders.db.service.reject(channel_id=1, request_id=row.id, moderator_id=900)
    reminders.bot.edit_message_text.side_effect = telegram_error(400, "Bad Request: message is not modified")
    await refresh(reminders)
    assert (await state(reminders)).last_pending_count == 0
    await refresh(reminders)
    reminders.bot.edit_message_text.assert_awaited_once()


async def test_counter_edit_respects_telegram_retry_after(reminders):
    row = await submit(reminders.db)
    await tick(reminders)
    await reminders.db.service.reject(channel_id=1, request_id=row.id, moderator_id=900)
    reminders.bot.edit_message_text.side_effect = [telegram_error(429, retry_after=120), None]
    await refresh(reminders)
    reminders.db.clock.now += timedelta(seconds=61)
    await refresh(reminders)
    reminders.bot.edit_message_text.assert_awaited_once()
    reminders.db.clock.now += timedelta(seconds=60)
    await refresh(reminders)
    assert reminders.bot.edit_message_text.await_count == 2
    assert (await state(reminders)).last_pending_count == 0
    reminders.bot.send_message.assert_awaited_once()


async def test_changed_binding_does_not_send_again_or_edit_old_chat(reminders):
    row = await submit(reminders.db)
    await tick(reminders)
    await reminders.db.service.reject(channel_id=1, request_id=row.id, moderator_id=900)
    await tick(reminders, chat=-10066)
    reminders.bot.send_message.assert_awaited_once()
    reminders.bot.edit_message_text.assert_not_awaited()


async def test_channels_have_independent_notifications(reminders):
    await submit(reminders.db)
    await submit(reminders.db, channel=2)
    await asyncio.gather(tick(reminders), tick(reminders, channel=2, chat=-10066))
    assert reminders.bot.send_message.await_count == 2
    assert {call.kwargs["chat_id"] for call in reminders.bot.send_message.await_args_list} == {-10055, -10066}
