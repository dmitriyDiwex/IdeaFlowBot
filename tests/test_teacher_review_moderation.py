import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine
from telebot.types import Message

from src.core_database.database import CrudBannedUser
from src.core_database.models.banned_user import BannedUser
from src.core_database.models.db_helper import db_helper
from src.editorial.models.teacher_review import TeacherReviewComplaint, TeacherReviewEvent
from src.editorial.services.teacher_review_moderation import TeacherReviewModeratorActions
from src.editorial.services.teacher_review_service import TeacherReviewError
from src.master import MasterBot
from test_teacher_reviews import NAME, OTHER_NAME, publish, review_db, submit
from test_teacher_review_ui import private_reviews


class ModeratorClient:
    def __init__(self, client):
        self.client, self.subbot, self.db = client, client.subbot, client.db
        self.roles = {99: "administrator", 900: "administrator"}
        self.binding = -10055

    @property
    def screen(self):
        return self.client.screen

    async def command(self, *, user=900, chat=None, text="/teacher_reviews"):
        chat = self.binding if chat is None else chat
        message = Message.de_json(
            {
                "message_id": self.client.next_id(),
                "date": 0,
                "chat": {"id": chat, "type": "supergroup" if chat < 0 else "private"},
                "from": {"id": user, "is_bot": False, "first_name": "Moderator"},
                "text": text,
            }
        )
        await self.subbot.sup_bot.process_new_messages([message])

    async def click(self, action=None, *, data=None, user=900, chat=None):
        await self.client.click(
            data=data or "trm:" + action, user=user, chat_id=self.binding if chat is None else chat
        )

    async def first(self, suffix):
        button = next(button for button in self.client.buttons() if button.callback_data.endswith(suffix))
        await self.click(data=button.callback_data)


@pytest.fixture(params=["administrator", "member"])
async def moderator(private_reviews, tmp_path, monkeypatch, request):
    client = ModeratorClient(private_reviews)
    client.roles[900] = request.param
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'local-bans.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(BannedUser.__table__.create)
    monkeypatch.setattr(db_helper, "engine", engine)
    monkeypatch.setattr("src.worker.settings.moderators", set())
    monkeypatch.setattr("src.worker.settings.general_admin", 9999)

    async def bindings(_):
        return [client.binding]

    async def member(chat_id, user_id):
        return SimpleNamespace(status=client.roles.get(user_id, "member"), is_member=True)

    async def banned(user, channel):
        return (
            (user, channel) in client.db.bans
            or (user, 0) in client.db.bans
            or await CrudBannedUser.is_user_banned(user, channel)
        )

    client.subbot.admins_database = SimpleNamespace(get_chat_admin_rows=AsyncMock(side_effect=bindings))
    client.subbot.sup_bot.get_chat_member = AsyncMock(side_effect=member)
    client.db.service.ban_check = banned
    monkeypatch.setattr("src.worker.Utils.check_banned_user", AsyncMock(side_effect=banned))
    try:
        yield client
    finally:
        await engine.dispose()


async def test_queue_new_teacher_card_approval_and_stale_rejection(moderator):
    client = moderator
    pending = await submit(client.db, author_username="student")
    await client.command()
    assert "Ожидают проверки: 1" in client.screen["text"]
    await client.click("queue:0")
    assert NAME in client.screen["text"] and "Преподаватель: новый" in client.screen["text"]
    assert "@student" in client.screen["text"] and "Telegram ID: 123" in client.screen["text"]
    await client.first(":approve")
    assert "Одобрен" in client.screen["text"]
    await client.click(f"r:{pending.id}:reject")
    assert "Одобрен" in client.screen["text"]
    own = await client.db.service.my_request(channel_id=1, author_id=123, request_id=pending.id)
    assert own.status == "approved"
    public = await client.db.service.public_reviews(channel_id=1, teacher_id=own.teacher_id)
    assert len(public) == 1
    assert "author_id" not in public[0].__slots__


