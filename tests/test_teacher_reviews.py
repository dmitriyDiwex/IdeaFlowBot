"""Business rules run locally on SQLite and, when configured, isolated PostgreSQL.

TEST_TEACHER_REVIEWS_POSTGRES_DSN must point to a test server. PostgreSQL tests use
a random private schema, never the application's tables or production DSN.
"""

import asyncio
from dataclasses import asdict
from datetime import date, datetime, timezone
import importlib.util
import io
import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import event, func, inspect, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.editorial.db.base import EditorialBase
from src.editorial.models.channel import Channel, ChannelSettingProfile
from src.editorial.models.teacher_review import (
    Teacher,
    TeacherReview,
    TeacherReviewComplaint,
    TeacherReviewDialog,
    TeacherReviewEvent,
    TeacherReviewNotification,
    TeacherReviewQuota,
    TeacherReviewRequest,
)
from src.editorial.services.teacher_names import (
    normalize_teacher_name,
    teacher_name_distance,
    validate_teacher_name,
)
from src.editorial.services.teacher_review_service import TeacherReviewError, TeacherReviewService

NAME = "Иванов Иван Иванович"
OTHER_NAME = "Петров Пётр Петрович"
TABLES = [
    Teacher.__table__,
    TeacherReview.__table__,
    TeacherReviewRequest.__table__,
    TeacherReviewEvent.__table__,
    TeacherReviewQuota.__table__,
    TeacherReviewComplaint.__table__,
    TeacherReviewDialog.__table__,
    TeacherReviewNotification.__table__,
]


@pytest.fixture(params=["sqlite", "postgres"])
async def review_db(request, tmp_path):
    schema = "test_teacher_reviews_" + uuid4().hex
    admin = None
    if request.param == "postgres":
        dsn = os.getenv("TEST_TEACHER_REVIEWS_POSTGRES_DSN")
        if not dsn:
            pytest.skip("Set TEST_TEACHER_REVIEWS_POSTGRES_DSN for real PostgreSQL coverage")
        admin = create_async_engine(dsn)
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(dsn, connect_args={"server_settings": {"search_path": schema}})
    else:
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path / 'reviews.db'}", connect_args={"timeout": 60}
        )

        @event.listens_for(engine.sync_engine, "connect")
        def foreign_keys(connection, _):
            connection.execute("PRAGMA foreign_keys=ON")

    sessions = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with engine.begin() as connection:
            await connection.run_sync(
                lambda conn: EditorialBase.metadata.create_all(
                    conn,
                    tables=[ChannelSettingProfile.__table__, Channel.__table__, *TABLES],
                )
            )
        async with sessions() as session, session.begin():
            session.add_all(
                [
                    Channel(id=1, tg_channel_id=-1001, short_code="first"),
                    Channel(id=2, tg_channel_id=-1002, short_code="second"),
                ]
            )
        bans = set()
        clock = SimpleNamespace(now=datetime(2026, 10, 25, 12, tzinfo=timezone.utc))

        async def banned(user_id, channel_tg_id):
            return (user_id, channel_tg_id) in bans or (user_id, 0) in bans

        service = TeacherReviewService(sessions, ban_check=banned, clock=lambda: clock.now)
        yield SimpleNamespace(service=service, sessions=sessions, engine=engine, bans=bans, clock=clock)
    finally:
        await engine.dispose()
        if admin is not None:
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()


async def submit(db, *, name=NAME, author=123, channel=1, body="Полезные занятия", key=None, **kwargs):
    return await db.service.submit(
        channel_id=channel,
        author_id=author,
        body_text=body,
        full_name=name,
        idempotency_key=key or uuid4().hex,
        **kwargs,
    )


async def publish(db, *, name=NAME, author=123, channel=1, body="Первоначальный отзыв"):
    row = await submit(db, name=name, author=author, channel=channel, body=body)
    return await db.service.approve(channel_id=channel, request_id=row.id, moderator_id=900)


