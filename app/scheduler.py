"""Планировщик регулярных задач (MES-D106, MES-D108, MES-D086, MES-D210, MES-D241).

Резервные копии и уничтожение данных выполняются по расписанию;
первое число месяца формируется сверка показателя успеха и месячный обзор;
по понедельникам формируется недельный технический отчёт (11:00 MSK).
Очередь уведомлений обрабатывается одноразовыми пробуждениями на время
следующей попытки: постоянного частого опроса нет. Каждый запуск задачи
пишется в историю `job_run`, критический сбой задачи становится срочным
событием. Напоминание о занятости выдаётся при открытии экрана групп
(MES-D131).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, time as dt_time, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

from .config import Settings
from .infra.clock import Clock, clock as default_clock
from .infra.db import connect, fetch_one, transaction
from .infra.logging import Journal
from .services import alerts, job_runs, notify, tech_report
from .services.analytics import run_monthly_checks
from .services.backup import create_backup
from .services.market import run_market_monthly, run_market_weekly
from .services.retention import purge_expired

MSK = ZoneInfo("Europe/Moscow")
OCCUPANCY_REMINDER = "job.occupancy_reminder"
REPORT_JOB = tech_report.JOB_REPORT
QUEUE_JOB = "job.notify.queue"
MODULE = "MOD-SETTINGS"

# Ссылка на планировщик нужна для одноразового пробуждения очереди.
_scheduler_handle: BackgroundScheduler | None = None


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
    JobSpec(REPORT_JOB, 11, 0, "Еженедельный технический отчёт"),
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


def execute_job(
    conn: sqlite3.Connection,
    journal: Journal,
    clock: Clock,
    job_id: str,
    action: Callable[[], None],
    *,
    catch_up: bool = False,
    planned_at: str | None = None,
    period_start: str | None = None,
    period_end: str | None = None,
) -> bool:
    """Выполняет задачу с записью в историю; сбой не ломает планировщик.

    Критический сбой запланированной задачи становится срочным событием
    (MES-D241, категория 3) и остаётся в «Требует внимания».
    """
    run_id = job_runs.start_run(
        conn, job_id, clock, planned_at=planned_at, catch_up=catch_up,
        period_start=period_start, period_end=period_end,
    )
    try:
        action()
    except Exception as exc:  # noqa: BLE001 — задача не должна останавливать планировщик
        code = type(exc).__name__
        job_runs.finish_run(conn, run_id, job_runs.STATUS_FAILED, clock, error_code=code)
        journal.tech(
            "error", MODULE, "job.failed", f"Сбой запланированной задачи {job_id}",
            {"error": code, "catch_up": bool(catch_up)},
        )
        alerts.job_failed(conn, journal, clock, job_id=job_id, error_code=code)
        return False
    job_runs.finish_run(conn, run_id, job_runs.STATUS_OK, clock)
    return True


def _drain_queue(conn: sqlite3.Connection, settings: Settings, journal: Journal, clock: Clock) -> None:
    """Обрабатывает готовые уведомления после задачи (сетевой сбой не критичен)."""
    try:
        notify.process_queue(conn, settings, journal, clock)
    except Exception as exc:  # noqa: BLE001 — очередь не должна ломать задачу
        journal.tech("error", MODULE, "notify.queue_failed",
                     "Сбой обработки очереди уведомлений", {"error": type(exc).__name__})


def _run_backup(settings: Settings, clock: Clock) -> None:
    conn = connect(settings.db_path)
    try:
        journal = Journal(conn, settings.logs_dir, clock)
        ok = execute_job(
            conn, journal, clock, "job.backup.daily",
            lambda: create_backup(conn, settings, journal, clock, kind="daily"),
        )
        if ok:
            _mark_done(conn, "job.backup.daily", clock)
        _drain_queue(conn, settings, journal, clock)
    finally:
        conn.close()


def _run_retention(settings: Settings, clock: Clock) -> None:
    conn = connect(settings.db_path)
    try:
        journal = Journal(conn, settings.logs_dir, clock)

        def action() -> None:
            purge_expired(conn, journal, clock, settings.files_dir)
            # Сроки хранения не пересекаются: бизнес-данные — по MES-D086,
            # история запусков — 15 календарных дней (MES-D242).
            job_runs.purge_expired(conn, clock, journal)
            alerts.check_storage_limit(conn, settings, journal, clock)

        if execute_job(conn, journal, clock, "job.retention.daily", action):
            _mark_done(conn, "job.retention.daily", clock)
        _drain_queue(conn, settings, journal, clock)
    finally:
        conn.close()


def _run_analytics(settings: Settings, clock: Clock) -> None:
    """Сверка показателя успеха за месяц (MES-D210)."""
    conn = connect(settings.db_path)
    try:
        journal = Journal(conn, settings.logs_dir, clock)
        if execute_job(
            conn, journal, clock, "job.analytics.monthly",
            lambda: run_monthly_checks(conn, journal, clock),
        ):
            _mark_done(conn, "job.analytics.monthly", clock)
        _drain_queue(conn, settings, journal, clock)
    finally:
        conn.close()


def _run_market(settings: Settings, clock: Clock) -> None:
    """Недельный мониторинг конкурентов (MES-D219)."""
    conn = connect(settings.db_path)
    try:
        journal = Journal(conn, settings.logs_dir, clock)
        if execute_job(
            conn, journal, clock, "job.market.weekly",
            lambda: run_market_weekly(conn, clock, journal, settings=settings),
        ):
            _mark_done(conn, "job.market.weekly", clock)
        _drain_queue(conn, settings, journal, clock)
    finally:
        conn.close()


def _run_market_monthly(settings: Settings, clock: Clock) -> None:
    """Месячный обзор рынка (MES-D219)."""
    conn = connect(settings.db_path)
    try:
        journal = Journal(conn, settings.logs_dir, clock)
        if execute_job(
            conn, journal, clock, "job.market.monthly",
            lambda: run_market_monthly(conn, clock, journal, settings=settings),
        ):
            _mark_done(conn, "job.market.monthly", clock)
        _drain_queue(conn, settings, journal, clock)
    finally:
        conn.close()


def _run_report(settings: Settings, clock: Clock, *, catch_up: bool = False) -> None:
    """Недельный технический отчёт (MES-D055, MES-D241)."""
    conn = connect(settings.db_path)
    try:
        journal = Journal(conn, settings.logs_dir, clock)
        start, end = (
            tech_report.catch_up_period(conn, clock.now_msk())
            if catch_up
            else tech_report.week_period(clock.now_msk())
        )

        def action() -> None:
            tech_report.generate(
                conn, settings, journal, clock,
                catch_up=catch_up, period_start=start, period_end=end,
            )
            tech_report.purge_expired(conn, clock, journal)
            alerts.check_storage_limit(conn, settings, journal, clock)

        if execute_job(
            conn, journal, clock, REPORT_JOB, action, catch_up=catch_up,
            period_start=start.isoformat(), period_end=end.isoformat(),
        ):
            _mark_done(conn, REPORT_JOB, clock)
        _drain_queue(conn, settings, journal, clock)
    finally:
        conn.close()



def weekly_planned(now: datetime, hour: int = 10, minute: int = 0) -> datetime:
    """Плановое время недельной задачи: понедельник, не позже текущего момента."""
    monday = now.date() - timedelta(days=now.weekday())
    planned = datetime.combine(monday, dt_time(hour, minute), tzinfo=MSK)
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

        def daily_action(spec=spec) -> None:
            if spec.job_id == "job.backup.daily":
                create_backup(conn, settings, journal, clock, kind="daily")
            elif spec.job_id == "job.retention.daily":
                purge_expired(conn, journal, clock, settings.files_dir)
                job_runs.purge_expired(conn, clock, journal)
                alerts.check_storage_limit(conn, settings, journal, clock)

        if not execute_job(conn, journal, clock, spec.job_id, daily_action,
                           catch_up=True, planned_at=planned.isoformat(timespec="seconds")):
            continue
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

        def monthly_action(spec=spec) -> None:
            if spec.job_id == "job.market.monthly":
                run_market_monthly(conn, clock, journal, catch_up=True, settings=settings)
            else:
                run_monthly_checks(conn, journal, clock, catch_up=True)

        if not execute_job(conn, journal, clock, spec.job_id, monthly_action,
                           catch_up=True, planned_at=planned.isoformat(timespec="seconds")):
            continue
        _mark_done(conn, spec.job_id, clock)
        journal.tech("info", "MOD-ANALYTICS", "job.catch_up",
                     f"Выполнена пропущенная задача {spec.job_id}", {"catch_up": True})
        executed.append(spec.job_id)

    for spec in WEEKLY_JOBS:
        hour, minute = (
            tech_report.report_schedule(conn)[1:] if spec.job_id == REPORT_JOB
            else (spec.hour, spec.minute)
        )
        planned = weekly_planned(now_msk, hour, minute)
        row = fetch_one(conn, "SELECT last_success_at FROM job_state WHERE job_id = ?", (spec.job_id,))
        last_success = row["last_success_at"] if row else None
        if last_success and last_success >= planned.astimezone(ZoneInfo("UTC")).isoformat(timespec="seconds"):
            continue
        if spec.job_id == REPORT_JOB:
            start, end = tech_report.catch_up_period(conn, now_msk)

            def report_action(start=start, end=end) -> None:
                tech_report.generate(conn, settings, journal, clock, catch_up=True,
                                     period_start=start, period_end=end)
                tech_report.purge_expired(conn, clock, journal)
                alerts.check_storage_limit(conn, settings, journal, clock)

            ok = execute_job(conn, journal, clock, spec.job_id, report_action, catch_up=True,
                             planned_at=planned.isoformat(timespec="seconds"),
                             period_start=start.isoformat(), period_end=end.isoformat())
            module = "MOD-JOURNAL"
        else:
            ok = execute_job(
                conn, journal, clock, spec.job_id,
                lambda: run_market_weekly(conn, clock, journal, catch_up=True,
                                          transport=market_transport, settings=settings),
                catch_up=True, planned_at=planned.isoformat(timespec="seconds"),
            )
            module = "MOD-MARKET"
        if not ok:
            continue
        _mark_done(conn, spec.job_id, clock)
        journal.tech("info", module, "job.catch_up",
                     f"Выполнена пропущенная задача {spec.job_id}", {"catch_up": True})
        executed.append(spec.job_id)
    return executed


def schedule_queue_wakeup(
    settings: Settings, clock: Clock, *, delay_seconds: int | None = None
) -> None:
    """Одноразовое пробуждение очереди на время следующей попытки.

    Постоянного частого опроса нет: планируется ровно один запуск, а следующий
    назначается по фактическому `next_attempt_at` из базы.
    """
    scheduler = _scheduler_handle
    if scheduler is None:
        return
    moment: str | None = None
    try:
        conn = connect(settings.db_path)
        try:
            moment = notify.next_attempt_at(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        moment = None
    if moment:
        try:
            run_date = datetime.fromisoformat(moment.replace("Z", "+00:00"))
        except ValueError:
            run_date = clock.now_utc() + timedelta(seconds=30)
    elif delay_seconds is not None:
        run_date = clock.now_utc() + timedelta(seconds=delay_seconds)
    else:
        return
    scheduler.add_job(
        lambda: queue_tick(settings, clock),
        DateTrigger(run_date=run_date),
        id=QUEUE_JOB,
        replace_existing=True,
    )


def queue_tick(settings: Settings, clock: Clock) -> dict[str, int]:
    """Обрабатывает очередь и назначает следующее одноразовое пробуждение."""
    stats: dict[str, int] = {}
    try:
        conn = connect(settings.db_path)
        try:
            journal = Journal(conn, settings.logs_dir, clock)
            stats = notify.process_queue(conn, settings, journal, clock)
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — очередь не должна останавливать планировщик
        stats = {}
    schedule_queue_wakeup(settings, clock)
    return stats


def build_scheduler(settings: Settings, clock: Clock | None = None) -> BackgroundScheduler:
    global _scheduler_handle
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
    weekday, hour, minute = _report_schedule(settings)
    scheduler.add_job(
        lambda: _run_report(settings, clock),
        CronTrigger(day_of_week=weekday, hour=hour, minute=minute, timezone=MSK),
        id=REPORT_JOB,
        replace_existing=True,
    )
    _scheduler_handle = scheduler
    schedule_queue_wakeup(settings, clock, delay_seconds=10)
    return scheduler


def _report_schedule(settings: Settings) -> tuple[str, int, int]:
    """Расписание отчёта из настроек (значение по умолчанию — Пн 11:00 MSK)."""
    try:
        conn = connect(settings.db_path)
        try:
            return tech_report.report_schedule(conn)
        finally:
            conn.close()
    except sqlite3.Error:
        return (tech_report.DEFAULT_WEEKDAY, tech_report.DEFAULT_HOUR, tech_report.DEFAULT_MINUTE)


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