async def test_rejection_is_immediate_without_reason_prompt(moderator):
    row = await submit(moderator.db)
    await moderator.command()
    await moderator.click("queue:0")
    await moderator.first(":reject")
    assert "Отклонён" in moderator.screen["text"]
    assert "причин" not in moderator.screen["text"].lower()
    assert (
        await moderator.db.service.my_request(channel_id=1, author_id=123, request_id=row.id)
    ).status == "rejected"


async def test_similar_names_and_dynamic_existing_teacher_are_shown(moderator):
    published = await publish(moderator.db, author=456)
    row = await submit(moderator.db, name="Иванов Иван Ивановичч")
    await moderator.command()
    await moderator.click("queue:0")
    assert "Похожие ФИО" in moderator.screen["text"] and NAME in moderator.screen["text"]
    await moderator.first(":reject")
    old = await submit(moderator.db, author=123, name=OTHER_NAME)
    other = await submit(moderator.db, author=789, name=OTHER_NAME)
    await moderator.db.service.approve(channel_id=1, request_id=other.id, moderator_id=900)
    await moderator.click(f"r:{old.id}:part:0")
    assert "уже есть в каталоге" in moderator.screen["text"]


async def test_skip_wraps_queue_and_terminal_cards_offer_next(moderator):
    first = await submit(moderator.db)
    second = await submit(moderator.db, author=456)
    await moderator.command()
    await moderator.click("queue:0")
    assert f"Отзыв №{first.id}" in moderator.screen["text"]
    await moderator.first(":skip")
    assert f"Отзыв №{second.id}" in moderator.screen["text"]
    await moderator.first(":skip")
    assert f"Отзыв №{first.id}" in moderator.screen["text"]
    await moderator.first(":reject")
    await moderator.first(":next")
    assert f"Отзыв №{second.id}" in moderator.screen["text"]


async def test_changes_show_old_and_proposed_text_and_approve_only_once(moderator):
    published = await publish(moderator.db, body="Старый опубликованный текст")
    row = await moderator.db.service.submit(
        channel_id=1,
        author_id=123,
        teacher_id=published.teacher_id,
        review_id=published.review_id,
        body_text="Предлагаемый новый текст",
        idempotency_key="edit",
    )
    await moderator.command()
    await moderator.click("queue:0")
    assert "Старый опубликованный текст" in moderator.screen["text"]
    assert "Предлагаемый новый текст" in moderator.screen["text"]
    await moderator.first(":approve")
    await moderator.click(f"r:{row.id}:approve")
    public = await moderator.db.service.public_reviews(channel_id=1, teacher_id=published.teacher_id)
    assert len(public) == 1 and public[0].body_text == "Предлагаемый новый текст"


async def test_long_cards_keep_full_name_author_and_entire_text(moderator):
    body = "😀<&>Занятия" * 700
    row = await submit(moderator.db, body=body)
    await moderator.command()
    await moderator.click("queue:0")
    pieces = []
    while True:
        text = moderator.screen["text"].split("\n\n", 1)[1]
        pieces.append(text.rsplit("\n\nЧасть ", 1)[0])
        following = [button for button in moderator.client.buttons() if button.text == "Продолжение текста →"]
        if not following:
            break
        await moderator.click(data=following[0].callback_data)
    combined = "".join(pieces)
    assert "Telegram ID: 123" in combined and combined.endswith(body)


@pytest.mark.parametrize("status", ["left", "kicked"])
async def test_nonmember_unbound_chat_private_and_wrong_bot_command_are_denied(moderator, status):
    moderator.roles[902] = status
    await submit(moderator.db, body="Текст только для модератора")
    for user, chat in [(902, -10055), (900, -10066), (123, 123)]:
        before = len(moderator.client.screens)
        await moderator.command(user=user, chat=chat)
        assert len(moderator.client.screens) == before
    await moderator.command(text="/teacher_reviews@another_bot")
    assert len(moderator.client.screens) == 0
    await moderator.command()
    before = len(moderator.client.screens)
    await moderator.click("queue:0", user=902)
    assert len(moderator.client.screens) == before
    assert "Нет доступа" in moderator.subbot.sup_bot.answer_callback_query.await_args.kwargs["text"]


