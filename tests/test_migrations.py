"""T-FR01/T-NFR02/T-FR03: миграции, схема данных и целостность обновления."""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from app.infra.db import connect
from app.infra.migrate import (
    MigrationError,
    apply_migrations,
    pending_migrations,
    schema_version,
)

MIGRATIONS = Path(__file__).resolve().parent.parent / "app" / "infra" / "migrations"


def migrations_v1(tmp_path: Path) -> Path:
    """Каталог только с исходной миграцией: проверка точной версии 1."""
    target = tmp_path / "migrations_v1"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copy(MIGRATIONS / "0001_init.sql", target / "0001_init.sql")
    return target


def table_names(conn: sqlite3.Connection) -> set[str]:
    return {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def seed_stage_two(conn: sqlite3.Connection, clock) -> dict[str, Any]:
    """Вымышленные данные этапа 2: профиль, бизнес, направление, две группы, обращение."""
    now = clock.now_iso()
    conn.execute("INSERT INTO owner (display_name, created_at) VALUES ('Тестовый профиль', ?)", (now,))
    conn.execute(
        "INSERT INTO business (owner_id, name, city, retention_days, created_at)"
        " VALUES (1, 'Тестовый бизнес', 'Тестовый город', 30, ?)",
        (now,),
    )
    conn.execute(
        "INSERT INTO direction (business_id, name, age_group) VALUES (1, 'Учебное направление', '5 лет')"
    )
    for start_time in ("15:30", "17:00"):
        conn.execute(
            "INSERT INTO study_group (business_id, direction_id, weekdays, start_time, capacity,"
            " enrolled, free_seats, data_state, status, updated_at)"
            " VALUES (1, 1, '1,3', ?, 10, 7, 3, 'actual', 'active', ?)",
            (start_time, now),
        )
    conn.execute(
        "INSERT INTO inquiry (business_id, group_id, source, parent_name, parent_contact, child_name,"
        " child_age, status, created_at, updated_at)"
        " VALUES (1, 1, 'Тестовый источник', 'Тестовый родитель', '+7 900 000-00-00',"
        " 'Тестовый ребёнок', 5, 'new', ?, ?)",
        (now, now),
    )
    return {"inquiry": 1, "group": 1, "other_group": 2}


def test_migrations_create_agreed_schema(conn):
    tables = table_names(conn)
    views = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='view'")}
    assert len(tables) == 38
    assert "inquiry_event" in tables
    assert "study_group_schedule" in tables
    assert "material_publication" in tables
    assert "consent_mark" in tables
    assert "market_source" in tables
    assert "market_snapshot" in tables
    assert "job_run" in tables
    assert "setting_change" in tables
    assert "tech_report" in tables
    assert "v_group_fill" in views
    assert schema_version(conn) == 11
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_initial_migration_keeps_exact_version_one(tmp_path):
    connection = connect(tmp_path / "v1.sqlite3")
    try:
        assert apply_migrations(connection, migrations_v1(tmp_path)) == ["0001_init.sql"]
        assert schema_version(connection) == 1
        assert len(table_names(connection)) == 29
        assert "inquiry_event" not in table_names(connection)
    finally:
        connection.close()


def test_migrations_are_idempotent(settings):
    connection = connect(settings.db_path)
    try:
        first = apply_migrations(connection, settings.migrations_dir)
        second = apply_migrations(connection, settings.migrations_dir)
        assert first == [
            "0001_init.sql", "0002_inquiry_events.sql", "0003_contact_cancellation.sql",
            "0004_group_schedule.sql", "0005_group_attributes.sql",
            "0006_direction_defaults.sql", "0007_materials_approval.sql",
            "0008_consent_marks.sql", "0009_market_sources.sql", "0010_market_report_review.sql",
            "0011_notifications_and_reports.sql",
        ]
        assert second == []
    finally:
        connection.close()


def test_foreign_keys_and_checks_enforced(conn):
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


def test_upgrade_from_version_one_keeps_records_and_foreign_keys(tmp_path, clock):
    connection = connect(tmp_path / "upgrade.sqlite3")
    try:
        apply_migrations(connection, migrations_v1(tmp_path))
        ids = seed_stage_two(connection, clock)

        assert apply_migrations(connection, MIGRATIONS) == [
            "0002_inquiry_events.sql", "0003_contact_cancellation.sql",
            "0004_group_schedule.sql", "0005_group_attributes.sql",
            "0006_direction_defaults.sql", "0007_materials_approval.sql",
            "0008_consent_marks.sql", "0009_market_sources.sql", "0010_market_report_review.sql",
            "0011_notifications_and_reports.sql",
        ]
        assert schema_version(connection) == 11
        assert connection.execute("SELECT count(*) FROM inquiry").fetchone()[0] == 1
        assert connection.execute("SELECT count(*) FROM study_group").fetchone()[0] == 2
        assert [tuple(row) for row in connection.execute(
            "SELECT group_id, weekday, start_time FROM study_group_schedule ORDER BY group_id, weekday"
        )] == [
            (1, 1, "15:30"), (1, 3, "15:30"),
            (2, 1, "17:00"), (2, 3, "17:00"),
        ]
        assert [tuple(row) for row in connection.execute(
            "SELECT age_group, lesson_format, price_rub FROM study_group ORDER BY id"
        )] == [("5 лет", None, None), ("5 лет", None, None)]
        assert connection.execute(
            "SELECT age_group FROM direction WHERE id = 1"
        ).fetchone()[0] == "5 лет"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []

        connection.execute(
            "INSERT INTO inquiry_event (inquiry_id, type, to_status, occurred_at)"
            " VALUES (?, 'created', 'new', ?)",
            (ids["inquiry"], clock.now_iso()),
        )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO inquiry_event (inquiry_id, type, to_status, occurred_at)"
                " VALUES (999, 'created', 'new', ?)",
                (clock.now_iso(),),
            )
        connection.execute("DELETE FROM inquiry WHERE id = ?", (ids["inquiry"],))
        assert connection.execute("SELECT count(*) FROM inquiry_event").fetchone()[0] == 0
    finally:
        connection.close()


