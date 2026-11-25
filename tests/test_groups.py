"""Приёмочные сценарии FR-01 и FR-02 на вымышленных данных."""

from datetime import datetime, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.domain.groups import (
    build_overview,
    evaluate_group,
    format_schedule,
    schedule_pairs,
    schedule_times,
)
from app.infra.db import scalar
from app.services.business import create_business, create_owner
from app.services.groups import (
    create_direction,
    create_group,
    get_group,
    list_groups,
    load_overview,
)
from app.web.common import get_conn, get_settings
from app.web.groups import get_clock, router

DIRECTION = {"name": "Учебное направление", "age_group": "6 лет",
             "lesson_format": "Очно", "price_rub": "5000", "note": ""}
GROUP = {"weekday": ["3", "1"], "start_time_1": "15:30", "start_time_3": "17:00",
         "status": "recruiting", "direction_id": "1", "capacity": "10", "enrolled": "7",
         "age_group": "6 лет", "lesson_format": "Очно", "price_rub": "5000"}


@pytest.fixture
def business_id(conn, clock):
    owner = create_owner(conn, "Учебный профиль", None, clock.now_iso())
    return create_business(conn, owner, "Учебный бизнес", "Тестовый город", clock.now_iso())


@pytest.fixture
def client(conn, settings, clock, business_id):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides = {
        get_conn: lambda: conn,
        get_settings: lambda: settings,
        get_clock: lambda: clock,
    }
    with TestClient(app) as test_client:
        yield test_client


def add_direction(client):
    response = client.post("/directions", data=DIRECTION, follow_redirects=False)
    assert response.status_code == 303


def add_group(client, **changes):
    response = client.post("/groups", data={**GROUP, **changes}, follow_redirects=False)
    assert response.status_code == 303


def sample(group_id, capacity, enrolled, free_seats, status="active"):
    return {"id": group_id, "capacity": capacity, "enrolled": enrolled, "free_seats": free_seats,
            "status": status, "data_state": "actual" if capacity and enrolled is not None else "unknown",
            "updated_at": "2026-11-22T06:00:00+00:00", "weekdays": "1,3", "start_time": "15:30"}


def test_t_fr01_01_create_and_edit_direction_and_schedule(client, conn, business_id):
    assert "создайте направление" in client.get("/groups/new").text
    assert client.get("/directions/new").status_code == 200
    add_direction(client)
    duplicate = client.post("/directions", data=DIRECTION)
    assert duplicate.status_code == 400
    assert "Направление с таким названием и возрастом" in duplicate.text
    assert "5000" in client.get("/directions/1").text
    renamed = client.post("/directions/1", data={**DIRECTION, "name": "Обновлённое направление"})
    assert "Направление изменено" in renamed.text

    add_group(client)
    group = get_group(conn, business_id, 1)
    assert (group["weekdays"], group["start_time"], group["capacity"]) == ("1,3", "15:30", 10)
    assert (group["age_group"], group["lesson_format"], group["price_rub"]) == ("6 лет", "Очно", 5000)
    assert (group["group_age_group"], group["group_lesson_format"], group["group_price_rub"]) == (
        "6 лет", "Очно", 5000
    )
    assert [tuple(row) for row in conn.execute(
        "SELECT weekday, start_time FROM study_group_schedule WHERE group_id = 1 ORDER BY weekday"
    )] == [(1, "15:30"), (3, "17:00")]
    assert group["direction"] == "Обновлённое направление"
    form = client.get("/groups/1")
    assert form.status_code == 200
    assert "Пн 15:30, Ср 17:00" in form.text
    assert 'value="1" checked' in form.text
    assert 'value="3" checked' in form.text
    assert 'name="start_time_1" value="15:30"' in form.text
    assert 'name="start_time_3" value="17:00"' in form.text
    bad_input = client.post("/groups/1", data={**GROUP, "capacity": str(2**63)})
    assert bad_input.status_code == 400
    assert "число слишком велико" in bad_input.text
    assert get_group(conn, business_id, 1)["capacity"] == 10

    changed = client.post("/groups/1", data={**GROUP, "start_time_3": "18:00"})
    assert changed.status_code == 200
    assert [tuple(row) for row in conn.execute(
        "SELECT weekday, start_time FROM study_group_schedule WHERE group_id = 1 ORDER BY weekday"
    )] == [(1, "15:30"), (3, "18:00")]
    repeat = client.post("/groups/1", data={**GROUP, "start_time_3": "18:00"})
    assert "повторная запись не выполнялась" in repeat.text
    overview = load_overview(conn, business_id)
    assert overview["groups"][0]["schedule"] == "Пн 15:30, Ср 18:00"