async def edit(db, published, *, body="Изменённый отзыв", key=None):
    return await db.service.submit(
        channel_id=published.channel_id,
        author_id=published.author_id,
        teacher_id=published.teacher_id,
        review_id=published.review_id,
        body_text=body,
        idempotency_key=key or uuid4().hex,
    )


@pytest.mark.parametrize("value", ["  ИВАНОВ   Иван  Иванович ", "Иванов\tИван\nИванович"])
def test_name_normalizes_spaces_and_case(value):
    assert normalize_teacher_name(value) == "иванов иван иванович"


def test_name_normalizes_yo_and_preserves_original_display():
    display, normalized = validate_teacher_name("Петров  Пётр Петрович")
    assert display == OTHER_NAME
    assert normalized == "петров петр петрович"


@pytest.mark.parametrize(
    "name",
    [
        "Иванов",
        "Иванов Иван",
        "Иванов И. И.",
        "Иванов И И",
        "Иванов 123 Иванович",
        "<b>Иванов</b> Иван Иванович",
        "Иванов Иван " + "А" * 256,
    ],
)
def test_name_requires_full_words(name):
    with pytest.raises(ValueError, match="ФИО"):
        validate_teacher_name(name)


@pytest.mark.parametrize(
    "name", ["Салтыков-Щедрин Михаил Евграфович", "Smith John Michael", "О’Коннор Иван Петрович"]
)
def test_name_allows_compound_and_non_cyrillic_names(name):
    assert validate_teacher_name(name)[0] == name


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        (NAME, NAME.upper(), 0),
        ("Петров Пётр Петрович", "Петров Петр Петрович", 0),
        (NAME, "Иванов Иван Ивановичч", 1),
        (NAME, "Иванофф Иван Иванович", 2),
        (NAME, "Иванов Пётр Сергеевич", None),
        (NAME, "Петров Иван Иванович", None),
        ("Ли Ян Мин", "Ли Ян Мэн", None),
    ],
)
def test_only_strong_full_name_matches(left, right, expected):
    assert teacher_name_distance(left, right) == expected


async def test_new_teacher_has_no_public_card_until_review_approved(review_db):
    db = review_db
    pending = await submit(db, author_username="@student")
    assert pending.is_new_teacher and pending.status == "pending"
    assert pending.author_username == "student"
    assert await db.service.search_teachers(channel_id=1, query="Иван") == []
    assert await db.service.pending_count(channel_id=1) == 1
    approved = await db.service.approve(channel_id=1, request_id=pending.id, moderator_id=900)
    assert approved.status == "approved" and not approved.is_new_teacher
    public = await db.service.public_reviews(channel_id=1, teacher_id=approved.teacher_id)
    assert len(public) == 1 and public[0].body_text == pending.body_text
    assert set(asdict(public[0])) == {"id", "teacher_id", "full_name", "body_text", "published_at"}
    assert public[0].published_at.tzinfo is not None


@pytest.mark.parametrize("body", ["", " \n\t", "x" * 8001])
async def test_empty_or_overlong_text_never_creates_teacher_or_quota(review_db, body):
    with pytest.raises(TeacherReviewError) as error:
        await submit(review_db, body=body)
    assert error.value.code == "invalid_text"
    async with review_db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Teacher)) == 0
        assert await session.scalar(select(func.count()).select_from(TeacherReviewQuota)) == 0


async def test_rejection_of_new_teacher_creates_no_catalogue_entry(review_db):
    row = await submit(review_db)
    rejected = await review_db.service.reject(channel_id=1, request_id=row.id, moderator_id=900)
    assert rejected.status == "rejected"
    assert await review_db.service.search_teachers(channel_id=1, query="Иван") == []
    own = await review_db.service.my_requests(channel_id=1, author_id=123)
    assert [item.status for item in own] == ["rejected"]


async def test_duplicate_normalized_full_name_requires_search(review_db):
    await publish(review_db, name=OTHER_NAME)
    with pytest.raises(TeacherReviewError) as error:
        await submit(review_db, name=" ПЕТРОВ   Петр Петрович ", author=456)
    assert error.value.code == "teacher_exists"
    assert "попробуйте найти" in str(error.value)


