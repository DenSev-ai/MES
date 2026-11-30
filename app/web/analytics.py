"""Маршруты этапа 5: аналитика цикла и показатель успеха (FR-06).

Отчёт и сверка считаются по активному бизнесу; персональные данные в отчёт,
журналы и адреса страниц не попадают (MES-D204, MES-D208).
"""

from __future__ import annotations

import sqlite3
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import Settings
from ..domain.analytics import METRIC_LABELS, STATUS_LABELS
from ..domain.periods import month_bounds, parse_day
from ..infra.clock import Clock, clock
from ..services.analytics import (
    AnalyticsError,
    ensure_targets,
    get_sources,
    monthly_checks,
    report,
    save_monthly_check,
    set_launch_date,
    set_sources,
    success,
    suggested_sources,
    targets,
)
from ..services.business import get_active_business
from .common import get_conn, get_settings, journal_for, parse_form, templates_for

router = APIRouter()
templates = templates_for()


def get_clock() -> Clock:
    return clock


@router.get("/analytics", response_class=HTMLResponse)
def analytics_page(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    current_clock: Clock = Depends(get_clock),
) -> HTMLResponse:
    active = get_active_business(conn)
    today = date.fromisoformat(current_clock.today_iso())
    month_start, _ = month_bounds(today)
    context: dict[str, Any] = {
        "active": active,
        "message": request.query_params.get("message", ""),
        "error": request.query_params.get("error", ""),
        "report": None,
        "success": None,
        "targets": [],
        "checks": [],
        "sources": [],
        "suggested": [],
        "labels": METRIC_LABELS,
        "statuses": STATUS_LABELS,
        "values": {
            "date_from": request.query_params.get("date_from") or month_start,
            "date_to": request.query_params.get("date_to") or today.isoformat(),
            "launch_date": "",
        },
    }
    if active is None:
        return templates.TemplateResponse(request, "analytics.html", context)
    business_id = int(active["id"])
    try:
        start = parse_day(context["values"]["date_from"], "Начало периода")
        end = parse_day(context["values"]["date_to"], "Окончание периода")
    except ValueError as exc:
        context["error"] = str(exc)
        start = date.fromisoformat(month_start)
        end = today
        context["values"]["date_from"] = start.isoformat()
        context["values"]["date_to"] = end.isoformat()
    ensure_targets(conn, business_id, current_clock.now_iso())
    summary = success(conn, business_id, today)
    if summary.get("launch_date"):
        context["values"]["launch_date"] = str(summary["launch_date"])
    context.update(
        {
            "report": report(
                conn,
                business_id,
                start=start,
                end=end,
                today=today,
                now_iso=current_clock.now_iso(),
            ),
            "success": summary,
            "targets": [dict(row) for row in targets(conn, business_id)],
            "checks": monthly_checks(conn, business_id),
            "sources": get_sources(conn, business_id),
            "suggested": suggested_sources(conn, business_id),
        }
    )
    return templates.TemplateResponse(
        request, "analytics.html", context, headers={"Cache-Control": "no-store"}
    )


@router.post("/analytics/sources")
async def save_sources(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    form = await parse_form(request)
    prepared = set_sources(
        conn, business_id, form.get("sources", ""), current_clock.now_iso()
    )
    journal = journal_for(conn, settings)
    journal.audit("analytics.sources", entity="setting", entity_id="sources",
                  business_id=business_id)
    journal.tech(
        "info", "MOD-ANALYTICS", "analytics.sources_updated",
        "Обновлён перечень источников аналитики",
        {"business_id": business_id, "count": len(prepared)},
    )
    return RedirectResponse("/analytics?message=sources_saved", status_code=303)


@router.post("/analytics/launch")
async def save_launch(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    form = await parse_form(request)
    today = date.fromisoformat(current_clock.today_iso())
    try:
        launch = set_launch_date(
            conn, business_id, form.get("launch_date", ""), today, current_clock.now_iso()
        )
    except AnalyticsError as exc:
        code = "launch_future" if "будущем" in str(exc) else "launch_invalid"
        return RedirectResponse(f"/analytics?message={code}", status_code=303)
    journal = journal_for(conn, settings)
    journal.audit("analytics.launch", entity="metric_target", entity_id=str(business_id),
                  business_id=business_id)
    journal.tech(
        "info", "MOD-ANALYTICS", "analytics.launch_date",
        "Зафиксирована дата ограниченного запуска",
        {"business_id": business_id, "launch_date": launch.isoformat()},
    )
    return RedirectResponse("/analytics?message=launch_saved", status_code=303)


@router.post("/analytics/check")
def run_check(
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    today = date.fromisoformat(current_clock.today_iso())
    summary = save_monthly_check(conn, business_id, today, current_clock.now_iso(), manual=True)
    if summary is None:
        return RedirectResponse("/analytics?message=check_unavailable", status_code=303)
    journal = journal_for(conn, settings)
    journal.tech(
        "info", "MOD-ANALYTICS", "analytics.monthly_check",
        "Сверка показателя успеха сформирована вручную",
        {"business_id": business_id},
    )
    return RedirectResponse("/analytics?message=check_saved", status_code=303)
