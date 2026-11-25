"""Общие зависимости веб-слоя: соединение, настройки, формы и журнал."""

from __future__ import annotations

import sqlite3
from typing import Iterator
from urllib.parse import parse_qs

from fastapi import Request

from ..config import Settings
from ..infra.clock import clock
from ..infra.db import connect
from ..infra.logging import Journal
from .security import templates_for


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    settings: Settings = request.app.state.settings
    conn = connect(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


async def parse_form(request: Request) -> dict[str, str]:
    """Разбирает форму, оставляя первое значение каждого поля."""
    raw = (await request.body()).decode("utf-8")
    parsed = parse_qs(raw, keep_blank_values=True)
    return {key: values[0] for key, values in parsed.items()}


async def parse_form_multi(request: Request) -> dict[str, list[str]]:
    """Разбирает форму с повторяющимися полями (например, дни недели)."""
    raw = (await request.body()).decode("utf-8")
    return parse_qs(raw, keep_blank_values=True)


def journal_for(conn: sqlite3.Connection, settings: Settings) -> Journal:
    return Journal(conn, settings.logs_dir, clock)
