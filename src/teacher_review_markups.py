"""Private teacher-review buttons contain screen tokens, never author identities."""

from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup


def review_markup(token: str, rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    for row in rows:
        buttons = []
        for label, action in row:
            data = f"tr:{token}:{action}"
            if len(data.encode("utf-8")) > 64:
                raise ValueError("Teacher-review callback exceeds Telegram's byte limit")
            buttons.append(InlineKeyboardButton(label, callback_data=data))
        markup.row(*buttons)
    return markup


def review_home_markup() -> InlineKeyboardMarkup:
    return review_markup(
        "root",
        [
            [("✉️ Написать в предложку", "suggest")],
            [("🎓 Отзывы на преподавателей", "reviews")],
        ],
    )


def review_recovery_markup() -> InlineKeyboardMarkup:
    return review_markup(
        "root",
        [
            [("Продолжить", "resume")],
            [("🎓 Отзывы на преподавателей", "reviews")],
            [("✉️ Написать в предложку", "suggest")],
        ],
    )


def moderation_markup(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    markup = InlineKeyboardMarkup()
    for row in rows:
        buttons = []
        for label, action in row:
            data = "trm:" + action
            if len(data.encode("utf-8")) > 64:
                raise ValueError("Teacher-review moderator callback is too long")
            buttons.append(InlineKeyboardButton(label, callback_data=data))
        markup.row(*buttons)
    return markup


def review_preview(text: str) -> str:
    return text if len(text) <= 200 else text[:200] + "…"


def review_text_parts(text: str, max_units: int = 3000) -> list[str]:
    """Split losslessly on Unicode code points, bounded in Telegram UTF-16 units."""
    parts, current, length = [], [], 0
    for char in text:
        units = 2 if ord(char) > 0xFFFF else 1
        if current and length + units > max_units:
            parts.append("".join(current))
            current, length = [], 0
        current.append(char)
        length += units
    if current or not parts:
        parts.append("".join(current))
    return parts
