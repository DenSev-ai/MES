"""Срочные события FR-10 (MES-D139, MES-D241).

Категории, согласованные в MES-D241:
1. ошибка резервного копирования или пропуск обязательной копии из-за
   отсутствия/недоступности носителя (пропуск «изменений нет» аварией не считается);
2. ошибка проверки целостности резервной копии;
3. критический сбой запланированной задачи;
4. достижение жёсткого лимита хранилища или невозможность безопасной записи
   из-за нехватки места (80 % остаётся предупреждением, новый порог не вводится).

Каждое событие сразу попадает в «Требует внимания» и в очередь Telegram.
Повторный `event_id` дубль не создаёт. Персональные данные, пути с именем
учётной записи и секреты в текст не включаются.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..config import Settings
from ..infra.clock import Clock
from ..infra.logging import Journal
from ..infra.storage import storage_status
from .notify import raise_urgent

TYPE_BACKUP_UNAVAILABLE = "backup.target_unavailable"
TYPE_BACKUP_ERROR = "backup.error"
TYPE_BACKUP_VERIFY_FAILED = "backup.verify_failed"
TYPE_JOB_FAILED = "job.failed"
TYPE_STORAGE_LIMIT = "storage.limit"


def _day(clock: Clock) -> str:
    return clock.today_iso()


def backup_target_unavailable(conn: sqlite3.Connection, journal: Journal, clock: Clock) -> None:
    """Копия не создана: внешний носитель не подключён или недоступен."""
    raise_urgent(
        conn,
        journal,
        clock,
        event_id=f"{TYPE_BACKUP_UNAVAILABLE}:{_day(clock)}",
        type=TYPE_BACKUP_UNAVAILABLE,
        message="Резервная копия не создана: внешний носитель недоступен",
    )


def backup_error(
    conn: sqlite3.Connection, journal: Journal, clock: Clock, *, code: str = "BACKUP_ERROR"
) -> None:
    """Ошибка при создании резервной копии."""
    raise_urgent(
        conn,
        journal,
        clock,
        event_id=f"{TYPE_BACKUP_ERROR}:{_day(clock)}",
        type=TYPE_BACKUP_ERROR,
        message="Ошибка при создании резервной копии",
        details={"code": code},
    )


def backup_verify_failed(
    conn: sqlite3.Connection,
    journal: Journal,
    clock: Clock,
    *,
    code: str = "VERIFY_FAILED",
    reason: str = "",
) -> None:
    """Проверка целостности копии не пройдена."""
    raise_urgent(
        conn,
        journal,
        clock,
        event_id=f"{TYPE_BACKUP_VERIFY_FAILED}:{_day(clock)}",
        type=TYPE_BACKUP_VERIFY_FAILED,
        message="Проверка целостности резервной копии не пройдена",
        details={"code": code, "reason": reason[:120]} if reason else {"code": code},
    )


def job_failed(
    conn: sqlite3.Connection,
    journal: Journal,
    clock: Clock,
    *,
    job_id: str,
    error_code: str = "INTERNAL_ERROR",
) -> None:
    """Критический сбой запланированной задачи."""
    raise_urgent(
        conn,
        journal,
        clock,
        event_id=f"{TYPE_JOB_FAILED}:{job_id}:{_day(clock)}",
        type=TYPE_JOB_FAILED,
        message=f"Сбой запланированной задачи {job_id}",
        details={"code": error_code},
    )


def check_storage_limit(
    conn: sqlite3.Connection,
    settings: Settings,
    journal: Journal,
    clock: Clock,
) -> dict[str, object]:
    """Проверяет жёсткий лимит хранилища (порог 80 % остаётся предупреждением)."""
    status = storage_status(settings)
    if float(status["percent"]) >= 100:
        raise_urgent(
            conn,
            journal,
            clock,
            event_id=f"{TYPE_STORAGE_LIMIT}:{_day(clock)}",
            type=TYPE_STORAGE_LIMIT,
            message="Достигнут жёсткий лимит хранилища MES",
            details={"percent": status["percent"], "limit_mb": status["limit_mb"]},
        )
    elif bool(status["warning"]):
        journal.tech(
            "warning",
            "MOD-SETTINGS",
            "storage.warning",
            "Приближение к лимиту хранилища",
            {"percent": status["percent"], "limit_mb": status["limit_mb"]},
        )
    return status


def write_failed(
    conn: sqlite3.Connection,
    journal: Journal,
    clock: Clock,
    *,
    code: str = "STORAGE_WRITE_FAILED",
    details: dict[str, Any] | None = None,
) -> None:
    """Безопасная запись невозможна из-за нехватки места."""
    raise_urgent(
        conn,
        journal,
        clock,
        event_id=f"{TYPE_STORAGE_LIMIT}:write:{_day(clock)}",
        type=TYPE_STORAGE_LIMIT,
        message="Запись данных MES невозможна: не хватает места",
        details={"code": code, **(details or {})},
    )
