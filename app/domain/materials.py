"""Правила материалов и разрешений (FR-05, MES-D045–MES-D047, MES-D134, MES-D137).

Домен не выполняет ввод-вывод. Материал без действующего разрешения
во внешний канал не передаётся; разрешение ограничено одним
каналом, составом материалов и сроком. Платное размещение требует
отдельного предварительного согласования (MES-D080).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

KIND_LABELS: dict[str, str] = {
    "text": "Текст",
    "photo": "Фотография",
}

STATUS_LABELS: dict[str, str] = {
    "draft": "Черновик",
    "approved": "Утверждён",
    "used": "Использован",
    "archived": "В архиве",
}

PACKAGE_STATUS_LABELS: dict[str, str] = {
    "draft": "Черновик",
    "active": "Действует",
    "scheduled": "Срок не начался",
    "revoked": "Отозван",
    "expired": "Срок истёк",
}

# Разрешённые переходы статуса материала: черновик → утверждён → использован.
ALLOWED_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "draft": ("approved", "archived"),
    "approved": ("used", "archived", "draft"),
    "used": ("archived",),
    "archived": ("draft",),
}

# Перечень ограничений для материалов (MES-D137). Тот же список передаётся
# в шаблон задания ИИ на подэтапе 4.3 и показывается оператору при утверждении.
RESTRICTIONS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "Без гарантий результата или набора группы",
        ("гарантиру", "100 % результат", "100% результат", "точно запиш", "все запишутся"),
    ),
    (
        "Без неподтверждённых заявлений о превосходстве",
        ("лучш", "№1", "№ 1", "самый эффективн", "единственн"),
    ),
    (
        "Без давления на детей",
        ("заставьте ребёнка", "стыдно", "позор", "если не запишетесь, ребёнок"),
    ),
    (
        "Без упоминания лицензии или статуса программы без подтверждения владельца",
        ("лицензи", "аккредитац", "государственн"),
    ),
)

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(r"^[0-2][0-9]:[0-5][0-9]$")


def parse_date(raw: str | None, field: str) -> str:
    """Проверяет дату в формате ГГГГ-ММ-ДД и возвращает её же."""
    text = (raw or "").strip()
    if not DATE_RE.match(text):
        raise ValueError(f"{field}: укажите дату в формате ГГГГ-ММ-ДД")
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field}: такой даты не существует") from exc
    return text


def parse_time(raw: str | None, field: str) -> str | None:
    """Проверяет необязательное время ЧЧ:ММ; пустое значение — не сообщено."""
    text = (raw or "").strip()
    if not text:
        return None
    if not TIME_RE.match(text):
        raise ValueError(f"{field}: укажите время в формате ЧЧ:ММ")
    return text


def today_from(now_iso: str) -> str:
    """Дата текущего момента в UTC — граница срока действия разрешения."""
    return (now_iso or "")[:10]



@dataclass(frozen=True)
class RestrictionHit:
    """Сработавшее ограничение MES-D137: формулировка и найденные слова."""

    rule: str
    found: tuple[str, ...]


def restriction_hits(text: str | None) -> tuple[RestrictionHit, ...]:
    """Ищет в тексте формулировки из перечня ограничений (MES-D137).

    Проверка справочная: она не блокирует сохранение, а напоминает
    оператору сверить материал перед утверждением (MES-D034, MES-D137).
    """
    lowered = (text or "").lower()
    hits: list[RestrictionHit] = []
    for rule, phrases in RESTRICTIONS:
        found = tuple(phrase for phrase in phrases if phrase in lowered)
        if found:
            hits.append(RestrictionHit(rule, found))
    return tuple(hits)


@dataclass(frozen=True)
class PackageState:
    """Действующее состояние разрешения с учётом срока."""

    effective: str
    active: bool
    reason: str


def package_state(status: str, period_start: str, period_end: str, today: str) -> PackageState:
    """Считает состояние разрешения: срок, отзыв и черновик прекращают действие.

    Даты сравниваются как ISO-строки: `period_start` и `period_end`
    включаются; `today` — дата UTC из `now_iso`.
    """
    if status == "revoked":
        return PackageState("revoked", False, "Разрешение отозвано пользователем")
    if status == "expired":
        return PackageState("expired", False, "Срок действия истёк")
    if status != "active":
        return PackageState("draft", False, "Разрешение не активировано")
    if today and period_start and today < period_start:
        return PackageState("scheduled", False, "Срок действия ещё не начался")
    if today and period_end and today > period_end:
        return PackageState("expired", False, "Срок действия истёк")
    return PackageState("active", True, "")


def transfer_block_reason(
    state: PackageState,
    *,
    in_package: bool,
    channel_matches: bool,
    paid_placement: bool,
    paid_approved: bool,
) -> str:
    """Причина запрета передачи материала во внешний канал; пусто — можно."""
    if not state.active:
        return f"Передача заблокирована: {state.reason.lower()}."
    if not in_package:
        return "Материал не входит в состав этого разрешения."
    if not channel_matches:
        return "Разрешение оформлено на другой канал: передача по этому каналу не разрешена."
    if paid_placement and not paid_approved:
        return (
            "Платное размещение запрещено без отдельного предварительного "
            "согласования (MES-D080)."
        )
    return ""


def can_move(current: str, target: str) -> bool:
    """Проверяет допустимость перехода статуса материала."""
    return target in ALLOWED_TRANSITIONS.get(current, ())


def material_label(title: str | None, content: str | None, material_id: int) -> str:
    """Название материала для списков: заголовок, первая строка или номер."""
    text = (title or "").strip()
    if text:
        return text
    lines = (content or "").strip().splitlines()
    if lines and lines[0].strip():
        return lines[0].strip()[:80]
    return f"Материал №{material_id}"
