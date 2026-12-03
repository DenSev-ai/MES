"""Еженедельный технический отчёт (FR-10, MES-D055, ARCHITECTURE §13, MES-D241).

Состав отчёта:
1. выполненные, пропущенные и неуспешные плановые задачи;
2. ошибки и сбои с безопасными кодами и причинами;
3. очередь уведомлений: состояния, попытки и результат;
4. состояние и версии модулей;
5. существенные изменения настроек и интеграций (только имена и время);
6. сводка технического журнала за период (агрегаты без сырых записей с ПД);
7. размер каталога проекта и его изменение относительно прошлого замера;
8. результат `PRAGMA integrity_check` рабочей БД (только чтение);
9. состояние резервных копий по данным MES;
10. фактические расходы ИИ и лимиты по существующим таблицам.

Отчёт хранится 15 календарных дней, исходные журналы — 30 дней: сроки
бизнес-данных не меняются. Внешняя отправка выполняется только через
адаптер email и только при включённом и настроенном канале.
"""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from typing import Any

from ..config import Settings
from ..infra.clock import MSK, Clock
from ..infra.db import fetch_all, fetch_one, transaction
from ..infra.logging import Journal
from ..infra.project_size import format_report, measure_project
from ..infra.storage import storage_status
from ..modules import module_report
from . import job_runs
from . import notify
from .business import get_setting
from .notify import build_adapters
from .notify import STATUS_FALLBACK, STATUS_FAILED, STATUS_SENT, STATUS_UNCERTAIN

JOB_REPORT = "job.report.weekly"
SETTING_HOUR = "job.report.weekly.hour"
SETTING_MINUTE = "job.report.weekly.minute"
SETTING_WEEKDAY = "job.report.weekly.weekday"
DEFAULT_HOUR = 11
DEFAULT_MINUTE = 0
DEFAULT_WEEKDAY = "mon"
KEEP_DAYS = 15
MODULE = "MOD-JOURNAL"
EMAIL_SUBJECT = "MES: технический отчёт за период {start} — {end}"
SEND_REQUEST_MIN_LENGTH = 8
SEND_REQUEST_MAX_LENGTH = 64

WEEKDAYS = {"mon", "tue", "wed", "thu", "fri", "sat", "sun"}
STATUS_TITLES = {
    "ok": "выполнено",
    "failed": "неуспешно",
    "skipped": "пропущено",
    "running": "не завершено",
}


def week_period(now_msk: datetime) -> tuple[date, date]:
    """Предыдущая полная неделя: понедельник — воскресенье (MES-D241)."""
    monday = now_msk.date() - timedelta(days=now_msk.weekday())
    return monday - timedelta(days=7), monday - timedelta(days=1)


def period_iso_range(period_start: date, period_end: date) -> tuple[str, str]:
    """Границы периода в UTC: [начало, начало следующего дня)."""
    start = datetime.combine(period_start, time(0, 0), tzinfo=MSK).astimezone(timezone.utc)
    end = datetime.combine(period_end + timedelta(days=1), time(0, 0), tzinfo=MSK)
    return start.isoformat(timespec="seconds"), end.astimezone(timezone.utc).isoformat(timespec="seconds")


def report_schedule(conn: sqlite3.Connection) -> tuple[str, int, int]:
    """Расписание отчёта из настроек; значения по умолчанию — Пн 11:00 MSK."""
    weekday = str(get_setting(conn, SETTING_WEEKDAY, DEFAULT_WEEKDAY) or DEFAULT_WEEKDAY).strip().lower()
    if weekday not in WEEKDAYS:
        weekday = DEFAULT_WEEKDAY
    try:
        hour = int(str(get_setting(conn, SETTING_HOUR, DEFAULT_HOUR)))
    except (TypeError, ValueError):
        hour = DEFAULT_HOUR
    try:
        minute = int(str(get_setting(conn, SETTING_MINUTE, DEFAULT_MINUTE)))
    except (TypeError, ValueError):
        minute = DEFAULT_MINUTE
    if not 0 <= hour <= 23:
        hour = DEFAULT_HOUR
    if not 0 <= minute <= 59:
        minute = DEFAULT_MINUTE
    return weekday, hour, minute


def email_subject(period_start: date, period_end: date) -> str:
    return EMAIL_SUBJECT.format(start=period_start.isoformat(), end=period_end.isoformat())