@pytest.mark.parametrize("status", ["left", "kicked"])
async def test_authorization_rechecks_membership_and_binding_on_every_action(moderator, status):
    row = await submit(moderator.db)
    await moderator.command()
    await moderator.click("queue:0")
    moderator.roles[900] = status
    await moderator.first(":approve")
    assert (
        await moderator.db.service.my_request(channel_id=1, author_id=123, request_id=row.id)
    ).status == "pending"
    moderator.roles[900] = "member"
    moderator.binding = -10066
    await moderator.click(f"r:{row.id}:approve", chat=-10055)
    assert (
        await moderator.db.service.my_request(channel_id=1, author_id=123, request_id=row.id)
    ).status == "pending"
    await moderator.click(f"r:{row.id}:approve", chat=-10066)
    assert (
        await moderator.db.service.my_request(channel_id=1, author_id=123, request_id=row.id)
    ).status == "approved"


async def test_foreign_channel_request_cannot_be_moderated(moderator):
    other = await submit(moderator.db, channel=2)
    await moderator.command()
    await moderator.click(f"r:{other.id}:approve")
    assert "Заявка не найдена" in moderator.screen["text"]
    assert await moderator.db.service.pending_count(channel_id=2) == 1


async def test_ban_is_local_rejects_current_request_and_blocks_other_pending_approval(moderator):
    first = await submit(moderator.db)
    second = await submit(moderator.db, name=OTHER_NAME)
    await moderator.command()
    await moderator.click("queue:0")
    await moderator.first(":ban")
    assert await CrudBannedUser.is_user_banned(123, -1001)
    assert not await CrudBannedUser.is_user_banned(123, -1002)
    assert (
        await moderator.db.service.my_request(channel_id=1, author_id=123, request_id=first.id)
    ).status == "rejected"
    await moderator.click(f"r:{second.id}:approve")
    assert "Автор отзыва заблокирован" in moderator.screen["text"]
    await submit(moderator.db, channel=2)
    # Old ban buttons must not ban an author again after a deliberate unban.
    await CrudBannedUser.delete_banned_user({"id_user": 123, "id_channel": -1001})
    await moderator.click(f"r:{first.id}:ban")
    assert not await CrudBannedUser.is_user_banned(123, -1001)


async def test_old_ban_button_after_approval_does_not_ban(moderator):
    row = await publish(moderator.db)
    await moderator.command()
    await moderator.click(f"r:{row.id}:ban")
    assert not await CrudBannedUser.is_user_banned(123, -1001)
    assert "Одобрен" in moderator.screen["text"]


async def test_ban_intent_blocks_approval_before_legacy_write_and_recovers(moderator, monkeypatch):
    row = await submit(moderator.db)
    writer = AsyncMock(side_effect=ConnectionError("legacy unavailable"))
    actions = TeacherReviewModeratorActions(moderator.db.service, bot_id=99, ban_writer=writer)
    with pytest.raises(ConnectionError):
        await actions.ban(channel_id=1, request_id=row.id, moderator_id=900)
    assert not await CrudBannedUser.is_user_banned(123, -1001)
    with pytest.raises(TeacherReviewError) as error:
        await moderator.db.service.approve(channel_id=1, request_id=row.id, moderator_id=901)
    assert error.value.code == "banned"
    with pytest.raises(TeacherReviewError):
        await submit(moderator.db, name=OTHER_NAME)
    await moderator.subbot.teacher_reviews_tick()
    assert await CrudBannedUser.is_user_banned(123, -1001)
    assert (
        await moderator.db.service.my_request(channel_id=1, author_id=123, request_id=row.id)
    ).status == "rejected"
    assert await moderator.db.service.pending_local_bans(channel_id=1) == []