async def test_teacher_appearing_during_moderation_updates_card_and_is_reused(review_db):
    first = await submit(review_db, author=123)
    second = await submit(review_db, author=456, name=" ИВАНОВ   Иван Иванович ")
    assert (
        await review_db.service.moderation_card(channel_id=1, request_id=second.id)
    ).request.is_new_teacher
    first = await review_db.service.approve(channel_id=1, request_id=first.id, moderator_id=900)
    card = await review_db.service.moderation_card(channel_id=1, request_id=second.id)
    assert not card.request.is_new_teacher and card.request.teacher_id == first.teacher_id
    second = await review_db.service.approve(channel_id=1, request_id=second.id, moderator_id=901)
    assert first.teacher_id == second.teacher_id
    assert len(await review_db.service.public_reviews(channel_id=1, teacher_id=first.teacher_id)) == 2


async def test_similar_names_only_from_this_channel_and_strong_matches(review_db):
    first = await publish(review_db)
    await publish(review_db, name="Иванов Пётр Сергеевич", author=456)
    await publish(review_db, channel=2, name="Иванов Иван Ивановичч", author=789)
    pending = await submit(review_db, name="Иванов Иван Ивановичч", author=321)
    card = await review_db.service.moderation_card(channel_id=1, request_id=pending.id)
    assert [(item.id, item.full_name) for item in card.similar_teachers] == [(first.teacher_id, NAME)]
    assert card.request.is_new_teacher


async def test_partial_name_search_normalization_and_channel_isolation(review_db):
    first = await publish(review_db, name=OTHER_NAME)
    await publish(review_db, channel=2)
    found = await review_db.service.search_teachers(channel_id=1, query="ПЕТР ПЕТРО")
    assert [item.id for item in found] == [first.teacher_id]
    assert await review_db.service.search_teachers(channel_id=1, query="Иванов") == []
    assert await review_db.service.search_teachers(channel_id=1, query="%") == []
    assert await review_db.service.search_teachers(channel_id=1, query=" ") == []


async def test_one_published_review_and_one_pending_update(review_db):
    first = await publish(review_db)
    with pytest.raises(TeacherReviewError) as error:
        await review_db.service.submit(
            channel_id=1,
            author_id=123,
            teacher_id=first.teacher_id,
            body_text="Второй отзыв",
            idempotency_key=uuid4().hex,
        )
    assert error.value.code == "review_exists"
    await edit(review_db, first)
    with pytest.raises(TeacherReviewError) as error:
        await edit(review_db, first, body="Ещё одна правка")
    assert error.value.code == "pending_exists"


async def test_update_rejection_keeps_original_then_approval_replaces_text(review_db):
    first = await publish(review_db)
    update = await edit(review_db, first)
    public = await review_db.service.public_reviews(channel_id=1, teacher_id=first.teacher_id)
    assert public[0].body_text == "Первоначальный отзыв"
    card = await review_db.service.moderation_card(channel_id=1, request_id=update.id)
    assert card.request.kind == "update" and card.request.published_text == "Первоначальный отзыв"
    await review_db.service.reject(channel_id=1, request_id=update.id, moderator_id=900)
    assert (await review_db.service.public_reviews(channel_id=1, teacher_id=first.teacher_id))[
        0
    ].body_text == "Первоначальный отзыв"
    update = await edit(review_db, first, body="Одобренное изменение")
    await review_db.service.approve(channel_id=1, request_id=update.id, moderator_id=900)
    public = await review_db.service.public_reviews(channel_id=1, teacher_id=first.teacher_id)
    assert len(public) == 1 and public[0].body_text == "Одобренное изменение"
    assert public[0].id == first.review_id