def retention_notice(period_start: date, generated_at: str) -> list[str]:
    """Отмечает недоступную детализацию, если период длиннее срока хранения.

    История запусков и записи очереди хранятся 15 календарных дней (MES-D241,
    MES-D242). Недостающие данные не восстанавливаются и не додумываются:
    отчёт прямо указывает, с какого момента детализация отсутствует.
    """
    try:
        generated = datetime.fromisoformat(str(generated_at).replace("Z", "+00:00"))
    except ValueError:
        return []
    if generated.tzinfo is None:
        generated = generated.replace(tzinfo=timezone.utc)
    cutoff = (generated - timedelta(days=job_runs.KEEP_DAYS)).astimezone(MSK)
    period_begin = datetime.combine(period_start, time(0, 0), tzinfo=MSK)
    if period_begin >= cutoff:
        return []
    return [
        f"  - Детализация до {cutoff.date().isoformat()} недоступна: история запусков"
        f" и очередь уведомлений хранятся {job_runs.KEEP_DAYS} календарных дней."
        " Недостающие данные не восстанавливаются и не оцениваются."
    ]


def _job_lines(conn: sqlite3.Connection, start_iso: str, end_iso: str) -> list[str]:
    rows = fetch_all(
        conn,
        "SELECT job_id, status, catch_up, count(*) AS total,"
        " coalesce(sum(duration_ms), 0) AS total_ms"
        " FROM job_run WHERE started_at >= ? AND started_at < ?"
        " GROUP BY job_id, status, catch_up ORDER BY job_id, status",
        (start_iso, end_iso),
    )
    if not rows:
        return ["Плановые задачи: история запусков за период отсутствует."]
    lines = ["Плановые задачи за период:"]
    for row in rows:
        marker = " (догоняющий)" if row["catch_up"] else ""
        title = STATUS_TITLES.get(str(row["status"]), str(row["status"]))
        seconds = round(int(row["total_ms"]) / 1000, 1)
        lines.append(
            f"  - {row['job_id']}: {title}{marker} — {row['total']} запуск(ов), {seconds} с"
        )
    failures = fetch_all(
        conn,
        "SELECT job_id, started_at, error_code, catch_up FROM job_run"
        " WHERE started_at >= ? AND started_at < ? AND status = 'failed'"
        " ORDER BY started_at, id LIMIT 20",
        (start_iso, end_iso),
    )
    if failures:
        lines.append("Неуспешные запуски:")
        for row in failures:
            catch = " (догоняющий)" if row["catch_up"] else ""
            code = row["error_code"] or "INTERNAL_ERROR"
            lines.append(f"  - {row['job_id']} в {row['started_at']}: код {code}{catch}")
    return lines


def _error_lines(conn: sqlite3.Connection, start_iso: str, end_iso: str) -> list[str]:
    rows = fetch_all(
        conn,
        "SELECT module, code, count(*) AS total FROM tech_log"
        " WHERE at >= ? AND at < ? AND level IN ('error','warning')"
        " GROUP BY module, code ORDER BY total DESC, module, code LIMIT 20",
        (start_iso, end_iso),
    )
    if not rows:
        return ["Ошибки и сбои: за период не зафиксированы."]
    lines = ["Ошибки и сбои (без персональных данных):"]
    for row in rows:
        lines.append(f"  - {row['module']} / {row['code']}: {row['total']}")
    reasons = fetch_all(
        conn,
        "SELECT at, module, code, message FROM tech_log"
        " WHERE at >= ? AND at < ? AND level = 'error' ORDER BY at DESC, id DESC LIMIT 10",
        (start_iso, end_iso),
    )
    for row in reasons:
        lines.append(
            f"  причина: {row['at']} {row['module']} {row['code']} — {str(row['message'])[:160]}"
        )
    return lines


def _notification_lines(conn: sqlite3.Connection, start_iso: str, end_iso: str) -> list[str]:
    rows = fetch_all(
        conn,
        "SELECT status, count(*) AS total, coalesce(sum(attempts), 0) AS attempts"
        " FROM notification WHERE created_at >= ? AND created_at < ? GROUP BY status"
        " ORDER BY status",
        (start_iso, end_iso),
    )
    if not rows:
        return ["Очередь уведомлений: за период записей не создавалось."]
    lines = ["Очередь уведомлений за период:"]
    for row in rows:
        lines.append(f"  - {row['status']}: {row['total']}, попыток: {row['attempts']}")
    open_rows = fetch_one(
        conn,
        "SELECT count(*) AS total FROM notification WHERE status IN (?,?,?)",
        (STATUS_UNCERTAIN, STATUS_FAILED, STATUS_FALLBACK),
    )
    if open_rows and open_rows["total"]:
        lines.append(f"Требуют решения оператора: {open_rows['total']}")
    sent_rows = fetch_one(
        conn,
        "SELECT count(*) AS total FROM notification WHERE status = ? AND created_at < ?",
        (STATUS_SENT, end_iso),
    )
    if sent_rows:
        lines.append(f"Успешных внешних отправок всего: {sent_rows['total']}")
    return lines


