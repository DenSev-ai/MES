"""Применение миграций по PRAGMA user_version (ARCHITECTURE.md, 10.4)."""

from __future__ import annotations

import sqlite3
from pathlib import Path


class MigrationError(RuntimeError):
    pass


def migration_version(path: Path) -> int:
    try:
        return int(path.name.split("_", 1)[0])
    except (ValueError, IndexError) as exc:
        raise MigrationError(f"Некорректное имя миграции: {path.name}") from exc


def apply_migrations(conn: sqlite3.Connection, migrations_dir: Path) -> list[str]:
    """Применяет все миграции с номером больше текущего. Возвращает список файлов."""
    if not migrations_dir.exists():
        raise MigrationError(f"Каталог миграций не найден: {migrations_dir}")
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    applied: list[str] = []
    for path in sorted(migrations_dir.glob("*.sql")):
        version = migration_version(path)
        if version <= current:
            continue
        script = path.read_text(encoding="utf-8")
        try:
            conn.executescript(script)
            conn.execute(f"PRAGMA user_version = {version}")
        except sqlite3.Error as exc:
            raise MigrationError(f"Ошибка миграции {path.name}: {exc}") from exc
        applied.append(path.name)
        current = version
    return applied


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])
