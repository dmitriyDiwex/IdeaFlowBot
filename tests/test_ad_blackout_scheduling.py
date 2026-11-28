from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import JSON, MetaData, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.editorial.db.base import EditorialBase
from src.editorial.models.ad_blackout import ChannelAdBlackout
from src.editorial.models.channel import Channel, ChannelSlot
from src.editorial.models.content import ContentItem
from src.editorial.models.enums import ContentItemStatus, ContentSourceType, PublicationStatus
from src.editorial.models.publication import PublicationLog
from src.editorial.services.publisher import PublisherService
from src.editorial.services.scheduler import SchedulerService
from src.editorial.utils.text import compute_text_hash, normalize_text


def at(hour, minute=0, *, day=28):
    return datetime(2026, 11, day, hour, minute, tzinfo=ZoneInfo("Europe/Moscow")).astimezone(timezone.utc)


@pytest.fixture
async def session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    metadata = MetaData()
    for table in EditorialBase.metadata.tables.values():
        clone = table.to_metadata(metadata)
        for column in clone.columns:
            if isinstance(column.type, JSONB):
                column.type = JSON()
    names = {"channels", "channel_slots", "channel_ad_blackouts", "submissions", "content_items", "publication_log"}
    async with engine.begin() as connection:
        await connection.run_sync(lambda conn: metadata.create_all(
            conn, tables=[metadata.tables[name] for name in names],
        ))
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add(Channel(
            id=1, tg_channel_id=-1001, short_code="blackout_test", is_active=True,
            timezone="Europe/Moscow", slot_jitter_minutes=0, min_gap_minutes=10,
            max_posts_per_day=20, allow_pastes=False, allow_generated=False,
            same_tag_cooldown_hours=0, same_template_cooldown_hours=0,
        ))
        texts = [
            "Astronomers photographed distant constellations at the observatory.",
            "The kitchen refrigerator needs replacement before summer.",
            "Swimming instructors organised a championship in the renovated pool.",
            "A jazz ensemble performs improvised melodies on saxophones tonight.",
        ]
        for priority, body in enumerate(texts):
            db.add(ContentItem(
                channel_id=1, source_type=ContentSourceType.EDITORIAL,
                body_text=body, normalized_text=normalize_text(body),
                text_hash=compute_text_hash(body), status=ContentItemStatus.APPROVED,
                review_required=False, priority=priority, created_at=at(0)-timedelta(days=1),
            ))
        await db.commit()
        yield db
    await engine.dispose()


def scheduler():
    return SchedulerService(paste_service=SimpleNamespace(
        build_availability_context=AsyncMock(return_value=SimpleNamespace()),
    ))


def publisher():
    service = PublisherService(
        telegram_adapter=SimpleNamespace(),
        legacy_reader=SimpleNamespace(get_bot_binding=AsyncMock(
            return_value=SimpleNamespace(bot_api_token="1:test"),
        )),
        legacy_publication_status=SimpleNamespace(
            mark_content_item_published=AsyncMock(),
            reconcile_published_review_statuses=AsyncMock(),
        ),
    )
    service._publish_submission_based_item = AsyncMock(return_value=777)
    return service


async def add_slot(session, when):
    local = when.astimezone(ZoneInfo("Europe/Moscow"))
    slot = ChannelSlot(channel_id=1, weekday=local.weekday(), slot_time=local.time(), is_active=True)
    session.add(slot)
    await session.flush()
    return slot


def add_blackout(session, start, end):
    session.add(ChannelAdBlackout(channel_id=1, starts_at=start, ends_at=end))


async def logs(session):
    return list((await session.scalars(select(PublicationLog).order_by(
        PublicationLog.scheduled_for, PublicationLog.id,
    ))).all())


@pytest.mark.parametrize("jitter", [0, 5, 30])
@pytest.mark.parametrize("count", [1, 3])
async def test_blocked_slots_reserve_posts_and_publish_in_order_after_ads(session, jitter, count):
    channel = await session.get(Channel, 1)
    channel.slot_jitter_minutes = jitter
    add_blackout(session, at(10), at(12))
    slots = [await add_slot(session, at(10, 15 + 15*i)) for i in range(count)]
    await session.commit()
    planner = scheduler()
    sender = publisher()

    # The original scheduling/jitter deadlines have already passed.
    result = await planner.run(session, now=at(11, 45))
    assert result.scheduled_items == count
    reserved = await logs(session)
    assert [row.slot_id for row in reserved] == [slot.id for slot in slots]
    assert all(row.retry_after == at(12).replace(tzinfo=None) for row in reserved)
    item_ids = [row.content_item_id for row in reserved]

    assert (await planner.run(session, now=at(11, 50))).scheduled_items == 0
    assert (await sender.run(session, now=at(11, 59))).sent == 0
    sender._publish_submission_based_item.assert_not_awaited()
    assert (await sender.run(session, now=at(12))).sent == count
    assert [call.kwargs["content_item"].id for call in sender._publish_submission_based_item.await_args_list] == item_ids
    assert all(row.publish_status == PublicationStatus.SENT for row in reserved)
    assert all(row.retry_after is None for row in reserved)
    assert (await sender.run(session, now=at(12, 1))).sent == 0
    assert (await planner.run(session, now=at(12, 1))).scheduled_items == 0