async def test_foreign_owner_or_channel_cannot_edit_withdraw_or_delete(review_db):
    first = await publish(review_db)
    for channel, author in [(1, 456), (2, 123)]:
        with pytest.raises(TeacherReviewError) as error:
            await review_db.service.submit(
                channel_id=channel,
                author_id=author,
                teacher_id=first.teacher_id,
                review_id=first.review_id,
                body_text="Чужая правка",
                idempotency_key=uuid4().hex,
            )
        assert error.value.code == "not_found"
        with pytest.raises(TeacherReviewError):
            await review_db.service.delete_own_review(
                channel_id=channel, review_id=first.review_id, author_id=author
            )
    pending = await edit(review_db, first)
    with pytest.raises(TeacherReviewError):
        await review_db.service.withdraw(channel_id=1, request_id=pending.id, author_id=456)
    assert await review_db.service.my_requests(channel_id=1, author_id=456) == []


async def test_delete_withdraws_update_and_stale_approval_cannot_restore(review_db):
    first = await publish(review_db)
    pending = await edit(review_db, first)
    await review_db.service.delete_own_review(channel_id=1, review_id=first.review_id, author_id=123)
    stale = await review_db.service.approve(channel_id=1, request_id=pending.id, moderator_id=900)
    assert stale.status == "withdrawn" and stale.is_deleted
    assert await review_db.service.public_reviews(channel_id=1, teacher_id=first.teacher_id) == []
    await review_db.service.delete_own_review(channel_id=1, review_id=first.review_id, author_id=123)
    async with review_db.sessions() as session:
        assert await session.scalar(select(TeacherReviewQuota.submission_count)) == 2


async def test_deleted_review_can_be_resubmitted_without_second_review_row(review_db):
    first = await publish(review_db)
    await review_db.service.delete_own_review(channel_id=1, review_id=first.review_id, author_id=123)
    new = await review_db.service.submit(
        channel_id=1,
        author_id=123,
        teacher_id=first.teacher_id,
        body_text="Новый вариант",
        idempotency_key=uuid4().hex,
    )
    new = await review_db.service.approve(channel_id=1, request_id=new.id, moderator_id=900)
    assert new.review_id == first.review_id
    async with review_db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(TeacherReview)) == 1


async def test_confirmation_replay_and_opposite_moderation_are_idempotent(review_db):
    first = await submit(review_db, key="confirmation")
    again = await submit(review_db, key="confirmation")
    assert first.id == again.id
    with pytest.raises(TeacherReviewError) as error:
        await submit(review_db, key="confirmation", body="Другой текст")
    assert error.value.code == "confirmation_conflict"
    approved = await review_db.service.approve(channel_id=1, request_id=first.id, moderator_id=900)
    replay = await submit(review_db, key="confirmation")
    assert replay.id == first.id and replay.status == "approved"
    rejected = await review_db.service.reject(channel_id=1, request_id=first.id, moderator_id=901)
    assert rejected.status == "approved" and rejected.review_id == approved.review_id
    async with review_db.sessions() as session:
        assert await session.scalar(select(TeacherReviewQuota.submission_count)) == 1
        assert await session.scalar(select(func.count()).select_from(TeacherReviewEvent)) == 2


async def test_concurrent_confirmation_counts_once(review_db):
    results = await asyncio.gather(*(submit(review_db, key="same") for _ in range(8)))
    assert len({row.id for row in results}) == 1
    assert await review_db.service.pending_count(channel_id=1) == 1
    async with review_db.sessions() as session:
        assert await session.scalar(select(TeacherReviewQuota.submission_count)) == 1


async def test_concurrent_author_pending_duplicate_counts_once(review_db):
    results = await asyncio.gather(*(submit(review_db) for _ in range(8)), return_exceptions=True)
    assert sum(not isinstance(row, Exception) for row in results) == 1
    assert all(row.code == "pending_exists" for row in results if isinstance(row, Exception))
    async with review_db.sessions() as session:
        assert await session.scalar(select(TeacherReviewQuota.submission_count)) == 1


async def test_concurrent_approvals_share_teacher_and_approve_each_request_once(review_db):
    first, second = await asyncio.gather(submit(review_db, author=123), submit(review_db, author=456))
    approved = await asyncio.gather(
        *(
            review_db.service.approve(channel_id=1, request_id=row.id, moderator_id=900 + offset)
            for row in (first, second)
            for offset in range(3)
        )
    )
    assert len({row.teacher_id for row in approved}) == 1
    async with review_db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Teacher)) == 1
        assert await session.scalar(select(func.count()).select_from(TeacherReview)) == 2
        assert await session.scalar(select(func.count()).select_from(TeacherReviewEvent)) == 4


