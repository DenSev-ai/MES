"""Подготовка задания для ИИ и проверка персональных данных (FR-11, MES-D133, MES-D181–MES-D194).

Перед вызовом модели текст обезличивается: телефоны, email и номера карт
заменяются токенами. После замены выполняется повторная проверка; адреса,
школы и классы считаются найденными ПД, возможные имена и числовые
последовательности — сомнением, при котором нужен ручной ответ оператора.
Фрагменты не сохраняются ни в журналах, ни в базе (MES-D186, MES-D187).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..infra.sanitize import CARD_RE, EMAIL_RE, PHONE_RE
from .materials import RESTRICTIONS

PROMPT_VERSION = "material_v1"
STATUS_CLEAN = "clean"
STATUS_PII = "pii_found"
STATUS_UNCERTAIN = "uncertain"

ADDRESS_RE = re.compile(
    r"\b(?:ул\.|улица|проспект|пр-т|переулок|пер\.|дом\s*\d+|д\.\s*\d+|кв\.\s*\d+)\b",
    re.IGNORECASE,
)
SCHOOL_RE = re.compile(r"(?:школ|класс|лице|гимнази|преподават|учител)", re.IGNORECASE)
NAME_RE = re.compile(
    r"\b[А-ЯЁ][а-яё]{2,}(?:ов|ев|ёв|ин|ын|ский|ская|цкий|цкая|ко|ук|юк)\b"
)
FIO_RE = re.compile(r"\b[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}\s+[А-ЯЁ][а-яё]{2,}\b")
DIGITS_RE = re.compile(r"(?<!\d)\d{6,}(?!\d)")


@dataclass(frozen=True)
class ScanResult:
    """Результат проверки: исход, фрагменты для показа и сработавшие правила."""

    status: str
    fragments: tuple[str, ...]
    rules: tuple[str, ...]

    @property
    def blocked(self) -> bool:
        return self.status != STATUS_CLEAN


@dataclass(frozen=True)
class BudgetState:
    spent_usd: float
    limit_usd: float
    allowed: bool
    warning: bool
    reason: str


def _fragment(text: str, match: re.Match[str], width: int = 35) -> str:
    start = max(0, match.start() - width)
    end = min(len(text), match.end() + width)
    return " ".join(text[start:end].split())


def anonymize(text: str) -> str:
    """Заменяет автоматически распознаваемые персональные данные токенами (MES-D133)."""
    result = PHONE_RE.sub("[ТЕЛЕФОН]", text or "")
    result = EMAIL_RE.sub("[EMAIL]", result)
    return CARD_RE.sub("[НОМЕР_КАРТЫ]", result)


def _collect(text, pattern, rule, fragments, rules) -> None:
    for match in pattern.finditer(text):
        fragments.append(_fragment(text, match))
        if rule not in rules:
            rules.append(rule)


def scan(text: str) -> ScanResult:
    """Три исхода: «чисто», «найдены ПД», «уверенно определить нельзя» (MES-D181)."""
    prepared = anonymize(text)
    fragments: list[str] = []
    rules: list[str] = []
    for pattern, rule in ((ADDRESS_RE, "адрес"), (SCHOOL_RE, "школа или класс")):
        _collect(prepared, pattern, rule, fragments, rules)
    if fragments:
        return ScanResult(STATUS_PII, tuple(fragments[:3]), tuple(rules))
    for pattern, rule in (
        (FIO_RE, "возможные фамилия, имя и отчество"),
        (NAME_RE, "возможная фамилия"),
        (DIGITS_RE, "длинная числовая последовательность"),
    ):
        _collect(prepared, pattern, rule, fragments, rules)
    if "@" in prepared:
        index = prepared.index("@")
        fragments.append(" ".join(prepared[max(0, index - 20): index + 20].split()))
        rules.append("символ @")
    if fragments:
        return ScanResult(STATUS_UNCERTAIN, tuple(fragments[:3]), tuple(rules))
    return ScanResult(STATUS_CLEAN, (), ())


def restrictions_text() -> str:
    """Перечень ограничений формулировок для шаблона задания (MES-D137)."""
    return "\n".join(
        f"- {rule}: например, {', '.join(examples)}" for rule, examples in RESTRICTIONS
    )


DEFAULT_TEMPLATE = (
    "Ты помогаешь детскому учебному клубу готовить короткие текстовые материалы "
    "для публикаций.\n"
    "Правила:\n"
    "- пиши по-русски, кратко, без канцелярита и без выдуманных фактов;\n"
    "- не используй персональные данные: имена, телефоны, адреса, названия школ и классов;\n"
    "- соблюдай ограничения формулировок:\n"
    "{restrictions}\n"
    "Задание:\n"
    "{task}"
)


def build_prompt(task: str, template: str | None = None) -> str:
    """Шаблон задания ИИ с ограничениями MES-D137 (T-FR05-07).

    Текст шаблона хранится в `app/templates/prompts` с версией (ARCHITECTURE §9);
    встроенный шаблон используется, если файл недоступен.
    """
    source = template or DEFAULT_TEMPLATE
    return source.replace("{restrictions}", restrictions_text()).replace(
        "{task}", task.strip()
    )


def budget_state(spent_usd: float, limit_usd: float) -> BudgetState:
    """Порог 80 % — предупреждение, 100 % — остановка (MES-D099)."""
    limit = max(0.0, float(limit_usd))
    spent = max(0.0, float(spent_usd))
    if limit and spent >= limit:
        return BudgetState(
            spent, limit, False, True,
            f"Лимит {limit:.2f} $ в месяц исчерпан: генерация остановлена (MES-D099).",
        )
    warning = bool(limit) and spent >= 0.8 * limit
    reason = f"Израсходовано {spent:.2f} $ из {limit:.2f} $" if warning else ""
    return BudgetState(spent, limit, True, warning, reason)
