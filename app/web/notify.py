"""Маршруты FR-10: «Требует внимания», очередь и технические отчёты.

Экран доступен только на 127.0.0.1; каждый POST защищён CSRF, Host и Origin
(MES-D117). Персональные данные и секреты в интерфейс не выводятся.
Ручной повтор неопределённого результата требует явного подтверждения:
возможен дубль у получателя.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..config import Settings
from ..infra.clock import clock
from ..services import notify, tech_report
from ..services.business import get_setting, set_setting
from ..services.job_runs import record_setting_change
from .common import get_conn, get_settings, journal_for, parse_form, templates_for

router = APIRouter()
templates = templates_for()

MODULE = "MOD-NOTIFY"

REPORT_MESSAGES = {
    "report_ready": "Технический отчёт сформирован.",
    "report_exists": "Отчёт за этот период уже существует — дубль не создан.",
    "report_not_found": "Технический отчёт не найден.",
    "report_email_disabled": "Отчёт сформирован, отправка недоступна: канал не настроен или отключён.",
}

NOTIFY_MESSAGES = {
    "queue_processed": "Очередь обработана.",
    "queue_empty": "Очередь пуста: отправлять нечего.",
    "retry_confirmed": "Ручной повтор поставлен в очередь.",
    "retry_needs_confirm": "Ручной повтор требует явного подтверждения.",
    "retry_unavailable": "Повтор возможен только для ошибки, резерва или неопределённого результата.",
    "settings_saved": "Настройки каналов сохранены.",
    "settings_invalid": "Проверьте значения расписания: день 0–6, часы 0–23, минуты 0–59.",
}


def _payload_text(raw: str) -> str:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("text") or "")[:300]


def _rows_with_text(rows: list[sqlite3.Row]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for row in rows:
        item = {key: row[key] for key in row.keys()}
        item["text"] = _payload_text(str(row["payload"]))
        item["state"] = notify.state_label(row)
        item["channel_title"] = notify.CHANNEL_LABELS.get(str(row["channel"]), str(row["channel"]))
        result.append(item)
    return result


@router.get("/notifications", response_class=HTMLResponse)
def notifications_page(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    context = {
        "message": request.query_params.get("message", ""),
        "messages": NOTIFY_MESSAGES,
        "urgent": _rows_with_text(notify.urgent_notifications(conn, limit=100)),
        "queue": _rows_with_text(notify.recent_notifications(conn, limit=100)),
        "summary": notify.queue_summary(conn),
        "channels": notify.channel_status(conn, settings),
        "schedule": tech_report.report_schedule(conn),
        "open_attention": notify.open_attention_count(conn),
    }
    return templates.TemplateResponse(
        request, "notifications.html", context, headers={"Cache-Control": "no-store"}
    )


@router.post("/notifications/process")
def process_now(
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    journal = journal_for(conn, settings)
    stats = notify.process_queue(conn, settings, journal, clock)
    message = "queue_processed" if stats.get("processed") else "queue_empty"
    return RedirectResponse(f"/notifications?message={message}", status_code=303)


@router.post("/notifications/{notification_id}/retry")
async def retry_notification(
    notification_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
):
    form = await parse_form(request)
    if (form.get("confirm") or "").strip() not in {"1", "on", "yes"}:
        return RedirectResponse("/notifications?message=retry_needs_confirm", status_code=303)
    try:
        notify.retry_manual(conn, notification_id, clock)
    except notify.NotifyError:
        return RedirectResponse("/notifications?message=retry_unavailable", status_code=303)
    journal = journal_for(conn, settings)
    journal.audit("notify.retry", entity="notification", entity_id=str(notification_id))
    journal.tech("info", MODULE, "notify.manual_retry",
                 "Оператор подтвердил ручной повтор уведомления",
                 {"notification_id": notification_id})
    return RedirectResponse("/notifications?message=retry_confirmed", status_code=303)


@router.post("/notifications/settings")
async def save_settings(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    """Включение каналов и расписание отчёта: без выпуска новой версии (MES-D106)."""
    form = await parse_form(request)
    now_iso = clock.now_iso()
    journal = journal_for(conn, settings)
    changed: list[str] = []

    def apply_flag(key: str, enabled: bool) -> None:
        current = str(get_setting(conn, key, "0")) == "1"
        if current != enabled:
            notify.set_flag(conn, key, enabled, now_iso)
            changed.append(key)
            # В историю попадает только имя параметра, без значения (MES-D241).
            record_setting_change(conn, scope=MODULE, key=key, at=now_iso)

    apply_flag(notify.SETTING_EMAIL_ENABLED, form.get("email_enabled") == "on")
    apply_flag(notify.SETTING_TELEGRAM_ENABLED, form.get("telegram_enabled") == "on")

    weekday = (form.get("report_weekday") or "").strip().lower()
    try:
        hour = int(form.get("report_hour") or tech_report.DEFAULT_HOUR)
        minute = int(form.get("report_minute") or tech_report.DEFAULT_MINUTE)
    except ValueError:
        return RedirectResponse("/notifications?message=settings_invalid", status_code=303)
    if weekday not in tech_report.WEEKDAYS or not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return RedirectResponse("/notifications?message=settings_invalid", status_code=303)
    for key, value in (
        (tech_report.SETTING_WEEKDAY, weekday),
        (tech_report.SETTING_HOUR, str(hour)),
        (tech_report.SETTING_MINUTE, str(minute)),
    ):
        if str(get_setting(conn, key, "")) != value:
            set_setting(conn, key, value, now_iso)
            changed.append(key)
            record_setting_change(conn, scope=tech_report.MODULE, key=key, at=now_iso)

    if changed:
        journal.tech("info", "MOD-SETTINGS", "settings.updated",
                     "Изменены настройки каналов или расписания отчёта",
                     {"keys": changed})
    return RedirectResponse("/notifications?message=settings_saved", status_code=303)


@router.get("/reports", response_class=HTMLResponse)
def reports_page(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    reports = []
    for row in tech_report.list_reports(conn):
        item = {key: row[key] for key in row.keys()}
        item["email_title"] = tech_report.email_status_label(str(row["email_status"]))
        reports.append(item)
    return templates.TemplateResponse(
        request,
        "tech_reports.html",
        {
            "message": request.query_params.get("message", ""),
            "messages": REPORT_MESSAGES,
            "reports": reports,
            "schedule": tech_report.report_schedule(conn),
            "keep_days": tech_report.KEEP_DAYS,
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/reports/run")
def run_report(
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    """Ручное формирование отчёта за предыдущую полную неделю без дублей."""
    journal = journal_for(conn, settings)
    period_start, period_end = tech_report.week_period(clock.now_msk())
    report_id, created = tech_report.generate(
        conn, settings, journal, clock,
        period_start=period_start, period_end=period_end,
    )
    journal.audit("report.generate", entity="tech_report", entity_id=str(report_id))
    message = "report_ready" if created else "report_exists"
    return RedirectResponse(f"/reports/{report_id}?message={message}", status_code=303)


@router.get("/reports/{report_id}", response_class=HTMLResponse)
def report_page(
    report_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    try:
        report = tech_report.get_report(conn, report_id)
    except LookupError:
        return RedirectResponse("/reports?message=report_not_found", status_code=303)
    return templates.TemplateResponse(
        request,
        "tech_report.html",
        {
            "report": report,
            "message": request.query_params.get("message", ""),
            "messages": REPORT_MESSAGES,
            "email_title": tech_report.email_status_label(str(report["email_status"])),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/reports/{report_id}/download")
def report_download(
    report_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Локальная выгрузка отчёта в text/plain без персональных данных."""
    try:
        report = tech_report.get_report(conn, report_id)
    except LookupError:
        return RedirectResponse("/reports?message=report_not_found", status_code=303)
    filename = f'tech-report-{report["period_start"]}-{report["period_end"]}.txt'
    return Response(
        content=str(report["body"] or ""),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
