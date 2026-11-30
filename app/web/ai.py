"""Маршруты генерации текста через OpenRouter (FR-11, MES-D181–MES-D194).

Генерация доступна и из карточки материала, и отдельно. Текст запроса и
ответ модели не сохраняются (MES-D194); при сомнении в персональных данных
вызов останавливается и требует решения оператора.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from ..config import Settings
from ..infra.clock import Clock, clock
from ..infra.secrets import SecretStore
from ..services.ai import (
    AiBlockedPii,
    AiError,
    AiLimitReached,
    AiNeedsConfirmation,
    AiNotConfigured,
    api_key,
    current_budget,
    generate_material_text,
)
from ..services.business import get_active_business
from ..services.materials import MaterialError, apply_generated_text, get_material
from .common import get_conn, get_settings, journal_for, parse_form, templates_for

router = APIRouter()
templates = templates_for()


def get_clock() -> Clock:
    return clock


def _action(material: sqlite3.Row | None) -> str:
    return (
        f"/materials/{material['id']}/generate" if material is not None else "/materials/generate"
    )


def _render(
    request: Request,
    *,
    active: sqlite3.Row,
    material: sqlite3.Row | None,
    mode: str,
    settings: Settings,
    conn: sqlite3.Connection,
    task: str = "",
    error: str = "",
    fragments: tuple[str, ...] = (),
    rules: tuple[str, ...] = (),
    result: dict[str, Any] | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    budget = current_budget(conn, settings, int(active["id"]), clock.now_iso())
    context = {
        "active": active,
        "material": material,
        "action": _action(material),
        "mode": mode,
        "task": task,
        "error": error,
        "fragments": fragments,
        "rules": rules,
        "result": result,
        "model": settings.ai_model,
        "provider": "OpenRouter",
        "budget": budget,
        "has_key": bool(api_key(SecretStore(settings.secrets_path))),
        "limit": settings.ai_monthly_limit_usd,
    }
    return templates.TemplateResponse(
        request, "ai_generate.html", context, status_code=status_code
    )


def _material_or_none(
    conn: sqlite3.Connection, business_id: int, material_id: int | None
) -> sqlite3.Row | None:
    if material_id is None:
        return None
    try:
        return get_material(conn, business_id, material_id)
    except PermissionError:
        return None



def _run(
    request: Request,
    conn: sqlite3.Connection,
    settings: Settings,
    current_clock: Clock,
    active: sqlite3.Row,
    material: sqlite3.Row | None,
    *,
    task: str,
    confirm: bool,
    material_id: int | None,
) -> HTMLResponse:
    business_id = int(active["id"])
    journal = journal_for(conn, settings)
    try:
        outcome = generate_material_text(
            conn, settings, business_id, task=task,
            now_iso=current_clock.now_iso(), confirm=confirm,
        )
    except (AiBlockedPii, AiNeedsConfirmation) as exc:
        journal.tech(
            "warning", "MOD-AI", exc.code, "Передача во внешний ИИ остановлена",
            {"business_id": business_id, "status": exc.result.status,
             "rules": list(exc.result.rules)},
        )
        return _render(
            request, active=active, material=material, mode="warning", settings=settings,
            conn=conn, task=task, error=str(exc),
            fragments=exc.result.fragments, rules=exc.result.rules, status_code=400,
        )
    except (AiLimitReached, AiNotConfigured, AiError) as exc:
        code = getattr(exc, "code", "AI_ERROR")
        journal.tech("error", "MOD-AI", code.lower(), "Генерация не выполнена",
                     {"business_id": business_id, "error_code": code})
        return _render(
            request, active=active, material=material, mode="error", settings=settings,
            conn=conn, task=task, error=str(exc), status_code=400,
        )
    journal.tech(
        "info", "MOD-AI", "ai.call.succeeded", "Генерация выполнена",
        {
            "business_id": business_id,
            "model": outcome.model,
            "tokens_in": outcome.tokens_in,
            "tokens_out": outcome.tokens_out,
            "cost_usd": outcome.cost_usd,
        },
    )
    journal.audit(
        "ai.generate",
        entity="material" if material_id else "business",
        entity_id=str(material_id or business_id),
        business_id=business_id,
    )
    return _render(
        request, active=active, material=material, mode="result", settings=settings,
        conn=conn, task=task,
        result={
            "text": outcome.text,
            "model": outcome.model,
            "tokens_in": outcome.tokens_in,
            "tokens_out": outcome.tokens_out,
            "cost_usd": outcome.cost_usd,
        },
    )


@router.get("/materials/{material_id}/generate", response_class=HTMLResponse)
def generate_form(
    material_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    material = _material_or_none(conn, int(active["id"]), material_id)
    if material is None:
        return RedirectResponse("/materials?message=material_not_found", status_code=303)
    return _render(request, active=active, material=material, mode="form",
                   settings=settings, conn=conn)


@router.post("/materials/{material_id}/generate")
async def generate_route(
    material_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    material = _material_or_none(conn, int(active["id"]), material_id)
    if material is None:
        return RedirectResponse("/materials?message=material_not_found", status_code=303)
    data = await parse_form(request)
    task = data.get("task", "").strip()
    if not task:
        return _render(
            request, active=active, material=material, mode="form", settings=settings,
            conn=conn, error="Опишите задание для ИИ", status_code=400,
        )
    return _run(
        request, conn, settings, current_clock, active, material,
        task=task, confirm=data.get("confirm") == "1", material_id=material_id,
    )


@router.post("/materials/{material_id}/apply")
async def apply_generated_route(
    material_id: int,
    request: Request,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_settings),
    current_clock: Clock = Depends(get_clock),
):
    """Вставка согласованного оператором ответа ИИ в материал (MES-D201)."""
    active = get_active_business(conn)
    if active is None:
        return RedirectResponse("/?message=business_required", status_code=303)
    business_id = int(active["id"])
    material = _material_or_none(conn, business_id, material_id)
    if material is None:
        return RedirectResponse("/materials?message=material_not_found", status_code=303)
    data = await parse_form(request)
    try:
        reset = apply_generated_text(
            conn, business_id, material_id,
            text=data.get("text"), model=data.get("model"),
            now_iso=current_clock.now_iso(),
        )
    except MaterialError as exc:
        return _render(
            request, active=active, material=material, mode="error", settings=settings,
            conn=conn, error=str(exc), status_code=400,
        )
    journal = journal_for(conn, settings)
    journal.audit("material.ai_apply", entity="material", entity_id=str(material_id),
                  business_id=business_id)
    journal.tech(
        "info", "MOD-MATERIALS", "material.ai_applied", "Ответ ИИ вставлен в материал",
        {"business_id": business_id, "material_id": material_id, "reset_to_draft": reset},
    )
    message = "ai_text_applied_draft" if reset else "ai_text_applied"
    return RedirectResponse(f"/materials/{material_id}?message={message}", status_code=303)