def _module_lines() -> list[str]:
    lines = ["Модули и версии:"]
    for item in module_report():
        lines.append(f"  - {item['id']} ({item['version']}): {item['state']}")
    return lines




def _settings_lines(conn: sqlite3.Connection, start_iso: str, end_iso: str) -> list[str]:
    rows = fetch_all(
        conn,
        "SELECT at, scope, key, kind FROM setting_change"
        " WHERE at >= ? AND at < ? ORDER BY at, id LIMIT 50",
        (start_iso, end_iso),
    )
    if not rows:
        return ["Изменения настроек и интеграций: не зафиксированы."]
    lines = ["Изменения настроек и интеграций (только имена и время):"]
    for row in rows:
        lines.append(f"  - {row['at']} {row['scope']} / {row['key']} ({row['kind']})")
    return lines


def _journal_lines(conn: sqlite3.Connection, start_iso: str, end_iso: str) -> list[str]:
    rows = fetch_all(
        conn,
        "SELECT level, module, count(*) AS total FROM tech_log"
        " WHERE at >= ? AND at < ? GROUP BY level, module ORDER BY level, module",
        (start_iso, end_iso),
    )
    if not rows:
        return ["Технический журнал: записей за период нет."]
    lines = ["Сводка технического журнала (агрегаты):"]
    for row in rows:
        lines.append(f"  - {row['level']} / {row['module']}: {row['total']}")
    return lines


def _size_lines(
    conn: sqlite3.Connection, settings: Settings
) -> tuple[list[str], dict[str, object]]:
    measurement = measure_project(settings)
    previous = fetch_one(
        conn,
        "SELECT project_size_bytes FROM tech_report WHERE project_size_bytes IS NOT NULL"
        " ORDER BY id DESC LIMIT 1",
    )
    previous_bytes = int(previous["project_size_bytes"]) if previous else None
    return format_report(measurement, previous_bytes), measurement


def _integrity_line(conn: sqlite3.Connection) -> str:
    try:
        result = conn.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.Error:
        return "Проверка целостности БД: неизвестно (ошибка чтения)"
    return f"Проверка целостности БД (integrity_check): {result}"


def _backup_lines(conn: sqlite3.Connection) -> list[str]:
    last_ok = fetch_one(
        conn,
        "SELECT kind, finished_at, size_bytes FROM backup_log"
        " WHERE kind IN ('daily','monthly','manual') ORDER BY id DESC LIMIT 1",
    )
    last_verify = fetch_one(
        conn,
        "SELECT verify_at, verify_result FROM backup_log WHERE verify_at IS NOT NULL"
        " ORDER BY verify_at DESC LIMIT 1",
    )
    total = fetch_one(
        conn,
        "SELECT count(*) AS total, coalesce(sum(size_bytes), 0) AS size FROM backup_log"
        " WHERE archive_path IS NOT NULL",
    )
    lines = ["Резервные копии (по данным MES):"]
    if last_ok is None:
        lines.append("  - успешных копий нет")
    else:
        size_mb = round(int(last_ok["size_bytes"] or 0) / 1024 / 1024, 2)
        lines.append(
            f"  - последняя успешная: {last_ok['kind']} от {last_ok['finished_at']}, {size_mb} МБ"
        )
    if last_verify is None:
        lines.append("  - проверка восстановления не выполнялась")
    else:
        lines.append(f"  - последняя проверка: {last_verify['verify_at']}")
        lines.append(f"  - результат проверки: {str(last_verify['verify_result'])[:200]}")
    if total:
        size_mb = round(int(total["size"]) / 1024 / 1024, 2)
        lines.append(f"  - известных копий: {total['total']}, суммарно {size_mb} МБ")
    return lines