def test_event_schema_rejects_inconsistent_rows(conn, clock):
    ids = seed_stage_two(conn, clock)
    now = clock.now_iso()
    insert = (
        "INSERT INTO inquiry_event (inquiry_id, type, from_status, to_status, from_group_id,"
        " to_group_id, reminder_no, occurred_at) VALUES (?,?,?,?,?,?,?,?)"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, (ids["inquiry"], "group_changed", None, None, None, ids["other_group"], None, now))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, (ids["inquiry"], "reminder_shown", None, None, None, None, 3, now))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, (ids["inquiry"], "created", None, "in_progress", None, None, None, now))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, (ids["inquiry"], "недопустимый тип", None, None, None, None, None, now))
    conn.execute(
        insert,
        (ids["inquiry"], "group_changed", None, None, ids["group"], ids["other_group"], None, now),
    )
    assert conn.execute("SELECT count(*) FROM inquiry_event").fetchone()[0] == 1


def test_before_migration_hook_gets_current_and_pending(tmp_path):
    connection = connect(tmp_path / "hook.sqlite3")
    calls: list[tuple[int, tuple[int, ...]]] = []
    try:
        applied = apply_migrations(
            connection,
            MIGRATIONS,
            before_migration=lambda current, pending: calls.append((current, tuple(pending))),
        )
        assert applied == [
            "0001_init.sql", "0002_inquiry_events.sql", "0003_contact_cancellation.sql",
            "0004_group_schedule.sql", "0005_group_attributes.sql",
            "0006_direction_defaults.sql", "0007_materials_approval.sql",
            "0008_consent_marks.sql", "0009_market_sources.sql", "0010_market_report_review.sql",
            "0011_notifications_and_reports.sql",
        ]
        assert calls == [(0, (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11))]
        assert pending_migrations(MIGRATIONS, schema_version(connection)) == []
    finally:
        connection.close()


def test_hook_failure_leaves_schema_untouched(tmp_path):
    connection = connect(tmp_path / "abort.sqlite3")
    try:
        apply_migrations(connection, migrations_v1(tmp_path))

        def failing_hook(current: int, pending: list[int]) -> None:
            raise MigrationError("копия перед миграцией не создана")

        with pytest.raises(MigrationError):
            apply_migrations(connection, MIGRATIONS, before_migration=failing_hook)
        assert schema_version(connection) == 1
        assert "inquiry_event" not in table_names(connection)
    finally:
        connection.close()


def test_failed_migration_rolls_back_ddl_and_version(tmp_path):
    broken = tmp_path / "migrations_broken"
    broken.mkdir()
    shutil.copy(MIGRATIONS / "0001_init.sql", broken / "0001_init.sql")
    (broken / "0002_broken.sql").write_text(
        "CREATE TABLE half_done (id INTEGER);\nCREATE TABLE oops (id INTEGER\n", encoding="utf-8"
    )
    connection = connect(tmp_path / "broken.sqlite3")
    try:
        with pytest.raises(MigrationError):
            apply_migrations(connection, broken)
        assert schema_version(connection) == 1
        assert connection.in_transaction is False
        assert "half_done" not in table_names(connection)
        # После отказа исправная миграция применяется, повтор версии 1 не выполняется.
        assert apply_migrations(connection, MIGRATIONS) == [
            "0002_inquiry_events.sql", "0003_contact_cancellation.sql",
            "0004_group_schedule.sql", "0005_group_attributes.sql",
            "0006_direction_defaults.sql", "0007_materials_approval.sql",
            "0008_consent_marks.sql", "0009_market_sources.sql", "0010_market_report_review.sql",
            "0011_notifications_and_reports.sql",
        ]
        assert schema_version(connection) == 11
    finally:
        connection.close()