async def test_concurrent_daily_limit_and_rejected_withdrawn_requests_still_count(review_db):
    # Every successful request is rejected/withdrawn so a new submission is valid.
    for index in range(19):
        row = await submit(review_db, key=f"initial-{index}")
        if index % 2:
            await review_db.service.withdraw(channel_id=1, request_id=row.id, author_id=123)
        else:
            await review_db.service.reject(channel_id=1, request_id=row.id, moderator_id=900)
    results = await asyncio.gather(
        *(
            submit(review_db, name=f"Иванов Иван Иванович{suffix}", key=f"last-{index}")
            for index, suffix in enumerate(["а", "б", "в", "г", "д", "е"])
        ),
        return_exceptions=True,
    )
    assert sum(not isinstance(row, Exception) for row in results) == 1
    assert all(row.code == "daily_limit" for row in results if isinstance(row, Exception))
    async with review_db.sessions() as session:
        assert await session.scalar(select(TeacherReviewQuota.submission_count)) == 20
        assert await session.scalar(select(func.count()).select_from(TeacherReviewRequest)) == 20


async def test_quota_uses_moscow_day_and_is_independent_per_channel(review_db):
    db = review_db
    db.clock.now = datetime(2026, 10, 25, 20, 59, 59, tzinfo=timezone.utc)
    first = await submit(db)
    await db.service.reject(channel_id=1, request_id=first.id, moderator_id=900)
    db.clock.now = datetime(2026, 10, 25, 21, 0, tzinfo=timezone.utc)
    await submit(db)
    await submit(db, channel=2)
    async with db.sessions() as session:
        rows = (
            await session.execute(
                select(
                    TeacherReviewQuota.channel_id, TeacherReviewQuota.day, TeacherReviewQuota.submission_count
                ).order_by(TeacherReviewQuota.channel_id, TeacherReviewQuota.day)
            )
        ).all()
    assert rows == [(1, date(2026, 10, 25), 1), (1, date(2026, 10, 26), 1), (2, date(2026, 10, 26), 1)]


async def test_updates_share_quota_and_invalid_actions_roll_it_back(review_db):
    first = await publish(review_db)
    pending = await edit(review_db, first)
    await review_db.service.withdraw(channel_id=1, request_id=pending.id, author_id=123)
    await edit(review_db, first)
    with pytest.raises(TeacherReviewError):
        await edit(review_db, first)
    async with review_db.sessions() as session:
        assert await session.scalar(select(TeacherReviewQuota.submission_count)) == 3


async def test_pending_duplicate_rejected_for_same_author_before_and_after_teacher_appears(review_db):
    first = await submit(review_db)
    with pytest.raises(TeacherReviewError) as error:
        await submit(review_db, name=NAME.upper())
    assert error.value.code == "pending_exists"
    other = await submit(review_db, author=456)
    other = await review_db.service.approve(channel_id=1, request_id=other.id, moderator_id=900)
    with pytest.raises(TeacherReviewError) as error:
        await review_db.service.submit(
            channel_id=1,
            author_id=123,
            teacher_id=other.teacher_id,
            body_text="Второй",
            idempotency_key=uuid4().hex,
        )
    assert error.value.code == "pending_exists"
    assert (
        await review_db.service.moderation_card(channel_id=1, request_id=first.id)
    ).request.teacher_id == other.teacher_id


async def test_local_and_global_bans_block_new_requests_and_approval(review_db):
    db = review_db
    pending = await submit(db)
    db.bans.add((123, -1001))
    with pytest.raises(TeacherReviewError) as error:
        await db.service.approve(channel_id=1, request_id=pending.id, moderator_id=900)
    assert error.value.code == "banned"
    with pytest.raises(TeacherReviewError):
        await submit(db, name=OTHER_NAME)
    await submit(db, channel=2)
    db.bans.add((456, 0))
    for channel in (1, 2):
        with pytest.raises(TeacherReviewError) as error:
            await submit(db, channel=channel, author=456)
        assert error.value.code == "banned"
    assert await db.service.pending_count(channel_id=1) == 1


