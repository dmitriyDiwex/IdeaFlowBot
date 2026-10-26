"""Full-name handling without extra services or language-specific dictionaries."""

from __future__ import annotations

import unicodedata


def clean_teacher_name(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", value).split())


def normalize_teacher_name(value: str) -> str:
    return clean_teacher_name(value).casefold().replace("ё", "е")


def validate_teacher_name(value: str) -> tuple[str, str]:
    display = clean_teacher_name(value)
    words = display.split()
    if not 3 <= len(words) <= 8 or len(display) > 255:
        raise ValueError("Введите полное ФИО преподавателя без сокращений.")
    for word in words:
        letters = [char for char in word if char.isalpha()]
        if len(letters) < 2 or any(not (char.isalpha() or char in "-'’") for char in word):
            raise ValueError("Введите полное ФИО преподавателя без сокращений.")
        if not word[0].isalpha() or not word[-1].isalpha():
            raise ValueError("Проверьте написание полного ФИО преподавателя.")
    return display, normalize_teacher_name(display)


def _edit_distance(left: str, right: str, limit: int = 2) -> int:
    """Levenshtein distance, bounded because only one/two-letter typos matter."""
    if abs(len(left) - len(right)) > limit:
        return limit + 1
    previous = list(range(len(right) + 1))
    for index, char in enumerate(left, 1):
        current = [index]
        for other_index, other in enumerate(right, 1):
            current.append(
                min(current[-1] + 1, previous[other_index] + 1, previous[other_index - 1] + (char != other))
            )
        if min(current) > limit:
            return limit + 1
        previous = current
    return previous[-1]


def teacher_name_distance(left: str, right: str) -> int | None:
    """Return a strong match only; a shared surname alone is insufficient."""
    left, right = normalize_teacher_name(left), normalize_teacher_name(right)
    if left == right:
        return 0
    left_parts, right_parts = left.split(), right.split()
    if len(left_parts) != len(right_parts):
        return None
    distances = [_edit_distance(a, b) for a, b in zip(left_parts, right_parts)]
    total = sum(distances)
    # Avoid unrelated short names and differences spread across all components.
    if total > 2 or not any(distance == 0 for distance in distances):
        return None
    if 1 - total / max(len(left), len(right), 1) < 0.90:
        return None
    return total
