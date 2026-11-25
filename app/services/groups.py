"""Справочники направлений и групп, фиксация занятости (FR-01, FR-02).

Источник данных первой версии — только ручной ввод (MES-D103).
Неизвестные значения сохраняются как NULL, расхождение вместимости
не исправляется автоматически.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..domain.groups import (
    build_overview,
    data_state_for,
    schedule_from_legacy,
    schedule_legacy,
)
from ..infra.db import fetch_all, fetch_one, transaction
from ..infra.logging import Journal

GROUP_STATUSES = {"active", "recruiting", "closed"}


class GroupError(ValueError):
    pass


def _clean(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


def _ensure_business(conn: sqlite3.Connection, business_id: int) -> None:
    if fetch_one(conn, "SELECT id FROM business WHERE id = ?", (business_id,)) is None:
        raise GroupError("Бизнес не найден")


def create_direction(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    name: str,
    age_group: str | None = None,
    lesson_format: str | None = None,
    price_rub: int | None = None,
    note: str | None = None,
) -> int:
    """Создаёт направление: название и значения по умолчанию для групп (MES-D159)."""
    fields = _direction_fields(name, age_group, lesson_format, price_rub, note)
    with transaction(conn):
        _ensure_business(conn, business_id)
        _check_direction_name(conn, business_id, fields[0], fields[1])
        cursor = conn.execute(
            "INSERT INTO direction (business_id, name, age_group, lesson_format, price_rub, note)"
            " VALUES (?,?,?,?,?,?)",
            (business_id, *fields),
        )
        return int(cursor.lastrowid)


def _direction_fields(
    name: str, age_group: str | None, lesson_format: str | None,
    price_rub: int | None, note: str | None,
) -> tuple[str, str | None, str | None, int | None, str | None]:
    clean_name = (name or "").strip()
    if not clean_name:
        raise GroupError("Название направления обязательно")
    if price_rub is not None and (type(price_rub) is not int or not 0 <= price_rub <= 2**63 - 1):
        raise GroupError("Цена указывается целым числом рублей")
    return clean_name, _clean(age_group), _clean(lesson_format), price_rub, _clean(note)


def _check_direction_name(
    conn: sqlite3.Connection, business_id: int, name: str,
    age_group: str | None, direction_id: int | None = None,
) -> None:
    # SQLite UNIQUE допускает несколько NULL. Проверка выполняется внутри BEGIN IMMEDIATE.
    if fetch_one(
        conn,
        "SELECT id FROM direction WHERE business_id = ? AND name = ?"
        " AND age_group IS ? AND id IS NOT ?",
        (business_id, name, age_group, direction_id),
    ) is not None:
        raise GroupError("Направление с таким названием и возрастом уже есть")


def get_direction(conn: sqlite3.Connection, business_id: int, direction_id: int) -> sqlite3.Row:
    row = fetch_one(conn, "SELECT * FROM direction WHERE id = ? AND business_id = ?",
                    (direction_id, business_id))
    if row is None:
        raise PermissionError("Направление недоступно для текущего профиля")
    return row


def update_direction(
    conn: sqlite3.Connection,
    business_id: int,
    direction_id: int,
    *,
    name: str,
    age_group: str | None,
    lesson_format: str | None,
    price_rub: int | None,
    note: str | None,
) -> None:
    fields = _direction_fields(name, age_group, lesson_format, price_rub, note)
    with transaction(conn):
        get_direction(conn, business_id, direction_id)
        _check_direction_name(conn, business_id, fields[0], fields[1], direction_id)
        conn.execute(
            "UPDATE direction SET name = ?, age_group = ?, lesson_format = ?, price_rub = ?, note = ?"
            " WHERE id = ? AND business_id = ?",
            (*fields, direction_id, business_id),
        )


def list_directions(conn: sqlite3.Connection, business_id: int) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        "SELECT d.id, d.name, d.age_group, d.lesson_format, d.price_rub, d.note,"
        " (SELECT count(*) FROM study_group g WHERE g.direction_id = d.id AND g.business_id = d.business_id) AS groups_count"
        " FROM direction d WHERE d.business_id = ?"
        " ORDER BY d.name, COALESCE(d.age_group, ''), d.id",
        (business_id,),
    )


def _validated(
    conn: sqlite3.Connection,
    business_id: int,
    direction_id: int,
    weekdays: str,
    start_time: str,
    capacity: int | None,
    enrolled: int | None,
    free_seats: int | None,
    status: str,
    schedule: tuple[tuple[int, str], ...] | None = None,
    age_group: str | None = None,
    lesson_format: str | None = None,
    price_rub: int | None = None,
) -> dict[str, Any]:
    if fetch_one(
        conn,
        "SELECT id FROM direction WHERE id = ? AND business_id = ?",
        (direction_id, business_id),
    ) is None:
        raise GroupError("Направление не найдено в текущем бизнесе")
    if status not in GROUP_STATUSES:
        raise GroupError("Недопустимый статус группы")
    if capacity is not None and capacity <= 0:
        raise GroupError("Вместимость должна быть больше нуля")
    if enrolled is not None and enrolled < 0:
        raise GroupError("Занято: значение не может быть отрицательным")
    if free_seats is not None and free_seats < 0:
        raise GroupError("Свободно: значение не может быть отрицательным")
    if price_rub is not None and (type(price_rub) is not int or not 0 <= price_rub <= 2**63 - 1):
        raise GroupError("Цена указывается целым числом рублей")
    pairs = schedule if schedule is not None else schedule_from_legacy(weekdays, start_time)
    days, first_time = schedule_legacy(pairs)
    return {
        "weekdays": days,
        "start_time": first_time,
        "schedule": tuple(sorted(pairs)),
        "age_group": _clean(age_group),
        "lesson_format": _clean(lesson_format),
        "price_rub": price_rub,
        "data_state": data_state_for(capacity, enrolled),
    }


def _capture(
    conn: sqlite3.Connection,
    group_id: int,
    capacity: int | None,
    enrolled: int | None,
    free_seats: int | None,
    now_iso: str,
) -> None:
    """Фиксирует изменение исходных данных занятости."""
    conn.execute(
        "INSERT INTO occupancy_snapshot (group_id, enrolled, free_seats, capacity, captured_at,"
        " is_baseline, source) VALUES (?,?,?,?,?,0,'manual')",
        (group_id, enrolled, free_seats, capacity, now_iso),
    )


def create_group(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    direction_id: int,
    weekdays: str = "",
    start_time: str = "",
    capacity: int | None = None,
    enrolled: int | None = None,
    free_seats: int | None = None,
    status: str = "active",
    note: str | None = None,
    now_iso: str,
    schedule: tuple[tuple[int, str], ...] | None = None,
    age_group: str | None = None,
    lesson_format: str | None = None,
    price_rub: int | None = None,
) -> int:
    """Создаёт группу со снимком, если сообщено хотя бы одно число.

    `schedule` — расписание по дням (день, время). Прежние `weekdays` и
    `start_time` принимаются для совместимости и раскладываются на все дни.
    Возраст, формат и цена задаются на уровне группы (MES-D158).
    """
    with transaction(conn):
        _ensure_business(conn, business_id)
        values = _validated(
            conn, business_id, direction_id, weekdays, start_time,
            capacity, enrolled, free_seats, status, schedule,
            age_group, lesson_format, price_rub,
        )
        cursor = conn.execute(
            "INSERT INTO study_group (business_id, direction_id, weekdays, start_time, capacity,"
            " enrolled, free_seats, data_state, status, note, updated_at,"
            " age_group, lesson_format, price_rub)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                business_id,
                direction_id,
                values["weekdays"],
                values["start_time"],
                capacity,
                enrolled,
                free_seats,
                values["data_state"],
                status,
                _clean(note),
                now_iso,
                values["age_group"],
                values["lesson_format"],
                values["price_rub"],
            ),
        )
        group_id = int(cursor.lastrowid)
        _save_schedule(conn, group_id, values["schedule"])
        if any(value is not None for value in (capacity, enrolled, free_seats)):
            _capture(conn, group_id, capacity, enrolled, free_seats, now_iso)
    return group_id


def _save_schedule(
    conn: sqlite3.Connection, group_id: int, schedule: tuple[tuple[int, str], ...]
) -> None:
    conn.execute("DELETE FROM study_group_schedule WHERE group_id = ?", (group_id,))
    conn.executemany(
        "INSERT INTO study_group_schedule (group_id, weekday, start_time) VALUES (?,?,?)",
        [(group_id, day, time) for day, time in schedule],
    )


def _current_schedule(conn: sqlite3.Connection, group_id: int) -> tuple[tuple[int, str], ...]:
    rows = conn.execute(
        "SELECT weekday, start_time FROM study_group_schedule WHERE group_id = ? ORDER BY weekday",
        (group_id,),
    ).fetchall()
    return tuple((int(row["weekday"]), str(row["start_time"])) for row in rows)


def update_group(
    conn: sqlite3.Connection,
    business_id: int,
    group_id: int,
    *,
    direction_id: int,
    weekdays: str = "",
    start_time: str = "",
    capacity: int | None,
    enrolled: int | None,
    free_seats: int | None,
    status: str,
    note: str | None,
    now_iso: str,
    journal: Journal | None = None,
    schedule: tuple[tuple[int, str], ...] | None = None,
    age_group: str | None = None,
    lesson_format: str | None = None,
    price_rub: int | None = None,
) -> bool:
    """Обновляет группу; возвращает False, если повторная запись ничего не меняет."""
    clean_note = _clean(note)
    with transaction(conn):
        current = get_group(conn, business_id, group_id)
        values = _validated(
            conn, business_id, direction_id, weekdays, start_time,
            capacity, enrolled, free_seats, status, schedule,
            age_group, lesson_format, price_rub,
        )
        occupancy_changed = (current["capacity"], current["enrolled"], current["free_seats"]) != (
            capacity, enrolled, free_seats
        )
        schedule_changed = _current_schedule(conn, group_id) != values["schedule"]
        if (
            not occupancy_changed
            and not schedule_changed
            and current["direction_id"] == direction_id
            and current["weekdays"] == values["weekdays"]
            and current["start_time"] == values["start_time"]
            and current["data_state"] == values["data_state"]
            and current["status"] == status
            and current["note"] == clean_note
            and current["age_group"] == values["age_group"]
            and current["lesson_format"] == values["lesson_format"]
            and current["price_rub"] == values["price_rub"]
        ):
            return False
        conn.execute(
            "UPDATE study_group SET direction_id = ?, weekdays = ?, start_time = ?, capacity = ?,"
            " enrolled = ?, free_seats = ?, data_state = ?, status = ?, note = ?, updated_at = ?,"
            " age_group = ?, lesson_format = ?, price_rub = ?"
            " WHERE id = ? AND business_id = ?",
            (
                direction_id,
                values["weekdays"],
                values["start_time"],
                capacity,
                enrolled,
                free_seats,
                values["data_state"],
                status,
                clean_note,
                now_iso,
                values["age_group"],
                values["lesson_format"],
                values["price_rub"],
                group_id,
                business_id,
            ),
        )
        if schedule_changed:
            _save_schedule(conn, group_id, values["schedule"])
        if occupancy_changed:
            _capture(conn, group_id, capacity, enrolled, free_seats, now_iso)
    if occupancy_changed and journal is not None:
        journal.tech("info", "MOD-GROUPS", "occupancy.captured", "Зафиксирована занятость",
                     {"business_id": business_id, "group_id": group_id})
    return True


GROUP_SELECT = (
    "SELECT g.id, g.business_id, g.direction_id, g.weekdays, g.start_time, g.capacity,"
    " g.enrolled, g.free_seats, g.data_state, g.status, g.note, g.updated_at,"
    " g.age_group AS group_age_group, g.lesson_format AS group_lesson_format,"
    " g.price_rub AS group_price_rub,"
    " COALESCE(g.age_group, d.age_group) AS age_group,"
    " COALESCE(g.lesson_format, d.lesson_format) AS lesson_format,"
    " COALESCE(g.price_rub, d.price_rub) AS price_rub,"
    " d.age_group AS direction_age_group, d.lesson_format AS direction_lesson_format,"
    " d.price_rub AS direction_price_rub, d.name AS direction,"
    " (SELECT max(s.captured_at) FROM occupancy_snapshot s WHERE s.group_id = g.id) AS data_at,"
    " (SELECT group_concat(s.weekday || '=' || s.start_time, ';')"
    "   FROM study_group_schedule s WHERE s.group_id = g.id) AS schedule_raw"
    " FROM study_group g JOIN direction d ON d.id = g.direction_id AND d.business_id = g.business_id"
)


def get_group(conn: sqlite3.Connection, business_id: int, group_id: int) -> sqlite3.Row:
    row = fetch_one(conn, GROUP_SELECT + " WHERE g.id = ? AND g.business_id = ?", (group_id, business_id))
    if row is None:
        raise PermissionError("Группа недоступна для текущего профиля")
    return row


def list_groups(conn: sqlite3.Connection, business_id: int) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        GROUP_SELECT + " WHERE g.business_id = ? ORDER BY d.name, COALESCE(g.age_group, ''), g.id",
        (business_id,),
    )


def load_overview(conn: sqlite3.Connection, business_id: int) -> dict[str, Any]:
    """Анализ загрузки на текущий момент; пересчёт выполняется на чтении."""
    return build_overview([dict(row) for row in list_groups(conn, business_id)])
