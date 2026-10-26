"""Bound moderator-chat review cards. Every command/callback is authorized anew."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from loguru import logger
from telebot.asyncio_helper import ApiTelegramException

from src.editorial.services.teacher_review_dialogs import TeacherReviewDialogs
from src.editorial.services.teacher_review_moderation import TeacherReviewModeratorActions
from src.editorial.services.teacher_review_service import TeacherReviewError, TeacherReviewService
from src.teacher_review_markups import moderation_markup, review_text_parts


class TeacherReviewModeratorUI:
    def __init__(
        self,
        *,
        bot,
        service: TeacherReviewService,
        dialogs: TeacherReviewDialogs,
        tg_channel_id: int,
        actions: TeacherReviewModeratorActions,
        authorize: Callable[[int, int], Awaitable[bool]],
        on_queue_change: Callable[[], Awaitable[None]] | None = None,
    ):
        self.bot, self.service, self.dialogs = bot, service, dialogs
        self.tg_channel_id, self.actions = tg_channel_id, actions
        self.authorize, self.on_queue_change = authorize, on_queue_change

    async def _channel(self):
        return await self.dialogs.channel_id(self.tg_channel_id)

    async def _show(self, chat_id, text, rows, message_id=None):
        kwargs = dict(
            chat_id=chat_id,
            text=text,
            reply_markup=moderation_markup(rows),
            parse_mode=None,
            disable_web_page_preview=True,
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
                    marker in description
                    for marker in (
                        "message to edit not found",
                        "message can't be edited",
                        "message_id_invalid",
                    )
                ):
                    raise
        await self.bot.send_message(**kwargs)

    async def _changed(self):
        if self.on_queue_change:
            try:
                await self.on_queue_change()
            except Exception:
                logger.warning("Teacher-review reminder refresh failed after moderation")

    async def _failure(self, chat_id, exc):
        text = (
            str(exc)
            if isinstance(exc, TeacherReviewError)
            else "Не удалось обработать отзывы. Попробуйте ещё раз."
        )
        if isinstance(exc, TeacherReviewError) and exc.code == "banned":
            text = "Автор отзыва заблокирован. Одобрение запрещено."
        logger.warning("Teacher-review moderator action failed ({})", type(exc).__name__)
        await self._show(chat_id, text, [[("К очереди отзывов", "queue:0")], [("К меню", "menu")]])

    async def handle_command(self, message):
        try:
            if (
                message.chat.id >= 0
                or message.from_user.is_bot
                or not await self.authorize(message.chat.id, message.from_user.id)
            ):
                return
            await self.menu(message.chat.id)
        except Exception as exc:
            # Authorization failures must not reveal a queue or author identities.
            logger.warning("Teacher-review moderator command failed ({})", type(exc).__name__)

    async def handle_callback(self, call):
        message = getattr(call, "message", None)
        allowed = False
        try:
            allowed = (
                message is not None
                and message.chat.id < 0
                and not call.from_user.is_bot
                and await self.authorize(message.chat.id, call.from_user.id)
            )
        except Exception:
            pass
        try:
            await asyncio.wait_for(
                self.bot.answer_callback_query(
                    call.id, text=None if allowed else "Нет доступа к модерации отзывов в этом чате."
                ),
                timeout=15,
            )
        except Exception:
            pass
        if not allowed:
            return
        chat_id, message_id = message.chat.id, message.message_id
        try:
            parts = call.data.split(":")
            kind = parts[1]
            if kind == "menu":
                await self.menu(chat_id, message_id)
            elif kind in {"queue", "complaints"}:
                await self.next_card(
                    chat_id, int(parts[2]), complaint=kind == "complaints", message_id=message_id
                )
            elif kind == "r":
                request_id, action = int(parts[2]), parts[3]
                channel_id = await self._channel()
                if action == "approve":
                    await self.service.approve(
                        channel_id=channel_id, request_id=request_id, moderator_id=call.from_user.id
                    )
                elif action == "reject":
                    await self.service.reject(
                        channel_id=channel_id, request_id=request_id, moderator_id=call.from_user.id
                    )
                elif action == "ban":
                    await self.actions.ban(
                        channel_id=channel_id, request_id=request_id, moderator_id=call.from_user.id
                    )
                elif action in {"skip", "next"}:
                    await self.next_card(chat_id, request_id, message_id=message_id)
                    return
                elif action != "part":
                    return
                if action in {"approve", "reject", "ban"}:
                    await self._changed()
                await self.request_card(
                    chat_id, request_id, part=int(parts[4]) if action == "part" else 0, message_id=message_id
                )
            elif kind == "c":
                complaint_id, action = int(parts[2]), parts[3]
                if action in {"hide", "close"}:
                    await self.service.close_complaint(
                        channel_id=await self._channel(),
                        complaint_id=complaint_id,
                        moderator_id=call.from_user.id,
                        hide_review=action == "hide",
                    )
                elif action == "next":
                    await self.next_card(chat_id, complaint_id, complaint=True, message_id=message_id)
                    return
                elif action != "part":
                    return
                await self.complaint_card(
                    chat_id,
                    complaint_id,
                    part=int(parts[4]) if action == "part" else 0,
                    message_id=message_id,
                )
        except Exception as exc:
            await self._failure(chat_id, exc)

    async def menu(self, chat_id, message_id=None, notice=""):
        channel_id = await self._channel()
        count = await self.service.pending_count(channel_id=channel_id)
        complaints = await self.service.complaint_count(channel_id=channel_id)
        text = (
            notice + "\n\n" if notice else ""
        ) + f"🎓 Отзывы на преподавателей\nОжидают проверки: {count}\nЖалобы: {complaints}"
        await self._show(
            chat_id,
            text,
            [[(f"Ожидают проверки ({count})", "queue:0")], [(f"Жалобы ({complaints})", "complaints:0")]],
            message_id,
        )

    async def next_card(self, chat_id, after_id=0, *, complaint=False, message_id=None):
        channel_id = await self._channel()
        method = self.service.pending_complaint_ids if complaint else self.service.pending_ids
        ids = await method(channel_id=channel_id, after_id=after_id, limit=1)
        if not ids and after_id:
            ids = await method(channel_id=channel_id, limit=1)
            if ids == [after_id]:
                ids = []
        if not ids:
            await self.menu(
                chat_id, message_id, "Других жалоб нет." if complaint else "Других ожидающих отзывов нет."
            )
        elif complaint:
            await self.complaint_card(chat_id, ids[0], message_id=message_id)
        else:
            await self.request_card(chat_id, ids[0], message_id=message_id)

    @staticmethod
    def _body(text, part, prefix, rows):
        sections = review_text_parts(text)
        part = min(max(part, 0), len(sections) - 1)
        navigation = []
        if part:
            navigation.append(("← Предыдущая часть", f"{prefix}:part:{part - 1}"))
        if part + 1 < len(sections):
            navigation.append(("Продолжение текста →", f"{prefix}:part:{part + 1}"))
        if navigation:
            rows.append(navigation)
        suffix = f"\n\nЧасть {part + 1} из {len(sections)}" if len(sections) > 1 else ""
        return sections[part] + suffix

    async def request_card(self, chat_id, request_id, *, part=0, message_id=None):
        card = await self.service.moderation_card(channel_id=await self._channel(), request_id=request_id)
        row = card.request
        prefix, rows = f"r:{row.id}", []
        username = "@" + row.author_username if row.author_username else "не указан"
        content = (
            f"Автор: {username}\nTelegram ID: {row.author_id}\n"
            f"Преподаватель: {'новый' if row.is_new_teacher else 'уже есть в каталоге'}\n"
            f"Тип заявки: {'изменение отзыва' if row.kind == 'update' else 'новый отзыв'}"
        )
        if card.similar_teachers:
            content += "\n\nПохожие ФИО в каталоге:\n" + "\n".join(
                item.full_name for item in card.similar_teachers
            )
        if row.kind == "update":
            content += "\n\nОпубликованный текст:\n" + (row.published_text or "Отзыв уже удалён.")
            content += "\n\nПредлагаемое изменение:\n" + row.body_text
        else:
            content += "\n\nТекст отзыва:\n" + row.body_text
        body = self._body(content, part, prefix, rows)
        statuses = {
            "pending": "Ожидает проверки",
            "approved": "Одобрен",
            "rejected": "Отклонён",
            "withdrawn": "Отозван автором",
            "superseded": "Заявка больше не актуальна",
        }
        text = f"Отзыв №{row.id}\n{row.full_name}\n{statuses.get(row.status, row.status)}\n\n{body}"
        if row.status == "pending":
            rows += [
                [("✅ Одобрить", prefix + ":approve"), ("❌ Отклонить", prefix + ":reject")],
                [("🚫 Забанить автора", prefix + ":ban")],
                [("Пропустить", prefix + ":skip")],
            ]
        else:
            rows.append([("Следующий отзыв", prefix + ":next")])
        rows.append([("К меню отзывов", "menu")])
        await self._show(chat_id, text, rows, message_id)

    async def complaint_card(self, chat_id, complaint_id, *, part=0, message_id=None):
        row = await self.service.complaint_card(channel_id=await self._channel(), complaint_id=complaint_id)
        prefix, rows = f"c:{row.id}", []
        username = "@" + row.author_username if row.author_username else "не указан"
        content = (
            f"Автор отзыва: {username}\nTelegram ID автора: {row.author_id}\nID заявителя: {row.reporter_id}"
        )
        if row.is_deleted:
            content += "\nОтзыв удалён автором."
        if row.is_hidden:
            content += "\nОтзыв скрыт модератором."
        content += "\n\nТекст отзыва:\n" + row.body_text
        body = self._body(content, part, prefix, rows)
        text = f"Жалоба №{row.id}\n{row.full_name}\n{'Ожидает проверки' if row.status == 'pending' else 'Закрыта'}\n\n{body}"
        if row.status == "pending":
            rows += [[("Скрыть отзыв", prefix + ":hide")], [("Закрыть жалобу", prefix + ":close")]]
        rows += [[("Следующая жалоба", prefix + ":next")], [("К меню отзывов", "menu")]]
        await self._show(chat_id, text, rows, message_id)