async def test_ban_retry_after_legacy_commit_and_review_finalize_failure(moderator, monkeypatch):
    row = await submit(moderator.db)
    original = moderator.db.service.complete_local_ban
    monkeypatch.setattr(
        moderator.db.service,
        "complete_local_ban",
        AsyncMock(side_effect=ConnectionError("reviews unavailable")),
    )
    actions = moderator.subbot.teacher_review_moderator_ui.actions
    with pytest.raises(ConnectionError):
        await actions.ban(channel_id=1, request_id=row.id, moderator_id=900)
    assert await CrudBannedUser.is_user_banned(123, -1001)
    monkeypatch.setattr(moderator.db.service, "complete_local_ban", original)
    await actions.recover_bans(channel_id=1)
    async with db_helper.engine.connect() as connection:
        assert await connection.scalar(select(func.count()).select_from(BannedUser)) == 1
    async with moderator.db.sessions() as session:
        assert (
            await session.scalar(
                select(func.count())
                .select_from(TeacherReviewEvent)
                .where(TeacherReviewEvent.action == "banned")
            )
            == 1
        )


async def test_complaint_hiding_closes_all_reports_and_cannot_be_undone_by_edit(moderator):
    first = await publish(moderator.db)
    complaint = await moderator.db.service.complain(channel_id=1, review_id=first.review_id, reporter_id=456)
    await moderator.db.service.complain(channel_id=1, review_id=first.review_id, reporter_id=789)
    await moderator.command()
    await moderator.click("complaints:0")
    assert "Telegram ID автора: 123" in moderator.screen["text"]
    await moderator.first(":hide")
    assert "Закрыта" in moderator.screen["text"]
    assert await moderator.db.service.complaint_count(channel_id=1) == 0
    assert await moderator.db.service.public_reviews(channel_id=1, teacher_id=first.teacher_id) == []
    update = await moderator.db.service.submit(
        channel_id=1,
        author_id=123,
        teacher_id=first.teacher_id,
        review_id=first.review_id,
        body_text="Новая версия",
        idempotency_key="hidden-edit",
    )
    await moderator.db.service.approve(channel_id=1, request_id=update.id, moderator_id=900)
    assert await moderator.db.service.public_reviews(channel_id=1, teacher_id=first.teacher_id) == []


async def test_closing_complaint_does_not_hide_review_and_stale_hide_is_ignored(moderator):
    first = await publish(moderator.db)
    complaint = await moderator.db.service.complain(channel_id=1, review_id=first.review_id, reporter_id=456)
    await moderator.command()
    await moderator.click("complaints:0")
    await moderator.first(":close")
    await moderator.click(f"c:{complaint}:hide")
    assert len(await moderator.db.service.public_reviews(channel_id=1, teacher_id=first.teacher_id)) == 1


async def test_full_private_submission_reminder_moderation_edit_and_local_ban(moderator):
    moderator.db.clock.now = datetime(2026, 10, 25, 2, tzinfo=timezone.utc)
    private = moderator.client
    await private.new_preview(body="Первый отзыв из личного диалога")
    await private.click("confirm")
    await moderator.subbot.teacher_reviews_tick()
    assert "Ожидают проверки: 1" in moderator.screen["text"]
    await moderator.click("queue:0")
    await moderator.first(":approve")
    notifications = [
        call
        for call in moderator.subbot.sup_bot.edit_message_text.await_args_list
        if "Ожидают проверки: 0" in call.kwargs["text"]
    ]
    assert notifications
    await private.read_teacher()
    assert "Первый отзыв из личного диалога" in private.screen["text"]
    assert "Telegram ID" not in private.screen["text"]
    await private.click("menu")
    await private.click("mine")
    await private.first("own:")
    await private.click("change")
    await private.send("Изменение через личный диалог")
    await private.click("confirm")
    await moderator.command()
    await moderator.click("queue:0")
    await moderator.first(":reject")
    await private.send("/reviews")
    await private.click("mine")
    assert "отклонён" in private.screen["text"]
    await private.start_write()
    await private.click("new")
    await private.send(OTHER_NAME)
    await private.send("Второй отзыв")
    await private.click("confirm")
    await moderator.command()
    await moderator.click("queue:0")
    await moderator.first(":ban")
    await private.click(data="tr:root:suggest")
    await private.send("Обычная предложка после бана")
    assert private.screen["text"] == "Вы заблокированы"
    moderator.subbot._process_single_submission.assert_not_awaited()
    assert not await CrudBannedUser.is_user_banned(123, -1002)


