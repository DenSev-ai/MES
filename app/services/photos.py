"""Фотографии: приём файла и отметка согласия на изображение (FR-05, FR-08, MES-D122).

Согласие на изображение хранится у владельца вне MES; в системе фиксируются
признак подтверждения, основание, дата и учётная запись ОС. Загрузка без
подтверждения запрещена, принимаются только JPEG и PNG до 5 МБ (MES-D196).
"""

from __future__ import annotations

import re
import sqlite3
import uuid
from pathlib import Path

from ..config import Settings
from ..infra.db import fetch_all, fetch_one, transaction

MAX_PHOTO_BYTES = 5 * 1024 * 1024
SIGNATURES: dict[bytes, tuple[str, str]] = {
    b"\xff\xd8\xff": ("image/jpeg", ".jpg"),
    b"\x89PNG\r\n\x1a\n": ("image/png", ".png"),
}
# Обезличенный номер ребёнка (латиница, цифры, дефис), не имя (MES-D197).
CHILD_REF_RE = re.compile(r"^[0-9A-Za-z\-_]{1,40}$")


class PhotoError(ValueError):
    pass


def sniff_type(data: bytes) -> tuple[str, str] | None:
    """Определяет тип по сигнатуре файла: (mime, расширение) или None."""
    for signature, kind in SIGNATURES.items():
        if data.startswith(signature):
            return kind
    return None


def save_photo(
    conn: sqlite3.Connection,
    settings: Settings,
    business_id: int,
    *,
    data: bytes,
    child_ref: str | None,
    basis: str | None,
    consent_confirmed: bool,
    confirmed_by: str | None,
    group_id: int | None = None,
    now_iso: str,
) -> int:
    """Сохраняет фотографию вместе с отметкой согласия на изображение.

    Файл кладётся в `data/files/photos/` под случайным именем: имя, присланное
    браузером, не используется (MES-D196).
    """
    if not data:
        raise PhotoError("Файл не выбран")
    if len(data) > MAX_PHOTO_BYTES:
        raise PhotoError("Файл больше 5 МБ: уменьшите изображение")
    detected = sniff_type(data)
    if detected is None:
        raise PhotoError("Принимаются только изображения JPEG и PNG")
    mime, extension = detected
    if not consent_confirmed:
        raise PhotoError(
            "Загрузка запрещена: подтвердите согласие законного представителя "
            "на использование фотографии (MES-D122). Основание: ст. 152.1 ГК РФ, "
            "ч. 1 ст. 9 152-ФЗ."
        )
    reference = (child_ref or "").strip()
    if not CHILD_REF_RE.match(reference):
        raise PhotoError(
            "Укажите обезличенный номер ребёнка: до 40 символов, буквы, цифры, дефис "
            "или подчёркивание; имя и другие персональные данные не вводятся."
        )
    clean_basis = (basis or "").strip()
    if not clean_basis:
        raise PhotoError("Укажите основание подтверждения согласия на изображение")
    relative = Path("photos") / f"{uuid.uuid4().hex}{extension}"
    target = settings.files_dir / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    try:
        with transaction(conn):
            if fetch_one(conn, "SELECT id FROM business WHERE id = ?", (business_id,)) is None:
                raise PhotoError("Бизнес не найден")
            if group_id is not None and fetch_one(
                conn,
                "SELECT id FROM study_group WHERE id = ? AND business_id = ?",
                (group_id, business_id),
            ) is None:
                raise PhotoError("Группа не найдена в текущем бизнесе")
            cursor = conn.execute(
                "INSERT INTO image_consent (business_id, group_id, child_ref, confirmed,"
                " basis, confirmed_at, confirmed_by) VALUES (?,?,?,1,?,?,?)",
                (business_id, group_id, reference, clean_basis, now_iso, (confirmed_by or "").strip() or None),
            )
            consent_id = int(cursor.lastrowid)
            cursor = conn.execute(
                "INSERT INTO photo (business_id, group_id, file_path, mime_type, size_bytes,"
                " image_consent_id, created_at) VALUES (?,?,?,?,?,?,?)",
                (
                    business_id,
                    group_id,
                    str(relative).replace("\\", "/"),
                    mime,
                    len(data),
                    consent_id,
                    now_iso,
                ),
            )
            return int(cursor.lastrowid)
    except Exception:
        target.unlink(missing_ok=True)
        raise


def list_photos(conn: sqlite3.Connection, business_id: int) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        "SELECT p.id, p.file_path, p.mime_type, p.size_bytes, p.created_at, p.group_id,"
        " i.child_ref, i.basis, i.confirmed_at, i.confirmed_by, d.name AS direction,"
        " g.age_group AS group_age"
        " FROM photo p"
        " JOIN image_consent i ON i.id = p.image_consent_id"
        " LEFT JOIN study_group g ON g.id = p.group_id"
        " LEFT JOIN direction d ON d.id = g.direction_id"
        " WHERE p.business_id = ? ORDER BY p.id DESC",
        (business_id,),
    )


def delete_photo(conn: sqlite3.Connection, settings: Settings, business_id: int, photo_id: int) -> None:
    """Удаляет фотографию и файл; отметка согласия остаётся как история."""
    row = fetch_one(
        conn, "SELECT file_path FROM photo WHERE id = ? AND business_id = ?", (photo_id, business_id)
    )
    if row is None:
        raise PhotoError("Фотография не найдена")
    with transaction(conn):
        conn.execute("DELETE FROM photo WHERE id = ? AND business_id = ?", (photo_id, business_id))
    path = settings.files_dir / str(row["file_path"])
    path.unlink(missing_ok=True)
