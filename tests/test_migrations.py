"""T-FR01/T-NFR02: миграции и схема данных."""

from app.infra.db import connect
from app.infra.migrate import apply_migrations, schema_version


def test_migrations_create_agreed_schema(conn):
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    views = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='view'")}
    assert len(tables) == 29
    assert "v_group_fill" in views
    assert schema_version(conn) == 1
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_migrations_are_idempotent(settings):
    connection = connect(settings.db_path)
    try:
        first = apply_migrations(connection, settings.migrations_dir)
        second = apply_migrations(connection, settings.migrations_dir)
        assert first == ["0001_init.sql"]
        assert second == []
    finally:
        connection.close()


def test_foreign_keys_and_checks_enforced(conn):
    import sqlite3
    import pytest

    conn.execute("INSERT INTO owner (display_name, created_at) VALUES ('Тест', '2026-11-22T00:00:00Z')")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO business (owner_id, name, city, retention_days, created_at)"
            " VALUES (999, 'X', 'Y', 30, '2026-11-22T00:00:00Z')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO business (owner_id, name, city, retention_days, created_at)"
            " VALUES (1, 'X', 'Y', 0, '2026-11-22T00:00:00Z')"
        )
