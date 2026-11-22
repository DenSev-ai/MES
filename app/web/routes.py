"""Маршруты этапа 1: профиль установки, бизнесы, состояние, копии."""

from __future__ import annotations

import sqlite3
from typing import Iterator
from urllib.parse import parse_qs

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from ..config import Settings
from ..config import settings as app_settings
from ..infra.clock import clock
from ..infra.db import connect, scalar
from ..infra.logging import Journal
from ..infra.migrate import schema_version
from ..infra.storage import storage_status
from ..modules import module_report
from ..services.backup import BackupError, create_backup, latest_backup, verify_archive
from ..services.business import (
    BusinessError,
    create_business,
    create_owner,
    get_active_business,
    get_business,
    list_businesses,
    set_active_business,
)

router = APIRouter()
templates = Jinja2Templates(directory=str(app_settings.templates_dir))


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    settings: Settings = request.app.state.settings
    conn = connect(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


async def _form(request: Request) -> dict[str, str]:
    raw = (await request.body()).decode("utf-8")
    parsed = parse_qs(raw, keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items()}


def _journal(conn: sqlite3.Connection, settings: Settings) -> Journal:
    return Journal(conn, settings.logs_dir, clock)


@router.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
) -> HTMLResponse:
    active = get_active_business(conn)
    groups_count = 0
    if active is not None:
        groups_count = scalar(
            conn, "SELECT count(*) FROM study_group WHERE business_id = ?", (int(active["id"]),)
        ) or 0
    context = {
        "businesses": list_businesses(conn),
        "active": active,
        "groups_count": groups_count,
        "storage": storage_status(settings),
        "last_backup": latest_backup(conn),
        "modules": module_report(),
        "logs": _journal(conn, settings).recent(8),
        "message": request.query_params.get("message", ""),
        "schema_version": schema_version(conn),
        "backup_dir": str(settings.backup_dir),
    }
    return templates.TemplateResponse(request, "index.html", context)


@router.get("/businesses/new", response_class=HTMLResponse)
def new_business_form(request: Request, conn: sqlite3.Connection = Depends(get_conn)) -> HTMLResponse:
    return templates.TemplateResponse(
        request,
        "business_new.html",
        {"error": "", "owners_count": scalar(conn, "SELECT count(*) FROM owner")},
    )


@router.post("/businesses")
async def create_business_route(
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
):
    data = await _form(request)
    journal = _journal(conn, settings)
    try:
        owner_id_raw = (data.get("owner_id") or "").strip()
        if owner_id_raw:
            owner_id = int(owner_id_raw)
            if conn.execute("SELECT 1 FROM owner WHERE id = ?", (owner_id,)).fetchone() is None:
                raise BusinessError("Владелец не найден")
        else:
            owner_id = create_owner(conn, data.get("owner_name", ""), data.get("owner_contact"), clock.now_iso())
        business_id = create_business(
            conn,
            owner_id=owner_id,
            name=data.get("name", ""),
            city=data.get("city", ""),
            retention_days=int(data.get("retention_days") or 30),
            activity=data.get("activity"),
            now_iso=clock.now_iso(),
        )
    except (BusinessError, ValueError) as exc:
        return templates.TemplateResponse(
            request,
            "business_new.html",
            {"error": str(exc), "owners_count": scalar(conn, "SELECT count(*) FROM owner")},
            status_code=400,
        )
    journal.audit("business.create", entity="business", entity_id=str(business_id), business_id=business_id)
    journal.tech("info", "MOD-ACCESS", "business.created", "Создан бизнес", {"business_id": business_id})
    return RedirectResponse("/?message=business_created", status_code=303)


@router.post("/businesses/{business_id}/select")
def select_business(business_id: int, conn: sqlite3.Connection = Depends(get_conn)):
    get_business(conn, business_id)
    set_active_business(conn, business_id, clock.now_iso())
    return RedirectResponse("/?message=business_selected", status_code=303)


@router.post("/backup/run")
def run_backup(
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
):
    result = create_backup(conn, settings, _journal(conn, settings), clock, kind="manual", force=True)
    return RedirectResponse(f"/?message=backup_{result['kind']}", status_code=303)


@router.post("/backup/verify")
def run_backup_verify(
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
):
    last = latest_backup(conn)
    if last is None or not last["archive_path"]:
        return RedirectResponse("/?message=backup_none", status_code=303)
    dest = settings.data_dir / "verify" / clock.now_msk().strftime("%Y%m%d-%H%M%S")
    try:
        result = verify_archive(conn, settings, _journal(conn, settings), clock, last["archive_path"], dest)
    except BackupError:
        return RedirectResponse("/?message=backup_verify_failed", status_code=303)
    message = "backup_verified" if result["result"] == "ok" else "backup_verify_failed"
    return RedirectResponse(f"/?message={message}", status_code=303)


@router.get("/health")
def health(conn: sqlite3.Connection = Depends(get_conn)) -> JSONResponse:
    return JSONResponse({"status": "ok", "schema_version": schema_version(conn)})