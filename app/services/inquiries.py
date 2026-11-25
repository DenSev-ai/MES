"""Карточки обращений и переходы FR-03 (MES-D063, MES-D146–MES-D152).

Все чтения и изменения ограничены текущим бизнесом, включая операции по
известному идентификатору. Сохранение статуса и событие истории выполняются
в одной транзакции (MES-D152).
"""

from __future__ import annotations

import sqlite3
from typing import Any, Sequence

from ..domain.groups import format_schedule, optional_int, weekday_label
from ..domain.inquiries import (
    EVENT_LABELS,
    UNFINISHED_STATUSES,
    Action,
    action_for,
    actions_for,
    can_change_group,
    next_action_overdue,
    parse_action_date,
    status_label,
)
from ..infra.db import fetch_all, fetch_one, transaction

TEXT_LIMIT = 120
ACTION_TYPE_LIMIT = 60


class InquiryError(ValueError):
    pass


INQUIRY_SELECT = (
    "SELECT i.id, i.business_id, i.group_id, i.source, i.parent_name, i.parent_contact,"
    " i.child_name, i.child_age, i.status, i.contact_result, i.next_action_type,"
    " i.next_action_date, i.is_client, i.created_at, i.updated_at, i.last_contact_at,"
    " d.name AS direction, COALESCE(g.age_group, d.age_group) AS age_group,"
    " COALESCE(g.lesson_format, d.lesson_format) AS lesson_format,"
    " COALESCE(g.price_rub, d.price_rub) AS price_rub, g.weekdays, g.start_time,"
    " g.status AS group_status,"
    " (SELECT group_concat(s.weekday || '=' || s.start_time, ';')"
    "   FROM study_group_schedule s WHERE s.group_id = i.group_id) AS schedule_raw"
    " FROM inquiry i"
    " JOIN study_group g ON g.id = i.group_id"
    " JOIN direction d ON d.id = g.direction_id AND d.business_id = i.business_id"
)


def _clean(value: str | None, field: str, limit: int = TEXT_LIMIT) -> str | None:
    text = (value or "").strip()
    if not text:
        return None
    if len(text) > limit:
        raise InquiryError(f"{field}: не более {limit} символов")
    return text


def _required(value: str | None, field: str, limit: int = TEXT_LIMIT) -> str:
    text = _clean(value, field, limit)
    if not text:
        raise InquiryError(f"{field}: обязательное поле")
    return text


def _parse_date(value: str | None) -> str | None:
    try:
        return parse_action_date(value)
    except ValueError as exc:
        raise InquiryError(str(exc)) from exc


def _action(status: str, key: str) -> Action:
    try:
        return action_for(status, key)
    except ValueError as exc:
        raise InquiryError(str(exc)) from exc


def _group_for_business(conn: sqlite3.Connection, business_id: int, group_id: int) -> sqlite3.Row:
    """Группа назначения должна принадлежать текущему бизнесу и быть открытой."""
    row = fetch_one(
        conn,
        "SELECT id, status FROM study_group WHERE id = ? AND business_id = ?",
        (group_id, business_id),
    )
    if row is None:
        raise InquiryError("Группа не найдена в текущем бизнесе")
    if row["status"] == "closed":
        raise InquiryError("Группа закрыта: выберите другую группу")
    return row


def get_inquiry(conn: sqlite3.Connection, business_id: int, inquiry_id: int) -> sqlite3.Row:
    row = fetch_one(
        conn, INQUIRY_SELECT + " WHERE i.id = ? AND i.business_id = ?", (inquiry_id, business_id)
    )
    if row is None:
        raise PermissionError("Обращение недоступно для текущего профиля")
    return row


def list_inquiries(conn: sqlite3.Connection, business_id: int) -> list[sqlite3.Row]:
    """Обращения бизнеса: сначала незавершённые, затем отказы и клиенты."""
    return fetch_all(
        conn,
        INQUIRY_SELECT
        + " WHERE i.business_id = ?"
        " ORDER BY CASE i.status WHEN 'client' THEN 2 WHEN 'refused' THEN 1 ELSE 0 END,"
        " i.created_at DESC, i.id DESC",
        (business_id,),
    )


