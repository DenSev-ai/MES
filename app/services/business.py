"""Профили владельцев и бизнесов; изоляция данных (MES-D006, MES-D023, NFR-02)."""

from __future__ import annotations

import sqlite3
from typing import Any

from ..infra.db import fetch_all, fetch_one, transaction


class BusinessError(ValueError):
    pass


def create_owner(conn: sqlite3.Connection, display_name: str, contact: str | None, now_iso: str) -> int:
    name = (display_name or "").strip()
    if not name:
        raise BusinessError("Имя владельца обязательно")
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO owner (display_name, contact, created_at) VALUES (?,?,?)",
            (name, (contact or "").strip() or None, now_iso),
        )
        return int(cursor.lastrowid)


def create_business(
    conn: sqlite3.Connection,
    owner_id: int,
    name: str,
    city: str,
    now_iso: str,
    retention_days: int = 30,
    activity: str | None = None,
    consent_scheme: str = "consent",
) -> int:
    clean_name = (name or "").strip()
    clean_city = (city or "").strip()
    if not clean_name or not clean_city:
        raise BusinessError("Название бизнеса и город обязательны")
    if not 1 <= int(retention_days) <= 3650:
        raise BusinessError("Срок хранения должен быть от 1 до 3650 дней")
    if consent_scheme not in {"consent", "mixed"}:
        raise BusinessError("Недопустимая схема правовых оснований")
    if fetch_one(conn, "SELECT id FROM owner WHERE id = ?", (owner_id,)) is None:
        raise BusinessError("Владелец не найден")
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO business (owner_id, name, city, activity, consent_scheme, retention_days, created_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (owner_id, clean_name, clean_city, activity, consent_scheme, int(retention_days), now_iso),
        )
        business_id = int(cursor.lastrowid)
    set_active_business(conn, business_id, now_iso)
    return business_id


def list_businesses(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        "SELECT b.id, b.name, b.city, b.retention_days, b.rkn_notice_confirmed_at,"
        " o.display_name AS owner_name"
        " FROM business b JOIN owner o ON o.id = b.owner_id ORDER BY b.id",
    )


def get_business(conn: sqlite3.Connection, business_id: int) -> sqlite3.Row:
    row = fetch_one(conn, "SELECT * FROM business WHERE id = ?", (business_id,))
    if row is None:
        raise PermissionError("Бизнес недоступен для текущего профиля")
    return row


def set_active_business(conn: sqlite3.Connection, business_id: int, now_iso: str) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO setting (business_id, key, value, updated_at) VALUES (0,'active_business_id',?,?)"
            " ON CONFLICT(business_id, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (str(business_id), now_iso),
        )


def get_active_business(conn: sqlite3.Connection) -> sqlite3.Row | None:
    row = fetch_one(conn, "SELECT value FROM setting WHERE business_id = 0 AND key = 'active_business_id'")
    if row is None:
        return None
    return fetch_one(conn, "SELECT * FROM business WHERE id = ?", (int(row["value"]),))


def get_setting(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = fetch_one(conn, "SELECT value FROM setting WHERE business_id = 0 AND key = ?", (key,))
    return default if row is None else row["value"]


def get_business_setting(
    conn: sqlite3.Connection, business_id: int, key: str, default: Any = None
) -> Any:
    """Настройка конкретного бизнеса (business_id > 0); данные не смешиваются."""
    row = fetch_one(
        conn,
        "SELECT value FROM setting WHERE business_id = ? AND key = ?",
        (int(business_id), key),
    )
    return default if row is None else row["value"]


def set_business_setting(
    conn: sqlite3.Connection, business_id: int, key: str, value: str, now_iso: str
) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO setting (business_id, key, value, updated_at) VALUES (?,?,?,?)"
            " ON CONFLICT(business_id, key) DO UPDATE SET value = excluded.value,"
            " updated_at = excluded.updated_at",
            (int(business_id), key, value, now_iso),
        )



def set_setting(conn: sqlite3.Connection, key: str, value: str, now_iso: str) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO setting (business_id, key, value, updated_at) VALUES (0,?,?,?)"
            " ON CONFLICT(business_id, key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, now_iso),
        )