def _ai_lines(conn: sqlite3.Connection, start_iso: str, end_iso: str) -> list[str]:
    try:
        usage = fetch_one(
            conn,
            "SELECT count(*) AS ops, coalesce(sum(cost_usd), 0) AS cost FROM ai_operation"
            " WHERE started_at >= ? AND started_at < ?",
            (start_iso, end_iso),
        )
        budget = fetch_one(
            conn,
            "SELECT sum(spent_usd) AS spent FROM ai_budget_usage WHERE month = ?",
            (start_iso[:7],),
        )
    except sqlite3.Error:
        return ["Расходы ИИ: неизвестно (данные недоступны)"]
    ops = int(usage["ops"]) if usage else 0
    cost = usage["cost"] if usage else None
    lines = ["Расходы ИИ по журналу:"]
    if ops == 0:
        lines.append("  - операций за период нет, расход 0,00 $ (по журналу ai_operation)")
    else:
        lines.append(f"  - операций: {ops}, расход: {float(cost or 0):.2f} $")
    if budget is None or budget["spent"] is None:
        lines.append("  - лимит по бизнесам: нет данных")
    else:
        lines.append(f"  - израсходовано по бизнесам за месяц: {float(budget['spent']):.2f} $")
    return lines


def build_body(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    period_start: date,
    period_end: date,
    generated_at: str,
    catch_up: bool = False,
) -> tuple[str, dict[str, object]]:
    """Текст отчёта и снимок размера проекта (измерение выполняется один раз)."""
    start_iso, end_iso = period_iso_range(period_start, period_end)
    size_lines, measurement = _size_lines(conn, settings)
    storage = storage_status(settings)
    header = [
        "MES — еженедельный технический отчёт",
        f"Период: {period_start.isoformat()} 00:00 — {period_end.isoformat()} 23:59 MSK",
        f"Сформирован: {generated_at}",
        f"Тип: {'догоняющий (сводный за пропущенный период)' if catch_up else 'плановый'}",
        "",
        "1. Плановые задачи",
        *retention_notice(period_start, generated_at),
        *_job_lines(conn, start_iso, end_iso),
        "",
        "2. Ошибки и сбои",
        *_error_lines(conn, start_iso, end_iso),
        "",
        "3. Очередь уведомлений",
        *_notification_lines(conn, start_iso, end_iso),
        "",
        "4. Состояние модулей",
        *_module_lines(),
        "",
        "5. Изменения настроек и интеграций",
        *_settings_lines(conn, start_iso, end_iso),
        "",
        "6. Технический журнал",
        *_journal_lines(conn, start_iso, end_iso),
        "",
        "7. Размер данных",
        *size_lines,
        f"Объём хранилища по контролю MES: {storage['total_mb']} из {storage['limit_mb']} МБ"
        f" ({storage['percent']} %)",
        "",
        "8. Целостность базы данных",
        _integrity_line(conn),
        "",
        "9. Резервные копии",
        *_backup_lines(conn),
        "",
        "10. Расходы ИИ",
        *_ai_lines(conn, start_iso, end_iso),
        "",
        "Отчёт содержит только технические агрегаты: персональные данные, секреты,",
        "сырые записи журналов и тексты пользовательских страниц не включаются.",
    ]
    return "\n".join(header), measurement

    return lines



def find_report(
    conn: sqlite3.Connection, period_start: date, period_end: date
) -> sqlite3.Row | None:
    return fetch_one(
        conn,
        "SELECT * FROM tech_report WHERE period_start = ? AND period_end = ? LIMIT 1",
        (period_start.isoformat(), period_end.isoformat()),
    )


def get_report(conn: sqlite3.Connection, report_id: int) -> sqlite3.Row:
    row = fetch_one(conn, "SELECT * FROM tech_report WHERE id = ?", (int(report_id),))
    if row is None:
        raise LookupError("Технический отчёт не найден")
    return row


def list_reports(conn: sqlite3.Connection, limit: int = 50) -> list[sqlite3.Row]:
    return fetch_all(
        conn,
        "SELECT id, period_start, period_end, generated_at, catch_up, email_status,"
        " email_at, expires_at, project_size_bytes FROM tech_report"
        " ORDER BY period_end DESC, id DESC LIMIT ?",
        (int(limit),),
    )


def email_status_label(status: str) -> str:
    return {
        "disabled": "не отправлен: канал не настроен или отключён",
        "queued": "ожидает отправки",
        "sent": "отправлен по электронной почте",
        "failed": "ошибка отправки",
        "uncertain": "результат отправки неизвестен",
    }.get(str(status), str(status))