def create_inquiry(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    group_id: int | None,
    source: str | None,
    parent_name: str | None,
    parent_contact: str | None,
    child_name: str | None,
    child_age: int | str | None = None,
    next_action_type: str | None = None,
    next_action_date: str | None = None,
    now_iso: str,
) -> int:
    """Создаёт карточку обращения с историей; группа обязательна (FR-03, MES-D073)."""
    if group_id is None:
        raise InquiryError("Выберите группу: обращение без группы не создаётся")
    fields = {
        "source": _required(source, "Источник обращения"),
        "parent_name": _required(parent_name, "Имя родителя"),
        "parent_contact": _required(parent_contact, "Контакт родителя"),
        "child_name": _required(child_name, "Имя ребёнка"),
    }
    age = optional_int(child_age, "Возраст ребёнка", 0)
    if age is not None and age > 99:
        raise InquiryError("Возраст ребёнка: не более 99")
    action_date = _parse_date(next_action_date)
    action_type = _clean(next_action_type, "Тип следующего действия", ACTION_TYPE_LIMIT)
    if action_date and not action_type:
        raise InquiryError("Укажите тип следующего действия")
    with transaction(conn):
        _group_for_business(conn, business_id, int(group_id))
        cursor = conn.execute(
            "INSERT INTO inquiry (business_id, group_id, source, parent_name, parent_contact,"
            " child_name, child_age, status, next_action_type, next_action_date, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,'new',?,?,?,?)",
            (
                business_id,
                int(group_id),
                fields["source"],
                fields["parent_name"],
                fields["parent_contact"],
                fields["child_name"],
                age,
                action_type,
                action_date,
                now_iso,
                now_iso,
            ),
        )
        inquiry_id = int(cursor.lastrowid)
        conn.execute(
            "INSERT INTO inquiry_event (inquiry_id, type, to_status, occurred_at)"
            " VALUES (?, 'created', 'new', ?)",
            (inquiry_id, now_iso),
        )
    return inquiry_id


def apply_action(
    conn: sqlite3.Connection,
    business_id: int,
    inquiry_id: int,
    action_key: str,
    *,
    payment_confirmed: bool = False,
    now_iso: str,
) -> sqlite3.Row:
    """Выполняет разрешённый переход и пишет событие истории (FR-03).

    «Клиент» выставляется только после подтверждения фактически полученной
    оплаты, включая частичную (MES-D149, MES-D150). Сумма не запрашивается.
    """
    current = get_inquiry(conn, business_id, inquiry_id)
    action = _action(current["status"], action_key)
    if action.requires_payment and not payment_confirmed:
        raise InquiryError(
            "Перевод в «Клиент» возможен только после подтверждения фактического"
            " получения оплаты, в том числе частичной"
        )
    with transaction(conn):
        row = get_inquiry(conn, business_id, inquiry_id)
        action = _action(row["status"], action_key)
        conn.execute(
            "UPDATE inquiry SET status = ?, is_client = ?, updated_at = ?"
            " WHERE id = ? AND business_id = ?",
            (action.target, 1 if action.target == "client" else int(row["is_client"]),
             now_iso, inquiry_id, business_id),
        )
        conn.execute(
            "INSERT INTO inquiry_event (inquiry_id, type, from_status, to_status, occurred_at)"
            " VALUES (?,?,?,?,?)",
            (inquiry_id, action.event, row["status"], action.target, now_iso),
        )
    return get_inquiry(conn, business_id, inquiry_id)


def reopen(conn: sqlite3.Connection, business_id: int, inquiry_id: int, *, now_iso: str) -> sqlite3.Row:
    """Повторное открытие после отказа в той же карточке с сохранением отказа."""
    return apply_action(conn, business_id, inquiry_id, "reopen", now_iso=now_iso)


def change_group(
    conn: sqlite3.Connection,
    business_id: int,
    inquiry_id: int,
    group_id: int,
    *,
    now_iso: str,
) -> bool:
    """Меняет группу до записи и сохраняет прежнюю группу в истории (MES-D151).

    Повторная отправка с той же группой ничего не меняет и не создаёт событие.
    """
    current = get_inquiry(conn, business_id, inquiry_id)
    if not can_change_group(current["status"]):
        raise InquiryError("Смена группы доступна только до записи в группу")
    if int(group_id) == int(current["group_id"]):
        return False
    with transaction(conn):
        row = get_inquiry(conn, business_id, inquiry_id)
        if not can_change_group(row["status"]):
            raise InquiryError("Смена группы доступна только до записи в группу")
        _group_for_business(conn, business_id, group_id)
        conn.execute(
            "UPDATE inquiry SET group_id = ?, updated_at = ? WHERE id = ? AND business_id = ?",
            (int(group_id), now_iso, inquiry_id, business_id),
        )
        conn.execute(
            "INSERT INTO inquiry_event (inquiry_id, type, from_group_id, to_group_id, occurred_at)"
            " VALUES (?, 'group_changed', ?, ?, ?)",
            (inquiry_id, int(row["group_id"]), int(group_id), now_iso),
        )
    return True


def set_next_action(
    conn: sqlite3.Connection,
    business_id: int,
    inquiry_id: int,
    *,
    action_type: str | None,
    action_date: str | None,
    now_iso: str,
) -> sqlite3.Row:
    """Задаёт или снимает следующее действие незавершённого обращения (FR-03)."""
    current = get_inquiry(conn, business_id, inquiry_id)
    if current["status"] not in UNFINISHED_STATUSES:
        raise InquiryError("У завершённого обращения следующее действие не ведётся")
    clean_type = _clean(action_type, "Тип следующего действия", ACTION_TYPE_LIMIT)
    parsed_date = _parse_date(action_date)
    if parsed_date and not clean_type:
        raise InquiryError("Укажите тип следующего действия")
    with transaction(conn):
        conn.execute(
            "UPDATE inquiry SET next_action_type = ?, next_action_date = ?, updated_at = ?"
            " WHERE id = ? AND business_id = ?",
            (clean_type, parsed_date, now_iso, inquiry_id, business_id),
        )
    return get_inquiry(conn, business_id, inquiry_id)



