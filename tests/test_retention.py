"""T-FR09: сроки хранения и уничтожение по категориям."""

from datetime import timedelta

from app.services.business import create_business, create_owner
from app.services.retention import purge_expired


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