def _size_details(measurement: dict[str, object]) -> str:
    import json

    return json.dumps(
        {
            "total_bytes": int(measurement.get("total_bytes") or 0),
            "categories": measurement.get("categories") or {},
            "partial": bool(measurement.get("partial")),
        },
        ensure_ascii=False,
        sort_keys=True,
    )


def send_event_id(report_id: int, request_id: str) -> str:
    """Ключ дедупликации ручной отправки: отчёт и подтверждение формы (MES-D242)."""
    return f"{notify.REPORT_EVENT_PREFIX}:{int(report_id)}:{request_id}"


def new_send_request_id() -> str:
    """Одноразовый идентификатор подтверждения: новое подтверждение — новый ключ."""
    import secrets as pysecrets

    return pysecrets.token_hex(16)


def send_request_valid(request_id: str | None) -> bool:
    """Проверяет идентификатор подтверждения: hex, разумная длина."""
    value = (request_id or "").strip().lower()
    if not SEND_REQUEST_MIN_LENGTH <= len(value) <= SEND_REQUEST_MAX_LENGTH:
        return False
    return all(symbol in "0123456789abcdef" for symbol in value)


def report_expired(report: sqlite3.Row | dict[str, Any], now_iso: str) -> bool:
    """Срок хранения отчёта истёк: отправка запрещена."""
    return str(report["expires_at"]) < str(now_iso)


def send_available(
    conn: sqlite3.Connection,
    settings: Settings,
    report: sqlite3.Row | None,
    now_iso: str,
) -> tuple[bool, str]:
    """Ручная отправка: отчёт есть, срок не истёк, SMTP настроен и включён.

    Возвращает признак доступности и причину отказа в виде ключа сообщения.
    """
    if report is None:
        return False, "report_not_found"
    if report_expired(report, now_iso):
        return False, "report_email_expired"
    if not notify.channel_status(conn, settings)["email"]["ready"]:
        return False, "report_email_disabled"
    return True, ""


def manual_send_state(conn: sqlite3.Connection, report_id: int) -> sqlite3.Row | None:
    """Последняя запись очереди по ручной отправке отчёта (без значений секретов)."""
    return fetch_one(
        conn,
        "SELECT * FROM notification WHERE event_id LIKE ? ORDER BY id DESC LIMIT 1",
        (f"{notify.REPORT_EVENT_PREFIX}:{int(report_id)}:%",),
    )


def enqueue_send(
    conn: sqlite3.Connection,
    journal: Journal,
    clock: Clock,
    report_id: int,
    request_id: str,
) -> tuple[int, bool]:
    """Ставит отчёт в очередь уведомлений после подтверждения оператора (MES-D242).

    Повторная передача того же подтверждения (двойной клик) не создаёт вторую
    запись: ключ дедупликации — отчёт и идентификатор подтверждения. Каждая
    осознанная повторная отправка требует новой формы и нового подтверждения.
    """
    row = get_report(conn, report_id)
    subject = email_subject(
        date.fromisoformat(row["period_start"]), date.fromisoformat(row["period_end"])
    )
    payload = {
        "subject": subject,
        "text": str(row["body"]),
        "report_id": str(int(report_id)),
        "period": f"{row['period_start']} — {row['period_end']}",
    }
    notification_id, created = notify.enqueue(
        conn,
        event_id=send_event_id(report_id, request_id),
        type=notify.TYPE_REPORT_EMAIL,
        severity=notify.NORMAL,
        channel="email",
        payload=payload,
        now_iso=clock.now_iso(),
    )
    if created:
        with transaction(conn):
            conn.execute(
                "UPDATE tech_report SET email_status = 'queued', email_error = NULL WHERE id = ?",
                (int(report_id),),
            )
        journal.tech(
            "info",
            MODULE,
            "journal.report_email_queued",
            "Ручная отправка технического отчёта поставлена в очередь",
            {"report_id": int(report_id), "notification_id": notification_id},
        )
    return notification_id, created