async def test_ban_blocks_updates_but_owner_can_withdraw_or_delete(review_db):
    first = await publish(review_db)
    pending = await edit(review_db, first)
    review_db.bans.add((123, -1001))
    await review_db.service.withdraw(channel_id=1, request_id=pending.id, author_id=123)
    with pytest.raises(TeacherReviewError) as error:
        await edit(review_db, first)
    assert error.value.code == "banned"
    await review_db.service.delete_own_review(channel_id=1, review_id=first.review_id, author_id=123)


async def test_public_pagination_has_no_repeats_after_new_approval(review_db):
    first = await publish(review_db, author=100)
    for author in range(101, 107):
        row = await review_db.service.submit(
            channel_id=1,
            author_id=author,
            teacher_id=first.teacher_id,
            body_text=str(author),
            idempotency_key=uuid4().hex,
        )
        await review_db.service.approve(channel_id=1, request_id=row.id, moderator_id=900)
    page = await review_db.service.public_reviews(channel_id=1, teacher_id=first.teacher_id)
    assert len(page) == 5
    row = await review_db.service.submit(
        channel_id=1, author_id=108, teacher_id=first.teacher_id, body_text="new", idempotency_key=uuid4().hex
    )
    await review_db.service.approve(channel_id=1, request_id=row.id, moderator_id=900)
    next_page = await review_db.service.public_reviews(
        channel_id=1, teacher_id=first.teacher_id, before_id=page[-1].id
    )
    assert len(next_page) == 2
    assert not {row.id for row in page} & {row.id for row in next_page}
    assert await review_db.service.public_reviews(channel_id=2, teacher_id=first.teacher_id) == []


async def test_complaints_are_deduplicated_and_cannot_cross_channels(review_db):
    first = await publish(review_db)
    ids = await asyncio.gather(
        *(
            review_db.service.complain(channel_id=1, review_id=first.review_id, reporter_id=456)
            for _ in range(4)
        )
    )
    assert len(set(ids)) == 1
    with pytest.raises(TeacherReviewError):
        await review_db.service.complain(channel_id=2, review_id=first.review_id, reporter_id=456)
    async with review_db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(TeacherReviewComplaint)) == 1


async def test_database_rejects_cross_channel_and_duplicate_pending_rows(review_db):
    first = await publish(review_db)
    async with review_db.sessions() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                insert(TeacherReview).values(channel_id=2, teacher_id=first.teacher_id, author_id=456)
            )
            await session.commit()
    pending = await edit(review_db, first)
    async with review_db.sessions() as session:
        row = await session.get(TeacherReviewRequest, pending.id)
        copied = {
            column.name: getattr(row, column.name)
            for column in TeacherReviewRequest.__table__.columns
            if column.name != "id"
        }
        copied["idempotency_key"] = uuid4().hex
        with pytest.raises(IntegrityError):
            await session.execute(insert(TeacherReviewRequest).values(**copied))
            await session.commit()


async def test_long_review_is_preserved_in_full(review_db):
    body = "А<&>😀" * 1600
    row = await publish(review_db, body=body)
    public = await review_db.service.public_reviews(channel_id=1, teacher_id=row.teacher_id)
    assert public[0].body_text == body and len(public[0].body_text) == 8000


async def test_error_after_quota_increment_rolls_back_entire_submission(review_db):
    with pytest.raises(ValueError, match="Username"):
        await submit(review_db, author_username="x" * 65)
    async with review_db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(TeacherReviewQuota)) == 0
        assert await session.scalar(select(func.count()).select_from(TeacherReviewRequest)) == 0
        assert await session.scalar(select(func.count()).select_from(TeacherReviewEvent)) == 0


