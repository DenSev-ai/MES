"""T-FR09: сроки хранения, уничтожение по категориям и недельные итоги (MES-D143, MES-D206)."""

from datetime import datetime, timedelta

from app.infra.clock import MSK
from app.services.business import create_business, create_owner
from app.services.retention import purge_expired, week_bounds


def _seed_business(conn, clock, retention_days: int = 30) -> int:
    owner_id = create_owner(conn, "Владелец", None, clock.now_iso())
    business_id = create_business(
        conn, owner_id, "БАБА-КЛАВА", "Севастополь", clock.now_iso(), retention_days=retention_days
    )
    conn.execute(
        "INSERT INTO direction (business_id, name, age_group) VALUES (?, 'Подготовка к школе', '5 лет')",
        (business_id,),
    )
    return business_id


def test_old_records_are_deleted_and_logged(conn, journal, clock, settings):
    business_id = _seed_business(conn, clock)
    direction_id = conn.execute("SELECT id FROM direction").fetchone()["id"]
    conn.execute(
        "INSERT INTO study_group (business_id, direction_id, weekdays, start_time, capacity, enrolled,"
        " free_seats, data_state, status, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (business_id, direction_id, "1,3", "18:50", 6, 4, 2, "actual", "active", clock.now_iso()),
    )
    group_id = conn.execute("SELECT id FROM study_group").fetchone()["id"]
    old_date = (clock.now_utc() - timedelta(days=40)).isoformat(timespec="seconds")
    fresh_date = clock.now_iso()

    conn.execute(
        "INSERT INTO inquiry (business_id, group_id, parent_name, parent_contact, child_name, status,"
        " created_at, updated_at, last_contact_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (business_id, group_id, "Ольга", "+7 900 111-22-33", "Аня", "new", old_date, old_date, old_date),
    )
    conn.execute(
        "INSERT INTO inquiry (business_id, group_id, parent_name, parent_contact, child_name, status,"
        " created_at, updated_at, last_contact_at) VALUES (?,?,?,?,?,?,?,?,?)",
        (business_id, group_id, "Ирина", "+7 900 222-33-44", "Петя", "new", fresh_date, fresh_date, fresh_date),
    )
    conn.execute(
        "INSERT INTO consent_text (business_id, purpose, version, body, created_at)"
        " VALUES (?, 'parent_data', 'v1', 'text', ?)",
        (business_id, old_date),
    )
    text_id = conn.execute("SELECT id FROM consent_text").fetchone()["id"]
    conn.execute(
        "INSERT INTO consent (business_id, text_id, purpose, given_at) VALUES (?,?,?,?)",
        (business_id, text_id, "parent_data", old_date),
    )

    removed = purge_expired(conn, journal, clock, settings.files_dir)

    assert removed["inquiry"] == 1
    assert removed["consent"] == 1
    assert conn.execute("SELECT count(*) FROM inquiry").fetchone()[0] == 1
    assert conn.execute("SELECT count(*) FROM consent").fetchone()[0] == 0
    categories = {row["category"] for row in conn.execute("SELECT category FROM deletion_log")}
    assert {"inquiry", "consent"} <= categories
    logs = conn.execute("SELECT message FROM tech_log WHERE code = 'retention.deleted'").fetchall()
    assert len(logs) == 1
    assert "Ольга" not in logs[0]["message"]


def test_fresh_data_is_kept(conn, journal, clock, settings):
    business_id = _seed_business(conn, clock, retention_days=30)
    conn.execute(
        "INSERT INTO direction (business_id, name, age_group) VALUES (?, 'Китайский язык', NULL)",
        (business_id,),
    )
    removed = purge_expired(conn, journal, clock, settings.files_dir)
    assert removed == {}
    assert conn.execute("SELECT count(*) FROM direction").fetchone()[0] == 2


def _seed_stage_three(conn, clock) -> tuple[int, str, str]:
    """Готовит карточки этапа 3 с историей и снимками занятости для итогов недели."""
    business_id = _seed_business(conn, clock)
    old_moment = clock.now_utc() - timedelta(days=40)
    old_iso = old_moment.isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO direction (business_id, name) VALUES (?, 'Китайский язык')", (business_id,)
    )
    directions = conn.execute("SELECT id, name FROM direction ORDER BY id").fetchall()
    groups = (
        (directions[0]["id"], "1,3", "18:50", 10, 7),
        (directions[1]["id"], "5", "13:00", 4, 3),
    )
    for direction_id, weekdays, start_time, capacity, enrolled in groups:
        conn.execute(
            "INSERT INTO study_group (business_id, direction_id, weekdays, start_time, capacity,"
            " enrolled, free_seats, data_state, status, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (business_id, direction_id, weekdays, start_time, capacity, enrolled,
             capacity - enrolled, "actual", "active", old_iso),
        )
    for group_id in (1, 2):
        conn.execute(
            "INSERT INTO occupancy_snapshot (group_id, enrolled, free_seats, capacity, captured_at,"
            " is_baseline, source) VALUES (?,?,?,?,?,0,'manual')",
            (group_id, 7 if group_id == 1 else 3, 3 if group_id == 1 else 1,
             10 if group_id == 1 else 4, old_iso),
        )
    cards = (
        ("Тестовый источник", "Тестовый родитель", "Тестовый ребёнок", "enrolled"),
        ("Тестовый источник 2", "Другой родитель", "Другой ребёнок", "refused"),
    )
    for source, parent, child, status in cards:
        conn.execute(
            "INSERT INTO inquiry (business_id, group_id, source, parent_name, parent_contact,"
            " child_name, status, created_at, updated_at, last_contact_at)"
            " VALUES (?, 1, ?, ?, '+7 900 000-00-00', ?, ?, ?, ?, ?)",
            (business_id, source, parent, child, status, old_iso, old_iso, old_iso),
        )
    events = (
        (1, "created", None, "new"),
        (1, "trial_done", "trial_scheduled", "trial_done"),
        (1, "enrolled", "trial_done", "enrolled"),
        (2, "created", None, "new"),
        (2, "refused", "in_progress", "refused"),
    )
    for inquiry_id, event_type, from_status, to_status in events:
        conn.execute(
            "INSERT INTO inquiry_event (inquiry_id, type, from_status, to_status, occurred_at)"
            " VALUES (?,?,?,?,?)",
            (inquiry_id, event_type, from_status, to_status, old_iso),
        )
    return business_id, old_iso, old_moment.astimezone(MSK).isoformat()


