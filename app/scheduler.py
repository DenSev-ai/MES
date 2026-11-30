"""Планировщик регулярных задач (MES-D106, MES-D108, MES-D086, MES-D210).

Резервные копии и уничтожение данных выполняются по расписанию;
первое число месяца формируется сверка показателя успеха.
Напоминание о занятости выдаётся при открытии экрана групп (MES-D131).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from .config import Settings
from .infra.clock import Clock, clock as default_clock
from .infra.db import connect, fetch_one, transaction
from .infra.logging import Journal
from .services.backup import create_backup
from .services.analytics import run_monthly_checks
from .services.market import run_market_monthly, run_market_weekly
from .services.retention import purge_expired

MSK = ZoneInfo("Europe/Moscow")
OCCUPANCY_REMINDER = "job.occupancy_reminder"


@dataclass(frozen=True)
class JobSpec:
    job_id: str
    hour: int
    minute: int
    title: str


DAILY_JOBS: tuple[JobSpec, ...] = (
    JobSpec("job.backup.daily", 2, 0, "Ежедневная резервная копия"),
    JobSpec("job.retention.daily", 3, 0, "Уничтожение данных по срокам"),
)

MONTHLY_JOBS: tuple[JobSpec, ...] = (
    JobSpec("job.analytics.monthly", 11, 0, "Ежемесячная сверка показателя успеха"),
    JobSpec("job.market.monthly", 11, 0, "Месячный обзор рынка"),
)

WEEKLY_JOBS: tuple[JobSpec, ...] = (
    JobSpec("job.market.weekly", 10, 0, "Мониторинг конкурентов"),
)


def claim_occupancy_reminder(conn: sqlite3.Connection, clock: Clock) -> bool:
    """Отмечает выдачу одного напоминания за московские сутки по Пн/Чт."""
    now = clock.now_msk()
    if now.weekday() not in (0, 3):
        return False
    day = now.date().isoformat()
    with transaction(conn):
        result = conn.execute(
            "INSERT INTO job_state (job_id, last_success_at, last_planned_at, last_status)"
            " VALUES (?, ?, ?, 'ok')"
            " ON CONFLICT(job_id) DO UPDATE SET last_success_at = excluded.last_success_at,"
            " last_planned_at = excluded.last_planned_at"
            " WHERE job_state.last_planned_at IS NULL"
            " OR job_state.last_planned_at < excluded.last_planned_at",
            (OCCUPANCY_REMINDER, now.isoformat(timespec="seconds"), day),
        )
    return result.rowcount == 1


def _run_backup(settings: Settings, clock: Clock) -> None:
    conn = connect(settings.db_path)
    try:
        journal = Journal(conn, settings.logs_dir, clock)
        create_backup(conn, settings, journal, clock, kind="daily")
        _mark_done(conn, "job.backup.daily", clock)
    finally:
        conn.close()


def _run_retention(settings: Settings, clock: Clock) -> None:
    conn = connect(settings.db_path)
    try:
        journal = Journal(conn, settings.logs_dir, clock)
        purge_expired(conn, journal, clock, settings.files_dir)
        _mark_done(conn, "job.retention.daily", clock)
    finally:
        conn.close()


def _run_analytics(settings: Settings, clock: Clock) -> None:
    """Сверка показателя успеха за месяц (MES-D210)."""
    conn = connect(settings.db_path)
    try:
        journal = Journal(conn, settings.logs_dir, clock)
        run_monthly_checks(conn, journal, clock)
        _mark_done(conn, "job.analytics.monthly", clock)
    finally:
        conn.close()


def _run_market(settings: Settings, clock: Clock) -> None:
    """Недельный мониторинг конкурентов (MES-D219)."""
    conn = connect(settings.db_path)
    try:
        journal = Journal(conn, settings.logs_dir, clock)
        run_market_weekly(conn, clock, journal, settings=settings)
        _mark_done(conn, "job.market.weekly", clock)
    finally:
        conn.close()


def _run_market_monthly(settings: Settings, clock: Clock) -> None:
    """Месячный обзор рынка (MES-D219)."""
    conn = connect(settings.db_path)
    try:
        journal = Journal(conn, settings.logs_dir, clock)
        run_market_monthly(conn, clock, journal, settings=settings)
        _mark_done(conn, "job.market.monthly", clock)
    finally:
        conn.close()


def weekly_planned(now: datetime) -> datetime:
    """Плановое время недельной задачи: понедельник 10:00 MSK, не позже текущего момента."""
    monday = now.date() - timedelta(days=now.weekday())
    planned = datetime.combine(monday, dt_time(10, 0), tzinfo=MSK)
    if now < planned:
        planned -= timedelta(days=7)
    return planned


def _mark_done(conn, job_id: str, clock: Clock) -> None:
    with transaction(conn):
        conn.execute(
            "INSERT INTO job_state (job_id, last_success_at, last_planned_at, last_status, catch_up)"
            " VALUES (?,?,?,?,0)"
            " ON CONFLICT(job_id) DO UPDATE SET last_success_at = excluded.last_success_at,"
            " last_planned_at = excluded.last_planned_at, last_status = 'ok', catch_up = 0",
            (job_id, clock.now_iso(), clock.now_iso(), "ok"),
        )


def catch_up(
    conn, settings: Settings, journal: Journal, clock: Clock, *, market_transport=None
) -> list[str]:
    """Выполняет пропущенные задачи, если их плановое время уже прошло.

    Возвращает список выполненных задач. Повторный запуск за тот же день
    не выполняется (MES-D106: пропуск не считается потерей).
    """
    executed: list[str] = []
    now_msk = clock.now_msk()
    for spec in DAILY_JOBS:
        planned = datetime.combine(now_msk.date(), dt_time(spec.hour, spec.minute), tzinfo=MSK)
        if now_msk < planned:
            continue
        row = fetch_one(conn, "SELECT last_success_at FROM job_state WHERE job_id = ?", (spec.job_id,))
        last_success = row["last_success_at"] if row else None
        if last_success and last_success >= planned.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds"):
            continue
        if spec.job_id == "job.backup.daily":
            create_backup(conn, settings, journal, clock, kind="daily")
        elif spec.job_id == "job.retention.daily":
            purge_expired(conn, journal, clock, settings.files_dir)
        _mark_done(conn, spec.job_id, clock)
        journal.tech("info", "MOD-SETTINGS", "job.catch_up", f"Выполнена пропущенная задача {spec.job_id}")
        executed.append(spec.job_id)

    for spec in MONTHLY_JOBS:
        planned = datetime(now_msk.year, now_msk.month, 1, spec.hour, spec.minute, tzinfo=MSK)
        if now_msk < planned:
            continue
        row = fetch_one(conn, "SELECT last_success_at FROM job_state WHERE job_id = ?", (spec.job_id,))
        last_success = row["last_success_at"] if row else None
        if last_success and last_success >= planned.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds"):
            continue
        if spec.job_id == "job.market.monthly":
            run_market_monthly(conn, clock, journal, catch_up=True, settings=settings)
        else:
            run_monthly_checks(conn, journal, clock, catch_up=True)
        _mark_done(conn, spec.job_id, clock)
        journal.tech("info", "MOD-ANALYTICS", "job.catch_up",
                     f"Выполнена пропущенная задача {spec.job_id}", {"catch_up": True})
        executed.append(spec.job_id)

    for spec in WEEKLY_JOBS:
        planned = weekly_planned(now_msk)
        row = fetch_one(conn, "SELECT last_success_at FROM job_state WHERE job_id = ?", (spec.job_id,))
        last_success = row["last_success_at"] if row else None
        if last_success and last_success >= planned.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds"):
            continue
        run_market_weekly(conn, clock, journal, catch_up=True, transport=market_transport,
                          settings=settings)
        _mark_done(conn, spec.job_id, clock)
        journal.tech("info", "MOD-MARKET", "job.catch_up",
                     f"Выполнена пропущенная задача {spec.job_id}", {"catch_up": True})
        executed.append(spec.job_id)
    return executed


def build_scheduler(settings: Settings, clock: Clock | None = None) -> BackgroundScheduler:
    clock = clock or default_clock
    scheduler = BackgroundScheduler(timezone=MSK)
    scheduler.add_job(
        lambda: _run_backup(settings, clock),
        CronTrigger(hour=2, minute=0, timezone=MSK),
        id="job.backup.daily",
        replace_existing=True,
    )
    scheduler.add_job(
        lambda: _run_retention(settings, clock),
        CronTrigger(hour=3, minute=0, timezone=MSK),
        id="job.retention.daily",
        replace_existing=True,
    )
    scheduler.add_job(
        lambda: _run_analytics(settings, clock),
        CronTrigger(day=1, hour=11, minute=0, timezone=MSK),
        id="job.analytics.monthly",
        replace_existing=True,
    )
    scheduler.add_job(
        lambda: _run_market(settings, clock),
        CronTrigger(day_of_week="mon", hour=10, minute=0, timezone=MSK),
        id="job.market.weekly",
        replace_existing=True,
    )
    scheduler.add_job(
        lambda: _run_market_monthly(settings, clock),
        CronTrigger(day=1, hour=11, minute=0, timezone=MSK),
        id="job.market.monthly",
        replace_existing=True,
    )
    return scheduler


def planned_times(now: datetime | None = None) -> list[dict[str, object]]:
    """Расписание для интерфейса (MSK)."""
    moment = now or datetime.now(MSK)
    tomorrow = moment + timedelta(days=1)
    result: list[dict[str, object]] = []
    for spec in DAILY_JOBS:
        planned = datetime.combine(tomorrow.date(), dt_time(spec.hour, spec.minute), tzinfo=MSK)
        result.append({"id": spec.job_id, "title": spec.title, "next_run": planned.isoformat(timespec="minutes")})
    for spec in MONTHLY_JOBS:
        first = datetime.combine(moment.date().replace(day=1), dt_time(spec.hour, spec.minute), tzinfo=MSK)
        if first <= moment:
            next_month = (first + timedelta(days=32)).replace(day=1)
            first = datetime.combine(next_month.date(), dt_time(spec.hour, spec.minute), tzinfo=MSK)
        result.append({"id": spec.job_id, "title": spec.title, "next_run": first.isoformat(timespec="minutes")})
    for spec in WEEKLY_JOBS:
        monday = moment.date() - timedelta(days=moment.weekday())
        planned = datetime.combine(monday, dt_time(spec.hour, spec.minute), tzinfo=MSK)
        if planned <= moment:
            planned += timedelta(days=7)
        result.append({"id": spec.job_id, "title": spec.title, "next_run": planned.isoformat(timespec="minutes")})
    return result
