"""Private Telegram interface for teacher reviews; moderation lives separately."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from uuid import uuid4
from weakref import WeakValueDictionary

from loguru import logger
from telebot.asyncio_helper import ApiTelegramException

from src.editorial.services.teacher_review_dialogs import (
    ReviewDialog,
    StaleTeacherReviewDialog,
    TeacherReviewDialogs,
)
from src.editorial.services.teacher_review_service import (
    MAX_REVIEW_LENGTH,
    TeacherReviewError,
    TeacherReviewRequestInfo,
    TeacherReviewService,
)
from src.teacher_review_markups import (
    review_home_markup,
    review_markup,
    review_preview,
    review_recovery_markup,
    review_text_parts,
)


class TeacherReviewUI:
    def __init__(
        self,
        *,
        bot,
        bot_id: int,
        tg_channel_id: int,
        service: TeacherReviewService,
        dialogs: TeacherReviewDialogs,
        write_guard: Callable[[int], Awaitable[bool]],
        hello_text: str = "Выберите действие.",
        on_queue_change: Callable[[], Awaitable[None]] | None = None,
    ):
        self.bot = bot
        self.bot_id = bot_id
        self.tg_channel_id = tg_channel_id
        self.service = service
        self.dialogs = dialogs
        self.write_guard = write_guard
        self.hello_text = hello_text
        self.on_queue_change = on_queue_change
        self._locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self._channel_id: int | None = None

    def _lock(self, user_id: int) -> asyncio.Lock:
        lock = self._locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[user_id] = lock
        return lock

    async def _channel(self) -> int:
        if self._channel_id is None:
            self._channel_id = await self.dialogs.channel_id(self.tg_channel_id)
        return self._channel_id

    async def _show(self, user_id: int, text: str, markup, message_id: int | None = None) -> None:
        kwargs = dict(
            chat_id=user_id, text=text, reply_markup=markup, parse_mode=None, disable_web_page_preview=True
        )
        if message_id is not None:
            try:
                await self.bot.edit_message_text(message_id=message_id, **kwargs)
                return
            except ApiTelegramException as exc:
                description = str(exc).lower()
                if exc.error_code == 400 and "message is not modified" in description:
                    return
                if exc.error_code != 400 or not any(
                    part in description
                    for part in (
                        "message to edit not found",
                        "message can't be edited",
                        "message_id_invalid",
                    )
                ):
                    raise
        await self.bot.send_message(**kwargs)

    async def _notice(self, user_id: int, text: str) -> None:
        await self._show(user_id, text, review_recovery_markup())

    async def _changed(self) -> None:
        if self.on_queue_change:
            try:
                await self.on_queue_change()
            except Exception:
                logger.warning("Teacher-review reminder refresh failed after user action")

    async def _save(
        self,
        user_id: int,
        old: ReviewDialog | None,
        state: str,
        payload: dict | None = None,
        *,
        replace: bool = False,
        input_id: int | None = None,
    ) -> ReviewDialog:
        data = dict(payload or {})
        if old and "_last_input_id" in old.payload:
            data.setdefault("_last_input_id", old.payload["_last_input_id"])
        if input_id is not None:
            data["_last_input_id"] = input_id
        return await self.dialogs.save(
            bot_id=self.bot_id,
            user_id=user_id,
            channel_id=await self._channel(),
            state=state,
            payload=data,
            previous=old,
            replace=replace,
        )

    async def _go(
        self,
        user_id: int,
        old: ReviewDialog | None,
        state: str,
        payload: dict | None = None,
        message_id: int | None = None,
        **kwargs,
    ) -> ReviewDialog:
        current = await self._save(user_id, old, state, payload, **kwargs)
        await self._render(current, message_id)
        return current

    async def _failure(self, user_id: int, exc: Exception) -> None:
        if isinstance(exc, (TeacherReviewError, StaleTeacherReviewDialog)):
            await self._notice(user_id, str(exc))
        else:
            # Avoid logging the payload or full exception: drafts are private data.
            logger.warning("Teacher-review interface failed ({})", type(exc).__name__)
            await self._notice(
                user_id,
                "Отзывы временно недоступны. Текст не отправлен в предложку. " "Попробуйте продолжить позже.",
            )

    async def start(self, message) -> None:
        user_id = message.from_user.id
        async with self._lock(user_id):
            try:
                old = await self.dialogs.get(self.bot_id, user_id)
                if old and message.message_id <= old.payload.get("_last_input_id", 0):
                    return
                await self._go(user_id, old, "main", replace=True, input_id=message.message_id)
            except Exception as exc:
                await self._failure(user_id, exc)

    async def open_menu(self, message, *, cancel: bool = False) -> None:
        user_id = message.from_user.id
        async with self._lock(user_id):
            try:
                old = await self.dialogs.get(self.bot_id, user_id)
                if old and message.message_id <= old.payload.get("_last_input_id", 0):
                    return
                await self._go(
                    user_id,
                    old,
                    "reviews",
                    {"notice": "Действие отменено." if cancel else ""},
                    replace=True,
                    input_id=message.message_id,
                )
            except Exception as exc:
                await self._failure(user_id, exc)

    @staticmethod
    def _reply_to_review_ui(message) -> bool:
        replied = getattr(message, "reply_to_message", None)
        markup = getattr(replied, "reply_markup", None)
        return bool(
            markup
            and any(
                (getattr(button, "callback_data", "") or "").startswith("tr:")
                for row in markup.keyboard
                for button in row
            )
        )

    async def handle_message(self, message) -> bool:
        if message.chat.type != "private" or message.chat.id != message.from_user.id:
            return False
        user_id = message.from_user.id
        async with self._lock(user_id):
            try:
                current = await self.dialogs.get(self.bot_id, user_id)
                if current and message.message_id <= current.payload.get("_last_input_id", 0):
                    return True
                if current is None or current.state == "main":
                    if self._reply_to_review_ui(message):
                        await self._notice(
                            user_id, "Это ответ на экран отзывов. Выберите нужный раздел кнопкой."
                        )
                        return True
                    return False
                if await self._expired(current):
                    return True
                value = (getattr(message, "text", None) or "").strip()
                if not value or value.startswith("/"):
                    await self._notice(
                        user_id, "Используйте кнопки раздела или отправьте текст. Для отмены — /cancel."
                    )
                    return True
                data = dict(current.payload)
                if current.state == "search":
                    data["query"] = value
                    await self._go(user_id, current, "search", data, input_id=message.message_id)
                elif current.state == "new_name":
                    try:
                        name = await self.service.check_new_teacher_name(
                            channel_id=await self._channel(), full_name=value
                        )
                    except TeacherReviewError as exc:
                        if exc.code != "teacher_exists":
                            raise
                        await self._go(
                            user_id,
                            current,
                            "search",
                            {
                                "intent": "write",
                                "notice": str(exc),
                                **({"draft_body": data["draft_body"]} if data.get("draft_body") else {}),
                            },
                            input_id=message.message_id,
                        )
                        return True
                    if await self.write_guard(user_id):
                        target = {"full_name": name}
                        if data.get("draft_body"):
                            target.update(body=data["draft_body"], confirmation_key=uuid4().hex, part=0)
                        await self._go(
                            user_id,
                            current,
                            "preview" if target.get("body") else "write",
                            target,
                            input_id=message.message_id,
                        )
                elif current.state in {"write", "preview"}:
                    if not await self.write_guard(user_id):
                        return True
                    if len(value) > MAX_REVIEW_LENGTH:
                        raise TeacherReviewError(
                            "invalid_text", "Напишите отзыв длиной от 1 до 8000 символов."
                        )
                    data.update(body=value, confirmation_key=uuid4().hex, part=0)
                    await self._go(user_id, current, "preview", data, input_id=message.message_id)
                else:
                    # Browsing/confirmation modes absorb text until explicit exit.
                    await self._render(current)
                return True
            except Exception as exc:
                await self._failure(user_id, exc)
                return True

    async def _expired(self, current: ReviewDialog, message_id: int | None = None) -> bool:
        if current.channel_id != await self._channel():
            await self._go(
                current.user_id,
                current,
                "reviews",
                {
                    "notice": "Подслушка изменилась. Выберите преподавателя заново.",
                },
                message_id,
            )
            return True
        if current.state != "main" and current.expires_at <= self.dialogs.now():
            # An uncertain submission must retain its confirmation key for recovery.
            if current.state == "submitting":
                return False
            await self._go(
                current.user_id,
                current,
                "reviews",
                {
                    "notice": "Время ожидания истекло. Предыдущее сообщение не отправлено в предложку. Выберите действие.",
                },
                message_id,
            )
            return True
        return False

    async def handle_callback(self, call) -> None:
        message = getattr(call, "message", None)
        valid = (
            message is not None and message.chat.type == "private" and message.chat.id == call.from_user.id
        )
        try:
            await asyncio.wait_for(
                self.bot.answer_callback_query(
                    call.id,
                    text=None if valid else "Эти кнопки доступны только в личном диалоге с ботом.",
                ),
                timeout=15,
            )
        except Exception:
            pass
        if not valid:
            return
        user_id, message_id = call.from_user.id, message.message_id
        async with self._lock(user_id):
            try:
                _, token, action = call.data.split(":", 2)
                current = await self.dialogs.get(self.bot_id, user_id)
                if token == "root":
                    if action == "suggest":
                        await self._go(user_id, current, "main", {"suggest": True}, message_id, replace=True)
                    elif action == "reviews":
                        await self._go(user_id, current, "reviews", message_id=message_id, replace=True)
                    elif action == "resume":
                        if current is None:
                            await self._go(user_id, None, "reviews", message_id=message_id)
                        elif not await self._expired(current, message_id):
                            await self._render(current, message_id)
                    return
                if current is None or token != current.token:
                    raise StaleTeacherReviewDialog(
                        "Эта кнопка устарела. Нажмите «Продолжить» для текущего экрана."
                    )
                if await self._expired(current, message_id):
                    return
                await self._action(current, action, call.from_user, message_id)
            except Exception as exc:
                await self._failure(user_id, exc)

    async def _begin_write(self, current: ReviewDialog, payload: dict, message_id: int) -> None:
        if await self.write_guard(current.user_id):
            if current.payload.get("draft_body"):
                payload.update(body=current.payload["draft_body"], confirmation_key=uuid4().hex, part=0)
            await self._go(
                current.user_id, current, "preview" if payload.get("body") else "write", payload, message_id
            )

    async def _action(self, current: ReviewDialog, action: str, user, message_id: int) -> None:
        uid, data, state = current.user_id, dict(current.payload), current.state
        base, _, value = action.partition(":")
        if action in {"menu", "cancel"}:
            await self._go(uid, current, "reviews", message_id=message_id)
        elif action == "home":
            await self._go(uid, current, "main", message_id=message_id)
        elif action in {"find", "write"}:
            if action == "write" and not await self.write_guard(uid):
                return
            await self._go(
                uid, current, "search", {"intent": "write" if action == "write" else "read"}, message_id
            )
        elif action == "new" and state == "search" and data["intent"] == "write":
            if await self.write_guard(uid):
                await self._go(
                    uid,
                    current,
                    "new_name",
                    {"draft_body": data["draft_body"]} if data.get("draft_body") else {},
                    message_id=message_id,
                )
        elif base == "pick" and state == "search":
            teacher = await self.service.get_teacher(channel_id=await self._channel(), teacher_id=int(value))
            if data["intent"] == "write":
                await self._begin_write(
                    current, {"teacher_id": teacher.id, "full_name": teacher.full_name}, message_id
                )
            else:
                await self._go(uid, current, "teacher", {"teacher_id": teacher.id}, message_id)
        elif action == "compose" and state in {"teacher", "public_list", "public_full"}:
            teacher = await self.service.get_teacher(
                channel_id=await self._channel(), teacher_id=data["teacher_id"]
            )
            await self._begin_write(
                current, {"teacher_id": teacher.id, "full_name": teacher.full_name}, message_id
            )
        elif action == "edit_text" and state == "preview":
            await self._go(uid, current, "write", data, message_id)
        elif action == "preview" and state == "write" and "body" in data:
            await self._go(uid, current, "preview", data, message_id)
        elif base == "part" and state in {"preview", "public_full", "mine_full"}:
            data["part"] = max(0, int(value))
            await self._go(uid, current, state, data, message_id)
        elif action == "confirm" and state in {"preview", "submitting"}:
            await self._confirm(current, user, message_id)
        elif action == "read" and state == "teacher":
            await self._public_list(current, data["teacher_id"], message_id)
        elif base == "older" and state in {"public_list", "mine_list"}:
            data["anchors"] = [*data["anchors"], int(value)]
            await self._go(uid, current, state, data, message_id)
        elif action == "newer" and state in {"public_list", "mine_list"}:
            data["anchors"] = data["anchors"][:-1] or [None]
            await self._go(uid, current, state, data, message_id)
        elif base == "open" and state == "public_list":
            review = await self.service.public_review(channel_id=await self._channel(), review_id=int(value))
            if review.teacher_id != data["teacher_id"]:
                raise TeacherReviewError("not_found", "Отзыв не найден.")
            data.update(review_id=review.id, part=0)
            data.pop("reported", None)
            await self._go(uid, current, "public_full", data, message_id)
        elif action == "list" and state == "public_full":
            await self._go(uid, current, "public_list", data, message_id)
        elif action in {"prev_review", "next_review"} and state == "public_full":
            target = await self.service.adjacent_public_review(
                channel_id=await self._channel(),
                teacher_id=data["teacher_id"],
                review_id=data["review_id"],
                newer=action == "prev_review",
                upper_id=data.get("ceiling"),
            )
            if target is not None:
                data.update(review_id=target, part=0)
                data.pop("reported", None)
                await self._go(uid, current, state, data, message_id)
        elif action == "report" and state == "public_full":
            if await self.write_guard(uid):
                await self.service.complain(
                    channel_id=await self._channel(), review_id=data["review_id"], reporter_id=uid
                )
                data["reported"] = True
                await self._go(uid, current, state, data, message_id)
        elif action == "mine":
            await self._go(uid, current, "mine_list", {"anchors": [None]}, message_id)
        elif base == "own" and state == "mine_list":
            await self.service.my_request(
                channel_id=await self._channel(), author_id=uid, request_id=int(value)
            )
            data.update(request_id=int(value), part=0)
            await self._go(uid, current, "mine_full", data, message_id)
        elif action == "mine_back" and state in {"mine_full", "delete_confirm"}:
            await self._go(uid, current, "mine_list", data, message_id)
        elif action in {"change", "withdraw", "delete", "delete_yes", "retry"} and state in {
            "mine_full",
            "delete_confirm",
        }:
            await self._own_action(current, action, message_id)

    async def _confirm(self, current: ReviewDialog, user, message_id: int) -> None:
        if not await self.write_guard(current.user_id):
            return
        data = dict(current.payload)
        sending = await self._save(current.user_id, current, "submitting", data)
        try:
            result = await self.service.submit(
                channel_id=await self._channel(),
                author_id=current.user_id,
                body_text=data["body"],
                idempotency_key=data["confirmation_key"],
                teacher_id=data.get("teacher_id"),
                full_name=None if data.get("teacher_id") is not None else data["full_name"],
                review_id=data.get("review_id"),
                author_username=getattr(user, "username", None),
            )
        except TeacherReviewError as exc:
            if exc.code == "teacher_exists":
                await self._go(
                    current.user_id,
                    sending,
                    "search",
                    {
                        "intent": "write",
                        "notice": str(exc) + " Текст отзыва сохранён.",
                        "draft_body": data["body"],
                    },
                    message_id,
                )
            else:
                data["notice"] = str(exc)
                await self._go(current.user_id, sending, "preview", data, message_id)
            return
        await self._changed()
        await self._go(current.user_id, sending, "submitted", {"request_id": result.id}, message_id)

    async def _public_list(self, current: ReviewDialog, teacher_id: int, message_id: int) -> None:
        latest = await self.service.public_reviews(
            channel_id=await self._channel(), teacher_id=teacher_id, limit=1
        )
        await self._go(
            current.user_id,
            current,
            "public_list",
            {
                "teacher_id": teacher_id,
                "anchors": [None],
                "ceiling": latest[0].id if latest else 0,
            },
            message_id,
        )

    async def _own_action(self, current: ReviewDialog, action: str, message_id: int) -> None:
        data, uid = dict(current.payload), current.user_id
        row = await self.service.my_request(
            channel_id=await self._channel(), author_id=uid, request_id=data["request_id"]
        )
        if action == "withdraw" and row.status == "pending":
            await self.service.withdraw(channel_id=await self._channel(), author_id=uid, request_id=row.id)
            await self._changed()
            await self._go(uid, current, "mine_full", data, message_id)
        elif action == "delete" and row.review_id and row.published_text:
            await self._go(uid, current, "delete_confirm", data, message_id)
        elif action == "delete_yes" and current.state == "delete_confirm" and row.review_id:
            await self.service.delete_own_review(
                channel_id=await self._channel(), author_id=uid, review_id=row.review_id
            )
            await self._changed()
            await self._go(uid, current, "mine_list", {"anchors": [None]}, message_id)
        elif action == "change" and row.review_id and row.published_text and row.status != "pending":
            await self._begin_write(
                current,
                {"teacher_id": row.teacher_id, "full_name": row.full_name, "review_id": row.review_id},
                message_id,
            )
        elif action == "retry" and row.status != "pending":
            if row.teacher_id is None:
                await self.service.check_new_teacher_name(
                    channel_id=await self._channel(), full_name=row.full_name
                )
            await self._begin_write(
                current, {"teacher_id": row.teacher_id, "full_name": row.full_name}, message_id
            )

    @staticmethod
    def _status(row: TeacherReviewRequestInfo) -> str:
        if row.is_deleted:
            return "Удалён"
        if row.is_hidden and row.status == "approved":
            return "Скрыт модератором"
        labels = {
            "pending": "Ожидает проверки",
            "approved": "Опубликован",
            "rejected": "Отклонён",
            "withdrawn": "Заявка отозвана",
            "superseded": "Заявка больше не актуальна",
        }
        label = labels.get(row.status, row.status)
        return "Изменение: " + label.lower() if row.kind == "update" else label

    @staticmethod
    def _parts(payload: dict, text: str, rows: list) -> str:
        parts = review_text_parts(text)
        index = min(max(payload.get("part", 0), 0), len(parts) - 1)
        buttons = []
        if index:
            buttons.append(("← Предыдущая часть", f"part:{index - 1}"))
        if index + 1 < len(parts):
            buttons.append(("Продолжение текста →", f"part:{index + 1}"))
        if buttons:
            rows.append(buttons)
        suffix = f"\n\nЧасть {index + 1} из {len(parts)}" if len(parts) > 1 else ""
        return parts[index] + suffix

    async def _render(self, current: ReviewDialog, message_id: int | None = None) -> None:
        uid, state, data = current.user_id, current.state, current.payload
        rows = []
        if state == "main":
            text = "Отправьте сообщение в предложку." if data.get("suggest") else self.hello_text
            await self._show(uid, text, review_home_markup(), message_id)
            return
        if state == "reviews":
            text = (
                data.get("notice", "") + "\n\n" if data.get("notice") else ""
            ) + "🎓 Отзывы на преподавателей\nВыберите действие."
            rows = [
                [("🔎 Найти преподавателя", "find")],
                [("✍️ Оставить отзыв", "write")],
                [("📋 Мои отзывы", "mine")],
                [("↩️ Главное меню", "home")],
            ]
        elif state == "search":
            text = "✍️ Напишите фамилию или часть ФИО преподавателя прямо в этот чат."
            if data["intent"] == "write":
                text += (
                    "\n\n➕ Если преподавателя нет в результатах поиска, нажмите "
                    "«Не нашёл преподавателя». Затем введите его полное ФИО."
                )
            if data.get("notice"):
                text = data["notice"] + "\n\n" + text
            if data.get("query"):
                teachers = await self.service.search_teachers(
                    channel_id=await self._channel(), query=data["query"], limit=6
                )
                if teachers:
                    text += "\n\n" + "\n".join(
                        f"{index}. {teacher.full_name}" for index, teacher in enumerate(teachers[:5], 1)
                    )
                    rows += [
                        [(f"{index}. {teacher.full_name[:60]}", f"pick:{teacher.id}")]
                        for index, teacher in enumerate(teachers[:5], 1)
                    ]
                    text += "\n\nЕсть другие совпадения — уточните ФИО." if len(teachers) > 5 else ""
                else:
                    text += "\n\nСовпадений не найдено. Попробуйте другую часть ФИО."
            if data["intent"] == "write":
                rows.append([("Не нашёл преподавателя", "new")])
            rows.append([("↩️ К отзывам", "menu")])
        elif state == "new_name":
            text = "Введите полное ФИО преподавателя без сокращений: фамилию, имя и отчество."
            rows = [[("↩️ К поиску", "write")], [("Отменить", "cancel")]]
        elif state == "write":
            text = f"{data['full_name']}\n\nНапишите отзыв. Предмет и учебный год при желании укажите прямо в тексте.\nОтправьте отзыв одним текстовым сообщением."
            if data.get("review_id"):
                text += "\nИзменение пройдёт модерацию. До одобрения останется прежний текст."
            if data.get("body"):
                rows.append([("Вернуться к предпросмотру", "preview")])
            rows.append([("Отменить", "cancel")])
        elif state == "preview":
            body = self._parts(data, data["body"], rows)
            text = f"Предпросмотр {'изменения' if data.get('review_id') else 'отзыва'}\n{data['full_name']}\n\n{body}"
            if data.get("notice"):
                text = data["notice"] + "\n\n" + text
            rows += [
                [("Отправить на модерацию", "confirm")],
                [("Изменить текст", "edit_text")],
                [("Отменить", "cancel")],
            ]
        elif state == "submitting":
            text = "Подтверждение отправки ещё не получено. Нажмите кнопку, чтобы проверить результат. Повторная проверка не создаст второй отзыв."
            rows = [[("Проверить отправку", "confirm")], [("📋 Мои отзывы", "mine")]]
        elif state == "submitted":
            row = await self.service.my_request(
                channel_id=await self._channel(), author_id=uid, request_id=data["request_id"]
            )
            text = f"Заявка принята.\n{row.full_name}\nСтатус: {self._status(row)}.\nПосле одобрения отзыв будет доступен в карточке преподавателя."
            rows = [[("📋 Мои отзывы", "mine")], [("↩️ К отзывам", "menu")]]
        elif state == "teacher":
            teacher = await self.service.get_teacher(
                channel_id=await self._channel(), teacher_id=data["teacher_id"]
            )
            text = teacher.full_name
            rows = [[("Читать отзывы", "read")], [("Оставить отзыв", "compose")], [("↩️ К поиску", "find")]]
        elif state == "public_list":
            teacher = await self.service.get_teacher(
                channel_id=await self._channel(), teacher_id=data["teacher_id"]
            )
            reviews = await self.service.public_reviews(
                channel_id=await self._channel(),
                teacher_id=teacher.id,
                before_id=data["anchors"][-1],
                upper_id=data["ceiling"],
                limit=6,
            )
            text = teacher.full_name + "\n\n"
            if reviews:
                text += "\n\n".join(
                    f"{index}. {review_preview(review.body_text)}"
                    for index, review in enumerate(reviews[:5], 1)
                )
                rows += [
                    [(f"Открыть отзыв {index}", f"open:{review.id}")]
                    for index, review in enumerate(reviews[:5], 1)
                ]
            else:
                text += "На этой странице пока нет доступных отзывов."
            navigation = []
            if len(data["anchors"]) > 1:
                navigation.append(("← Новее", "newer"))
            if len(reviews) > 5:
                navigation.append(("Старее →", f"older:{reviews[4].id}"))
            if navigation:
                rows.append(navigation)
            rows += [[("Оставить отзыв", "compose")], [("↩️ К отзывам", "menu")]]
        elif state == "public_full":
            try:
                review = await self.service.public_review(
                    channel_id=await self._channel(), review_id=data["review_id"]
                )
            except TeacherReviewError as exc:
                if exc.code != "not_found":
                    raise
                text = "Этот отзыв больше недоступен. Вернитесь к списку."
                rows = [[("↩️ К списку", "list")], [("↩️ К отзывам", "menu")]]
            else:
                body = self._parts(data, review.body_text, rows)
                text = f"{review.full_name}\n\n{body}"
                navigation = []
                for newer, label, action in [
                    (True, "← Предыдущий отзыв", "prev_review"),
                    (False, "Следующий отзыв →", "next_review"),
                ]:
                    target = await self.service.adjacent_public_review(
                        channel_id=await self._channel(),
                        teacher_id=review.teacher_id,
                        review_id=review.id,
                        newer=newer,
                        upper_id=data.get("ceiling"),
                    )
                    if target is not None:
                        navigation.append((label, action))
                if navigation:
                    rows.append(navigation)
                rows += [[("↩️ К списку", "list")], [("Оставить отзыв", "compose")]]
                if data.get("reported"):
                    text += "\n\nЖалоба отправлена модераторам."
                else:
                    rows.append([("Пожаловаться", "report")])
        elif state == "mine_list":
            own = await self.service.my_requests(
                channel_id=await self._channel(),
                author_id=uid,
                before_id=data["anchors"][-1],
                latest_only=True,
                limit=6,
            )
            text = "📋 Мои отзывы\n\n"
            text += (
                "\n\n".join(
                    f"{index}. {row.full_name}\n{self._status(row)}" for index, row in enumerate(own[:5], 1)
                )
                if own
                else "На этой странице отзывов нет."
            )
            rows = [[(f"Открыть {index}", f"own:{row.id}")] for index, row in enumerate(own[:5], 1)]
            navigation = []
            if len(data["anchors"]) > 1:
                navigation.append(("← Новее", "newer"))
            if len(own) > 5:
                navigation.append(("Старее →", f"older:{own[4].id}"))
            if navigation:
                rows.append(navigation)
            rows.append([("↩️ К отзывам", "menu")])
        elif state in {"mine_full", "delete_confirm"}:
            row = await self.service.my_request(
                channel_id=await self._channel(), author_id=uid, request_id=data["request_id"]
            )
            if state == "delete_confirm":
                text = f"{row.full_name}\n\nУдалить ваш опубликованный отзыв? Ожидающее изменение также будет снято."
                rows = [[("Да, удалить", "delete_yes")], [("↩️ К моим отзывам", "mine_back")]]
            else:
                content = "Текст заявки:\n" + row.body_text
                if row.published_text and row.published_text != row.body_text:
                    content = "Опубликованный текст:\n" + row.published_text + "\n\n" + content
                body = self._parts(data, content, rows)
                text = f"{row.full_name}\nСтатус: {self._status(row)}\n\n{body}"
                if row.status == "pending":
                    rows.append([("Отозвать заявку", "withdraw")])
                elif row.published_text:
                    rows.append([("Предложить изменение", "change")])
                else:
                    rows.append([("Написать новый вариант", "retry")])
                if row.published_text:
                    rows.append([("Удалить мой отзыв", "delete")])
                rows.append([("↩️ К моим отзывам", "mine_back")])
        else:
            raise ValueError("Сценарий изменился. Вернитесь в меню отзывов.")
        await self._show(uid, text, review_markup(current.token, rows), message_id)
