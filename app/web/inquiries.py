"""Маршруты этапа 3: обращения, переходы, история, контакты и напоминания.

Проверки принадлежности и допустимости действий выполняются на сервере:
маршруты вызывают сервисы, которые ограничивают выборку текущим бизнесом.
Персональные данные не попадают в адреса страниц, журналы и уведомления.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from ..config import Settings
from ..config import settings as app_settings
from ..domain.groups import weekday_label
from ..domain.inquiries import CHANNELS
from ..infra.clock import Clock, clock
from ..services.business import get_active_business
from ..services.contacts import (
    MESSAGE_KINDS,
    approve_contact,
    cancel_approval,
    claim_reminders,
    get_reminder_days,
    list_contacts,
    prepare_contact,
    record_execution,
    reminder_state,
    set_reminder_days,
)
from ..services.groups import list_groups
from ..services.inquiries import (
    apply_action,
    change_group,
    create_inquiry,
    describe,
    get_inquiry,
    history,
    list_inquiries,
    set_next_action,
    unfinished_buckets,
)
from .common import get_conn, get_settings, journal_for, parse_form

router = APIRouter()
templates = Jinja2Templates(directory=str(app_settings.templates_dir))

FORM_DEFAULTS: dict[str, str] = {
    "group_id": "",
    "source": "",
    "parent_name": "",
    "parent_contact": "",
    "child_name": "",
    "child_age": "",
    "next_action_type": "",
    "next_action_date": "",
}


def get_clock() -> Clock:
    return clock


def _group_choices(conn: sqlite3.Connection, business_id: int) -> list[dict[str, Any]]:
    """Открытые группы бизнеса с подписями для выбора."""
    result: list[dict[str, Any]] = []
    for row in list_groups(conn, business_id):
        if row["status"] == "closed":
            continue
        schedule = f"{weekday_label(str(row['weekdays']))} {row['start_time']}".strip()
        label = str(row["direction"])
        if row["age_group"]:
            label += f" · {row['age_group']}"
        result.append({"id": int(row["id"]), "label": f"{label} · {schedule}"})
    return result


def _card_context(
    conn: sqlite3.Connection,
    business_id: int,
    inquiry_id: int,
    current_clock: Clock,
    **extra: Any,
) -> dict[str, Any]:
    card_row = get_inquiry(conn, business_id, inquiry_id)
    days = get_reminder_days(conn)
    return {
        "active": get_active_business(conn),
        "card": describe(card_row, current_clock.today_iso()),
        "history": history(conn, business_id, inquiry_id),
        "contacts": list_contacts(conn, business_id, inquiry_id),
        "groups": _group_choices(conn, business_id),
        "reminder": reminder_state(conn, business_id, inquiry_id, current_clock.now_utc(), days),
        "reminder_days": days,
        "channels": CHANNELS,
        "message_kinds": MESSAGE_KINDS,
        **extra,
    }


def _render_card(
    request: Request,
    context: dict[str, Any],
    *,
    error: str = "",
    message: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    context = {**context, "error": error, "message": message}
    return templates.TemplateResponse(
        request, "inquiry.html", context, status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@router.get("/inquiries", response_class=HTMLResponse)
def inquiries_page(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    current_clock: Clock = Depends(get_clock),
) -> HTMLResponse:
    active = get_active_business(conn)
    days = get_reminder_days(conn)
    context: dict[str, Any] = {
        "active": active,
        "message": request.query_params.get("message", ""),
        "items": [],
        "buckets": None,
        "reminders": [],
        "reminder_days": days,
        "channels": CHANNELS,
    }
    if active is not None:
        business_id = int(active["id"])
        rows = list_inquiries(conn, business_id)
        items = [describe(row, current_clock.today_iso()) for row in rows]
        by_id = {int(item["id"]): item for item in items}
        claimed = claim_reminders(conn, business_id, current_clock.now_utc(), days)
        context["items"] = items
        context["buckets"] = unfinished_buckets(rows, current_clock.today_iso())
        context["reminders"] = [
            {**state, "item": by_id[int(state["inquiry_id"])]}
            for state in claimed
            if int(state["inquiry_id"]) in by_id
        ]
    return templates.TemplateResponse(
        request, "inquiries.html", context, headers={"Cache-Control": "no-store"}
    )


@router.post("/inquiries/settings")
async def save_settings(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
) -> RedirectResponse:
    form = await parse_form(request)
    try:
        value = set_reminder_days(conn, form.get("reminder_days", ""), current_clock.now_iso())
    except ValueError:
        return RedirectResponse("/inquiries?message=settings_error", status_code=303)
    journal_for(conn, settings).tech(
        "info", "MOD-CONTACT", "contact.settings", "Изменён интервал напоминаний",
        {"reminder_days": value},
    )
    return RedirectResponse("/inquiries?message=settings_saved", status_code=303)


@router.get("/inquiries/new", response_class=HTMLResponse)
def new_inquiry_form(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    return _render_form(request, conn, int(active["id"]), dict(FORM_DEFAULTS))


def _render_form(
    request: Request,
    conn: sqlite3.Connection,
    business_id: int,
    values: dict[str, str],
    *,
    error: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "inquiry_new.html",
        {
            "active": get_active_business(conn),
            "groups": _group_choices(conn, business_id),
            "values": values,
            "error": error,
        },
        status_code=status_code,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/inquiries")
async def create_inquiry_route(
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
    values = {field: form.get(field, "") for field in FORM_DEFAULTS}
    try:
        inquiry_id = create_inquiry(
            conn,
            business_id,
            group_id=int(values["group_id"]) if values["group_id"] else None,
            source=values["source"],
            parent_name=values["parent_name"],
            parent_contact=values["parent_contact"],
            child_name=values["child_name"],
            child_age=values["child_age"],
            next_action_type=values["next_action_type"],
            next_action_date=values["next_action_date"],
            now_iso=current_clock.now_iso(),
        )
    except ValueError as exc:
        return _render_form(request, conn, business_id, values, error=str(exc), status_code=400)
    journal = journal_for(conn, settings)
    journal.audit("inquiry.create", entity="inquiry", entity_id=str(inquiry_id), business_id=business_id)
    journal.tech("info", "MOD-INQUIRY", "inquiry.created", "Создано обращение",
                 {"business_id": business_id, "inquiry_id": inquiry_id})
    return RedirectResponse(f"/inquiries/{inquiry_id}?message=inquiry_created", status_code=303)


@router.get("/inquiries/{inquiry_id}", response_class=HTMLResponse)
def inquiry_page(
    inquiry_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    try:
        context = _card_context(conn, business_id, inquiry_id, current_clock)
    except PermissionError:
        return RedirectResponse("/inquiries?message=inquiry_not_found", status_code=303)
    except ValueError:
        return RedirectResponse("/inquiries?message=business_required", status_code=303)
    return _render_card(request, context, message=request.query_params.get("message", ""))


async def _apply_card_action(
    request: Request,
    conn: sqlite3.Connection,
    settings: Settings,
    current_clock: Clock,
    business_id: int,
    inquiry_id: int,
    handler,
    action_name: str,
    event_code: str,
) -> HTMLResponse | RedirectResponse:
    """Выполняет действие карточки и перерисовывает её с понятной ошибкой при отказе."""
    try:
        handler()
    except PermissionError:
        return RedirectResponse("/inquiries?message=inquiry_not_found", status_code=303)
    except ValueError as exc:
        context = _card_context(conn, business_id, inquiry_id, current_clock)
        return _render_card(request, context, error=str(exc), status_code=400)
    journal = journal_for(conn, settings)
    journal.audit(f"inquiry.{action_name}", entity="inquiry", entity_id=str(inquiry_id),
                  business_id=business_id)
    journal.tech("info", "MOD-INQUIRY", event_code, "Действие по обращению",
                 {"business_id": business_id, "inquiry_id": inquiry_id})
    return RedirectResponse(f"/inquiries/{inquiry_id}?message={event_code}", status_code=303)


def _checkbox(value: str | None) -> bool:
    return (value or "").strip().lower() in {"yes", "on", "true", "1"}



@router.post("/inquiries/{inquiry_id}/action")
async def inquiry_action(
    inquiry_id: int,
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
    return await _apply_card_action(
        request, conn, settings, current_clock, business_id, inquiry_id,
        handler=lambda: apply_action(
            conn, business_id, inquiry_id, form.get("action", ""),
            payment_confirmed=_checkbox(form.get("payment_confirmed")),
            now_iso=current_clock.now_iso(),
        ),
        action_name="action", event_code="action_done",
    )


@router.post("/inquiries/{inquiry_id}/group")
async def inquiry_group(
    inquiry_id: int,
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
    raw = (form.get("group_id") or "").strip()
    try:
        if not raw:
            raise ValueError("Выберите группу")
        changed = change_group(conn, business_id, inquiry_id, int(raw), now_iso=current_clock.now_iso())
    except PermissionError:
        return RedirectResponse("/inquiries?message=inquiry_not_found", status_code=303)
    except ValueError as exc:
        context = _card_context(conn, business_id, inquiry_id, current_clock)
        return _render_card(request, context, error=str(exc), status_code=400)
    journal = journal_for(conn, settings)
    journal.audit("inquiry.group", entity="inquiry", entity_id=str(inquiry_id), business_id=business_id)
    journal.tech("info", "MOD-INQUIRY", "group_changed" if changed else "group_unchanged",
                 "Смена группы обращения" if changed else "Группа не изменилась",
                 {"business_id": business_id, "inquiry_id": inquiry_id})
    code = "group_changed" if changed else "group_unchanged"
    return RedirectResponse(f"/inquiries/{inquiry_id}?message={code}", status_code=303)


@router.post("/inquiries/{inquiry_id}/next-action")
async def inquiry_next_action(
    inquiry_id: int,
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
    return await _apply_card_action(
        request, conn, settings, current_clock, business_id, inquiry_id,
        handler=lambda: set_next_action(
            conn, business_id, inquiry_id,
            action_type=form.get("next_action_type", ""),
            action_date=form.get("next_action_date", ""),
            now_iso=current_clock.now_iso(),
        ),
        action_name="next_action", event_code="next_action_saved",
    )


@router.post("/inquiries/{inquiry_id}/contacts")
async def contact_prepare_route(
    inquiry_id: int,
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
    ads = _checkbox(form.get("ads_consent"))
    is_ads = (form.get("message_kind") or "service") == "ads"
    journal = journal_for(conn, settings)

    def handler() -> int:
        return prepare_contact(
            conn, business_id, inquiry_id,
            channel=form.get("channel"),
            text=form.get("text"),
            message_kind=form.get("message_kind") or "service",
            ads_consent=ads,
            now_iso=current_clock.now_iso(),
        )

    result = await _apply_card_action(
        request, conn, settings, current_clock, business_id, inquiry_id,
        handler=handler, action_name="contact.prepare", event_code="contact_prepared",
    )
    if isinstance(result, RedirectResponse) and is_ads and ads and "contact_prepared" in str(
        result.headers.get("location", "")
    ):
        journal.audit("contact.ads_consent_confirmed", entity="inquiry",
                      entity_id=str(inquiry_id), business_id=business_id)
    return result



@router.post("/inquiries/{inquiry_id}/contacts/{attempt_id}/approve")
async def contact_approve_route(
    inquiry_id: int,
    attempt_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    return await _apply_card_action(
        request, conn, settings, current_clock, business_id, inquiry_id,
        handler=lambda: approve_contact(conn, business_id, inquiry_id, attempt_id,
                                        now_iso=current_clock.now_iso()),
        action_name="contact.approve", event_code="contact_approved",
    )


@router.post("/inquiries/{inquiry_id}/contacts/{attempt_id}/cancel")
async def contact_cancel_route(
    inquiry_id: int,
    attempt_id: int,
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
    return await _apply_card_action(
        request, conn, settings, current_clock, business_id, inquiry_id,
        handler=lambda: cancel_approval(
            conn, business_id, inquiry_id, attempt_id,
            reason=form.get("reason", ""), now_iso=current_clock.now_iso(),
        ),
        action_name="contact.cancel", event_code="contact_cancelled",
    )


@router.post("/inquiries/{inquiry_id}/contacts/{attempt_id}/execute")
async def contact_execute_route(
    inquiry_id: int,
    attempt_id: int,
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
    return await _apply_card_action(
        request, conn, settings, current_clock, business_id, inquiry_id,
        handler=lambda: record_execution(
            conn, business_id, inquiry_id, attempt_id,
            result=form.get("result", ""), now_iso=current_clock.now_iso(),
        ),
        action_name="contact.execute", event_code="contact_recorded",
    )