def _aggregate_rows(conn, business_id):
    return [
        dict(row)
        for row in conn.execute(
            "SELECT metric, dimension_json, value, period_start, period_end"
            " FROM anonymized_aggregate WHERE business_id = ? ORDER BY id",
            (business_id,),
        )
    ]


def test_weekly_aggregates_are_saved_before_deletion(conn, journal, clock, settings):
    business_id, old_iso, _ = _seed_stage_three(conn, clock)

    removed = purge_expired(conn, journal, clock, settings.files_dir)

    assert removed["inquiry"] == 2
    assert conn.execute("SELECT count(*) FROM inquiry").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM inquiry_event").fetchone()[0] == 0

    rows = _aggregate_rows(conn, business_id)
    metrics = {row["metric"] for row in rows}
    assert metrics == {
        "analytics_version", "inquiries", "inquiries_by_source",
        "trials_done", "enrollments", "refusals",
        "inquiries_by_group", "trials_done_by_group",
        "enrollments_by_group", "refusals_by_group",
        "occupancy_enrolled", "occupancy_capacity",
        "chinese_enrolled", "chinese_capacity",
    }
    values = {(row["metric"], row["dimension_json"]): row["value"] for row in rows}
    assert values[("inquiries", "{}")] == 2
    assert values[("refusals", "{}")] == 1
    assert values[("analytics_version", "{}")] == 1
    assert values[("inquiries_by_group", '{"group_id": 1}')] == 2
    assert values[("trials_done_by_group", '{"group_id": 1}')] == 1
    assert values[("enrollments_by_group", '{"group_id": 1}')] == 1
    assert values[("refusals_by_group", '{"group_id": 1}')] == 1
    assert values[("inquiries_by_source", '{"source": "Тестовый источник"}')] == 1
    assert values[("inquiries_by_source", '{"source": "Тестовый источник 2"}')] == 1
    assert values[("trials_done", "{}")] == 1
    assert values[("enrollments", "{}")] == 1
    assert values[("occupancy_enrolled", '{"group_id": 1}')] == 7
    assert values[("occupancy_capacity", '{"group_id": 1}')] == 10
    assert values[("chinese_enrolled", "{}")] == 3
    assert values[("chinese_capacity", "{}")] == 4
    week = week_bounds(datetime.fromisoformat(old_iso))
    assert {(row["period_start"], row["period_end"]) for row in rows} == {week}
    assert all("Тестовый родитель" not in row["dimension_json"] for row in rows)



def test_weekly_aggregates_do_not_grow_on_repeat_run(conn, journal, clock, settings):
    business_id, _, _ = _seed_stage_three(conn, clock)
    purge_expired(conn, journal, clock, settings.files_dir)
    first = _aggregate_rows(conn, business_id)
    assert first
    purge_expired(conn, journal, clock, settings.files_dir)
    assert _aggregate_rows(conn, business_id) == first


def test_aggregate_source_is_anonymized(conn, journal, clock, settings):
    business_id = _seed_business(conn, clock)
    old_iso = (clock.now_utc() - timedelta(days=40)).isoformat(timespec="seconds")
    conn.execute(
        "INSERT INTO study_group (business_id, direction_id, weekdays, start_time, capacity,"
        " enrolled, free_seats, data_state, status, updated_at)"
        " VALUES (?, 1, '1,3', '18:50', 6, 4, 2, 'actual', 'active', ?)",
        (business_id, old_iso),
    )
    conn.execute(
        "INSERT INTO inquiry (business_id, group_id, source, parent_name, parent_contact,"
        " child_name, status, created_at, updated_at, last_contact_at)"
        " VALUES (?, 1, '+7 900 111-22-33', 'Тестовый родитель', '+7 900 111-22-33',"
        " 'Тестовый ребёнок', 'new', ?, ?, ?)",
        (business_id, old_iso, old_iso, old_iso),
    )

    purge_expired(conn, journal, clock, settings.files_dir)

    rows = [row for row in _aggregate_rows(conn, business_id)
            if row["metric"] == "inquiries_by_source"]
    assert [row["dimension_json"] for row in rows] == ['{"source": "[ТЕЛЕФОН]"}']
    assert "+7 900 111-22-33" not in rows[0]["dimension_json"]
