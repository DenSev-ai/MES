"""Маршруты подэтапа 4.2: отметки согласий, уведомление РКН и фотографии (FR-08).

Реестр согласий не ведётся: фиксируются отметка о наличии внешнего документа,
её дата и учётная запись ОС (MES-D126, MES-D168, MES-D197). Фотография
принимается только с подтверждением согласия законного представителя (MES-D122).
"""

from __future__ import annotations

import getpass
import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import Settings
from ..domain.consent import PURPOSES
from ..domain.legal import DISCLAIMER, LEGAL_BASIS, RKN_LEGAL
from ..infra.clock import Clock, clock
from ..services.business import get_active_business
from ..services.consent import (
    ConsentError,
    ads_check,
    confirm_operator,
    marks_overview,
    require_rkn,
    rkn_state,
    set_mark,
    set_rkn_confirmation,
    state_for,
)
from ..services.groups import list_groups
from ..services.photos import (
    MAX_PHOTO_BYTES,
    PhotoError,
    delete_photo,
    list_photos,
    save_photo,
)
from .common import get_conn, get_settings, journal_for, parse_form, templates_for

router = APIRouter()
templates = templates_for()


def get_clock() -> Clock:
    return clock


def _os_user() -> str:
    try:
        return getpass.getuser()[:64]
    except Exception:  # noqa: BLE001 - имя учётной записи не критично
        return ""


