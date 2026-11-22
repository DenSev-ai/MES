"""Сроки хранения и уничтожение данных (FR-09, MES-D086)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

from ..infra.clock import Clock
from ..infra.db import fetch_all, transaction
from ..infra.logging import Journal


def _cutoff_iso(now: datetime, retention_days: int) -> str:
    return (now - timedelta(days=retention_days)).isoformat(timespec="seconds")


def purge_expired(conn: sqlite3.Connection, journal: Journal, clock: Clock, files_dir: Path) -> dict[str, int]:
    """Удаляет данные старше срока хранения по каждому бизнесу.

    Возвращает количество удалённых записей по категориям. Персональные
    данные в журнал уничтожения не пишутся: только категория, число и основание.
    """
    removed: dict[str, int] = {}
    now = clock.now_utc()
    for business in fetch_all(conn, "SELECT id, retention_days, name FROM business"):
        business_id = int(business["id"])
        retention_days = int(business["retention_days"])
        cutoff = _cutoff_iso(now, retention_days)

        inquiries = fetch_all(
            conn,
            "SELECT id FROM inquiry WHERE business_id = ? AND COALESCE(last_contact_at, created_at) < ?",
            (business_id, cutoff),
        )
        inquiry_ids = [int(row["id"]) for row in inquiries]
        if inquiry_ids:
            placeholders = ",".join("?" * len(inquiry_ids))
            with transaction(conn):
                conn.execute(f"DELETE FROM inquiry WHERE id IN ({placeholders})", inquiry_ids)
                conn.execute(
                    "INSERT INTO deletion_log (business_id, category, record_count, basis, method, deleted_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (business_id, "inquiry", len(inquiry_ids),
                     f"retention_days={retention_days}", "delete_with_cascade", clock.now_iso()),
                )
            removed["inquiry"] = removed.get("inquiry", 0) + len(inquiry_ids)

        consents = fetch_all(
            conn,
            "SELECT id FROM consent WHERE business_id = ? AND given_at < ?",
            (business_id, cutoff),
        )
        if consents:
            with transaction(conn):
                conn.executemany("DELETE FROM consent WHERE id = ?", [(int(row["id"]),) for row in consents])
                conn.execute(
                    "INSERT INTO deletion_log (business_id, category, record_count, basis, method, deleted_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (business_id, "consent", len(consents),
                     f"retention_days={retention_days}", "delete", clock.now_iso()),
                )
            removed["consent"] = removed.get("consent", 0) + len(consents)

        photos = fetch_all(
            conn,
            "SELECT id, file_path FROM photo WHERE business_id = ? AND created_at < ?",
            (business_id, cutoff),
        )
        if photos:
            with transaction(conn):
                conn.executemany("DELETE FROM photo WHERE id = ?", [(int(row["id"]),) for row in photos])
                conn.execute(
                    "INSERT INTO deletion_log (business_id, category, record_count, basis, method, deleted_at)"
                    " VALUES (?,?,?,?,?,?)",
                    (business_id, "photo", len(photos),
                     f"retention_days={retention_days}", "delete_file", clock.now_iso()),
                )
            for row in photos:
                candidate = files_dir / str(row["file_path"])
                if candidate.is_file():
                    candidate.unlink(missing_ok=True)
            removed["photo"] = removed.get("photo", 0) + len(photos)

    if removed:
        journal.tech("info", "MOD-RETENTION", "retention.deleted", "Удалены данные по срокам хранения", removed)
        journal.audit("retention.purge", entity="retention", result="ok")
    return removed
