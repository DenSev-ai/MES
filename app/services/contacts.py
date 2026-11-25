"""Повторный контакт и напоминания FR-04 (MES-D100, MES-D121, MES-D144, MES-D145).

Подготовка, подтверждение, отмена и фиксация факта — отдельные действия.
MES не выполняет внешнюю отправку: оператор звонит или пишет сам (MES-D100),
а MES сохраняет подготовленный текст, канал, подтверждение, результат и
причину отмены. Напоминание «пора связаться» показывается не более двух раз
по согласованным точкам отсчёта.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from ..domain.inquiries import CHANNELS, UNFINISHED_STATUSES
from ..infra.db import fetch_all, fetch_one, transaction
from .business import get_setting, set_setting
from .inquiries import get_inquiry

DEFAULT_REMINDER_DAYS = 3
MAX_REMINDERS = 2
REMINDER_DAYS_SETTING = "contact.reminder_days"
UNFINISHED_SQL = ",".join(f"'{status}'" for status in UNFINISHED_STATUSES)

MESSAGE_KINDS: dict[str, str] = {
    "service": "Сервисное сообщение или звонок",
    "ads": "Рекламное сообщение",
}

TEXT_LIMIT = 2000
RESULT_LIMIT = 500
REASON_LIMIT = 300


class ContactError(ValueError):
    pass


def get_reminder_days(conn: sqlite3.Connection) -> int:
    """Настроенный интервал напоминаний в днях; по умолчанию три дня."""
    raw = get_setting(conn, REMINDER_DAYS_SETTING, str(DEFAULT_REMINDER_DAYS))
    try:
        value = int(str(raw))
    except (TypeError, ValueError):
        return DEFAULT_REMINDER_DAYS
    return value if 1 <= value <= 365 else DEFAULT_REMINDER_DAYS


def set_reminder_days(conn: sqlite3.Connection, days: str | int, now_iso: str) -> int:
    """Меняет интервал напоминаний (настройка оператора, MES-D121)."""
    try:
        value = int(str(days).strip())
    except (TypeError, ValueError) as exc:
        raise ContactError("Интервал напоминаний: укажите целое число дней") from exc
    if not 1 <= value <= 365:
        raise ContactError("Интервал напоминаний: от 1 до 365 дней")
    set_setting(conn, REMINDER_DAYS_SETTING, str(value), now_iso)
    return value


def _text(value: str | None, field: str, limit: int) -> str:
    text = (value or "").strip()
    if not text:
        raise ContactError(f"{field}: обязательное поле")
    if len(text) > limit:
        raise ContactError(f"{field}: не более {limit} символов")
    return text


def _attempt(
    conn: sqlite3.Connection, business_id: int, inquiry_id: int, attempt_id: int
) -> sqlite3.Row:
    row = fetch_one(
        conn,
        "SELECT a.* FROM contact_attempt a JOIN inquiry i ON i.id = a.inquiry_id"
        " WHERE a.id = ? AND a.inquiry_id = ? AND i.business_id = ?",
        (attempt_id, inquiry_id, business_id),
    )
    if row is None:
        raise PermissionError("Контакт недоступен для текущего профиля")
    return row


def prepare_contact(
    conn: sqlite3.Connection,
    business_id: int,
    inquiry_id: int,
    *,
    channel: str | None,
    text: str | None,
    message_kind: str = "service",
    ads_consent: bool = False,
    now_iso: str,
) -> int:
    """Готовит контакт: канал и текст выбирает оператор (FR-04, MES-D100)."""
    card = get_inquiry(conn, business_id, inquiry_id)
    if card["status"] not in UNFINISHED_STATUSES:
        raise ContactError("По завершённому обращению повторный контакт не готовится")
    if channel not in CHANNELS:
        raise ContactError("Выберите канал: телефон, WhatsApp или Telegram")
    prepared = _text(text, "Текст сообщения", TEXT_LIMIT)
    kind = message_kind or "service"
    if kind not in MESSAGE_KINDS:
        raise ContactError("Неизвестный тип сообщения")
    if kind == "ads" and not ads_consent:
        raise ContactError(
            "Рекламное сообщение требует подтверждённого согласия по каналу (MES-D084)"
        )
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO contact_attempt (inquiry_id, channel, prepared_text, created_at)"
            " VALUES (?,?,?,?)",
            (inquiry_id, channel, prepared, now_iso),
        )
        return int(cursor.lastrowid)


def approve_contact(
    conn: sqlite3.Connection, business_id: int, inquiry_id: int, attempt_id: int, *, now_iso: str
) -> bool:
    """Подтверждает подготовленный контакт; повторное подтверждение ничего не меняет."""
    attempt = _attempt(conn, business_id, inquiry_id, attempt_id)
    if attempt["executed_at"]:
        raise ContactError("Контакт уже выполнен")
    if attempt["approval_cancelled_at"]:
        raise ContactError("Подтверждение отменено: подготовьте новый контакт")
    if attempt["approved_at"]:
        return False
    with transaction(conn):
        conn.execute(
            "UPDATE contact_attempt SET approved_at = ? WHERE id = ?", (now_iso, attempt_id)
        )
    return True


def cancel_approval(
    conn: sqlite3.Connection,
    business_id: int,
    inquiry_id: int,
    attempt_id: int,
    *,
    reason: str | None,
    now_iso: str,
) -> str:
    """Отменяет подтверждение с причиной; действие при этом не выполняется."""
    attempt = _attempt(conn, business_id, inquiry_id, attempt_id)
    if attempt["executed_at"]:
        raise ContactError("Выполненный контакт отменить нельзя")
    if attempt["approval_cancelled_at"]:
        raise ContactError("Подтверждение уже отменено")
    if not attempt["approved_at"]:
        raise ContactError("Отменять нечего: подтверждение не выдавалось")
    clean = _text(reason, "Причина отмены", REASON_LIMIT)
    with transaction(conn):
        conn.execute(
            "UPDATE contact_attempt SET approval_cancelled_at = ?, cancellation_reason = ?"
            " WHERE id = ?",
            (now_iso, clean, attempt_id),
        )
    return clean


def record_execution(
    conn: sqlite3.Connection,
    business_id: int,
    inquiry_id: int,
    attempt_id: int,
    *,
    result: str | None,
    now_iso: str,
) -> sqlite3.Row:
    """Фиксирует ручное выполнение и результат; обновляет дату последнего контакта."""
    attempt = _attempt(conn, business_id, inquiry_id, attempt_id)
    if attempt["executed_at"]:
        raise ContactError("Контакт уже зафиксирован")
    if attempt["approval_cancelled_at"]:
        raise ContactError("Подтверждение отменено: контакт не выполнялся")
    if not attempt["approved_at"]:
        raise ContactError("Сначала подтвердите подготовленный контакт")
    clean = _text(result, "Результат контакта", RESULT_LIMIT)
    with transaction(conn):
        conn.execute(
            "UPDATE contact_attempt SET executed_at = ?, result = ? WHERE id = ?",
            (now_iso, clean, attempt_id),
        )
        conn.execute(
            "UPDATE inquiry SET last_contact_at = ?, contact_result = ?, updated_at = ?"
            " WHERE id = ? AND business_id = ?",
            (now_iso, clean, now_iso, inquiry_id, business_id),
        )
    return _attempt(conn, business_id, inquiry_id, attempt_id)


def list_contacts(
    conn: sqlite3.Connection, business_id: int, inquiry_id: int
) -> list[dict[str, Any]]:
    """Контакты карточки с подписями и состоянием каждого действия."""
    get_inquiry(conn, business_id, inquiry_id)
    result: list[dict[str, Any]] = []
    for row in fetch_all(
        conn,
        "SELECT a.* FROM contact_attempt a JOIN inquiry i ON i.id = a.inquiry_id"
        " WHERE a.inquiry_id = ? AND i.business_id = ? ORDER BY a.created_at, a.id",
        (inquiry_id, business_id),
    ):
        item: dict[str, Any] = dict(row)
        item["channel_label"] = CHANNELS.get(str(item["channel"]), str(item["channel"]))
        if item["executed_at"]:
            item["state"] = "выполнен"
        elif item["approval_cancelled_at"]:
            item["state"] = "отменено"
        elif item["approved_at"]:
            item["state"] = "подтверждено"
        else:
            item["state"] = "подготовлено"
        item["created_short"] = str(item["created_at"])[:16].replace("T", " ")
        result.append(item)
    return result



def _as_datetime(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


CANDIDATE_SELECT = (
    "SELECT i.id, i.created_at, i.last_contact_at,"
    " (SELECT count(*) FROM inquiry_event e"
    "  WHERE e.inquiry_id = i.id AND e.type = 'reminder_shown') AS shown,"
    " (SELECT max(e.occurred_at) FROM inquiry_event e"
    "  WHERE e.inquiry_id = i.id AND e.type = 'reminder_shown') AS last_reminder_at"
    " FROM inquiry i WHERE i.business_id = ?"
    f" AND i.status IN ({UNFINISHED_SQL})"
)


def _reminder_state(
    row: sqlite3.Row, now: datetime, days: int
) -> dict[str, Any] | None:
    """Наступило ли напоминание и какое по счёту (MES-D144, MES-D145)."""
    shown = int(row["shown"])
    if shown >= MAX_REMINDERS:
        return None
    references: list[tuple[str, datetime]] = []
    created = _as_datetime(row["created_at"])
    if created is not None:
        references.append(("поступление", created))
    contact = _as_datetime(row["last_contact_at"])
    if contact is not None:
        references.append(("последний контакт", contact))
    shown_at = _as_datetime(row["last_reminder_at"])
    if shown_at is not None:
        references.append(("предыдущее напоминание", shown_at))
    if not references:
        return None
    label, reference = max(references, key=lambda item: item[1])
    due_at = reference + timedelta(days=days)
    if now < due_at:
        return None
    return {
        "inquiry_id": int(row["id"]),
        "reminder_no": shown + 1,
        "reference": label,
        "reference_at": reference.isoformat(timespec="seconds"),
        "due_at": due_at.isoformat(timespec="seconds"),
    }


def reminder_candidates(
    conn: sqlite3.Connection, business_id: int, now: datetime, days: int
) -> list[dict[str, Any]]:
    """Наступившие напоминания без записи в историю (для справки до показа)."""
    result: list[dict[str, Any]] = []
    for row in fetch_all(conn, CANDIDATE_SELECT, (business_id,)):
        state = _reminder_state(row, now, days)
        if state is not None:
            result.append(state)
    return result


def claim_reminders(
    conn: sqlite3.Connection, business_id: int, now: datetime, days: int
) -> list[dict[str, Any]]:
    """Показывает наступившие напоминания и фиксирует их в истории обращения.

    Повторный запрос до истечения интервала новое событие не создаёт;
    после двух напоминаний подсказки прекращаются (MES-D121, MES-D145).
    """
    claimed: list[dict[str, Any]] = []
    with transaction(conn):
        for row in fetch_all(conn, CANDIDATE_SELECT, (business_id,)):
            state = _reminder_state(row, now, days)
            if state is None:
                continue
            conn.execute(
                "INSERT INTO inquiry_event (inquiry_id, type, reminder_no, occurred_at)"
                " VALUES (?, 'reminder_shown', ?, ?)",
                (state["inquiry_id"], state["reminder_no"], now.isoformat(timespec="seconds")),
            )
            claimed.append(state)
    return claimed


def reminder_state(
    conn: sqlite3.Connection,
    business_id: int,
    inquiry_id: int,
    now: datetime,
    days: int,
) -> dict[str, Any]:
    """Состояние подсказки для карточки обращения."""
    get_inquiry(conn, business_id, inquiry_id)
    row = fetch_one(conn, CANDIDATE_SELECT + " AND i.id = ?", (business_id, inquiry_id))
    if row is None:
        return {"shown": 0, "limit": MAX_REMINDERS, "due": False, "reminder_no": None,
                "due_at": None, "reference": None}
    state = _reminder_state(row, now, days)
    return {
        "shown": int(row["shown"]),
        "limit": MAX_REMINDERS,
        "due": state is not None,
        "reminder_no": state["reminder_no"] if state else None,
        "due_at": state["due_at"] if state else None,
        "reference": state["reference"] if state else None,
    }

