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
    "report_email_disabled": "Отправка недоступна: канал электронной почты не настроен или отключён.",
    "report_email_expired": "Отправка недоступна: срок хранения отчёта истёк (15 календарных дней).",
    "report_email_needs_confirm": "Отправка отчёта требует подтверждения: отметьте подтверждение и повторите.",
    "report_email_queued": "Отчёт поставлен в очередь на отправку.",
    "report_email_sent": "Отчёт отправлен по электронной почте.",
    "report_email_failed": "Отправка не выполнена: ошибка канала. Подробности — в очереди уведомлений.",
    "report_email_uncertain": (
        "Результат отправки неизвестен; автоматический повтор не выполняется."
        " Проверьте почту и при необходимости повторите вручную."
    ),
    "report_email_duplicate": "Повторный запрос не создал новую отправку: это подтверждение уже принято.",
}

# Состояние записи очереди → сообщение для оператора (MES-D242).
SEND_RESULT_MESSAGES = {
    notify.STATUS_SENT: "report_email_sent",
    notify.STATUS_QUEUED: "report_email_queued",
    notify.STATUS_FAILED: "report_email_failed",
    notify.STATUS_FALLBACK: "report_email_failed",
    notify.STATUS_UNCERTAIN: "report_email_uncertain",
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
        # Состояние последней ручной отправки: ожидает, отправлено, ошибка,
        # повтор назначен, неопределённый результат (MES-D242).
        state = tech_report.manual_send_state(conn, int(row["id"]))
        item["manual_state"] = "" if state is None else notify.state_label(state)
        item["manual_at"] = "" if state is None else str(state["updated_at"] or state["created_at"])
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
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    try:
        report = tech_report.get_report(conn, report_id)
    except LookupError:
        return RedirectResponse("/reports?message=report_not_found", status_code=303)
    allowed, reason = tech_report.send_available(conn, settings, report, clock.now_iso())
    state = tech_report.manual_send_state(conn, report_id)
    return templates.TemplateResponse(
        request,
        "tech_report.html",
        {
            "report": report,
            "message": request.query_params.get("message", ""),
            "messages": REPORT_MESSAGES,
            "email_title": tech_report.email_status_label(str(report["email_status"])),
            "send_allowed": allowed,
            "send_reason": "" if allowed else REPORT_MESSAGES.get(reason, reason),
            # Новое подтверждение — новый ключ: повторная осознанная отправка
            # требует отдельной формы, двойной клик дубля не создаёт (MES-D242).
            "send_request_id": tech_report.new_send_request_id(),
            "send_recipient": notify.smtp_config(conn).recipient,
            "manual_state": None if state is None else {
                "state": notify.state_label(state),
                "at": str(state["updated_at"] or state["created_at"]),
                "next_attempt_at": str(state["next_attempt_at"] or ""),
                "error_code": str(state["error_code"] or ""),
            },
        },
        headers={"Cache-Control": "no-store"},
    )


@router.post("/reports/{report_id}/send")
async def send_report(
    report_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> RedirectResponse:
    """Ручная отправка сформированного отчёта через очередь (MES-D242).

    Письмо не отправляется из обработчика напрямую: создаётся запись очереди,
    а доставку выполняет существующий адаптер SMTP с правилами повторов.
    Автоматической отправки старых отчётов при включении канала нет.
    """
    form = await parse_form(request)
    if (form.get("confirm") or "").strip() not in {"1", "on", "yes"}:
        return RedirectResponse(
            f"/reports/{report_id}?message=report_email_needs_confirm", status_code=303
        )
    request_id = (form.get("send_request_id") or "").strip().lower()
    if not tech_report.send_request_valid(request_id):
        return RedirectResponse(
            f"/reports/{report_id}?message=report_email_needs_confirm", status_code=303
        )
    try:
        report = tech_report.get_report(conn, report_id)
    except LookupError:
        return RedirectResponse("/reports?message=report_not_found", status_code=303)
    allowed, reason = tech_report.send_available(conn, settings, report, clock.now_iso())
    if not allowed:
        return RedirectResponse(f"/reports/{report_id}?message={reason}", status_code=303)

    journal = journal_for(conn, settings)
    notification_id, created = tech_report.enqueue_send(
        conn, journal, clock, report_id, request_id
    )
    if not created:
        return RedirectResponse(
            f"/reports/{report_id}?message=report_email_duplicate", status_code=303
        )
    journal.audit("report.email_send", entity="tech_report", entity_id=str(report_id))
    try:
        notify.process_queue(conn, settings, journal, clock)
    except Exception:  # noqa: BLE001 — сбой очереди не должен ломать экран отчёта
        journal.tech(
            "error", MODULE, "notify.queue_failed",
            "Сбой обработки очереди уведомлений после ручной отправки отчёта",
            {"report_id": report_id, "notification_id": notification_id},
        )
    state = tech_report.manual_send_state(conn, report_id)
    status = str(state["status"]) if state is not None else notify.STATUS_QUEUED
    message = SEND_RESULT_MESSAGES.get(status, "report_email_queued")
    return RedirectResponse(f"/reports/{report_id}?message={message}", status_code=303)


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
