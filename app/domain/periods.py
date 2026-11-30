"""Границы недель и месяцев по Москве (FR-06, MES-D205, MES-D209).

Домен не выполняет ввод-вывод и не зависит от часов: функции получают даты.
Неделя — с понедельника по воскресенье; месяц — календарный.
"""

from __future__ import annotations

from datetime import date, timedelta


def parse_day(value: str | date | None, field: str = "Дата") -> date:
    """Разбирает дату ГГГГ-ММ-ДД; пустое значение и иной формат — ошибка."""
    if isinstance(value, date):
        return value
    text = (value or "").strip()
    if not text:
        raise ValueError(f"{field}: укажите дату в формате ГГГГ-ММ-ДД")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{field}: укажите дату в формате ГГГГ-ММ-ДД") from exc


def week_bounds(day: date) -> tuple[str, str]:
    """Границы недели: понедельник и воскресенье в ISO-датах."""
    monday = day - timedelta(days=day.weekday())
    return monday.isoformat(), (monday + timedelta(days=6)).isoformat()


def month_bounds(day: date) -> tuple[str, str]:
    """Границы календарного месяца: первое и последнее число."""
    first = day.replace(day=1)
    next_month = (first + timedelta(days=32)).replace(day=1)
    return first.isoformat(), (next_month - timedelta(days=1)).isoformat()


def next_month_first(day: date) -> date:
    return (day.replace(day=1) + timedelta(days=32)).replace(day=1)


def evaluation_window(launch: date) -> tuple[date, date]:
    """Два полных календарных месяца после запуска (MES-D209).

    Если запуск был первого числа, месяц запуска входит в расчёт.
    Возвращает первый день первого месяца и последний день второго.
    """
    start = launch.replace(day=1) if launch.day == 1 else next_month_first(launch)
    deadline = next_month_first(next_month_first(start)) - timedelta(days=1)
    return start, deadline


def weeks_in_period(start: date, end: date) -> list[tuple[str, str]]:
    """Недели, пересекающие период; границы — ISO-даты понедельника и воскресенья."""
    if end < start:
        raise ValueError("Дата окончания периода раньше даты начала")
    result: list[tuple[str, str]] = []
    monday = start - timedelta(days=start.weekday())
    while monday <= end:
        result.append((monday.isoformat(), (monday + timedelta(days=6)).isoformat()))
        monday += timedelta(days=7)
    return result


def week_inside(period_start: date, period_end: date, week: tuple[str, str]) -> bool:
    """Полностью ли неделя попадает в выбранный период."""
    return week[0] >= period_start.isoformat() and week[1] <= period_end.isoformat()