def _consents_context(
    request: Request,
    conn: sqlite3.Connection,
    active: sqlite3.Row,
    *,
    error: str = "",
    message: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    business_id = int(active["id"])
    context: dict[str, Any] = {
        "active": active,
        "purposes": PURPOSES,
        "marks": marks_overview(conn, business_id),
        "rkn": rkn_state(conn, business_id),
        "rkn_legal": RKN_LEGAL,
        "disclaimer": DISCLAIMER,
        "ads": ads_check(conn, business_id),
        "error": error,
        "message": message or request.query_params.get("message", ""),
    }
    return templates.TemplateResponse(
        request, "consents.html", context, status_code=status_code
    )


@router.get("/consents", response_class=HTMLResponse)
def consents_page(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    active = get_active_business(conn)
    if active is None:
        return templates.TemplateResponse(
            request,
            "consents.html",
            {"active": None, "purposes": PURPOSES, "marks": [], "rkn": None, "ads": None,
             "rkn_legal": RKN_LEGAL, "disclaimer": DISCLAIMER,
             "error": "", "message": request.query_params.get("message", "")},
            headers={"Cache-Control": "no-store"},
        )
    return _consents_context(request, conn, active)


@router.post("/consents/{purpose}/mark")
async def mark_consent_route(
    purpose: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    data = await parse_form(request)
    try:
        set_mark(
            conn,
            business_id,
            purpose,
            present=True,
            marked_by=_os_user(),
            note=data.get("note"),
            now_iso=current_clock.now_iso(),
        )
    except ConsentError as exc:
        return _consents_context(request, conn, active, error=str(exc), status_code=400)
    _journal_mark(conn, settings, business_id, purpose, "consent.marked",
                  "Зафиксирована отметка о наличии документа", "consent.mark")
    return RedirectResponse("/consents?message=mark_saved", status_code=303)


@router.post("/consents/{purpose}/revoke")
async def revoke_consent_route(
    purpose: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    """Отметка об отзыве: отзыв оформляется вне MES (MES-D172)."""
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    data = await parse_form(request)
    try:
        set_mark(
            conn,
            business_id,
            purpose,
            present=False,
            marked_by=_os_user(),
            note=data.get("note"),
            now_iso=current_clock.now_iso(),
        )
    except ConsentError as exc:
        return _consents_context(request, conn, active, error=str(exc), status_code=400)
    _journal_mark(conn, settings, business_id, purpose, "consent.revoked",
                  "Зафиксирована отметка об отзыве", "consent.revoke")
    return RedirectResponse("/consents?message=mark_revoked", status_code=303)


@router.post("/consents/{purpose}/confirm")
def confirm_consent_route(
    purpose: str,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    """Подтверждение оператора после отзыва: действует до следующего отзыва."""
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    try:
        confirm_operator(
            conn, business_id, purpose, marked_by=_os_user(),
            now_iso=current_clock.now_iso(),
        )
    except ConsentError as exc:
        return _consents_context(request, conn, active, error=str(exc), status_code=400)
    _journal_mark(conn, settings, business_id, purpose, "consent.confirmed",
                  "Отдельное подтверждение оператора после отзыва", "consent.confirm")
    return RedirectResponse("/consents?message=mark_confirmed", status_code=303)


@router.post("/consents/rkn")
async def rkn_route(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    """Подтверждение подачи уведомления РКН владельцем (MES-D087)."""
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    data = await parse_form(request)
    confirmed = data.get("confirmed") == "1"
    try:
        set_rkn_confirmation(
            conn,
            business_id,
            confirmed=confirmed,
            reference=data.get("reference"),
            now_iso=current_clock.now_iso(),
        )
    except ConsentError as exc:
        return _consents_context(request, conn, active, error=str(exc), status_code=400)
    journal = journal_for(conn, settings)
    journal.audit("rkn.confirm" if confirmed else "rkn.clear", entity="business",
                  entity_id=str(business_id), business_id=business_id)
    journal.tech(
        "info", "MOD-CONSENT",
        "rkn.confirmed" if confirmed else "rkn.cleared",
        "Отметка об уведомлении РКН изменена", {"business_id": business_id},
    )
    return RedirectResponse("/consents?message=rkn_saved", status_code=303)


def _journal_mark(
    conn: sqlite3.Connection,
    settings: Settings,
    business_id: int,
    purpose: str,
    code: str,
    message: str,
    audit: str,
) -> None:
    journal = journal_for(conn, settings)
    journal.audit(audit, entity="consent_mark", entity_id=purpose, business_id=business_id)
    journal.tech("info", "MOD-CONSENT", code, message,
                 {"business_id": business_id, "purpose": purpose})


def _photos_context(
    request: Request,
    conn: sqlite3.Connection,
    active: sqlite3.Row,
    *,
    error: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    business_id = int(active["id"])
    context: dict[str, Any] = {
        "active": active,
        "photos": list_photos(conn, business_id),
        "groups": list_groups(conn, business_id),
        "rkn": rkn_state(conn, business_id),
        "photo_mark": state_for(conn, business_id, "photo"),
        "photo_legal": LEGAL_BASIS["photo"],
        "rkn_legal": RKN_LEGAL,
        "disclaimer": DISCLAIMER,
        "max_mb": MAX_PHOTO_BYTES // (1024 * 1024),
        "error": error,
        "message": request.query_params.get("message", ""),
    }
    return templates.TemplateResponse(
        request, "photos.html", context, status_code=status_code
    )


@router.get("/photos", response_class=HTMLResponse)
def photos_page(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    active = get_active_business(conn)
    if active is None:
        return templates.TemplateResponse(
            request,
            "photos.html",
            {"active": None, "photos": [], "groups": [], "rkn": None, "photo_mark": None,
             "photo_legal": LEGAL_BASIS["photo"], "rkn_legal": RKN_LEGAL,
             "disclaimer": DISCLAIMER,
             "max_mb": MAX_PHOTO_BYTES // (1024 * 1024), "error": "",
             "message": request.query_params.get("message", "")},
            headers={"Cache-Control": "no-store"},
        )
    return _photos_context(request, conn, active)


@router.post("/photos")
async def upload_photo_route(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    """Приём фотографии: без подтверждения согласия и уведомления РКН запрещён."""
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    form = await request.form()
    upload = form.get("file")
    data = await upload.read() if hasattr(upload, "read") else b""
    group_raw = str(form.get("group_id") or "").strip()
    confirmed = str(form.get("consent_confirmed") or "") == "1"
    try:
        require_rkn(conn, business_id)
        photo_id = save_photo(
            conn,
            settings,
            business_id,
            data=data,
            child_ref=str(form.get("child_ref") or ""),
            basis=str(form.get("basis") or ""),
            consent_confirmed=confirmed,
            confirmed_by=_os_user(),
            group_id=int(group_raw) if group_raw.isdigit() else None,
            now_iso=current_clock.now_iso(),
        )
    except ConsentError as exc:
        return _photos_context(request, conn, active, error=str(exc), status_code=400)
    except PhotoError as exc:
        return _photos_context(request, conn, active, error=str(exc), status_code=400)
    journal = journal_for(conn, settings)
    journal.audit("photo.upload", entity="photo", entity_id=str(photo_id),
                  business_id=business_id)
    journal.tech("info", "MOD-MATERIALS", "photo.uploaded", "Загружена фотография",
                 {"business_id": business_id, "photo_id": photo_id})
    return RedirectResponse("/photos?message=photo_uploaded", status_code=303)


@router.post("/photos/{photo_id}/delete")
def delete_photo_route(
    photo_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    try:
        delete_photo(conn, settings, business_id, photo_id)
    except PhotoError as exc:
        return _photos_context(request, conn, active, error=str(exc), status_code=400)
    journal = journal_for(conn, settings)
    journal.audit("photo.delete", entity="photo", entity_id=str(photo_id),
                  business_id=business_id)
    journal.tech("info", "MOD-MATERIALS", "photo.deleted", "Удалена фотография",
                 {"business_id": business_id, "photo_id": photo_id})
    return RedirectResponse("/photos?message=photo_deleted", status_code=303)


