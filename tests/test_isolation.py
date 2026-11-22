"""T-NFR02: изоляция владельцев и бизнесов; бизнес-профили."""

import pytest

from app.services.business import (
    BusinessError,
    create_business,
    create_owner,
    get_active_business,
    get_business,
    list_businesses,
    set_active_business,
)


def _seed(conn):
    owner_a = create_owner(conn, "Владелец А", "+7 900 000-00-01", "2026-11-22T00:00:00Z")
    owner_b = create_owner(conn, "Владелец Б", None, "2026-11-22T00:00:00Z")
    business_a = create_business(conn, owner_a, "БАБА-КЛАВА", "Севастополь", "2026-11-22T00:00:00Z")
    business_b = create_business(conn, owner_b, "Другой клуб", "Симферополь", "2026-11-22T00:00:00Z")
    return business_a, business_b


def test_business_creation_and_active_profile(conn):
    business_a, business_b = _seed(conn)
    rows = list_businesses(conn)
    assert [row["id"] for row in rows] == [business_a, business_b]
    assert get_active_business(conn)["id"] == business_b
    set_active_business(conn, business_a, "2026-11-22T00:00:00Z")
    assert get_active_business(conn)["id"] == business_a


def test_data_isolation_between_businesses(conn):
    business_a, business_b = _seed(conn)
    conn.execute(
        "INSERT INTO direction (business_id, name, age_group) VALUES (?, 'Подготовка к школе', '5 лет')",
        (business_a,),
    )
    direction_id = conn.execute("SELECT id FROM direction").fetchone()["id"]
    conn.execute(
        "INSERT INTO study_group (business_id, direction_id, weekdays, start_time, capacity, enrolled,"
        " free_seats, data_state, status, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (business_a, direction_id, "1,3", "18:50", 6, 4, 2, "actual", "active", "2026-11-22T00:00:00Z"),
    )
    count_a = conn.execute(
        "SELECT count(*) FROM study_group WHERE business_id = ?", (business_a,)
    ).fetchone()[0]
    count_b = conn.execute(
        "SELECT count(*) FROM study_group WHERE business_id = ?", (business_b,)
    ).fetchone()[0]
    assert count_a == 1
    assert count_b == 0


def test_unknown_business_is_denied(conn):
    _seed(conn)
    with pytest.raises(PermissionError):
        get_business(conn, 999)


def test_validation_rejects_invalid_profile(conn):
    owner_id = create_owner(conn, "Владелец", None, "2026-11-22T00:00:00Z")
    with pytest.raises(BusinessError):
        create_business(conn, owner_id, "", "Севастополь", "2026-11-22T00:00:00Z")
    with pytest.raises(BusinessError):
        create_business(conn, owner_id, "Клуб", "Севастополь", "2026-11-22T00:00:00Z", retention_days=0)
