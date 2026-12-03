"""Журналы: технический и аудит (NFR-05, FR-10).

Персональные данные в журналы не пишутся: тексты проходят санитизацию.
"""

from __future__ import annotations

import getpass
import json
import sqlite3
from pathlib import Path
from typing import Any

from .clock import Clock, clock as default_clock
from .log_rotation import rotate_if_needed
from .sanitize import sanitize_text


class Journal:
    def __init__(self, conn: sqlite3.Connection, logs_dir: Path, clock: Clock | None = None) -> None:
        self.conn = conn
        self.logs_dir = logs_dir
        self.clock = clock or default_clock

    def tech(
        self,
        level: str,
        module: str,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        if level not in {"info", "warning", "error"}:
            raise ValueError(f"Некорректный уровень журнала: {level}")
        safe_message = sanitize_text(message)
        safe_details = sanitize_text(json.dumps(details, ensure_ascii=False)) if details else None
        at = self.clock.now_iso()
        self.conn.execute(
            "INSERT INTO tech_log (at, level, module, code, message, details_json) VALUES (?,?,?,?,?,?)",
            (at, level, module, code, safe_message, safe_details),
        )
        self._append_file({"at": at, "level": level, "module": module, "code": code,
                           "message": safe_message, "details": safe_details})

    def audit(
        self,
        action: str,
        entity: str | None = None,
        entity_id: str | None = None,
        result: str = "ok",
        business_id: int | None = None,
        os_user: str | None = None,
    ) -> None:
        self.conn.execute(
            "INSERT INTO audit_log (at, business_id, os_user, action, entity, entity_id, result)"
            " VALUES (?,?,?,?,?,?,?)",
            (self.clock.now_iso(), business_id, os_user or getpass.getuser(), action, entity, entity_id, result),
        )

    def _append_file(self, record: dict[str, Any]) -> None:
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        # Ротация по 5 МБ с хранением 30 дней (ARCHITECTURE §13, MES-D241):
        # активный журнал не теряется, другие файлы не затрагиваются.
        rotate_if_needed(self.logs_dir, self.clock)
        line = json.dumps(record, ensure_ascii=False)
        with (self.logs_dir / "mes.log").open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")

    def recent(self, limit: int = 20) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT at, level, module, code, message FROM tech_log ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