async def test_concurrent_opposite_decisions_keep_one_final_status(review_db):
    row = await submit(review_db)
    approved, rejected = await asyncio.gather(
        review_db.service.approve(channel_id=1, request_id=row.id, moderator_id=900),
        review_db.service.reject(channel_id=1, request_id=row.id, moderator_id=901),
    )
    assert approved.status == rejected.status
    async with review_db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(TeacherReviewEvent)) == 2
        count = await session.scalar(select(func.count()).select_from(TeacherReview))
        assert count == (1 if approved.status == "approved" else 0)


async def test_conflict_with_existing_published_review_supersedes_pending_create(review_db):
    row = await submit(review_db)
    # Simulates a pre-existing approved record discovered during reconciliation.
    async with review_db.sessions() as session, session.begin():
        teacher = Teacher(channel_id=1, full_name=NAME, normalized_name=normalize_teacher_name(NAME))
        session.add(teacher)
        await session.flush()
        session.add(
            TeacherReview(
                channel_id=1,
                teacher_id=teacher.id,
                author_id=123,
                published_text="Уже опубликовано",
                published_at=review_db.clock.now,
            )
        )
    result = await review_db.service.approve(channel_id=1, request_id=row.id, moderator_id=900)
    assert result.status == "superseded"
    public = await review_db.service.public_reviews(channel_id=1, teacher_id=result.teacher_id)
    assert len(public) == 1 and public[0].body_text == "Уже опубликовано"


async def test_default_ban_repository_receives_telegram_channel_id(review_db, monkeypatch):
    from unittest.mock import AsyncMock
    from src.core_database.database import CrudBannedUser

    check = AsyncMock(return_value=True)
    monkeypatch.setattr(CrudBannedUser, "is_user_banned", check)
    service = TeacherReviewService(review_db.sessions)
    with pytest.raises(TeacherReviewError) as error:
        await service.submit(
            channel_id=1, author_id=123, full_name=NAME, body_text="Текст", idempotency_key=uuid4().hex
        )
    assert error.value.code == "banned"
    check.assert_awaited_once_with(123, -1001)


async def test_failed_ban_lookup_does_not_accept_submission(review_db):
    async def unavailable(*_):
        raise ConnectionError("ban database unavailable")

    service = TeacherReviewService(review_db.sessions, ban_check=unavailable)
    with pytest.raises(ConnectionError):
        await service.submit(
            channel_id=1, author_id=123, full_name=NAME, body_text="Текст", idempotency_key=uuid4().hex
        )
    assert await review_db.service.pending_count(channel_id=1) == 0


async def test_database_rejects_complaint_for_another_channel(review_db):
    first = await publish(review_db)
    async with review_db.sessions() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                insert(TeacherReviewComplaint).values(
                    channel_id=2,
                    review_id=first.review_id,
                    reporter_id=456,
                    status="pending",
                )
            )
            await session.commit()


async def test_foreign_moderation_scope_and_pending_pagination(review_db):
    first = await submit(review_db)
    second = await submit(review_db, author=456)
    assert await review_db.service.pending_ids(channel_id=1, limit=1) == [first.id]
    assert await review_db.service.pending_ids(channel_id=1, after_id=first.id) == [second.id]
    for method in (review_db.service.approve, review_db.service.reject):
        with pytest.raises(TeacherReviewError) as error:
            await method(channel_id=2, request_id=first.id, moderator_id=900)
        assert error.value.code == "not_found"
    with pytest.raises(TeacherReviewError):
        await review_db.service.moderation_card(channel_id=2, request_id=first.id)


def migration_module(name="20261025_31_teacher_reviews"):
    path = Path(__file__).resolve().parents[1] / f"alembic/versions/{name}.py"
    spec = importlib.util.spec_from_file_location("teacher_reviews_migration", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_compiles_for_postgresql_and_only_adds_new_tables():
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer}
    )
    with Operations.context(context):
        migration_module().upgrade()
    sql = buffer.getvalue()
    assert "CREATE TABLE teachers" in sql
    assert "WHERE status = 'pending'" in sql
    assert "ALTER TABLE" not in sql and "UPDATE " not in sql and "DROP TABLE" not in sql
    assert sql.count("CREATE TABLE ") == 8


