"""Правила учёта групп и расчёта загрузки (FR-01, FR-02).

Домен не выполняет ввод-вывод. Неизвестные значения («не сообщено»)
остаются как None и не заменяются нулями или расчётными значениями.
Расчёт заполнения — ARCHITECTURE.md, раздел 10.1.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

WEEKDAYS: dict[int, str] = {1: "Пн", 2: "Вт", 3: "Ср", 4: "Чт", 5: "Пт", 6: "Сб", 7: "Вс"}

STATUS_LABELS: dict[str, str] = {
    "active": "Работает",
    "recruiting": "Идёт набор",
    "closed": "Закрыта",
}

DATA_STATE_LABELS: dict[str, str] = {
    "actual": "Данные есть",
    "unknown": "Не сообщено",
}

FREE_SOURCE_LABELS: dict[str, str] = {
    "stated": "по данным учёта",
    "calculated": "расчёт по вместимости",
    "unknown": "не сообщено",
}


def split_weekdays(raw: str) -> tuple[int, ...]:
    """Проверяет и нормализует дни недели: '3,1' → (1, 3)."""
    text = (raw or "").strip()
    if not text:
        raise ValueError("Укажите хотя бы один день недели")
    days: set[int] = set()
    for part in (piece.strip() for piece in text.split(",")):
        if not part:
            continue
        try:
            day = int(part)
        except ValueError as exc:
            raise ValueError("Дни недели задаются числами от 1 (Пн) до 7 (Вс)") from exc
        if day not in WEEKDAYS:
            raise ValueError("Дни недели задаются числами от 1 (Пн) до 7 (Вс)")
        days.add(day)
    if not days:
        raise ValueError("Укажите хотя бы один день недели")
    return tuple(sorted(days))


def weekday_label(raw: str) -> str:
    """Человекочитаемые дни недели; некорректный текст возвращается как есть."""
    try:
        days = split_weekdays(raw)
    except ValueError:
        return (raw or "").strip() or "не сообщено"
    return ", ".join(WEEKDAYS[day] for day in days)


def parse_start_time(raw: str) -> str:
    """Проверяет время начала ЧЧ:ММ и возвращает нормализованное значение."""
    text = (raw or "").strip()
    if len(text) != 5 or text[2] != ":":
        raise ValueError("Время начала указывается в формате ЧЧ:ММ")
    hours, minutes = text[:2], text[3:]
    if not (hours.isdigit() and minutes.isdigit()):
        raise ValueError("Время начала указывается в формате ЧЧ:ММ")
    hour, minute = int(hours), int(minutes)
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("Время начала вне диапазона 00:00–23:59")
    return f"{hour:02d}:{minute:02d}"


def schedule_pairs(weekdays: str, times: Mapping[str, str]) -> tuple[tuple[int, str], ...]:
    """Расписание по дням: каждому выбранному дню — своё время начала."""
    pairs: list[tuple[int, str]] = []
    for day in split_weekdays(weekdays):
        raw = times.get(str(day), "")
        if not (raw or "").strip():
            raise ValueError(f"Укажите время начала для дня {WEEKDAYS[day]}")
        pairs.append((day, parse_start_time(raw)))
    return tuple(pairs)


def schedule_from_legacy(weekdays: str, start_time: str) -> tuple[tuple[int, str], ...]:
    """Прежний формат «дни + одно время» → расписание по дням."""
    value = parse_start_time(start_time)
    return tuple((day, value) for day in split_weekdays(weekdays))


def schedule_legacy(pairs: tuple[tuple[int, str], ...]) -> tuple[str, str]:
    """Совместимое представление: дни строкой и время первого дня."""
    if not pairs:
        raise ValueError("Укажите хотя бы один день недели")
    ordered = sorted(pairs)
    return ",".join(str(day) for day, _ in ordered), ordered[0][1]


def format_schedule(raw: str) -> str:
    """Строка расписания из БД ('1=15:30;3=17:00') → «Пн 15:30, Ср 17:00»."""
    pairs: list[tuple[int, str]] = []
    for part in (raw or "").split(";"):
        day, _, time = part.partition("=")
        text = day.strip()
        if text.isdigit() and int(text) in WEEKDAYS and time.strip():
            pairs.append((int(text), time.strip()))
    if not pairs:
        return "не сообщено"
    return ", ".join(f"{WEEKDAYS[day]} {time}" for day, time in sorted(set(pairs)))


def schedule_times(raw: str) -> dict[str, str]:
    """Времена по дням для формы: {'1': '15:30', '3': '17:00'}."""
    times: dict[str, str] = {}
    for part in (raw or "").split(";"):
        day, _, time = part.partition("=")
        text = day.strip()
        if text.isdigit() and int(text) in WEEKDAYS and time.strip():
            times[text] = time.strip()
    return times


def optional_int(raw: str | int | None, field: str, minimum: int = 0) -> int | None:
    """Разбирает необязательное целое; пустое значение остаётся «не сообщено»."""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError(f"{field}: укажите целое число")
    if isinstance(raw, int):
        value = raw
    else:
        text = str(raw).strip()
        if not text:
            return None
        try:
            value = int(text)
        except ValueError as exc:
            raise ValueError(f"{field}: укажите целое число") from exc
    if value < minimum:
        raise ValueError(f"{field}: значение не может быть меньше {minimum}")
    if value > 2**63 - 1:
        raise ValueError(f"{field}: число слишком велико")
    return value


def data_state_for(capacity: int | None, enrolled: int | None) -> str:
    if capacity is not None and capacity > 0 and enrolled is not None:
        return "actual"
    return "unknown"


@dataclass(frozen=True)
class GroupLoad:
    """Результат расчёта загрузки одной группы."""

    free_seats: int | None
    free_source: str          # stated | calculated | unknown
    fill_pct: float | None
    data_known: bool
    mismatch: bool
    mismatch_text: str


def evaluate_group(
    capacity: int | None,
    enrolled: int | None,
    free_seats: int | None,
    data_state: str,
) -> GroupLoad:
    """Расчёт заполнения и свободных мест без подмены неизвестных значений."""
    data_known = data_state == data_state_for(capacity, enrolled) == "actual"
    fill_pct = round(100.0 * enrolled / capacity, 1) if data_known else None

    if free_seats is not None:
        free_value: int | None = free_seats
        free_source = "stated"
    elif capacity is not None and enrolled is not None:
        free_value = capacity - enrolled
        free_source = "calculated"
    else:
        free_value = None
        free_source = "unknown"

    mismatch = (
        capacity is not None
        and enrolled is not None
        and free_seats is not None
        and enrolled + free_seats != capacity
    )
    mismatch_text = (
        f"Занято {enrolled} + свободно {free_seats} = {enrolled + free_seats}, вместимость {capacity}"
        if mismatch
        else ""
    )
    return GroupLoad(free_value, free_source, fill_pct, data_known, mismatch, mismatch_text)


def _priority_basis(item: Mapping[str, Any]) -> str:
    if item["free_seats"] is not None and int(item["free_seats"]) > 0:
        parts = [f"Свободно {item['free_seats']}"]
        if item["capacity"] is not None:
            parts[0] += f" из {item['capacity']} мест"
        if item["fill_pct"] is not None:
            parts.append(f"заполнено {item['fill_pct']} %")
        if item["free_source"] == "calculated":
            parts.append("свободные места рассчитаны")
        return "; ".join(parts) + f"; данные от {item['data_at_short']}"
    if item["status"] == "recruiting" and item["data_state"] == "unknown":
        return f"Требует уточнения: идёт набор, занятость не сообщена; обновлено {item['data_at_short']}"
    if item["fill_pct"] is not None:
        return f"Заполнено {item['fill_pct']} %, свободных мест нет; данные от {item['data_at_short']}"
    return f"Данные о занятости не сообщены; обновлено {item['data_at_short']}"


def build_overview(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Строит список групп, приоритет недозагруженных и сводные показатели."""
    items: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        data_state = item.get("data_state") or "unknown"
        load = evaluate_group(
            item.get("capacity"), item.get("enrolled"), item.get("free_seats"), data_state
        )
        data_at = item.get("data_at") or item.get("updated_at") or ""
        item.update(
            {
                "data_state": data_state,
                "reported_free_seats": item.get("free_seats"),
                "free_seats": load.free_seats,
                "free_source": load.free_source,
                "free_source_label": FREE_SOURCE_LABELS[load.free_source],
                "fill_pct": load.fill_pct,
                "data_known": load.data_known,
                "mismatch": load.mismatch,
                "mismatch_text": load.mismatch_text,
                "weekdays_label": weekday_label(item.get("weekdays", "")),
                "schedule": (
                    format_schedule(item.get("schedule_raw", ""))
                    if item.get("schedule_raw")
                    else f"{weekday_label(item.get('weekdays', ''))} {item.get('start_time', '')}".strip()
                ),
                "status_label": STATUS_LABELS.get(item.get("status", ""), item.get("status", "")),
                "data_state_label": DATA_STATE_LABELS.get(data_state, data_state),
                "data_at": data_at,
                "data_at_short": str(data_at)[:16].replace("T", " "),
            }
        )
        item["basis"] = _priority_basis(item)
        items.append(item)

    priority = sorted(
        (item for item in items if item["free_seats"] is not None and int(item["free_seats"]) > 0),
        key=lambda item: (-int(item["free_seats"]), int(item["id"])),
    )
    priority_ids = {item["id"] for item in priority}
    priority.extend(
        item
        for item in items
        if item["status"] == "recruiting"
        and item["data_state"] == "unknown"
        and item["id"] not in priority_ids
    )
    unknown = [item for item in items if not item["data_known"]]
    mismatches = [item for item in items if item["mismatch"]]
    known_fill = [item["fill_pct"] for item in items if item["fill_pct"] is not None]
    return {
        "groups": items,
        "priority": priority,
        "unknown": unknown,
        "mismatches": mismatches,
        "average_fill_pct": round(sum(known_fill) / len(known_fill), 1) if known_fill else None,
        "known_groups": len(known_fill),
        "total_groups": len(items),
        "free_total": sum(
            int(item["free_seats"]) for item in items if item["free_seats"] is not None
        ),
        "capacity_total": sum(
            int(item["capacity"]) for item in items if item["capacity"] is not None
        ),
    }
