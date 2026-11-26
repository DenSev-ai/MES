"""Санитизация текстов: персональные данные не должны попадать в журналы и отчёты.

Правила (NFR-05, MES-D073):
- телефоны, email и длинные числовые последовательности заменяются маркерами;
- известные имена (переданные явно) заменяются на [ИМЯ];
- функция contains_pii используется перед отправкой текста в модель (FR-11).
"""

from __future__ import annotations

import re
from typing import Iterable

PHONE_RE = re.compile(
    # Форматированный номер: +7 900 123-45-67, 8 (900) 123 45 67, 8-900-123-45-67.
    r"(?:(?:\+7|8)\s*[\(\-]?\s*\d{3}\s*[\)\-]?\s*\d{3}\s*[\-]?\s*\d{2}\s*[\-]?\s*\d{2})"
    # Слитный номер: 89001234567, +79001234567, 9001234567.
    # Разделители здесь не допускаются, поэтому дата и время в имени файла копии
    # («mes-manual-20261126-193314.mesbk») телефоном не считаются (10+ цифр подряд
    # в таком имени нет), а журнал сохраняет имя архива (MES-D142, FR-10).
    r"|(?<![\d+])\+?\d{10,15}(?!\d)"
)
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
CARD_RE = re.compile(r"\b\d{4}[\s\-]?\d{4}[\s\-]?\d{4}[\s\-]?\d{4}\b")
TOKEN_RE = re.compile(r"\[(?:РОДИТЕЛЬ|РЕБЁНОК|ТЕЛЕФОН|EMAIL|АДРЕС|ИМЯ)\]")


def sanitize_text(text: str | None) -> str:
    """Убирает персональные данные из текста для журналов и отчётов."""
    if not text:
        return ""
    result = PHONE_RE.sub("[ТЕЛЕФОН]", text)
    result = EMAIL_RE.sub("[EMAIL]", result)
    result = CARD_RE.sub("[НОМЕР_КАРТЫ]", result)
    return result


def anonymize_for_ai(text: str, names: Iterable[str] = ()) -> str:
    """Обезличивает текст перед передачей в модель: токены вместо идентификаторов."""
    result = PHONE_RE.sub("[ТЕЛЕФОН]", text)
    result = EMAIL_RE.sub("[EMAIL]", result)
    for name in sorted({n.strip() for n in names if n and n.strip()}, key=len, reverse=True):
        result = re.sub(re.escape(name), "[ИМЯ]", result, flags=re.IGNORECASE)
    return result


def contains_pii(text: str, names: Iterable[str] = ()) -> bool:
    """Проверяет, остались ли в тексте персональные данные после обезличивания."""
    if PHONE_RE.search(text) or EMAIL_RE.search(text) or CARD_RE.search(text):
        return True
    lowered = text.lower()
    return any(name.strip() and name.strip().lower() in lowered for name in names)