@pytest.mark.parametrize("second_start", [at(10, 30), at(11)])
async def test_overlapping_and_adjacent_blackouts_release_after_last_window(session, second_start):
    add_blackout(session, at(10), at(11))
    add_blackout(session, second_start, at(12))
    await add_slot(session, at(10, 15))
    await session.commit()
    # The first window has ended, but its slot must wait for the connected one.
    assert (await scheduler().run(session, now=at(11, 30))).scheduled_items == 1
    assert (await logs(session))[0].retry_after == at(12).replace(tzinfo=None)
    sender = publisher()
    assert (await sender.run(session, now=at(11, 59))).sent == 0
    assert (await sender.run(session, now=at(12))).sent == 1


async def test_scheduler_recovers_slots_at_end_of_window_across_midnight(session):
    add_blackout(session, at(23), at(1, day=29))
    first = await add_slot(session, at(23, 15))
    second = await add_slot(session, at(0, 15, day=29))
    await session.commit()
    assert (await scheduler().run(session, now=at(1, 2, day=29))).scheduled_items == 2
    reserved = await logs(session)
    assert [row.slot_id for row in reserved] == [first.id, second.id]
    assert [row.slot_date for row in reserved] == [at(23).date(), at(23, day=29).date()]
    assert (await publisher().run(session, now=at(1, 2, day=29))).sent == 2


async def test_connected_windows_spanning_days_recover_the_earliest_slot(session):
    add_blackout(session, at(10, day=25), at(11, day=26))
    add_blackout(session, at(10, day=26), at(11, day=27))
    add_blackout(session, at(10, day=27), at(12))
    slot = await add_slot(session, at(10, 15, day=25))
    await session.commit()
    assert (await scheduler().run(session, now=at(12))).scheduled_items == 1
    reserved = await logs(session)
    assert reserved[0].slot_id == slot.id
    assert reserved[0].slot_date == at(10, day=25).date()
    assert (await publisher().run(session, now=at(12))).sent == 1


async def test_new_ad_window_extends_already_reserved_posts(session):
    add_blackout(session, at(10), at(11))
    await add_slot(session, at(10, 15))
    await session.commit()
    assert (await scheduler().run(session, now=at(10, 15))).scheduled_items == 1
    add_blackout(session, at(10, 30), at(12))
    await session.commit()
    sender = publisher()
    assert (await sender.run(session, now=at(11))).sent == 0
    sender._publish_submission_based_item.assert_not_awaited()
    assert (await sender.run(session, now=at(12))).sent == 1


async def test_deferred_slots_still_observe_daily_limit(session):
    channel = await session.get(Channel, 1)
    channel.max_posts_per_day = 1
    add_blackout(session, at(10), at(12))
    await add_slot(session, at(10, 15))
    await add_slot(session, at(10, 30))
    await session.commit()
    assert (await scheduler().run(session, now=at(11))).scheduled_items == 1
    assert len(await logs(session)) == 1


async def test_jitter_cannot_publish_blocked_slot_before_ad_window(session):
    channel = await session.get(Channel, 1)
    channel.slot_jitter_minutes = 30
    add_blackout(session, at(10), at(12))
    await add_slot(session, at(10))
    await session.commit()
    assert (await scheduler().run(session, now=at(9, 55))).scheduled_items == 1
    sender = publisher()
    assert (await sender.run(session, now=at(9, 55))).sent == 0
    assert (await sender.run(session, now=at(10))).sent == 0
    assert (await sender.run(session, now=at(12))).sent == 1


async def test_regular_slots_and_window_end_boundary_publish_normally(session):
    add_blackout(session, at(10), at(12))
    await add_slot(session, at(9))
    await add_slot(session, at(12))
    await session.commit()
    planner = scheduler()
    assert (await planner.run(session, now=at(9))).scheduled_items == 1
    assert (await planner.run(session, now=at(12))).scheduled_items == 1
    assert all(row.retry_after is None for row in await logs(session))
    assert (await publisher().run(session, now=at(12))).sent == 2


async def test_expired_regular_slot_is_not_recovered_by_unrelated_blackout(session):
    add_blackout(session, at(10), at(12))
    await add_slot(session, at(9))
    await session.commit()
    assert (await scheduler().run(session, now=at(11))).scheduled_items == 0