async def test_migration_roundtrip_matches_models_on_configured_database(review_db):
    async with review_db.engine.begin() as connection:

        def run(sync):
            migration = migration_module()
            EditorialBase.metadata.drop_all(sync, tables=TABLES)
            with Operations.context(MigrationContext.configure(sync)):
                migration.upgrade()
                migration_module("20261025_32_teacher_review_reminders").upgrade()
            inspector = inspect(sync)
            for table in TABLES:
                assert {column.name for column in table.columns} == {
                    column["name"] for column in inspector.get_columns(table.name)
                }
                assert {index.name for index in table.indexes} == {
                    index["name"]
                    for index in inspector.get_indexes(table.name)
                    if not index.get("duplicates_constraint")
                }
                assert {
                    constraint.name
                    for constraint in table.constraints
                    if constraint.__class__.__name__ == "UniqueConstraint"
                } == {constraint["name"] for constraint in inspector.get_unique_constraints(table.name)}

        await connection.run_sync(run)
    async with review_db.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Channel)) == 2
    published = await publish(review_db)
    assert published.status == "approved"


async def test_migration_upgrade_downgrade_preserves_unrelated_data(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'migration.db'}")
    try:
        async with engine.begin() as connection:
            await connection.execute(text("CREATE TABLE channels (id INTEGER PRIMARY KEY, title TEXT)"))
            await connection.execute(text("INSERT INTO channels VALUES (1, 'existing channel')"))
            await connection.execute(text("CREATE TABLE unrelated_posts (id INTEGER PRIMARY KEY, body TEXT)"))
            await connection.execute(text("INSERT INTO unrelated_posts VALUES (1, 'existing post')"))

            def run(sync):
                migration = migration_module()
                with Operations.context(MigrationContext.configure(sync)):
                    migration.upgrade()
                    reminders = migration_module("20261025_32_teacher_review_reminders")
                    reminders.upgrade()
                    assert {table.name for table in TABLES}.issubset(inspect(sync).get_table_names())
                    reminders.downgrade()
                    migration.downgrade()
                assert set(inspect(sync).get_table_names()) == {"channels", "unrelated_posts"}

            await connection.run_sync(run)
            assert await connection.scalar(text("SELECT body FROM unrelated_posts")) == "existing post"
            assert await connection.scalar(text("SELECT title FROM channels")) == "existing channel"
    finally:
        await engine.dispose()


def test_reminder_migration_compiles_for_postgresql_only_touching_reminders():
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer}
    )
    with Operations.context(context):
        migration_module("20261025_32_teacher_review_reminders").upgrade()
    sql = buffer.getvalue()
    assert "ADD COLUMN last_pending_count" in sql and "'skipped'" in sql
    assert "ALTER TABLE channels" not in sql and "CREATE TABLE" not in sql


async def test_reminder_migration_preserves_existing_delivery_records(review_db):
    async with review_db.engine.begin() as connection:

        def run(sync):
            migration = migration_module("20261025_32_teacher_review_reminders")
            with Operations.context(MigrationContext.configure(sync)):
                migration.downgrade()
                sync.execute(
                    text(
                        "INSERT INTO teacher_review_notifications "
                        "(channel_id, day, chat_id, message_id, state, created_at, updated_at) "
                        "VALUES (1, '2026-10-25', -10055, 77, 'sent', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    )
                )
                migration.upgrade()
                assert sync.scalar(text("SELECT message_id FROM teacher_review_notifications")) == 77
                assert (
                    sync.scalar(text("SELECT last_pending_count FROM teacher_review_notifications")) is None
                )
                sync.execute(text("UPDATE teacher_review_notifications SET state = 'skipped'"))
                migration.downgrade()
                assert sync.scalar(text("SELECT state FROM teacher_review_notifications")) == "failed"
                assert sync.scalar(text("SELECT message_id FROM teacher_review_notifications")) == 77
                migration.upgrade()

        await connection.run_sync(run)