def test_schedule_helpers_keep_time_per_day():
    pairs = schedule_pairs("3,1", {"1": "15:30", "3": "17:00"})
    assert pairs == ((1, "15:30"), (3, "17:00"))
    assert format_schedule("3=17:00;1=15:30") == "Пн 15:30, Ср 17:00"
    assert schedule_times("1=15:30;3=17:00") == {"1": "15:30", "3": "17:00"}
    assert format_schedule("") == "не сообщено"
    with pytest.raises(ValueError):
        schedule_pairs("1,3", {"1": "15:30"})


def test_t_fr01_07_schedule_requires_time_for_each_selected_day(client, conn, business_id):
    add_direction(client)
    response = client.post("/groups", data={**GROUP, "start_time_3": ""})
    assert response.status_code == 400
    assert "Укажите время начала для дня Ср" in response.text
    assert scalar(conn, "SELECT count(*) FROM study_group") == 0


def test_t_fr01_08_form_hints_calculated_free_seats(client, conn, business_id):
    add_direction(client)
    form = client.get("/groups/new")
    assert form.status_code == 200
    assert 'id="free-hint"' in form.text
    assert "/static/group_form.js" in form.text
    assert 'name="start_time_1"' in form.text
    add_group(client, free_seats="")
    group = get_group(conn, business_id, 1)
    assert group["free_seats"] is None
    page = client.get("/groups")
    assert "Свободно 3" in page.text
    assert "свободные места рассчитаны" in page.text


def test_t_fr01_09_group_inherits_direction_and_can_override(client, conn, business_id):
    add_direction(client)
    direction_id = int(scalar(conn, "SELECT id FROM direction ORDER BY id LIMIT 1"))
    base = {"direction_id": str(direction_id), "weekday": ["1"], "start_time_1": "10:00",
            "capacity": "8", "enrolled": "2", "status": "active"}
    inherited_payload = {**base, "age_group": "", "lesson_format": "", "price_rub": ""}
    override_payload = {**base, "start_time_1": "11:00", "age_group": "7 лет",
                        "lesson_format": "Онлайн", "price_rub": "6000"}
    assert client.post("/groups", data=inherited_payload, follow_redirects=False).status_code == 303
    assert client.post("/groups", data=override_payload, follow_redirects=False).status_code == 303

    inheriting = get_group(conn, business_id, 1)
    assert (inheriting["age_group"], inheriting["lesson_format"], inheriting["price_rub"]) == (
        "6 лет", "Очно", 5000
    )
    assert (inheriting["group_age_group"], inheriting["group_lesson_format"],
            inheriting["group_price_rub"]) == (None, None, None)
    overriding = get_group(conn, business_id, 2)
    assert (overriding["age_group"], overriding["lesson_format"], overriding["price_rub"]) == (
        "7 лет", "Онлайн", 6000
    )

    assert client.post("/directions/1", data={**DIRECTION, "age_group": "8 лет"}).status_code == 200
    assert get_group(conn, business_id, 1)["age_group"] == "8 лет"
    assert get_group(conn, business_id, 2)["age_group"] == "7 лет"

    direction_page = client.get("/directions/1")
    assert 'name="age_group"' in direction_page.text
    form = client.get("/groups/1")
    assert 'name="age_group"' in form.text
    assert "Из направления: возраст 8 лет" in form.text


def test_t_fr01_02_blank_values_stay_unknown_even_if_free_seats_reported(client, conn, business_id):
    add_direction(client)
    add_group(client, capacity="", enrolled="", free_seats="2")
    group = get_group(conn, business_id, 1)
    assert (group["capacity"], group["enrolled"], group["free_seats"], group["data_state"]) == (
        None, None, 2, "unknown"
    )
    page = client.get("/groups")
    assert page.status_code == 200
    assert "<h2>Не сообщено</h2>" in page.text
    assert "Свободно 2" in page.text
    assert "нет групп с достоверными данными" in page.text


def test_t_fr01_03_discrepancy_warns_without_correcting(client, conn, business_id):
    add_direction(client)
    add_group(client, free_seats="1")
    assert "Занято 7 + свободно 1 = 8, вместимость 10" in client.get("/groups").text
    assert "Занято 7 + свободно 1" in client.get("/groups/1").text
    group = get_group(conn, business_id, 1)
    assert (group["capacity"], group["enrolled"], group["free_seats"]) == (10, 7, 1)


def test_t_fr01_04_active_business_isolation(client, conn, business_id, clock):
    add_direction(client)
    add_group(client)
    other_owner = create_owner(conn, "Другой профиль", None, clock.now_iso())
    other = create_business(conn, other_owner, "Другой бизнес", "Тестовый город", clock.now_iso())
    assert list_groups(conn, other) == []
    with pytest.raises(PermissionError):
        get_group(conn, other, 1)
    assert DIRECTION["name"] not in client.get("/groups").text
    assert client.get("/groups/1", follow_redirects=False).headers["location"].endswith("group_not_found")
    assert client.post("/groups/1", data=GROUP, follow_redirects=False).headers["location"].endswith(
        "group_not_found"
    )
    assert client.get("/directions/1", follow_redirects=False).headers["location"].endswith(
        "direction_not_found"
    )
    assert client.post("/groups", data=GROUP).status_code == 400
    assert len(list_groups(conn, business_id)) == 1


