"""Маршруты этапа 6: мониторинг рынка и отчёты (FR-07, MES-D212–MES-D227).

Экран только для 127.0.0.1; каждый POST защищён CSRF (MES-D117). Текст страниц
и персональные данные в интерфейс и журналы не попадают.
"""

from __future__ import annotations

import sqlite3
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from ..config import Settings
from ..domain.market import (
    CHECK_STATUS_LABELS,
    SOURCE_STATUS_LABELS,
    mask_url,
    week_bounds,
)
from ..infra.clock import Clock, clock
from ..services.business import get_active_business
from ..services.market import (
    MarketError,
    add_source,
    build_weekly_report,
    delete_source,
    find_report,
    get_report,
    limits,
    list_reports,
    list_sources,
    mark_report_reviewed,
    run_weekly,
    set_status,
)
from .common import get_conn, get_settings, journal_for, parse_form, templates_for

router = APIRouter()
templates = templates_for()

STATUS_ACTIONS = {"approve": "active", "reject": "rejected", "pause": "paused", "resume": "active"}


def get_clock() -> Clock:
    return clock


@router.get("/market", response_class=HTMLResponse)
def market_page(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    current_clock: Clock = Depends(get_clock),
) -> HTMLResponse:
    active = get_active_business(conn)
    context: dict[str, Any] = {
        "active": active,
        "message": request.query_params.get("message", ""),
        "sources": {"active": [], "suggested": [], "paused": [], "rejected": []},
        "reports": [],
        "limits": None,
        "status_labels": SOURCE_STATUS_LABELS,
        "check_labels": CHECK_STATUS_LABELS,
    }
    if active is None:
        return templates.TemplateResponse(request, "market.html", context)
    business_id = int(active["id"])
    rows = list_sources(conn, business_id)
    for row in rows:
        context["sources"][str(row["status"])].append(row)
    context["reports"] = list_reports(conn, business_id, limit=20)
    context["limits"] = limits(conn, business_id, current_clock.now_iso())
    return templates.TemplateResponse(
        request, "market.html", context, headers={"Cache-Control": "no-store"}
    )


@router.post("/market/sources")
async def add_source_route(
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
    raw_url = form.get("url", "")
    try:
        source_id = add_source(conn, business_id, raw_url, now_iso=current_clock.now_iso())
    except MarketError:
        return RedirectResponse("/market?message=source_duplicate", status_code=303)
    except ValueError:
        return RedirectResponse("/market?message=source_invalid", status_code=303)
    journal = journal_for(conn, settings)
    journal.audit("market.source.add", entity="market_source", entity_id=str(source_id),
                  business_id=business_id)
    journal.tech("info", "MOD-MARKET", "market.source_added", "Добавлен источник мониторинга",
                 {"business_id": business_id, "url": mask_url(raw_url)})
    return RedirectResponse("/market?message=source_added", status_code=303)


@router.post("/market/sources/{source_id}/{action}")
def source_action(
    source_id: int,
    action: str,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    journal = journal_for(conn, settings)
    try:
        if action == "delete":
            delete_source(conn, business_id, source_id)
            message = "source_deleted"
        else:
            status = STATUS_ACTIONS.get(action)
            if status is None:
                return RedirectResponse("/market?message=action_unknown", status_code=303)
            set_status(conn, business_id, source_id, status, current_clock.now_iso())
            message = "source_updated"
    except MarketError:
        return RedirectResponse("/market?message=source_not_found", status_code=303)
    journal.audit(f"market.source.{action}", entity="market_source", entity_id=str(source_id),
                  business_id=business_id)
    journal.tech("info", "MOD-MARKET", "market.source_changed", "Изменён статус источника",
                 {"business_id": business_id, "source_id": source_id, "action": action})
    return RedirectResponse(f"/market?message={message}", status_code=303)


@router.post("/market/run")
def run_market_now(
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    """Ручная проверка источников и недельный отчёт (MES-D224).

    Повторный запуск за ту же неделю не создаёт дубль: возвращается
    существующий отчёт и сообщение о периоде.
    """
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    journal = journal_for(conn, settings)
    now_iso = current_clock.now_iso()
    today = date.fromisoformat(current_clock.today_iso())
    monday, sunday = week_bounds(today)
    existing = find_report(
        conn, business_id, kind="weekly", period_start=monday.isoformat()
    )
    if existing is not None:
        report_id = int(existing["id"])
        journal.audit("market.run", entity="market_report", entity_id=str(report_id),
                      business_id=business_id)
        return RedirectResponse("/market?message=run_exists", status_code=303)
    result = run_weekly(conn, business_id, now_iso=now_iso, journal=journal)
    report_id = build_weekly_report(
        conn, business_id,
        period_start=monday.isoformat(), period_end=sunday.isoformat(),
        now_iso=now_iso, settings=settings, journal=journal,
    )
    journal.audit("market.run", entity="market_report", entity_id=str(report_id),
                  business_id=business_id)
    if result["checked"] == 0:
        return RedirectResponse("/market?message=run_empty", status_code=303)
    return RedirectResponse("/market?message=run_done", status_code=303)


@router.get("/market/reports/{report_id}", response_class=HTMLResponse)
def report_page(
    report_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    try:
        report = get_report(conn, int(active["id"]), report_id)
    except MarketError:
        return RedirectResponse("/market?message=report_not_found", status_code=303)
    return templates.TemplateResponse(
        request,
        "market_report.html",
        {
            "active": active,
            "report": report,
            "message": request.query_params.get("message", ""),
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/market/reports/{report_id}/download")
def report_download(
    report_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Локальная выгрузка отчёта: текст без персональных данных (MES-D224)."""
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    try:
        report = get_report(conn, int(active["id"]), report_id)
    except MarketError:
        return RedirectResponse("/market?message=report_not_found", status_code=303)
    return Response(
        content=str(report["body"] or ""),
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="market-report-{int(report["id"])}.txt"'
        },
    )


@router.post("/market/reports/{report_id}/checked")
def report_checked(
    report_id: int,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    try:
        mark_report_reviewed(conn, business_id, report_id, current_clock.now_iso())
    except MarketError:
        return RedirectResponse("/market?message=report_not_found", status_code=303)
    journal = journal_for(conn, settings)
    journal.audit("market.report.checked", entity="market_report", entity_id=str(report_id),
                  business_id=business_id)
    return RedirectResponse(
        f"/market/reports/{report_id}?message=report_checked", status_code=303
    )
