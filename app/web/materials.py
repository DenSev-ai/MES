"""Маршруты этапа 4: материалы, пакеты согласования и ручные публикации (FR-05).

Черновик создаётся без подтверждения. Передача во внешний канал требует
действующего пакета по этому каналу, платное размещение — отдельного
предварительного согласования (MES-D080, MES-D134).
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import Settings
from ..domain.materials import (
    KIND_LABELS,
    PACKAGE_STATUS_LABELS,
    RESTRICTIONS,
    STATUS_LABELS,
    material_label,
    restriction_hits,
    today_from,
)
from ..infra.clock import Clock, clock
from ..services.business import get_active_business
from ..services.consent import ads_check
from ..services.groups import list_groups
from ..services.materials import (
    MaterialError,
    activate_package,
    approve_material,
    approve_paid_placement,
    archive_material,
    available_materials,
    check_transfer,
    create_material,
    create_package,
    get_material,
    get_package,
    list_materials,
    list_packages,
    list_publications,
    package_materials,
    record_publication,
    revoke_package,
    update_material,
)
from .common import (
    get_conn,
    get_settings,
    journal_for,
    parse_form,
    parse_form_multi,
    templates_for,
)

router = APIRouter()
templates = templates_for()


def get_clock() -> Clock:
    return clock


def _material_values(material: sqlite3.Row | None = None) -> dict[str, Any]:
    if material is None:
        return {"title": "", "channel": "", "content": "", "ai_generated": False, "ai_model": ""}
    return {
        "title": material["title"] or "",
        "channel": material["channel"] or "",
        "content": material["content"] or "",
        "ai_generated": bool(material["ai_generated"]),
        "ai_model": material["ai_model"] or "",
    }


def _publication_values(form: dict[str, str] | None = None) -> dict[str, str]:
    values = {"channel": "", "published_on": "", "published_time": "", "note": ""}
    if form:
        values.update({key: form.get(key, "") for key in values})
    return values


def _material_form(
    request: Request,
    active: sqlite3.Row,
    *,
    values: dict[str, Any],
    material: sqlite3.Row | None = None,
    error: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "material_form.html",
        {"active": active, "values": values, "material": material, "error": error},
        status_code=status_code,
    )


@router.get("/materials", response_class=HTMLResponse)
def materials_page(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
) -> HTMLResponse:
    active = get_active_business(conn)
    context: dict[str, Any] = {
        "active": active,
        "message": request.query_params.get("message", ""),
        "materials": [],
        "publications": [],
    }
    if active is not None:
        business_id = int(active["id"])
        context["materials"] = [
            {
                **dict(row),
                "label": material_label(row["title"], row["content"], int(row["id"])),
                "status_label": STATUS_LABELS.get(str(row["status"]), str(row["status"])),
                "kind_label": KIND_LABELS.get(str(row["kind"]), str(row["kind"])),
            }
            for row in list_materials(conn, business_id)
        ]
        context["publications"] = list_publications(conn, business_id)[:10]
    return templates.TemplateResponse(
        request, "materials.html", context, headers={"Cache-Control": "no-store"}
    )


@router.get("/materials/new", response_class=HTMLResponse)
def new_material_form(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    return _material_form(request, active, values=_material_values())


@router.post("/materials")
async def create_material_route(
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
    values = {key: data.get(key, "") for key in ("title", "channel", "content")}
    values["ai_generated"] = data.get("ai_generated") == "1"
    values["ai_model"] = data.get("ai_model", "")
    try:
        material_id = create_material(
            conn,
            business_id,
            title=values["title"],
            content=values["content"],
            channel=values["channel"],
            now_iso=current_clock.now_iso(),
            ai_generated=values["ai_generated"],
            ai_model=values["ai_model"],
        )
    except MaterialError as exc:
        return _material_form(request, active, values=values, error=str(exc), status_code=400)
    journal = journal_for(conn, settings)
    journal.audit(
        "material.create", entity="material", entity_id=str(material_id), business_id=business_id
    )
    journal.tech(
        "info", "MOD-MATERIALS", "material.created", "Создан черновик материала",
        {"business_id": business_id, "material_id": material_id},
    )
    return RedirectResponse(f"/materials/{material_id}?message=material_created", status_code=303)


def _material_detail(
    request: Request,
    conn: sqlite3.Connection,
    active: sqlite3.Row,
    material_id: int,
    *,
    current_clock: Clock,
    error: str = "",
    values: dict[str, str] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    business_id = int(active["id"])
    material = get_material(conn, business_id, material_id)
    today = today_from(current_clock.now_iso())
    channel = material["channel"] or ""
    transfer = (
        check_transfer(conn, business_id, material_id, channel=channel, today=today)
        if channel
        else None
    )
    packages = [
        item
        for item in list_packages(conn, business_id, today)
        if any(int(row["id"]) == material_id for row in package_materials(conn, int(item["id"])))
    ]
    context = {
        "active": active,
        "material": material,
        "label": material_label(material["title"], material["content"], material_id),
        "kind_label": KIND_LABELS.get(str(material["kind"]), str(material["kind"])),
        "status_label": STATUS_LABELS.get(str(material["status"]), str(material["status"])),
        "restrictions": RESTRICTIONS,
        "hits": restriction_hits(material["content"]),
        "transfer": transfer,
        "publications": list_publications(conn, business_id, material_id),
        "packages": packages,
        "package_statuses": PACKAGE_STATUS_LABELS,
        "values": _publication_values(values),
        "today": today,
        "ads": ads_check(conn, business_id),
        "error": error,
        "message": request.query_params.get("message", ""),
    }
    return templates.TemplateResponse(
        request, "material_detail.html", context, status_code=status_code
    )


@router.get("/materials/{material_id}", response_class=HTMLResponse)
def material_page(
    material_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    try:
        return _material_detail(request, conn, active, material_id, current_clock=current_clock)
    except PermissionError:
        return RedirectResponse("/materials?message=material_not_found", status_code=303)


@router.get("/materials/{material_id}/edit", response_class=HTMLResponse)
def edit_material_form(
    material_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    try:
        material = get_material(conn, int(active["id"]), material_id)
    except PermissionError:
        return RedirectResponse("/materials?message=material_not_found", status_code=303)
    return _material_form(request, active, values=_material_values(material), material=material)


@router.post("/materials/{material_id}")
async def update_material_route(
    material_id: int,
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
    values = {key: data.get(key, "") for key in ("title", "channel", "content")}
    values["ai_generated"] = data.get("ai_generated") == "1"
    values["ai_model"] = data.get("ai_model", "")
    try:
        material = get_material(conn, business_id, material_id)
    except PermissionError:
        return RedirectResponse("/materials?message=material_not_found", status_code=303)
    try:
        changed, reset = update_material(
            conn,
            business_id,
            material_id,
            title=values["title"],
            content=values["content"],
            channel=values["channel"],
            now_iso=current_clock.now_iso(),
            ai_generated=values["ai_generated"],
            ai_model=values["ai_model"],
        )
    except MaterialError as exc:
        return _material_form(
            request, active, values=values, material=material, error=str(exc), status_code=400
        )
    if not changed:
        return RedirectResponse(
            f"/materials/{material_id}?message=material_unchanged", status_code=303
        )
    journal = journal_for(conn, settings)
    journal.audit(
        "material.update", entity="material", entity_id=str(material_id), business_id=business_id
    )
    journal.tech(
        "info", "MOD-MATERIALS", "material.updated", "Изменён материал",
        {"business_id": business_id, "material_id": material_id, "reset_to_draft": reset},
    )
    message = "material_updated_draft" if reset else "material_updated"
    return RedirectResponse(f"/materials/{material_id}?message={message}", status_code=303)


def _change_status(
    request: Request,
    conn: sqlite3.Connection,
    settings: Settings,
    business_id: int,
    material_id: int,
    now_iso: str,
    action: str,
    *,
    current_clock: Clock,
):
    """Утверждение или архивирование материала с записью в журналы."""
    active = get_active_business(conn)
    try:
        if action == "approve":
            approve_material(conn, business_id, material_id, now_iso)
            audit, code, text, result = (
                "material.approve",
                "material.approved",
                "Материал утверждён",
                "material_approved",
            )
        else:
            archive_material(conn, business_id, material_id, now_iso)
            audit, code, text, result = (
                "material.archive",
                "material.archived",
                "Материал перенесён в архив",
                "material_archived",
            )
    except PermissionError:
        return RedirectResponse("/materials?message=material_not_found", status_code=303)
    except MaterialError as exc:
        return _material_detail(
            request, conn, active, material_id, current_clock=current_clock,
            error=str(exc), status_code=400,
        )
    journal = journal_for(conn, settings)
    journal.audit(audit, entity="material", entity_id=str(material_id), business_id=business_id)
    journal.tech(
        "info", "MOD-MATERIALS", code, text,
        {"business_id": business_id, "material_id": material_id},
    )
    return RedirectResponse(f"/materials/{material_id}?message={result}", status_code=303)


@router.post("/materials/{material_id}/approve")
def approve_material_route(
    material_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    return _change_status(
        request, conn, settings, int(active["id"]), material_id,
        current_clock.now_iso(), "approve", current_clock=current_clock,
    )


@router.post("/materials/{material_id}/archive")
def archive_material_route(
    material_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    return _change_status(
        request, conn, settings, int(active["id"]), material_id,
        current_clock.now_iso(), "archive", current_clock=current_clock,
    )


@router.post("/materials/{material_id}/publications")
async def record_publication_route(
    material_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    """Фиксирует факт ручной публикации: без записи он не подтверждён (MES-D134)."""
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    data = await parse_form(request)
    values = {key: data.get(key, "") for key in ("channel", "published_on", "published_time", "note")}
    try:
        record_publication(
            conn,
            business_id,
            material_id,
            channel=values["channel"],
            published_on=values["published_on"],
            published_time=values["published_time"],
            note=values["note"],
            today=today_from(current_clock.now_iso()),
            now_iso=current_clock.now_iso(),
        )
    except PermissionError:
        return RedirectResponse("/materials?message=material_not_found", status_code=303)
    except MaterialError as exc:
        return _material_detail(
            request, conn, active, material_id, current_clock=current_clock,
            error=str(exc), values=values, status_code=400,
        )
    journal = journal_for(conn, settings)
    journal.audit(
        "publication.record", entity="material", entity_id=str(material_id), business_id=business_id
    )
    journal.tech(
        "info", "MOD-APPROVAL", "publication.recorded", "Зафиксирована ручная публикация",
        {"business_id": business_id, "material_id": material_id},
    )
    return RedirectResponse(f"/materials/{material_id}?message=publication_recorded",
                            status_code=303)


def _package_values(form: dict[str, list[str]] | None = None) -> dict[str, Any]:
    values: dict[str, Any] = {
        "channel": "",
        "audience": "",
        "target_group_id": "",
        "period_start": "",
        "period_end": "",
        "paid_placement": "",
        "material_ids": [],
    }
    if form:
        for key in ("channel", "audience", "target_group_id", "period_start", "period_end"):
            values[key] = (form.get(key) or [""])[0]
        values["paid_placement"] = "1" if form.get("paid_placement") else ""
        values["material_ids"] = [
            value for value in form.get("material_id", []) if value.strip()
        ]
    return values


def _package_form(
    request: Request,
    conn: sqlite3.Connection,
    active: sqlite3.Row,
    *,
    current_clock: Clock,
    values: dict[str, Any],
    error: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    business_id = int(active["id"])
    return templates.TemplateResponse(
        request,
        "package_form.html",
        {
            "active": active,
            "values": values,
            "error": error,
            "groups": list_groups(conn, business_id),
            "materials": available_materials(conn, business_id),
            "today": today_from(current_clock.now_iso()),
        },
        status_code=status_code,
    )


@router.get("/packages", response_class=HTMLResponse)
def packages_page(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    current_clock: Clock = Depends(get_clock),
) -> HTMLResponse:
    active = get_active_business(conn)
    context: dict[str, Any] = {
        "active": active,
        "message": request.query_params.get("message", ""),
        "packages": [],
        "status_labels": PACKAGE_STATUS_LABELS,
    }
    if active is not None:
        context["packages"] = list_packages(
            conn, int(active["id"]), today_from(current_clock.now_iso())
        )
        context["ads"] = ads_check(conn, int(active["id"]))
    return templates.TemplateResponse(
        request, "packages.html", context, headers={"Cache-Control": "no-store"}
    )


@router.get("/packages/new", response_class=HTMLResponse)
def new_package_form(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    values = _package_values()
    values["period_start"] = today_from(current_clock.now_iso())
    return _package_form(request, conn, active, current_clock=current_clock, values=values)


@router.post("/packages")
async def create_package_route(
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
    values = _package_values(form)
    group_raw = str(values["target_group_id"]).strip()
    try:
        material_ids = tuple(int(value) for value in values["material_ids"])
        package_id = create_package(
            conn,
            business_id,
            channel=values["channel"],
            period_start=values["period_start"],
            period_end=values["period_end"],
            audience=values["audience"],
            target_group_id=int(group_raw) if group_raw else None,
            paid_placement=bool(values["paid_placement"]),
            material_ids=material_ids,
            now_iso=current_clock.now_iso(),
        )
    except ValueError as exc:
        return _package_form(
            request, conn, active, current_clock=current_clock, values=values,
            error=str(exc), status_code=400,
        )
    journal = journal_for(conn, settings)
    journal.audit(
        "package.create", entity="approval_package", entity_id=str(package_id),
        business_id=business_id,
    )
    journal.tech(
        "info", "MOD-APPROVAL", "package.created", "Создан черновик пакета",
        {"business_id": business_id, "package_id": package_id},
    )
    return RedirectResponse(f"/packages/{package_id}?message=package_created", status_code=303)


def _package_detail(
    request: Request,
    conn: sqlite3.Connection,
    active: sqlite3.Row,
    package_id: int,
    *,
    current_clock: Clock,
    error: str = "",
    status_code: int = 200,
) -> HTMLResponse:
    business_id = int(active["id"])
    package = get_package(conn, business_id, package_id)
    today = today_from(current_clock.now_iso())
    current = next(
        (item for item in list_packages(conn, business_id, today) if int(item["id"]) == package_id),
        None,
    )
    effective = str(current["effective"]) if current else str(package["status"])
    context = {
        "active": active,
        "package": package,
        "state": current,
        "status_label": PACKAGE_STATUS_LABELS.get(effective, effective),
        "materials": package_materials(conn, package_id),
        "publications": [
            row
            for row in list_publications(conn, business_id)
            if row["package_id"] is not None and int(row["package_id"]) == package_id
        ],
        "today": today,
        "error": error,
        "message": request.query_params.get("message", ""),
    }
    return templates.TemplateResponse(
        request, "package_detail.html", context, status_code=status_code
    )


@router.get("/packages/{package_id}", response_class=HTMLResponse)
def package_page(
    package_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    try:
        return _package_detail(request, conn, active, package_id, current_clock=current_clock)
    except PermissionError:
        return RedirectResponse("/packages?message=package_not_found", status_code=303)


def _package_action(
    request: Request,
    conn: sqlite3.Connection,
    settings: Settings,
    business_id: int,
    package_id: int,
    now_iso: str,
    action: str,
    *,
    current_clock: Clock,
):
    """Активация, отзыв пакета и отдельное согласование платного размещения."""
    active = get_active_business(conn)
    actions = {
        "activate": (
            activate_package, "package.activate", "package.activated",
            "Разрешение активировано", "package_activated",
        ),
        "revoke": (
            revoke_package, "package.revoke", "package.revoked",
            "Разрешение отозвано", "package_revoked",
        ),
        "paid": (
            approve_paid_placement, "package.paid", "package.paid_approved",
            "Платное размещение согласовано", "paid_approved",
        ),
    }
    handler, audit, code, text, result = actions[action]
    try:
        handler(conn, business_id, package_id, now_iso)
    except PermissionError:
        return RedirectResponse("/packages?message=package_not_found", status_code=303)
    except MaterialError as exc:
        return _package_detail(
            request, conn, active, package_id, current_clock=current_clock,
            error=str(exc), status_code=400,
        )
    journal = journal_for(conn, settings)
    journal.audit(
        audit, entity="approval_package", entity_id=str(package_id), business_id=business_id
    )
    journal.tech(
        "info", "MOD-APPROVAL", code, text,
        {"business_id": business_id, "package_id": package_id},
    )
    return RedirectResponse(f"/packages/{package_id}?message={result}", status_code=303)


@router.post("/packages/{package_id}/activate")
def activate_package_route(
    package_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    return _package_action(
        request, conn, settings, int(active["id"]), package_id,
        current_clock.now_iso(), "activate", current_clock=current_clock,
    )


@router.post("/packages/{package_id}/revoke")
def revoke_package_route(
    package_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    return _package_action(
        request, conn, settings, int(active["id"]), package_id,
        current_clock.now_iso(), "revoke", current_clock=current_clock,
    )


@router.post("/packages/{package_id}/paid-approval")
def paid_approval_route(
    package_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    return _package_action(
        request, conn, settings, int(active["id"]), package_id,
        current_clock.now_iso(), "paid", current_clock=current_clock,
    )





