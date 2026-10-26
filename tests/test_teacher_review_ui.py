"""Exercise private review flows through the real SubBot handler registration."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from telebot.async_telebot import AsyncTeleBot
from telebot.types import CallbackQuery, Message

from src.editorial.models.teacher_review import TeacherReviewQuota
from src.editorial.services.teacher_review_dialogs import StaleTeacherReviewDialog, TeacherReviewDialogs
from src.editorial.services.teacher_review_service import MOSCOW
from src.teacher_review_markups import review_preview, review_text_parts
from src.teacher_review_ui import TeacherReviewUI
from src.worker import SubBot
from test_teacher_reviews import NAME, OTHER_NAME, publish, review_db, submit


class PrivateReviewClient:
    def __init__(self, subbot, db):
        self.subbot, self.db = subbot, db
        self.number = 0
        self.screens = []

    def next_id(self):
        self.number += 1
        return self.number

    async def show(self, chat_id, text, **kwargs):
        assert len(text.encode("utf-16-le")) // 2 <= 4096
        row = dict(chat_id=chat_id, text=text, **kwargs)
        row.setdefault("message_id", self.next_id())
        self.screens.append(row)
        return SimpleNamespace(message_id=row["message_id"])

    @property
    def screen(self):
        return self.screens[-1]

    def buttons(self):
        markup = self.screen.get("reply_markup")
        return [button for row in markup.keyboard for button in row] if markup else []

    def callback_data(self, action):
        return next(
            button.callback_data
            for button in self.buttons()
            if button.callback_data.split(":", 2)[2] == action
        )

    async def send(self, text=None, *, user=123, reply=None, photo=False):
        payload = {
            "message_id": self.next_id(),
            "date": 0,
            "chat": {"id": user, "type": "private"},
            "from": {"id": user, "is_bot": False, "first_name": "Student", "username": "student"},
        }
        if photo:
            payload["photo"] = [{"file_id": "file", "file_unique_id": "unique", "width": 1, "height": 1}]
        else:
            payload["text"] = text
        if reply:
            payload["reply_to_message"] = self.telegram_screen(reply)
        message = Message.de_json(payload)
        await self.subbot.sup_bot.process_new_messages([message])
        return message

    @staticmethod
    def telegram_screen(screen):
        return {
            "message_id": screen["message_id"],
            "date": 0,
            "chat": {"id": screen["chat_id"], "type": "private"},
            "from": {"id": 99, "is_bot": True, "first_name": "Bot"},
            "text": screen["text"],
            "reply_markup": screen["reply_markup"].to_dict() if screen.get("reply_markup") else {},
        }

    async def click(self, action=None, *, data=None, user=123, chat_id=None):
        screen = dict(self.screen)
        screen["chat_id"] = user if chat_id is None else chat_id
        message = self.telegram_screen(screen)
        if chat_id is not None and chat_id < 0:
            message["chat"]["type"] = "supergroup"
        call = CallbackQuery.de_json(
            {
                "id": str(self.next_id()),
                "from": {"id": user, "is_bot": False, "first_name": "Student", "username": "student"},
                "message": message,
                "chat_instance": "test",
                "data": data or self.callback_data(action),
            }
        )
        await self.subbot.sup_bot.process_new_callback_query([call])

    async def first(self, prefix):
        action = next(
            button.callback_data.split(":", 2)[2]
            for button in self.buttons()
            if button.callback_data.split(":", 2)[2].startswith(prefix)
        )
        await self.click(action)

    async def start_write(self):
        await self.send("/start")
        await self.click("reviews")
        await self.click("write")

    async def new_preview(self, body="Отзыв о занятиях", name=NAME):
        await self.start_write()
        await self.send("неизвестный преподаватель")
        await self.click("new")
        await self.send(name)
        await self.send(body)

    async def read_teacher(self, query="Иванов"):
        await self.send("/reviews")
        await self.click("find")
        await self.send(query)
        await self.first("pick:")
        await self.click("read")


@pytest.fixture
async def private_reviews(review_db, monkeypatch):
    subbot = SubBot.__new__(SubBot)
    subbot.bot_info = SimpleNamespace(id=99, username="suggest_bot")
    subbot.channel_id, subbot.channel_username = -1001, "@Overheard"
    subbot.hello_msg, subbot.ban_usr_msg = "Привет! Выберите действие.", "Вы заблокированы"
    subbot.users_data = {123, 456}
    subbot.chat_suggest = -10055
    subbot.user_database = SimpleNamespace(insert_user=AsyncMock())
    subbot.sup_bot = AsyncTeleBot("1:test")
    client = PrivateReviewClient(subbot, review_db)
    subbot.sup_bot.send_message = AsyncMock(side_effect=client.show)
    subbot.sup_bot.edit_message_text = AsyncMock(side_effect=client.show)
    subbot.sup_bot.answer_callback_query = AsyncMock()
    subbot.sup_bot.get_chat_member = AsyncMock(return_value=SimpleNamespace(status="member"))
    subbot._refresh_chat_suggest = AsyncMock(return_value=-10055)
    subbot._process_single_submission = AsyncMock()
    subbot._queue_media_group = AsyncMock()

    async def banned(user, channel):
        return (user, channel) in review_db.bans or (user, 0) in review_db.bans

    monkeypatch.setattr("src.worker.Utils.check_banned_user", AsyncMock(side_effect=banned))
    subbot.teacher_review_ui = TeacherReviewUI(
        bot=subbot.sup_bot,
        bot_id=99,
        tg_channel_id=-1001,
        service=review_db.service,
        dialogs=TeacherReviewDialogs(review_db.sessions, clock=lambda: review_db.clock.now),
        write_guard=subbot._teacher_review_write_allowed,
        hello_text=subbot.hello_msg,
    )
    await subbot._SubBot__setup_handlers()
    yield client


@pytest.mark.parametrize("length", [199, 200, 201])
def test_preview_boundary(length):
    value = "x" * length
    assert review_preview(value) == (value if length <= 200 else value[:200] + "…")


def test_parts_are_lossless_and_obey_utf16_limit():
    value = "А<&>😀" * 1600
    parts = review_text_parts(value)
    assert "".join(parts) == value
    assert all(len(part.encode("utf-16-le")) // 2 <= 3000 for part in parts)


async def test_main_menu_and_ordinary_submission_still_work(private_reviews):
    client = private_reviews
    await client.send("/start")
    assert [button.text for button in client.buttons()] == [
        "✉️ Написать в предложку",
        "🎓 Отзывы на преподавателей",
    ]
    message = await client.send("Обычное сообщение")
    client.subbot._process_single_submission.assert_awaited_once_with(message)
    await client.click("reviews")
    await client.send("Этот текст внутри раздела")
    assert client.subbot._process_single_submission.await_count == 1
    await client.click("home")
    message = await client.send("Снова предложка")
    assert client.subbot._process_single_submission.await_count == 2


async def test_new_teacher_full_flow_never_enters_suggestion_queue(private_reviews):
    client = private_reviews
    await client.new_preview(body="Мой отзыв <b>текст</b> & без форматирования")
    assert "Предпросмотр" in client.screen["text"]
    assert client.screen["parse_mode"] is None
    assert await client.db.service.pending_count(channel_id=1) == 0
    await client.click("confirm")
    assert "Заявка принята" in client.screen["text"]
    own = await client.db.service.my_requests(channel_id=1, author_id=123)
    assert len(own) == 1 and own[0].full_name == NAME and own[0].is_new_teacher
    assert own[0].author_username == "student"
    assert await client.db.service.search_teachers(channel_id=1, query="Иванов") == []
    client.subbot._process_single_submission.assert_not_awaited()
    client.subbot._queue_media_group.assert_not_awaited()


async def test_search_existing_teacher_and_no_duplicate_new_name(private_reviews):
    client = private_reviews
    published = await publish(client.db, author=900, name=OTHER_NAME)
    await client.start_write()
    await client.click("new")
    await client.send(" ПЕТРОВ Петр Петрович ")
    assert "Преподаватель уже есть в каталоге" in client.screen["text"]
    current = await client.subbot.teacher_review_ui.dialogs.get(99, 123)
    assert current.state == "search"
    await client.send("Петр")
    assert OTHER_NAME in client.screen["text"]
    await client.first("pick:")
    assert "Напишите отзыв" in client.screen["text"]
    await client.send("Спасибо за объяснения")
    await client.click("confirm")
    own = await client.db.service.my_requests(channel_id=1, author_id=123)
    assert own[0].teacher_id == published.teacher_id and not own[0].is_new_teacher


async def test_invalid_short_name_preserves_name_prompt(private_reviews):
    client = private_reviews
    await client.start_write()
    await client.click("new")
    await client.send("Иванов И. И.")
    assert "полное ФИО" in client.screen["text"]
    assert (await client.subbot.teacher_review_ui.dialogs.get(99, 123)).state == "new_name"
    await client.send(NAME)
    assert "Напишите отзыв" in client.screen["text"]


async def test_old_preview_cannot_send_replaced_draft_and_double_click_counts_once(private_reviews):
    client = private_reviews
    await client.new_preview(body="Первый вариант")
    stale = client.callback_data("confirm")
    await client.send("Второй вариант")
    await client.click(data=stale)
    assert "устарела" in client.screen["text"]
    assert await client.db.service.pending_count(channel_id=1) == 0
    await client.click("resume")
    assert "Второй вариант" in client.screen["text"]
    confirm = client.callback_data("confirm")
    await client.click(data=confirm)
    await client.click(data=confirm)
    own = await client.db.service.my_requests(channel_id=1, author_id=123)
    assert len(own) == 1 and own[0].body_text == "Второй вариант"
    async with client.db.sessions() as session:
        assert await session.scalar(select(TeacherReviewQuota.submission_count)) == 1


async def test_preview_text_can_be_changed_without_spending_quota(private_reviews):
    client = private_reviews
    await client.new_preview()
    await client.click("edit_text")
    assert "Напишите отзыв" in client.screen["text"]
    await client.send("Исправленный текст")
    assert "Исправленный текст" in client.screen["text"]
    assert await client.db.service.pending_count(channel_id=1) == 0


async def test_restart_resumes_persistent_draft(private_reviews):
    client = private_reviews
    await client.new_preview(body="Сохранённый черновик")
    old = client.subbot.teacher_review_ui
    # Reconstruct controller state, as after restarting/re-registering the bot.
    fresh = TeacherReviewUI(
        bot=client.subbot.sup_bot,
        bot_id=99,
        tg_channel_id=-1001,
        service=client.db.service,
        dialogs=TeacherReviewDialogs(client.db.sessions, clock=lambda: client.db.clock.now),
        write_guard=client.subbot._teacher_review_write_allowed,
    )
    assert await fresh.handle_message(
        Message.de_json(
            {
                "message_id": client.next_id(),
                "date": 0,
                "chat": {"id": 123, "type": "private"},
                "from": {"id": 123, "is_bot": False, "first_name": "Student"},
                "text": "После перезапуска",
            }
        )
    )
    assert "После перезапуска" in client.screen["text"]
    assert old is not fresh
    client.subbot._process_single_submission.assert_not_awaited()


async def test_expiry_cancel_and_reply_to_old_screen_do_not_forward_drafts(private_reviews):
    client = private_reviews
    await client.new_preview()
    old_screen = dict(client.screen)
    client.db.clock.now += timedelta(minutes=31)
    await client.send("Текст после истечения срока")
    assert "Время ожидания истекло" in client.screen["text"]
    await client.send("/cancel")
    assert "отменено" in client.screen["text"]
    await client.send("Ещё один текст")
    client.subbot._process_single_submission.assert_not_awaited()
    await client.click("home")
    await client.send("Ответ на прежний отзыв", reply=old_screen)
    client.subbot._process_single_submission.assert_not_awaited()
    assert "ответ на экран отзывов" in client.screen["text"]
    await client.click("suggest")
    await client.send("Теперь обычная предложка")
    client.subbot._process_single_submission.assert_awaited_once()


async def test_media_and_private_replies_in_review_mode_are_consumed(private_reviews):
    client = private_reviews
    await client.start_write()
    await client.click("new")
    prompt = dict(client.screen)
    await client.send(NAME, reply=prompt)
    assert "Напишите отзыв" in client.screen["text"]
    await client.send(photo=True)
    assert "отправьте текст" in client.screen["text"]
    await client.send("Содержательный отзыв", reply=client.screen)
    assert "Предпросмотр" in client.screen["text"]
    client.subbot._queue_media_group.assert_not_awaited()
    client.subbot._process_single_submission.assert_not_awaited()


async def test_database_failure_is_fail_closed_for_private_input(private_reviews, monkeypatch):
    client = private_reviews
    await client.start_write()
    dialogs = client.subbot.teacher_review_ui.dialogs
    original = dialogs.get
    monkeypatch.setattr(dialogs, "get", AsyncMock(side_effect=ConnectionError("unavailable")))
    await client.send("ФИО или текст черновика")
    assert "Текст не отправлен в предложку" in client.screen["text"]
    client.subbot._process_single_submission.assert_not_awaited()
    monkeypatch.setattr(dialogs, "get", original)
    await client.click("resume")
    assert "Найдите преподавателя" in client.screen["text"]


async def test_uncertain_commit_recovery_reuses_confirmation_even_after_expiry(private_reviews, monkeypatch):
    client = private_reviews
    await client.new_preview()
    original = client.db.service.submit
    attempts = 0

    async def ambiguous(**kwargs):
        nonlocal attempts
        result = await original(**kwargs)
        attempts += 1
        if attempts == 1:
            raise ConnectionError("response lost after commit")
        return result

    monkeypatch.setattr(client.db.service, "submit", ambiguous)
    await client.click("confirm")
    assert await client.db.service.pending_count(channel_id=1) == 1
    assert (await client.subbot.teacher_review_ui.dialogs.get(99, 123)).state == "submitting"
    client.db.clock.now += timedelta(hours=1)
    await client.click("resume")
    assert "Подтверждение отправки" in client.screen["text"]
    await client.click("confirm")
    assert "Заявка принята" in client.screen["text"]
    async with client.db.sessions() as session:
        assert await session.scalar(select(TeacherReviewQuota.submission_count)) == 1


async def test_public_five_previews_paging_and_full_review_return(private_reviews):
    client = private_reviews
    first = await publish(client.db, author=900, body="Первый короткий отзыв")
    for author in range(901, 907):
        row = await client.db.service.submit(
            channel_id=1,
            author_id=author,
            teacher_id=first.teacher_id,
            body_text=f"{author}: " + "x" * 230,
            idempotency_key=str(author),
        )
        await client.db.service.approve(channel_id=1, request_id=row.id, moderator_id=900)
    await client.read_teacher()
    public_screen = dict(client.screen)
    open_buttons = [button for button in client.buttons() if ":open:" in button.callback_data]
    assert len(open_buttons) == 5
    assert "x" * 200 not in public_screen["text"]  # prefix counts towards the 200-character preview
    assert "…" in public_screen["text"]
    oldest_anchor = next(
        button.callback_data.split(":", 2)[2]
        for button in client.buttons()
        if ":older:" in button.callback_data
    )
    await client.first("open:")
    assert "x" * 230 in client.screen["text"]
    assert "student" not in client.screen["text"] and client.screen["parse_mode"] is None
    await client.click("list")
    assert client.screen["text"] == public_screen["text"]
    row = await client.db.service.submit(
        channel_id=1,
        author_id=908,
        teacher_id=first.teacher_id,
        body_text="Самый новый",
        idempotency_key="908",
    )
    await client.db.service.approve(channel_id=1, request_id=row.id, moderator_id=900)
    await client.click(oldest_anchor)
    assert len([button for button in client.buttons() if ":open:" in button.callback_data]) == 2
    await client.click("newer")
    assert "Самый новый" not in client.screen["text"]
    assert client.screen["text"] == public_screen["text"]
    assert client.subbot.sup_bot.edit_message_text.await_count >= 5


async def test_long_public_text_is_readable_losslessly_without_extra_messages(private_reviews):
    client = private_reviews
    body = "А<&>😀" * 1600
    await publish(client.db, author=900, body=body)
    await client.read_teacher()
    await client.first("open:")
    sent = client.subbot.sup_bot.send_message.await_count
    parts = []
    while True:
        text = client.screen["text"].split("\n\n", 1)[1]
        parts.append(text.rsplit("\n\nЧасть ", 1)[0])
        next_buttons = [button for button in client.buttons() if button.text == "Продолжение текста →"]
        if not next_buttons:
            break
        await client.click(data=next_buttons[0].callback_data)
    assert "".join(parts) == body
    assert client.subbot.sup_bot.send_message.await_count == sent


async def test_full_navigation_skips_removed_reviews_and_handles_deleted_current(private_reviews):
    client = private_reviews
    first = await publish(client.db, author=900, body="Старый")
    row = await client.db.service.submit(
        channel_id=1, author_id=901, teacher_id=first.teacher_id, body_text="Новый", idempotency_key="next"
    )
    second = await client.db.service.approve(channel_id=1, request_id=row.id, moderator_id=900)
    await client.read_teacher()
    await client.first("open:")
    assert "Новый" in client.screen["text"]
    await client.click("next_review")
    assert "Старый" in client.screen["text"]
    await client.db.service.delete_own_review(channel_id=1, review_id=first.review_id, author_id=900)
    await client.click(data="tr:root:resume")
    assert "больше недоступен" in client.screen["text"]
    await client.click("list")
    assert "Старый" not in client.screen["text"]
    assert "Новый" in client.screen["text"]


async def test_my_reviews_edit_withdraw_and_rejection_keep_public_version(private_reviews):
    client = private_reviews
    first = await publish(client.db, body="Старый опубликованный текст")
    await client.send("/reviews")
    await client.click("mine")
    await client.first("own:")
    await client.click("change")
    await client.send("Предлагаемый текст")
    await client.click("confirm")
    assert (await client.db.service.public_reviews(channel_id=1, teacher_id=first.teacher_id))[
        0
    ].body_text == "Старый опубликованный текст"
    await client.click("mine")
    assert len([button for button in client.buttons() if ":own:" in button.callback_data]) == 1
    await client.first("own:")
    assert "Опубликованный текст:" in client.screen["text"] and "Предлагаемый текст" in client.screen["text"]
    await client.click("withdraw")
    assert "отозвана" in client.screen["text"]
    await client.click("change")
    await client.send("Ещё один вариант")
    await client.click("confirm")
    pending = (await client.db.service.my_requests(channel_id=1, author_id=123))[0]
    await client.db.service.reject(channel_id=1, request_id=pending.id, moderator_id=900)
    await client.click("mine")
    assert "отклонён" in client.screen["text"]
    await client.first("own:")
    assert "Старый опубликованный текст" in client.screen["text"]
    assert "Ещё один вариант" in client.screen["text"]


async def test_delete_own_review_also_withdraws_pending_change(private_reviews):
    client = private_reviews
    first = await publish(client.db)
    pending = await client.db.service.submit(
        channel_id=1,
        author_id=123,
        teacher_id=first.teacher_id,
        review_id=first.review_id,
        body_text="Правка",
        idempotency_key="edit",
    )
    await client.send("/reviews")
    await client.click("mine")
    await client.first("own:")
    await client.click("delete")
    assert "Удалить ваш опубликованный отзыв?" in client.screen["text"]
    await client.click("delete_yes")
    assert "Удалён" in client.screen["text"]
    assert await client.db.service.public_reviews(channel_id=1, teacher_id=first.teacher_id) == []
    row = await client.db.service.my_request(channel_id=1, author_id=123, request_id=pending.id)
    assert row.status == "withdrawn"


async def test_rejected_new_review_can_be_rewritten(private_reviews):
    client = private_reviews
    row = await submit(client.db)
    await client.db.service.reject(channel_id=1, request_id=row.id, moderator_id=900)
    await client.send("/reviews")
    await client.click("mine")
    await client.first("own:")
    await client.click("retry")
    await client.send("Новый текст")
    await client.click("confirm")
    assert await client.db.service.pending_count(channel_id=1) == 1


async def test_report_repeatedly_does_not_create_multiple_complaints(private_reviews):
    client = private_reviews
    published = await publish(client.db, author=900)
    await client.read_teacher()
    await client.first("open:")
    await client.click("report")
    assert "Жалоба отправлена" in client.screen["text"]
    complaint = await client.db.service.complain(channel_id=1, review_id=published.review_id, reporter_id=123)
    assert complaint > 0


async def test_report_state_does_not_carry_to_another_review(private_reviews):
    client = private_reviews
    first = await publish(client.db, author=900)
    row = await client.db.service.submit(
        channel_id=1,
        author_id=901,
        teacher_id=first.teacher_id,
        body_text="Второй отзыв",
        idempotency_key="second",
    )
    await client.db.service.approve(channel_id=1, request_id=row.id, moderator_id=900)
    await client.read_teacher()
    await client.first("open:")
    await client.click("report")
    assert "Жалоба отправлена" in client.screen["text"]
    await client.click("next_review")
    assert "Жалоба отправлена" not in client.screen["text"]
    assert any(button.callback_data.endswith(":report") for button in client.buttons())


async def test_new_teacher_appearing_before_confirmation_preserves_draft(private_reviews):
    client = private_reviews
    await client.new_preview(body="Текст, который нельзя потерять")
    published = await publish(client.db, author=900)
    await client.click("confirm")
    assert "Преподаватель уже есть" in client.screen["text"]
    assert "Текст отзыва сохранён" in client.screen["text"]
    await client.send("Иванов")
    await client.first("pick:")
    assert "Предпросмотр" in client.screen["text"]
    assert "Текст, который нельзя потерять" in client.screen["text"]
    await client.click("confirm")
    own = await client.db.service.my_requests(channel_id=1, author_id=123)
    assert len(own) == 1 and own[0].teacher_id == published.teacher_id


async def test_daily_limit_shows_error_without_creating_another_request(private_reviews):
    client = private_reviews
    async with client.db.sessions() as session, session.begin():
        session.add(
            TeacherReviewQuota(
                channel_id=1,
                author_id=123,
                day=client.db.clock.now.astimezone(MOSCOW).date(),
                submission_count=20,
            )
        )
    await client.new_preview()
    await client.click("confirm")
    assert "не более 20" in client.screen["text"]
    assert await client.db.service.pending_count(channel_id=1) == 0
    assert (await client.subbot.teacher_review_ui.dialogs.get(99, 123)).state == "preview"


async def test_duplicate_start_update_cannot_reset_active_draft(private_reviews):
    client = private_reviews
    start = await client.send("/start")
    await client.click("reviews")
    await client.click("write")
    await client.click("new")
    await client.send(NAME)
    await client.send("Черновик")
    before = await client.subbot.teacher_review_ui.dialogs.get(99, 123)
    await client.subbot.sup_bot.process_new_messages([start])
    after = await client.subbot.teacher_review_ui.dialogs.get(99, 123)
    assert before.token == after.token and after.state == "preview"
    client.subbot._process_single_submission.assert_not_awaited()


async def test_delayed_draft_update_after_start_cannot_enter_suggestion_queue(private_reviews):
    client = private_reviews
    await client.start_write()
    await client.click("new")
    await client.send(NAME)
    draft = await client.send("Черновик до перезапуска сценария")
    await client.send("/start")
    await client.subbot.sup_bot.process_new_messages([draft])
    client.subbot._process_single_submission.assert_not_awaited()
    fresh = await client.send("Обычная предложка после /start")
    client.subbot._process_single_submission.assert_awaited_once_with(fresh)


async def test_own_long_published_and_pending_versions_are_readable_in_full(private_reviews):
    client = private_reviews
    original = "😀Старый <текст>&" * 400
    proposed = "😀Новый <текст>&" * 400
    first = await publish(client.db, body=original)
    await client.db.service.submit(
        channel_id=1,
        author_id=123,
        teacher_id=first.teacher_id,
        review_id=first.review_id,
        body_text=proposed,
        idempotency_key="long-edit",
    )
    await client.send("/reviews")
    await client.click("mine")
    await client.first("own:")
    parts = []
    while True:
        text = client.screen["text"].split("\n\n", 1)[1]
        parts.append(text.rsplit("\n\nЧасть ", 1)[0])
        next_buttons = [button for button in client.buttons() if button.text == "Продолжение текста →"]
        if not next_buttons:
            break
        await client.click(data=next_buttons[0].callback_data)
    assert "".join(parts) == "Опубликованный текст:\n" + original + "\n\nТекст заявки:\n" + proposed


async def test_ui_buttons_do_not_write_moderation_audit(private_reviews, monkeypatch):
    client = private_reviews
    audit = AsyncMock()
    monkeypatch.setattr("src.worker.Utils.save_admin_action", audit)
    await client.start_write()
    await client.click("new")
    audit.assert_not_awaited()


async def test_deleted_navigation_message_falls_back_to_a_new_screen(private_reviews):
    from telebot.asyncio_helper import ApiTelegramException

    client = private_reviews
    await client.send("/start")
    original = client.subbot.sup_bot.edit_message_text.side_effect
    client.subbot.sup_bot.edit_message_text.side_effect = ApiTelegramException(
        "editMessageText",
        None,
        {"error_code": 400, "description": "Bad Request: message to edit not found"},
    )
    await client.click("reviews")
    assert "Отзывы на преподавателей" in client.screen["text"]
    client.subbot.sup_bot.edit_message_text.side_effect = original
    await client.click("write")
    assert "Найдите преподавателя" in client.screen["text"]


async def test_same_screen_not_modified_error_is_harmless(private_reviews):
    from telebot.asyncio_helper import ApiTelegramException

    client = private_reviews
    await client.send("/reviews")
    sent = client.subbot.sup_bot.send_message.await_count
    client.subbot.sup_bot.edit_message_text.side_effect = ApiTelegramException(
        "editMessageText",
        None,
        {"error_code": 400, "description": "Bad Request: message is not modified"},
    )
    await client.click(data="tr:root:resume")
    assert client.subbot.sup_bot.send_message.await_count == sent


async def test_unexpected_error_details_are_not_shown_to_users(private_reviews, monkeypatch):
    client = private_reviews
    await client.send("/reviews")
    monkeypatch.setattr(
        client.subbot.teacher_review_ui.dialogs,
        "get",
        AsyncMock(side_effect=ValueError("private DSN credentials must not be shown")),
    )
    await client.send("Черновик")
    assert "private DSN" not in client.screen["text"]
    assert "временно недоступны" in client.screen["text"]


async def test_my_reviews_pages_group_versions_by_teacher(private_reviews):
    client = private_reviews
    names = [
        NAME,
        OTHER_NAME,
        "Сидоров Семён Семёнович",
        "Смирнов Сергей Сергеевич",
        "Кузнецов Павел Павлович",
        "Попов Михаил Михайлович",
    ]
    first = await publish(client.db, name=names[0])
    for name in names[1:]:
        await submit(client.db, name=name)
    await client.db.service.submit(
        channel_id=1,
        author_id=123,
        teacher_id=first.teacher_id,
        review_id=first.review_id,
        body_text="Изменение",
        idempotency_key="edit",
    )
    await client.send("/reviews")
    await client.click("mine")
    assert len([button for button in client.buttons() if ":own:" in button.callback_data]) == 5
    await client.first("older:")
    assert len([button for button in client.buttons() if ":own:" in button.callback_data]) == 1
    await client.click("newer")
    assert "изменение" in client.screen["text"].lower()


async def test_default_worker_registration_initializes_the_review_controller(review_db, monkeypatch):
    subbot = SubBot("master", "1:test", "@Overheard", "Привет", "Бан", "Принято", AsyncMock())
    subbot.bot_info = SimpleNamespace(id=99, username="suggest_bot")
    subbot.channel_id = -1001
    subbot.users_data = {123}
    subbot.sup_bot.send_message = AsyncMock()
    monkeypatch.setattr("src.worker.session_factory", review_db.sessions)
    await subbot._SubBot__setup_handlers()
    assert isinstance(subbot.teacher_review_ui, TeacherReviewUI)
    assert subbot.teacher_review_ui.tg_channel_id == -1001
    assert subbot.teacher_review_ui.service.sessions is review_db.sessions


async def test_foreign_own_request_and_group_callback_never_reveal_author_or_text(private_reviews):
    client = private_reviews
    other = await submit(client.db, author=456, body="Чужой секретный текст")
    await client.send("/reviews")
    await client.click("mine")
    current = await client.subbot.teacher_review_ui.dialogs.get(99, 123)
    await client.click(data=f"tr:{current.token}:own:{other.id}")
    assert "не найдена" in client.screen["text"]
    assert "Чужой секретный текст" not in client.screen["text"]
    count = len(client.screens)
    await client.click(data="tr:root:reviews", chat_id=-10055)
    assert len(client.screens) == count
    assert "личном диалоге" in client.subbot.sup_bot.answer_callback_query.await_args.kwargs["text"]


@pytest.mark.parametrize("status", ["left", "kicked"])
async def test_unsubscribed_users_can_browse_but_cannot_write(private_reviews, status):
    client = private_reviews
    await client.send("/reviews")
    client.subbot.sup_bot.get_chat_member.return_value = SimpleNamespace(status=status)
    await client.click("write")
    assert "подпишитесь на канал" in client.screen["text"]
    assert await client.db.service.pending_count(channel_id=1) == 0


async def test_local_ban_blocks_confirmation_but_not_browsing(private_reviews):
    client = private_reviews
    await client.new_preview()
    client.db.bans.add((123, -1001))
    await client.click("confirm")
    assert client.screen["text"] == "Вы заблокированы"
    assert await client.db.service.pending_count(channel_id=1) == 0
    await client.click(data="tr:root:reviews")
    assert "Отзывы на преподавателей" in client.screen["text"]


async def test_dialog_transitions_are_scoped_and_reject_simultaneous_stale_writes(review_db):
    store = TeacherReviewDialogs(review_db.sessions, clock=lambda: review_db.clock.now)
    first = await store.save(bot_id=99, user_id=123, channel_id=1, state="search", payload={})
    await store.save(bot_id=100, user_id=123, channel_id=2, state="write", payload={})
    await store.save(bot_id=99, user_id=456, channel_id=1, state="reviews", payload={})
    results = await asyncio.gather(
        *(
            store.save(
                bot_id=99,
                user_id=123,
                channel_id=1,
                state="preview",
                payload={"index": index},
                previous=first,
            )
            for index in range(5)
        ),
        return_exceptions=True,
    )
    assert sum(not isinstance(result, Exception) for result in results) == 1
    assert all(
        isinstance(result, StaleTeacherReviewDialog) for result in results if isinstance(result, Exception)
    )
    assert (await store.get(100, 123)).state == "write"
    assert (await store.get(99, 456)).state == "reviews"
