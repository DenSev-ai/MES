"""История запусков планировщика и изменений настроек (FR-10, MES-D055).

`job_state` хранит только последнее состояние задачи, поэтому для недельного
отчёта нужна компактная история: время, длительность, статус, признак
догоняющего запуска и безопасный код ошибки. Персональные данные и секреты
в историю не попадают.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from ..infra.clock import Clock
from ..infra.db import fetch_all, transaction

STATUS_RUNNING = "running"
STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

# Срок хранения строк истории запусков — 15 календарных дней (MES-D242).
# Сроки уведомлений, технических журналов (30 дней), резервных копий и
# бизнес-данных этим правилом не меняются.
KEEP_DAYS = 15
MODULE = "MOD-JOURNAL"


def start_run(
    conn: sqlite3.Connection,
    job_id: str,
    clock: Clock,
    *,
    planned_at: str | None = None,
    catch_up: bool = False,
    period_start: str | None = None,
    period_end: str | None = None,
) -> int:
    """Регистрирует начало запуска задачи."""
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO job_run (job_id, period_start, period_end, planned_at, started_at,"
            " status, catch_up) VALUES (?,?,?,?,?,?,?)",
            (job_id, period_start, period_end, planned_at, clock.now_iso(),
             STATUS_RUNNING, 1 if catch_up else 0),
        )
    return int(cursor.lastrowid)


def _duration_ms(started_at: str, finished_at: str) -> int | None:
    try:
        start = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
        end = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(0, int((end - start).total_seconds() * 1000))


def finish_run(
    conn: sqlite3.Connection,
    run_id: int,
    status: str,
    clock: Clock,
    *,
    error_code: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Завершает запуск: статус, длительность и безопасный код ошибки."""
    if status not in {STATUS_OK, STATUS_FAILED, STATUS_SKIPPED}:
        raise ValueError(f"Недопустимый статус запуска: {status}")
    now_iso = clock.now_iso()
    row = conn.execute("SELECT started_at FROM job_run WHERE id = ?", (int(run_id),)).fetchone()
    duration = _duration_ms(str(row["started_at"]), now_iso) if row else None
    details_json = json.dumps(details, ensure_ascii=False, sort_keys=True)[:1000] if details else None
    with transaction(conn):
        conn.execute(
            "UPDATE job_run SET finished_at = ?, duration_ms = ?, status = ?,"
            " error_code = ?, details_json = ? WHERE id = ?",
            (now_iso, duration, status, error_code, details_json, int(run_id)),
        )


def record_setting_change(
    conn: sqlite3.Connection,
    *,
    scope: str,
    key: str,
    at: str,
    kind: str = "setting",
    business_id: int | None = None,
) -> None:
    """Фиксирует факт изменения настройки без старого и нового значения."""
    if kind not in {"setting", "secret", "integration"}:
        raise ValueError(f"Недопустимый вид изменения: {kind}")
    with transaction(conn):
        conn.execute(
            "INSERT INTO setting_change (at, scope, key, kind, business_id) VALUES (?,?,?,?,?)",
            (at, scope[:80], key[:120], kind, business_id),
        )


def runs_for_period(
    conn: sqlite3.Connection, start_iso: str, end_iso: str
) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        "SELECT job_id, status, catch_up, started_at, finished_at, duration_ms, error_code"
        " FROM job_run WHERE started_at >= ? AND started_at < ? ORDER BY started_at, id",
        (start_iso, end_iso),
    )


def settings_changes_for_period(
    conn: sqlite3.Connection, start_iso: str, end_iso: str
) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        "SELECT at, scope, key, kind FROM setting_change"
        " WHERE at >= ? AND at < ? ORDER BY at, id",
        (start_iso, end_iso),
    )


def retention_cutoff(clock: Clock, keep_days: int = KEEP_DAYS) -> str:
    """Граница хранения истории запусков в UTC: строки раньше неё удаляются."""
    return (clock.now_utc() - timedelta(days=int(keep_days))).isoformat(timespec="seconds")


def purge_expired(
    conn: sqlite3.Connection,
    clock: Clock,
    journal: Any | None = None,
    *,
    keep_days: int = KEEP_DAYS,
) -> int:
    """Удаляет строки `job_run` старше 15 календарных дней (MES-D242).

    Граница включительная в пользу сохранения: строка, которой ровно 15 дней,
    остаётся, удаляются только более старые. Очистка идемпотентна (повторный
    запуск ничего не удаляет), выполняется одной транзакцией и не затрагивает
    другие таблицы. Запускается в существующем процессе MES после догоняющих
    задач, отдельной службы нет.
    """
    cutoff = retention_cutoff(clock, keep_days)
    count = purge_old_runs(conn, cutoff)
    if count and journal is not None:
        journal.tech(
            "info",
            MODULE,
            "job.history_purged",
            "Удалена история запусков по сроку хранения",
            {"count": count, "keep_days": int(keep_days)},
        )
    return count


def purge_old_runs(conn: sqlite3.Connection, before_iso: str) -> int:
    """Удаляет устаревшую историю запусков (срок технических отчётов)."""
    with transaction(conn):
        cursor = conn.execute("DELETE FROM job_run WHERE started_at < ?", (before_iso,))
    return int(cursor.rowcount or 0)


def latest_run(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row | None:
    row = conn.execute(
        "SELECT * FROM job_run WHERE job_id = ? ORDER BY id DESC LIMIT 1", (job_id,)
    ).fetchone()
    return row


def utc_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")
