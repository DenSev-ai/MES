"""Маршруты этапа 2: направления, группы, занятость и анализ загрузки.

FR-01 — учёт направлений, групп, расписания и вместимости.
FR-02 — расчёт заполнения и список приоритетных недозагруженных групп.
Данные привязаны к активному бизнесу (NFR-02).
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import Settings
from ..domain.groups import (
    STATUS_LABELS,
    WEEKDAYS,
    evaluate_group,
    format_schedule,
    optional_int,
    schedule_pairs,
    schedule_times,
    weekday_label,
)
from ..infra.clock import Clock, clock
from ..scheduler import claim_occupancy_reminder
from ..services.business import get_active_business
from ..services.groups import (
    create_direction,
    create_group,
    get_direction,
    get_group,
    list_directions,
    load_overview,
    update_direction,
    update_group,
)
from .common import get_conn, get_settings, journal_for, parse_form_multi, templates_for

router = APIRouter()
templates = templates_for()

DIRECTION_FIELDS = ("name", "age_group", "lesson_format", "price_rub", "note")

FORM_DEFAULTS: dict[str, Any] = {
    "direction_id": "",
    "weekdays": [],
    "times": {str(day): "" for day in WEEKDAYS},
    "age_group": "",
    "lesson_format": "",
    "price_rub": "",
    "capacity": "",
    "enrolled": "",
    "free_seats": "",
    "status": "active",
    "note": "",
}


def get_clock() -> Clock:
    return clock


def _first(form: dict[str, list[str]], key: str) -> str:
    values = form.get(key) or [""]
    return values[0]


def _values_from_form(form: dict[str, list[str]]) -> dict[str, Any]:
    return {
        "direction_id": _first(form, "direction_id"),
        "weekdays": [value for value in form.get("weekday", []) if value.strip()],
        "times": {str(day): _first(form, f"start_time_{day}") for day in WEEKDAYS},
        "age_group": _first(form, "age_group"),
        "lesson_format": _first(form, "lesson_format"),
        "price_rub": _first(form, "price_rub"),
        "capacity": _first(form, "capacity"),
        "enrolled": _first(form, "enrolled"),
        "free_seats": _first(form, "free_seats"),
        "status": _first(form, "status") or "active",
        "note": _first(form, "note"),
    }


def _values_from_group(group: sqlite3.Row) -> dict[str, Any]:
    times = {str(day): "" for day in WEEKDAYS}
    if "schedule_raw" in group.keys() and group["schedule_raw"]:
        times.update(schedule_times(str(group["schedule_raw"])))
    else:
        for day in str(group["weekdays"]).split(","):
            if day.strip():
                times[day.strip()] = str(group["start_time"])
    return {
        "direction_id": str(group["direction_id"]),
        "weekdays": [day for day in str(group["weekdays"]).split(",") if day],
        "times": times,
        "age_group": group["group_age_group"] or "",
        "lesson_format": group["group_lesson_format"] or "",
        "price_rub": "" if group["group_price_rub"] is None else str(group["group_price_rub"]),
        "capacity": "" if group["capacity"] is None else str(group["capacity"]),
        "enrolled": "" if group["enrolled"] is None else str(group["enrolled"]),
        "free_seats": "" if group["free_seats"] is None else str(group["free_seats"]),
        "status": group["status"],
        "note": group["note"] or "",
    }


def _group_form(
    request: Request,
    conn: sqlite3.Connection,
    active: sqlite3.Row,
    *,
    values: dict[str, Any],
    group: sqlite3.Row | None = None,
    error: str = "",
    warning: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    context = {
        "active": active,
        "directions": list_directions(conn, int(active["id"])),
        "values": values,
        "group": group,
        "schedule": (
            format_schedule(str(group["schedule_raw"]))
            if group is not None and group["schedule_raw"]
            else (f"{weekday_label(group['weekdays'])} {group['start_time']}" if group else "")
        ),
        "error": error,
        "warning": warning,
        "weekdays": WEEKDAYS,
        "statuses": STATUS_LABELS,
        "inherited": (
            {
                "age_group": group["direction_age_group"] or "",
                "lesson_format": group["direction_lesson_format"] or "",
                "price_rub": "" if group["direction_price_rub"] is None else str(group["direction_price_rub"]),
            }
            if group is not None
            else {"age_group": "", "lesson_format": "", "price_rub": ""}
        ),
    }
    return templates.TemplateResponse(request, "group_form.html", context, status_code=status_code)


def _group_fields(values: dict[str, Any]) -> dict[str, Any]:
    """Приводит поля формы к значениям сервиса; пустое остаётся «не сообщено»."""
    if not values["direction_id"]:
        raise ValueError("Выберите направление")
    if not values["weekdays"]:
        raise ValueError("Выберите хотя бы один день недели")
    return {
        "direction_id": int(values["direction_id"]),
        "schedule": schedule_pairs(",".join(values["weekdays"]), values["times"]),
        "age_group": values["age_group"],
        "lesson_format": values["lesson_format"],
        "price_rub": optional_int(values["price_rub"], "Цена"),
        "capacity": optional_int(values["capacity"], "Вместимость", 1),
        "enrolled": optional_int(values["enrolled"], "Занято", 0),
        "free_seats": optional_int(values["free_seats"], "Свободно", 0),
        "status": values["status"],
        "note": values["note"],
    }


@router.get("/groups", response_class=HTMLResponse)
def groups_page(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    current_clock: Clock = Depends(get_clock),
) -> HTMLResponse:
    active = get_active_business(conn)
    context: dict[str, Any] = {
        "active": active,
        "message": request.query_params.get("message", ""),
        "overview": None,
        "directions": [],
    }
    if active is not None:
        business_id = int(active["id"])
        context["overview"] = load_overview(conn, business_id)
        context["directions"] = list_directions(conn, business_id)
        context["occupancy_reminder"] = claim_occupancy_reminder(conn, current_clock)
    return templates.TemplateResponse(
        request, "groups.html", context, headers={"Cache-Control": "no-store"}
    )


@router.get("/directions/new", response_class=HTMLResponse)
def new_direction_form(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    return _direction_form(request, active, {})


def _direction_form(
    request: Request, active: sqlite3.Row, values: dict[str, Any],
    direction_id: int | None = None, error: str = "",
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "direction_new.html",
        {"active": active, "error": error, "values": values, "direction_id": direction_id},
        status_code=400 if error else 200,
    )


@router.get("/directions/{direction_id}", response_class=HTMLResponse)
def edit_direction_form(
    direction_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    try:
        direction = get_direction(conn, int(active["id"]), direction_id)
    except PermissionError:
        return RedirectResponse("/groups?message=direction_not_found", status_code=303)
    values = {field: direction[field] for field in DIRECTION_FIELDS}
    return _direction_form(request, active, values, direction_id)


@router.post("/directions")
async def create_direction_route(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
):
    return await _save_direction(request, conn, settings)


@router.post("/directions/{direction_id}")
async def update_direction_route(
    direction_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
):
    return await _save_direction(request, conn, settings, direction_id)


async def _save_direction(
    request: Request, conn: sqlite3.Connection, settings: Settings,
    direction_id: int | None = None,
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    form = await parse_form_multi(request)
    values = {field: _first(form, field) for field in DIRECTION_FIELDS}
    creating = direction_id is None
    try:
        fields = {**values, "price_rub": optional_int(values["price_rub"], "Цена")}
        if creating:
            direction_id = create_direction(conn, business_id, **fields)
        else:
            update_direction(conn, business_id, direction_id, **fields)
    except PermissionError:
        return RedirectResponse("/groups?message=direction_not_found", status_code=303)
    except ValueError as exc:
        return _direction_form(request, active, values, direction_id, str(exc))
    journal = journal_for(conn, settings)
    action = "create" if creating else "update"
    event = "direction_created" if creating else "direction_updated"
    journal.audit(f"direction.{action}", entity="direction", entity_id=str(direction_id),
                  business_id=business_id)
    journal.tech("info", "MOD-GROUPS", event.replace("_", "."),
                 "Создано направление" if creating else "Изменено направление",
                 {"business_id": business_id, "direction_id": direction_id})
    return RedirectResponse(f"/groups?message={event}", status_code=303)


@router.get("/groups/new", response_class=HTMLResponse)
def new_group_form(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    return _group_form(request, conn, active, values=dict(FORM_DEFAULTS))


@router.post("/groups")
async def create_group_route(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    form = await parse_form_multi(request)
    values = _values_from_form(form)
    try:
        fields = _group_fields(values)
        group_id = create_group(conn, business_id, now_iso=current_clock.now_iso(), **fields)
    except ValueError as exc:
        return _group_form(request, conn, active, values=values, error=str(exc), status_code=400)
    journal = journal_for(conn, settings)
    journal.audit("group.create", entity="group", entity_id=str(group_id), business_id=business_id)
    journal.tech("info", "MOD-GROUPS", "group.created", "Создана группа",
                 {"business_id": business_id, "group_id": group_id})
    if any(fields[field] is not None for field in ("capacity", "enrolled", "free_seats")):
        journal.tech("info", "MOD-GROUPS", "occupancy.captured", "Зафиксирована занятость",
                     {"business_id": business_id, "group_id": group_id})
    _journal_load(conn, journal, business_id)
    return RedirectResponse("/groups?message=group_created", status_code=303)


@router.get("/groups/{group_id}", response_class=HTMLResponse)
def edit_group_form(
    group_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    try:
        group = get_group(conn, int(active["id"]), group_id)
    except PermissionError:
        return RedirectResponse("/groups?message=group_not_found", status_code=303)
    load = evaluate_group(group["capacity"], group["enrolled"], group["free_seats"], group["data_state"])
    return _group_form(
        request,
        conn,
        active,
        values=_values_from_group(group),
        group=group,
        warning=load.mismatch_text,
    )


@router.post("/groups/{group_id}")
async def update_group_route(
    group_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    form = await parse_form_multi(request)
    values = _values_from_form(form)
    try:
        group = get_group(conn, business_id, group_id)
    except PermissionError:
        return RedirectResponse("/groups?message=group_not_found", status_code=303)
    journal = journal_for(conn, settings)
    try:
        fields = _group_fields(values)
        changed = update_group(
            conn, business_id, group_id, now_iso=current_clock.now_iso(), journal=journal, **fields
        )
    except PermissionError:
        return RedirectResponse("/groups?message=group_not_found", status_code=303)
    except ValueError as exc:
        load = evaluate_group(
            group["capacity"], group["enrolled"], group["free_seats"], group["data_state"]
        )
        return _group_form(
            request,
            conn,
            active,
            values=values,
            group=group,
            error=str(exc),
            warning=load.mismatch_text,
            status_code=400,
        )
    if not changed:
        return RedirectResponse("/groups?message=group_unchanged", status_code=303)
    journal.audit("group.update", entity="group", entity_id=str(group_id), business_id=business_id)
    journal.tech("info", "MOD-GROUPS", "group.updated", "Изменена группа",
                 {"business_id": business_id, "group_id": group_id})
    _journal_load(conn, journal, business_id)
    return RedirectResponse("/groups?message=group_updated", status_code=303)


def _journal_load(conn: sqlite3.Connection, journal, business_id: int) -> None:
    overview = load_overview(conn, business_id)
    journal.tech("info", "MOD-LOAD", "load.recalculated", "Пересчитана загрузка групп",
                 {"business_id": business_id, "priority_groups": len(overview["priority"])})