def test_t_fr01_05_manual_input_only(client, conn):
    add_direction(client)
    add_group(client)
    paths = ("/groups", "/groups/new", "/groups/1", "/directions/new", "/directions/1")
    for path in paths:
        response = client.get(path)
        assert response.status_code == 200
        assert 'type="file"' not in response.text
        assert "импорт" not in response.text.lower()
    assert client.post("/groups/import").status_code in (404, 422)
    assert scalar(conn, "SELECT source FROM occupancy_snapshot") == "manual"


def test_t_fr01_06_reminder_once_per_moscow_day(client, conn, clock):
    add_direction(client)
    add_group(client)
    before = conn.execute("SELECT * FROM study_group").fetchall()
    snapshots = conn.execute("SELECT * FROM occupancy_snapshot").fetchall()
    banner = "Обновите данные о занятости групп."
    assert banner not in client.get("/groups").text
    for utc_day in (22, 25, 29):  # В 21:00 UTC уже понедельник или четверг в Москве.
        clock.set(datetime(2026, 11, utc_day, 21, tzinfo=timezone.utc))
        first = client.get("/groups")
        assert first.status_code == 200
        assert first.text.count(banner) == 1
        assert first.headers["cache-control"] == "no-store"
        assert banner not in client.get("/groups").text
    clock.set(datetime(2026, 12, 1, 6, tzinfo=timezone.utc))
    assert banner not in client.get("/groups").text
    assert conn.execute("SELECT * FROM study_group").fetchall() == before
    assert conn.execute("SELECT * FROM occupancy_snapshot").fetchall() == snapshots


@pytest.mark.parametrize(
    ("stated", "expected_free", "expected_source"), [(0, 0, "stated"), (None, 3, "calculated")]
)
def test_t_fr02_01_calculates_fill_and_labels_free_seats(stated, expected_free, expected_source):
    load = evaluate_group(10, 7, stated, "actual")
    assert (load.free_seats, load.free_source, load.fill_pct) == (expected_free, expected_source, 70.0)


def test_t_fr02_02_priority_by_free_seats_then_unknown_recruiting():
    overview = build_overview([
        sample(1, None, None, None, "recruiting"),
        sample(2, 10, 7, None),
        sample(3, None, None, 5, "recruiting"),
        sample(4, 10, 10, 0),
    ])
    assert [group["id"] for group in overview["priority"]] == [3, 2, 1]
    assert "Свободно 5" in overview["priority"][0]["basis"]
    assert "Требует уточнения" in overview["priority"][-1]["basis"]
    assert all("2026-11-22" in item["basis"] for item in overview["priority"])


def test_t_fr02_03_only_known_groups_count_in_average():
    overview = build_overview([sample(1, 10, 6, None), sample(2, 4, 0, 4), sample(3, 8, None, None)])
    assert (overview["average_fill_pct"], overview["known_groups"], overview["total_groups"]) == (30, 2, 3)
    assert [item["id"] for item in overview["unknown"]] == [3]


def test_t_fr02_04_updates_and_snapshots_follow_occupancy_changes(client, conn, business_id, clock):
    add_direction(client)
    add_group(client)
    assert "70.0 %" in client.get("/groups").text
    assert "В учёте: не сообщено" in client.get("/groups").text
    assert get_group(conn, business_id, 1)["free_seats"] is None
    assert scalar(conn, "SELECT count(*) FROM occupancy_snapshot") == 1

    clock.set(datetime(2026, 11, 24, 6, tzinfo=timezone.utc))
    updated = {**GROUP, "enrolled": "9"}
    result = client.post("/groups/1", data=updated)
    assert "90.0 %" in result.text
    assert "2026-11-24" in result.text
    assert "повторная запись не выполнялась" in client.post("/groups/1", data=updated).text
    assert client.post("/groups/1", data={**updated, "note": "Тестовая заметка"}).status_code == 200
    assert scalar(conn, "SELECT count(*) FROM occupancy_snapshot") == 2
    assert scalar(conn, "SELECT count(*) FROM tech_log WHERE code = 'occupancy.captured'") == 2

    result = client.post("/groups/1", data={**GROUP, "enrolled": "", "capacity": ""})
    assert "<h2>Не сообщено</h2>" in result.text
    assert scalar(conn, "SELECT count(*) FROM occupancy_snapshot") == 3
    latest = conn.execute("SELECT capacity, enrolled, free_seats FROM occupancy_snapshot ORDER BY id DESC").fetchone()
    assert tuple(latest) == (None, None, None)
    assert "Тестовая заметка" not in scalar(conn, "SELECT group_concat(details_json) FROM tech_log")