HISTORY_SELECT = (
    "SELECT e.id, e.type, e.from_status, e.to_status, e.reminder_no, e.occurred_at,"
    " fd.name AS from_direction, fw.weekdays AS from_weekdays, fw.start_time AS from_time,"
    " (SELECT group_concat(s.weekday || '=' || s.start_time, ';')"
    "   FROM study_group_schedule s WHERE s.group_id = e.from_group_id) AS from_schedule_raw,"
    " td.name AS to_direction, tw.weekdays AS to_weekdays, tw.start_time AS to_time,"
    " (SELECT group_concat(s.weekday || '=' || s.start_time, ';')"
    "   FROM study_group_schedule s WHERE s.group_id = e.to_group_id) AS to_schedule_raw"
    " FROM inquiry_event e"
    " LEFT JOIN study_group fw ON fw.id = e.from_group_id"
    " LEFT JOIN direction fd ON fd.id = fw.direction_id"
    " LEFT JOIN study_group tw ON tw.id = e.to_group_id"
    " LEFT JOIN direction td ON td.id = tw.direction_id"
)


def _group_label(
    direction: object,
    schedule_raw: object = None,
    weekdays: object = None,
    start_time: object = None,
) -> str:
    if not direction:
        return "группа не указана"
    if schedule_raw:
        schedule = format_schedule(str(schedule_raw))
    else:
        schedule = f"{weekday_label(str(weekdays or ''))} {str(start_time or '')}".strip()
    return f"{direction} · {schedule}" if schedule and schedule != "не сообщено" else str(direction)


def describe(row: sqlite3.Row, today_iso: str = "") -> dict[str, Any]:
    """Представление карточки для интерфейса и списков незавершённых."""
    item: dict[str, Any] = dict(row)
    item["status_label"] = status_label(item["status"])
    item["schedule"] = (
        format_schedule(str(item["schedule_raw"]))
        if item.get("schedule_raw")
        else f"{weekday_label(str(item.get('weekdays') or ''))} {item.get('start_time') or ''}".strip()
    )
    item["group_label"] = _group_label(
        item.get("direction"), item.get("schedule_raw"), item.get("weekdays"), item.get("start_time")
    )
    item["actions"] = actions_for(item["status"])
    item["can_change_group"] = can_change_group(item["status"])
    item["no_next_action"] = not item.get("next_action_date") and not item.get("next_action_type")
    item["overdue"] = next_action_overdue(item.get("next_action_date"), today_iso)
    item["no_contact_result"] = not str(item.get("contact_result") or "").strip()
    item["created_short"] = str(item.get("created_at") or "")[:16].replace("T", " ")
    item["next_action_short"] = str(item.get("next_action_date") or "")
    item["age_label"] = "не сообщено" if item.get("child_age") is None else f"{item['child_age']} лет"
    return item


def history(conn: sqlite3.Connection, business_id: int, inquiry_id: int) -> list[dict[str, Any]]:
    """История обращения в порядке событий; проверка принадлежности бизнесу."""
    get_inquiry(conn, business_id, inquiry_id)
    result: list[dict[str, Any]] = []
    for row in fetch_all(conn, HISTORY_SELECT + " WHERE e.inquiry_id = ? ORDER BY e.occurred_at, e.id",
                         (inquiry_id,)):
        item: dict[str, Any] = dict(row)
        item["label"] = EVENT_LABELS.get(str(item["type"]), str(item["type"]))
        item["at_short"] = str(item["occurred_at"])[:16].replace("T", " ")
        if item["type"] == "group_changed":
            item["detail"] = (
                f"{_group_label(item['from_direction'], item.get('from_schedule_raw'), item['from_weekdays'], item['from_time'])}"
                f" → {_group_label(item['to_direction'], item.get('to_schedule_raw'), item['to_weekdays'], item['to_time'])}"
            )
        elif item["type"] == "reminder_shown":
            item["detail"] = f"Напоминание №{item['reminder_no']}"
        elif item["from_status"]:
            item["detail"] = f"{status_label(str(item['from_status']))} → {status_label(str(item['to_status']))}"
        else:
            item["detail"] = status_label(str(item["to_status"])) if item["to_status"] else ""
        result.append(item)
    return result


def unfinished_buckets(
    rows: Sequence[sqlite3.Row], today_iso: str
) -> dict[str, list[dict[str, Any]]]:
    """Незавершённые обращения: без следующего действия, с просроченным, без результата."""
    items = [describe(row, today_iso) for row in rows if row["status"] in UNFINISHED_STATUSES]
    return {
        "all": items,
        "no_next_action": [item for item in items if item["no_next_action"]],
        "overdue": [item for item in items if item["overdue"]],
        "no_contact_result": [item for item in items if item["no_contact_result"]],
    }