def deliver_email(
    conn: sqlite3.Connection,
    settings: Settings,
    journal: Journal,
    clock: Clock,
    report_id: int,
    *,
    adapters: dict[str, Any] | None = None,
) -> str:
    """Отправка готового отчёта при включённом канале. Старые отчёты не досылаются."""
    row = get_report(conn, report_id)
    if str(row["email_status"]) in {"sent", "uncertain"}:
        return str(row["email_status"])
    if adapters is None:
        adapters = build_adapters(conn, settings)
    adapter = adapters.get("email")
    if adapter is None:
        return "disabled"
    subject = email_subject(
        date.fromisoformat(row["period_start"]), date.fromisoformat(row["period_end"])
    )
    try:
        result = adapter.send(subject, str(row["body"]))
    except Exception:  # noqa: BLE001 — сбой канала не должен ломать отчёт
        outcome, code, message = "uncertain", "ADAPTER_ERROR", "Сбой адаптера канала"
    else:
        outcome, code, message = result.outcome, result.code, result.message
    status = {"sent": "sent", "uncertain": "uncertain"}.get(outcome, "failed")
    with transaction(conn):
        conn.execute(
            "UPDATE tech_report SET email_status = ?, email_at = ?, email_error = ? WHERE id = ?",
            (
                status,
                clock.now_iso(),
                f"{code}: {message}"[:300] if status != "sent" else None,
                int(report_id),
            ),
        )
    journal.tech(
        "info" if status == "sent" else "warning",
        MODULE,
        f"journal.email_{status}",
        "Результат отправки технического отчёта",
        {"report_id": int(report_id), "code": code or ""},
    )
    return status


def generate(
    conn: sqlite3.Connection,
    settings: Settings,
    journal: Journal,
    clock: Clock,
    *,
    catch_up: bool = False,
    period_start: date | None = None,
    period_end: date | None = None,
    adapters: dict[str, Any] | None = None,
) -> tuple[int, bool]:
    """Формирует отчёт; повторный период не создаёт дубликат."""
    if period_start is None or period_end is None:
        start, end = week_period(clock.now_msk())
    else:
        start, end = period_start, period_end
    if end < start:
        raise ValueError("Конец периода раньше начала")
    existing = find_report(conn, start, end)
    if existing is not None:
        journal.tech(
            "info",
            MODULE,
            "journal.report_exists",
            "Технический отчёт за период уже существует",
            {"report_id": int(existing["id"])},
        )
        return int(existing["id"]), False
    generated_at = clock.now_iso()
    body, measurement = build_body(
        conn, settings, period_start=start, period_end=end,
        generated_at=generated_at, catch_up=catch_up,
    )
    expires_at = (
        datetime.fromisoformat(generated_at.replace("Z", "+00:00")) + timedelta(days=KEEP_DAYS)
    ).isoformat(timespec="seconds")
    with transaction(conn):
        cursor = conn.execute(
            "INSERT INTO tech_report (period_start, period_end, generated_at, catch_up, body,"
            " project_size_bytes, size_details_json, email_status, expires_at)"
            " VALUES (?,?,?,?,?,?,?, 'disabled', ?)",
            (
                start.isoformat(),
                end.isoformat(),
                generated_at,
                1 if catch_up else 0,
                body,
                int(measurement.get("total_bytes") or 0),
                _size_details(measurement),
                expires_at,
            ),
        )
    report_id = int(cursor.lastrowid)
    status = deliver_email(conn, settings, journal, clock, report_id, adapters=adapters)
    journal.tech(
        "info",
        MODULE,
        "journal.report_ready",
        "Сформирован технический отчёт",
        {"report_id": report_id, "catch_up": bool(catch_up), "email_status": status},
    )
    return report_id, True


def catch_up_period(conn: sqlite3.Connection, now_msk: datetime) -> tuple[date, date]:
    """Один сводный отчёт за весь пропущенный период (MES-D130)."""
    start, end = week_period(now_msk)
    row = fetch_one(conn, "SELECT max(period_end) AS last FROM tech_report")
    last = row["last"] if row else None
    if not last:
        return start, end
    try:
        last_end = date.fromisoformat(str(last))
    except ValueError:
        return start, end
    if last_end >= end:
        return start, end
    return last_end + timedelta(days=1), end


def purge_expired(conn: sqlite3.Connection, clock: Clock, journal: Journal | None = None) -> int:
    """Удаляет технические отчёты старше 15 календарных дней; журналы не трогает."""
    with transaction(conn):
        cursor = conn.execute("DELETE FROM tech_report WHERE expires_at < ?", (clock.now_iso(),))
    count = int(cursor.rowcount or 0)
    if count and journal is not None:
        journal.tech(
            "info", MODULE, "journal.report_purged",
            "Удалены технические отчёты по сроку хранения", {"count": count},
        )
    return count
