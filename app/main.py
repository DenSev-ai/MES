"""Точка входа приложения MES (этап 1 «Каркас»).

Сервер слушает только 127.0.0.1 (MES-D090). Миграции применяются при старте,
затем выполняется догоняющий запуск задач (MES-D106) и стартует планировщик.
"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from .config import load_settings
from .infra.clock import clock
from .infra.db import connect
from .infra.logging import Journal
from .infra.migrate import apply_migrations
from .scheduler import build_scheduler, catch_up
from .services.ai import ensure_key_import
from .services.backup import cleanup_verify_temp, pre_migration_backup
from .web.ai import router as ai_router
from .web.analytics import router as analytics_router
from .web.consent import router as consent_router
from .web.groups import router as groups_router
from .web.inquiries import router as inquiries_router
from .web.market import router as market_router
from .web.materials import router as materials_router
from .web.routes import router
from .web.security import install_security

settings = load_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.settings = settings
    conn = connect(settings.db_path)
    try:
        applied = apply_migrations(
            conn,
            settings.migrations_dir,
            before_migration=lambda current, pending: pre_migration_backup(
                conn, settings, clock, current, pending
            ),
        )
        journal = Journal(conn, settings.logs_dir, clock)
        if applied:
            journal.tech("info", "MOD-SETTINGS", "schema.migrated",
                         f"Применены миграции: {', '.join(applied)}")
        cleanup_verify_temp(settings, journal)
        if ensure_key_import(settings):
            journal.tech(
                "info", "MOD-AI", "ai.key_imported",
                "Ключ OpenRouter импортирован в защищённое хранилище; файл .env можно удалить",
                {"storage": "secrets.bin"},
            )
        executed = catch_up(conn, settings, journal, clock)
        if executed:
            journal.tech("info", "MOD-SETTINGS", "job.catch_up",
                         f"Догоняющий запуск: {', '.join(executed)}")
    finally:
        conn.close()

    scheduler = build_scheduler(settings, clock)
    scheduler.start()
    app.state.scheduler = scheduler
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)


app = FastAPI(title="MES — Marketing Engine", version="0.1.0", lifespan=lifespan)
install_security(app, settings)
app.mount("/static", StaticFiles(directory=str(settings.static_dir)), name="static")
app.include_router(router)
app.include_router(groups_router)
app.include_router(inquiries_router)
# Порядок важен: /materials/generate должен обрабатываться маршрутом ИИ,
# а не попадать в /materials/{material_id}.
app.include_router(ai_router)
app.include_router(materials_router)
app.include_router(consent_router)
app.include_router(analytics_router)
app.include_router(market_router)
