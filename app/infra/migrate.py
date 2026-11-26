"""Применение миграций по PRAGMA user_version (ARCHITECTURE.md, 10.4).

Каждая миграция выполняется вместе с обновлением версии схемы в одной
транзакции: при ошибке SQL откатываются и DDL, и `PRAGMA user_version`.
Скрипты миграций не должны содержать собственных `BEGIN`/`COMMIT`.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Callable

# Хук перед миграцией: (текущая версия, список новых версий).
BeforeMigration = Callable[[int, list[int]], None]


class MigrationError(RuntimeError):
    pass


def migration_version(path: Path) -> int:
    try:
        return int(path.name.split("_", 1)[0])
    except (ValueError, IndexError) as exc:
        raise MigrationError(f"Некорректное имя миграции: {path.name}") from exc


def pending_migrations(migrations_dir: Path, current: int) -> list[tuple[int, Path]]:
    """Миграции с номером больше текущей версии, по возрастанию номера."""
    result: list[tuple[int, Path]] = []
    for path in sorted(migrations_dir.glob("*.sql")):
        version = migration_version(path)
        if version > current:
            result.append((version, path))
    return result


def apply_migrations(
    conn: sqlite3.Connection,
    migrations_dir: Path,
    *,
    before_migration: BeforeMigration | None = None,
) -> list[str]:
    """Применяет все миграции с номером больше текущего. Возвращает список файлов.

    `before_migration` вызывается один раз перед первой миграцией и получает
    текущую версию схемы и перечень новых версий.
    """
    if not migrations_dir.exists():
        raise MigrationError(f"Каталог миграций не найден: {migrations_dir}")
    current = int(conn.execute("PRAGMA user_version").fetchone()[0])
    pending = pending_migrations(migrations_dir, current)
    if pending and before_migration is not None:
        before_migration(current, [version for version, _ in pending])
    applied: list[str] = []
    for version, path in pending:
        script = path.read_text(encoding="utf-8")
        try:
            conn.executescript(f"BEGIN;\n{script}\nPRAGMA user_version = {version};\nCOMMIT;")
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise MigrationError(f"Ошибка миграции {path.name}: {exc}") from exc
        applied.append(path.name)
        current = version
    return applied


def schema_version(conn: sqlite3.Connection) -> int:
    return int(conn.execute("PRAGMA user_version").fetchone()[0])
