"""Отметки о наличии согласий и подтверждение уведомления РКН (FR-08).

Реестр согласий не ведётся (MES-D126): в MES хранится отметка о наличии
внешнего документа, дата, учётная запись ОС и признак отзыва (MES-D197).
Обработка персональных данных не начинается без подтверждения подачи
уведомления РКН (MES-D087).
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..domain.consent import PURPOSES, ConsentState, consent_state
from ..domain.legal import LEGAL_BASIS
from ..infra.db import fetch_all, fetch_one, transaction


class ConsentError(ValueError):
    pass


def _clean(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


def _ensure_business(conn: sqlite3.Connection, business_id: int) -> None:
    if fetch_one(conn, "SELECT id FROM business WHERE id = ?", (business_id,)) is None:
        raise ConsentError("Бизнес не найден")


def _check_purpose(purpose: str) -> None:
    if purpose not in PURPOSES:
        raise ConsentError("Неизвестная цель отметки о согласии")


def get_mark(
    conn: sqlite3.Connection, business_id: int, purpose: str
) -> sqlite3.Row | None:
    return fetch_one(
        conn,
        "SELECT * FROM consent_mark WHERE business_id = ? AND purpose = ?",
        (business_id, purpose),
    )


def mark_states(conn: sqlite3.Connection, business_id: int) -> list[ConsentState]:
    """Состояние всех целей: отсутствующие отметки возвращаются как «нет»."""
    rows = {
        str(row["purpose"]): row
        for row in fetch_all(
            conn, "SELECT * FROM consent_mark WHERE business_id = ?", (business_id,)
        )
    }
    return [consent_state(purpose, rows.get(purpose)) for purpose in PURPOSES]


def state_for(conn: sqlite3.Connection, business_id: int, purpose: str) -> ConsentState:
    _check_purpose(purpose)
    return consent_state(purpose, get_mark(conn, business_id, purpose))


def marks_overview(conn: sqlite3.Connection, business_id: int) -> list[dict[str, Any]]:
    """Строки для интерфейса: состояние отметки и её даты по каждой цели."""
    rows = {
        str(row["purpose"]): row
        for row in fetch_all(
            conn, "SELECT * FROM consent_mark WHERE business_id = ?", (business_id,)
        )
    }
    overview: list[dict[str, Any]] = []
    for purpose, title in PURPOSES.items():
        row = rows.get(purpose)
        overview.append(
            {
                "purpose": purpose,
                "title": title,
                "state": consent_state(purpose, row),
                "marked_at": row["marked_at"] if row is not None else None,
                "marked_by": row["marked_by"] if row is not None else None,
                "revoked_at": row["revoked_marked_at"] if row is not None else None,
                "confirmed_at": row["operator_confirmed_at"] if row is not None else None,
                "legal": LEGAL_BASIS[purpose],
            }
        )
    return overview


def set_mark(
    conn: sqlite3.Connection,
    business_id: int,
    purpose: str,
    *,
    present: bool,
    marked_by: str | None,
    note: str | None = None,
    now_iso: str,
) -> None:
    """Фиксирует наличие или отсутствие внешнего документа (MES-D167–MES-D172).

    Новая отметка после отзыва снимает прежнее подтверждение оператора
    (MES-D175); отзыв сбрасывает подтверждение (MES-D174).
    """
    _check_purpose(purpose)
    clean_note = _clean(note)
    if clean_note is not None and len(clean_note) > 200:
        raise ConsentError("Примечание длиннее 200 символов")
    with transaction(conn):
        _ensure_business(conn, business_id)
        existing = get_mark(conn, business_id, purpose)
        if existing is None:
            conn.execute(
                "INSERT INTO consent_mark (business_id, purpose, has_document, marked_at,"
                " marked_by, revoked_marked_at, operator_confirmed_at, note, updated_at)"
                " VALUES (?,?,?,?,?,?,NULL,?,?)",
                (
                    business_id,
                    purpose,
                    1 if present else 0,
                    now_iso if present else None,
                    _clean(marked_by),
                    None if present else now_iso,
                    clean_note,
                    now_iso,
                ),
            )
            return
        conn.execute(
            "UPDATE consent_mark SET has_document = ?, marked_at = ?, marked_by = ?,"
            " revoked_marked_at = ?, operator_confirmed_at = NULL, note = ?, updated_at = ?"
            " WHERE business_id = ? AND purpose = ?",
            (
                1 if present else 0,
                now_iso if present else existing["marked_at"],
                _clean(marked_by),
                None if present else now_iso,
                clean_note,
                now_iso,
                business_id,
                purpose,
            ),
        )


def confirm_operator(
    conn: sqlite3.Connection,
    business_id: int,
    purpose: str,
    *,
    marked_by: str | None,
    now_iso: str,
) -> None:
    """Отдельное подтверждение оператора после отзыва (MES-D173–MES-D175)."""
    _check_purpose(purpose)
    with transaction(conn):
        _ensure_business(conn, business_id)
        state = state_for(conn, business_id, purpose)
        if state.state == "present":
            raise ConsentError("Отметка о наличии согласия уже есть: подтверждение не требуется")
        if state.state == "confirmed":
            raise ConsentError("Подтверждение уже зафиксировано")
        if get_mark(conn, business_id, purpose) is None:
            conn.execute(
                "INSERT INTO consent_mark (business_id, purpose, has_document, marked_at,"
                " marked_by, revoked_marked_at, operator_confirmed_at, note, updated_at)"
                " VALUES (?,?,0,NULL,?,NULL,?,NULL,?)",
                (business_id, purpose, _clean(marked_by), now_iso, now_iso),
            )
        else:
            conn.execute(
                "UPDATE consent_mark SET operator_confirmed_at = ?, marked_by = ?, updated_at = ?"
                " WHERE business_id = ? AND purpose = ?",
                (now_iso, _clean(marked_by), now_iso, business_id, purpose),
            )


def ads_check(conn: sqlite3.Connection, business_id: int) -> ConsentState:
    """Проверка рекламного действия: отметка, подтверждение или блокировка."""
    return state_for(conn, business_id, "ads")


def rkn_state(conn: sqlite3.Connection, business_id: int) -> dict[str, Any]:
    row = fetch_one(
        conn,
        "SELECT rkn_notice_confirmed_at, rkn_notice_ref FROM business WHERE id = ?",
        (business_id,),
    )
    if row is None:
        raise ConsentError("Бизнес не найден")
    return {
        "confirmed": bool(row["rkn_notice_confirmed_at"]),
        "confirmed_at": row["rkn_notice_confirmed_at"],
        "reference": row["rkn_notice_ref"],
    }


def set_rkn_confirmation(
    conn: sqlite3.Connection,
    business_id: int,
    *,
    confirmed: bool,
    reference: str | None,
    now_iso: str,
) -> None:
    """Фиксирует подтверждение подачи уведомления РКН (MES-D087)."""
    with transaction(conn):
        _ensure_business(conn, business_id)
        conn.execute(
            "UPDATE business SET rkn_notice_confirmed_at = ?, rkn_notice_ref = ? WHERE id = ?",
            (now_iso if confirmed else None, _clean(reference) if confirmed else None, business_id),
        )


def require_rkn(conn: sqlite3.Connection, business_id: int) -> None:
    """Не даёт начать обработку данных без подтверждения уведомления РКН."""
    if not rkn_state(conn, business_id)["confirmed"]:
        raise ConsentError(
            "Обработка не начинается: подтвердите подачу уведомления Роскомнадзора "
            "в разделе «Согласия и отметки» (MES-D087). Основание: ст. 22 152-ФЗ; "
            "ч. 10 ст. 13.11 КоАП РФ."
        )

