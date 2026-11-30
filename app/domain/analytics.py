"""Правила аналитики цикла (FR-06, MES-D205–MES-D209).

Домен не выполняет ввод-вывод. Здесь: сопоставление событий обращения
показателям, привязка события к группе по истории, классификация источников
и оценка показателя успеха. Персональные данные в домен не передаются.
"""

from __future__ import annotations

from datetime import date
from typing import Iterable, Mapping, Sequence

# Событие истории обращения -> показатель отчёта (MES-D205).
EVENT_METRICS: dict[str, str] = {
    "created": "inquiries",
    "reopened": "returns",
    "trial_scheduled": "trials_scheduled",
    "trial_done": "trials_done",
    "enrolled": "enrollments",
    "client": "clients",
    "refused": "refusals",
}

METRIC_ORDER: tuple[str, ...] = (
    "inquiries",
    "returns",
    "trials_scheduled",
    "trials_done",
    "enrollments",
    "clients",
    "refusals",
)

METRIC_LABELS: dict[str, str] = {
    "inquiries": "Обращения",
    "returns": "Повторные обращения",
    "trials_scheduled": "Пробные назначены",
    "trials_done": "Пробные проведены",
    "enrollments": "Записи в группы",
    "clients": "Переходы в клиента",
    "refusals": "Отказы",
}

UNKNOWN_SOURCE = "другое или не указано"
UNKNOWN_GROUP_LABEL = "группа не определена"

STATUS_LABELS: dict[str, str] = {
    "not_configured": "цели не заданы",
    "awaiting_launch": "дата запуска не задана",
    "no_data": "нет данных",
    "pending": "срок не истёк",
    "met": "цель достигнута",
    "missed": "цель не достигнута",
}


def normalize_source(value: object) -> str:
    """Нормализация названия источника: регистр и лишние пробелы не важны."""
    return " ".join(str(value or "").split()).casefold()


def classify_source(raw: object, allowed: Iterable[str]) -> str:
    """Источник из согласованного перечня либо «другое или не указано» (MES-D208).

    Произвольный текст не копируется: значение вне перечня заменяется меткой.
    """
    key = normalize_source(raw)
    for name in allowed:
        if key and key == normalize_source(name):
            return name
    return UNKNOWN_SOURCE


def percent(part: int | None, total: int | None) -> int | None:
    """Доля в процентах; при отсутствии данных — None, а не ноль."""
    if part is None or total is None or total <= 0:
        return None
    return int(round(part * 100 / total))


def seats_status(
    baseline: int | None,
    current: int | None,
    target: int | None,
    deadline: date | None,
    today: date,
) -> str:
    """Статус цели по занятым местам (MES-D107, MES-D209)."""
    if baseline is None or target is None or current is None:
        return "no_data"
    if current >= target:
        return "met"
    if deadline is None:
        return "pending"
    return "missed" if today > deadline else "pending"


def chinese_status(pct: int | None, deadline: date | None, today: date, target_pct: int = 70) -> str:
    """Статус цели по заполнению китайских групп (MES-D107, MES-D209)."""
    if pct is None:
        return "no_data"
    if pct >= target_pct:
        return "met"
    if deadline is None:
        return "pending"
    return "missed" if today > deadline else "pending"


def attribute_events(rows: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    """Сопоставляет события показателям и группе, действовавшей в момент события.

    `rows` — события одного или нескольких обращений с полями: inquiry_id,
    event_id, type, occurred_at (datetime), from_group_id, to_group_id,
    group_id (текущая группа карточки), source. Возвращает список записей
    с полями inquiry_id, metric, group_id, occurred_at, source.

    Начальная группа восстанавливается по первому событию смены группы
    (MES-D151, MES-D207); если смены не было — берётся текущая группа.
    """
    by_inquiry: dict[int, list[Mapping[str, object]]] = {}
    for row in rows:
        by_inquiry.setdefault(int(row["inquiry_id"]), []).append(row)

    result: list[dict[str, object]] = []
    for inquiry_id, items in by_inquiry.items():
        ordered = sorted(items, key=lambda row: (row["occurred_at"], int(row.get("event_id") or 0)))
        current = ordered[0].get("group_id")
        for row in ordered:
            if row["type"] == "group_changed" and row.get("from_group_id") is not None:
                current = row.get("from_group_id")
                break
        for row in ordered:
            if row["type"] == "group_changed":
                if row.get("to_group_id") is not None:
                    current = row.get("to_group_id")
                continue
            metric = EVENT_METRICS.get(str(row["type"]))
            if metric is None:
                continue
            result.append(
                {
                    "inquiry_id": inquiry_id,
                    "metric": metric,
                    "group_id": None if current is None else int(current),
                    "occurred_at": row["occurred_at"],
                    "source": row.get("source"),
                }
            )
    return result