async def test_failed_counter_refresh_does_not_undo_moderation(moderator, monkeypatch):
    row = await submit(moderator.db)
    await moderator.command()
    await moderator.click("queue:0")
    monkeypatch.setattr(
        moderator.subbot.teacher_review_moderator_ui,
        "on_queue_change",
        AsyncMock(side_effect=ConnectionError("reminder unavailable")),
    )
    await moderator.first(":approve")
    assert "Одобрен" in moderator.screen["text"]
    assert (
        await moderator.db.service.my_request(channel_id=1, author_id=123, request_id=row.id)
    ).status == "approved"


@pytest.mark.parametrize(
    ("status", "is_member", "allowed"),
    [
        ("member", True, True),
        ("administrator", True, True),
        ("creator", True, True),
        ("restricted", True, True),
        ("restricted", False, False),
        ("left", False, False),
        ("kicked", False, False),
    ],
)
async def test_access_depends_on_current_chat_membership(moderator, status, is_member, allowed):
    original_member = moderator.subbot.sup_bot.get_chat_member

    async def member(chat_id, user_id):
        if user_id == 901:
            return SimpleNamespace(status=status, is_member=is_member)
        return await original_member(chat_id=chat_id, user_id=user_id)

    moderator.subbot.sup_bot.get_chat_member = AsyncMock(side_effect=member)
    assert await moderator.subbot._teacher_review_moderator_allowed(moderator.binding, 901) is allowed


@pytest.mark.parametrize("user", [901, 9999])
async def test_configured_moderator_or_general_admin_must_still_be_a_member(moderator, monkeypatch, user):
    monkeypatch.setattr("src.worker.settings.moderators", {901})
    await moderator.command(user=user)
    assert "Ожидают проверки" in moderator.screen["text"]
    before = len(moderator.client.screens)
    moderator.roles[user] = "left"
    await moderator.click("queue:0", user=user)
    assert len(moderator.client.screens) == before


async def test_concurrent_local_ban_upserts_keep_one_legacy_record(moderator):
    results = await asyncio.gather(*(CrudBannedUser.add_local_ban(123, -1001, 99) for _ in range(8)))
    assert sum(results) == 1
    assert await CrudBannedUser.is_user_banned(123, -1001)
    assert not await CrudBannedUser.is_user_banned(123, -1002)


async def test_scheduler_starts_once_stops_cleanly_and_isolates_bot_failures():
    master = MasterBot.__new__(MasterBot)
    good = SimpleNamespace(teacher_reviews_tick=AsyncMock())
    bad = SimpleNamespace(teacher_reviews_tick=AsyncMock(side_effect=ConnectionError("offline")))
    master.bots_work = [good, bad]
    await master._teacher_reviews_tick()
    good.teacher_reviews_tick.assert_awaited_once()
    master._start_teacher_reviews_scheduler()
    first = master.teacher_reviews_task
    master._start_teacher_reviews_scheduler()
    assert first is master.teacher_reviews_task
    await asyncio.sleep(0)
    await master._stop_teacher_reviews_scheduler()
    assert master.teacher_reviews_task is None and first.done()
