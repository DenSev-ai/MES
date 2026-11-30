"""T-FR06: аналитика цикла, недельные итоги и показатель успеха (MES-D204–MES-D210)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from app.domain.periods import evaluation_window, month_bounds, week_bounds
from app.infra.clock import MSK, FrozenClock
from app.services.analytics import (
    ensure_targets,
    get_sources,
    monthly_checks,
    report,
    run_monthly_checks,
    save_monthly_check,
    set_launch_date,
    set_sources,
    success,
)
from app.services.business import create_business, create_owner
from app.services.retention import purge_expired

# Моменты задаются по Москве: границы недель и месяцев считаются по MSK (MES-D205).
BASE = datetime(2026, 11, 3, 9, 0, tzinfo=MSK)


def _business(conn, clock, name: str = "БАБА-КЛАВА") -> tuple[int, int, int]:
    owner_id = create_owner(conn, "Владелец", None, clock.now_iso())
    business_id = create_business(conn, owner_id, name, "Севастополь", clock.now_iso(),
                                  retention_days=30)
    conn.execute("INSERT INTO direction (business_id, name) VALUES (?, 'Подготовка к школе')",
                 (business_id,))
    conn.execute("INSERT INTO direction (business_id, name) VALUES (?, 'Китайский язык')",
                 (business_id,))
    rows = conn.execute(
        "SELECT id FROM direction WHERE business_id = ? ORDER BY id", (business_id,)
    ).fetchall()
    return business_id, int(rows[0]["id"]), int(rows[1]["id"])


def _group(conn, clock, business_id, direction_id, *, capacity=10, enrolled=7,
           when: datetime | None = None) -> int:
    cursor = conn.execute(
        "INSERT INTO study_group (business_id, direction_id, weekdays, start_time, capacity,"
        " enrolled, free_seats, data_state, status, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (business_id, direction_id, "1,3", "18:50", capacity, enrolled,
         None if capacity is None or enrolled is None else capacity - enrolled,
         "actual" if capacity is not None and enrolled is not None else "unknown",
         "active", (when or BASE).isoformat()),
    )
    return int(cursor.lastrowid)


def _inquiry(conn, business_id, group_id, source: str, when: datetime, status: str = "new") -> int:
    cursor = conn.execute(
        "INSERT INTO inquiry (business_id, group_id, source, parent_name, parent_contact,"
        " child_name, status, created_at, updated_at, last_contact_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?)",
        (business_id, group_id, source, "Родитель", "+7 900 000-00-00", "Ребёнок",
         status, when.isoformat(), when.isoformat(), when.isoformat()),
    )
    inquiry_id = int(cursor.lastrowid)
    conn.execute(
        "INSERT INTO inquiry_event (inquiry_id, type, to_status, occurred_at)"
        " VALUES (?, 'created', 'new', ?)",
        (inquiry_id, when.isoformat()),
    )
    return inquiry_id


def _event(conn, inquiry_id: int, event_type: str, when: datetime,
           from_status: str | None = None, to_status: str | None = None,
           from_group: int | None = None, to_group: int | None = None) -> None:
    conn.execute(
        "INSERT INTO inquiry_event (inquiry_id, type, from_status, to_status, from_group_id,"
        " to_group_id, occurred_at) VALUES (?,?,?,?,?,?,?)",
        (inquiry_id, event_type, from_status, to_status, from_group, to_group, when.isoformat()),
    )


def _period_report(conn, clock, business_id, start: date, end: date, today: date | None = None):
    return report(
        conn, business_id, start=start, end=end,
        today=today or date(2026, 11, 30), now_iso=clock.now_iso(),
    )


def test_totals_match_hand_count(conn, clock):
    business_id, dir_main, _ = _business(conn, clock)
    group_id = _group(conn, clock, business_id, dir_main)
    set_sources(conn, business_id, "ВКонтакте\nСайт", clock.now_iso())

    first = _inquiry(conn, business_id, group_id, "ВКонтакте", BASE)
    _event(conn, first, "in_progress", BASE + timedelta(hours=1), "new", "in_progress")
    _event(conn, first, "trial_scheduled", BASE + timedelta(days=1),
           "in_progress", "trial_scheduled")
    _event(conn, first, "trial_done", BASE + timedelta(days=2), "trial_scheduled", "trial_done")
    _event(conn, first, "enrolled", BASE + timedelta(days=4), "trial_done", "enrolled")
    _event(conn, first, "client", BASE + timedelta(days=5), "enrolled", "client")

    second = _inquiry(conn, business_id, group_id, "Сайт", BASE + timedelta(days=2))
    _event(conn, second, "refused", BASE + timedelta(days=3), "in_progress", "refused")

    third = _inquiry(conn, business_id, group_id, "ВКонтакте", BASE + timedelta(days=9))
    _event(conn, third, "in_progress", BASE + timedelta(days=9, hours=2),
           "new", "in_progress")
    _event(conn, third, "enrolled", BASE + timedelta(days=9, hours=4),
           "in_progress", "enrolled")

    data = _period_report(conn, clock, business_id, date(2026, 11, 1), date(2026, 11, 30))
    assert data["totals"] == {
        "inquiries": 3, "returns": 0, "trials_scheduled": 1, "trials_done": 1,
        "enrollments": 2, "clients": 1, "refusals": 1,
    }
    sources = {item["source"]: item["count"] for item in data["by_source"]}
    assert sources == {"ВКонтакте": 2, "Сайт": 1}
    assert data["completeness"]["sources_configured"] is True


def test_return_counted_in_week_of_return(conn, clock):
    business_id, dir_main, _ = _business(conn, clock)
    group_id = _group(conn, clock, business_id, dir_main)
    inquiry_id = _inquiry(conn, business_id, group_id, "Сайт", BASE)
    _event(conn, inquiry_id, "refused", BASE + timedelta(days=1), "new", "refused")
    _event(conn, inquiry_id, "reopened", BASE + timedelta(days=10), "refused", "in_progress")

    data = _period_report(conn, clock, business_id, date(2026, 11, 1), date(2026, 11, 30))
    assert data["totals"]["inquiries"] == 1
    assert data["totals"]["returns"] == 1
    assert data["totals"]["refusals"] == 1


def test_week_and_month_boundaries(conn, clock):
    # MES-D205: неделя по Москве, воскресенье и понедельник — разные недели.
    assert week_bounds(date(2026, 11, 29)) == ("2026-11-23", "2026-11-29")
    assert week_bounds(date(2026, 11, 30)) == ("2026-11-30", "2026-12-06")
    assert month_bounds(date(2026, 12, 31)) == ("2026-12-01", "2026-12-31")
    assert month_bounds(date(2027, 1, 1)) == ("2027-01-01", "2027-01-31")

    business_id, dir_main, _ = _business(conn, clock)
    group_id = _group(conn, clock, business_id, dir_main)
    sunday = datetime(2026, 11, 29, 23, 59, tzinfo=MSK)
    monday = datetime(2026, 11, 30, 0, 1, tzinfo=MSK)
    _inquiry(conn, business_id, group_id, "Сайт", sunday)
    _inquiry(conn, business_id, group_id, "Сайт", monday)

    data = _period_report(conn, clock, business_id, date(2026, 11, 1), date(2026, 12, 31))
    weeks = {(item["start"], item["end"]) for item in data["weeks"]}
    assert ("2026-11-23", "2026-11-29") in weeks
    assert ("2026-11-30", "2026-12-06") in weeks
    assert data["totals"]["inquiries"] == 2


def test_report_survives_deletion(conn, clock, journal, settings):
    business_id, dir_main, _ = _business(conn, clock)
    group_id = _group(conn, clock, business_id, dir_main)
    old_iso = (clock.now_utc() - timedelta(days=40)).isoformat(timespec="seconds")
    old_day = datetime.fromisoformat(old_iso).astimezone(MSK)
    inquiry_id = _inquiry(conn, business_id, group_id, "Сайт", old_day)
    _event(conn, inquiry_id, "trial_done", old_day + timedelta(hours=2),
           "trial_scheduled", "trial_done")
    _event(conn, inquiry_id, "enrolled", old_day + timedelta(hours=3), "trial_done", "enrolled")
    _event(conn, inquiry_id, "client", old_day + timedelta(hours=4), "enrolled", "client")

    start = old_day.date().replace(day=1)
    end = date.fromisoformat(month_bounds(start)[1])
    before = _period_report(conn, clock, business_id, start, end, today=old_day.date())
    purge_expired(conn, journal, clock, settings.files_dir)
    after = _period_report(conn, clock, business_id, start, end, today=old_day.date())

    assert before["totals"] == after["totals"]
    assert after["totals"]["inquiries"] == 1
    assert after["totals"]["trials_done"] == 1
    assert after["totals"]["enrollments"] == 1
    assert after["totals"]["clients"] == 1
    # Новые итоги помечены версией: неполноты нет (MES-D206).
    assert after["completeness"]["legacy_weeks"] == 0


def test_legacy_aggregates_are_incomplete_not_zero(conn, clock):
    business_id, dir_main, _ = _business(conn, clock)
    _group(conn, clock, business_id, dir_main)
    rows = (
        ("trials_done", "{}", 1),
        ("inquiries_by_source", '{"source": "+7 900 111-22-33"}', 1),
    )
    for metric, dimension, value in rows:
        conn.execute(
            "INSERT INTO anonymized_aggregate (business_id, period_start, period_end, metric,"
            " dimension_json, value, created_at) VALUES (?,?,?,?,?,?,?)",
            (business_id, "2026-10-05", "2026-10-11", metric, dimension, value,
             clock.now_iso()),
        )

    data = _period_report(conn, clock, business_id, date(2026, 10, 1), date(2026, 10, 31))
    assert data["totals"]["trials_done"] == 1
    assert data["totals"]["inquiries"] == 1
    assert data["completeness"]["legacy_weeks"] == 1
    assert any("до этапа 5" in note for note in data["completeness"]["notes"])
    sources = {item["source"]: item["count"] for item in data["by_source"]}
    assert sources == {"[ТЕЛЕФОН]": 1}


def test_group_attribution_uses_history(conn, clock):
    business_id, dir_main, dir_chinese = _business(conn, clock)
    first_group = _group(conn, clock, business_id, dir_main)
    second_group = _group(conn, clock, business_id, dir_chinese)
    inquiry_id = _inquiry(conn, business_id, first_group, "Сайт", BASE)
    _event(conn, inquiry_id, "in_progress", BASE + timedelta(hours=1), "new", "in_progress")
    _event(conn, inquiry_id, "group_changed", BASE + timedelta(days=1),
           from_group=first_group, to_group=second_group)
    _event(conn, inquiry_id, "enrolled", BASE + timedelta(days=2),
           "in_progress", "enrolled")

    data = _period_report(conn, clock, business_id, date(2026, 11, 1), date(2026, 11, 30))
    groups = {item["label"].split(" · ")[0]: dict(item["metrics"]) for item in data["groups"]}
    assert groups["Подготовка к школе"]["Обращения"] == 1
    assert groups["Китайский язык"]["Записи в группы"] == 1
    assert data["completeness"]["unknown_group_events"] == 0


def test_sources_classified_and_masked(conn, clock):
    business_id, dir_main, _ = _business(conn, clock)
    group_id = _group(conn, clock, business_id, dir_main)
    set_sources(conn, business_id, "ВКонтакте\nСайт", clock.now_iso())
    assert get_sources(conn, business_id) == ["ВКонтакте", "Сайт"]
    _inquiry(conn, business_id, group_id, "вконтакте", BASE)
    _inquiry(conn, business_id, group_id, "+7 900 111-22-33", BASE + timedelta(days=1))

    data = _period_report(conn, clock, business_id, date(2026, 11, 1), date(2026, 11, 30))
    sources = {item["source"]: item["count"] for item in data["by_source"]}
    assert sources == {"ВКонтакте": 1, "другое или не указано": 1}
    assert "+7 900 111-22-33" not in str(data)


def test_targets_only_for_target_business(conn, clock):
    other_id, dir_main, _ = _business(conn, clock, name="Другой клуб")
    _group(conn, clock, other_id, dir_main)
    assert ensure_targets(conn, other_id, clock.now_iso()) == []
    other = success(conn, other_id, date(2026, 11, 22))
    assert other["overall"] == "not_configured"
    assert other["target_business"] is False

    business_id, dir_main, _ = _business(conn, clock, name="БАБА-КЛАВА")
    _group(conn, clock, business_id, dir_main)
    rows = {row["code"]: row for row in ensure_targets(conn, business_id, clock.now_iso())}
    assert set(rows) == {"seats_gain_other", "chinese_fill_pct"}
    assert int(rows["seats_gain_other"]["baseline_value"]) == 33
    assert int(rows["seats_gain_other"]["target_value"]) == 45
    assert int(rows["chinese_fill_pct"]["target_value"]) == 70
    summary = success(conn, business_id, date(2026, 11, 22))
    assert summary["overall"] == "awaiting_launch"
    assert summary["target_business"] is True
    assert summary["baseline_known_capacity"] == 67


def test_evaluation_window_two_full_months(conn, clock):
    assert evaluation_window(date(2026, 12, 1)) == (date(2026, 12, 1), date(2027, 1, 31))
    assert evaluation_window(date(2026, 12, 15)) == (date(2027, 1, 1), date(2027, 2, 28))
    assert evaluation_window(date(2026, 11, 30)) == (date(2026, 12, 1), date(2027, 1, 31))


def test_success_uses_confirmed_capacity_only(conn, clock):
    business_id, dir_main, dir_chinese = _business(conn, clock)
    group_id = _group(conn, clock, business_id, dir_main, capacity=60, enrolled=40)
    chinese_id = _group(conn, clock, business_id, dir_chinese, capacity=10, enrolled=8)
    ensure_targets(conn, business_id, clock.now_iso())
    set_launch_date(conn, business_id, "2026-12-01", date(2026, 12, 15), clock.now_iso())

    pending = success(conn, business_id, date(2026, 12, 15))
    assert pending["seats_status"] == "pending"
    assert pending["gain"] == 7
    assert pending["remaining"] == 5
    assert pending["chinese_pct"] == 80
    assert pending["overall"] == "pending"

    conn.execute("UPDATE study_group SET enrolled = 50 WHERE id = ?", (group_id,))
    met = success(conn, business_id, date(2026, 12, 15))
    assert met["seats_status"] == "met"
    assert met["chinese_status"] == "met"
    assert met["overall"] == "met"

    # Без подтверждённой вместимости китайских групп цель не оценивается (MES-D107).
    conn.execute("UPDATE study_group SET capacity = NULL, enrolled = NULL WHERE id = ?",
                 (chinese_id,))
    no_data = success(conn, business_id, date(2026, 12, 15))
    assert no_data["chinese_pct"] is None
    assert no_data["chinese_status"] == "no_data"
    assert no_data["overall"] == "no_data"

    late = success(conn, business_id, date(2027, 2, 1))
    assert late["seats_status"] == "met"
    assert late["overall"] == "no_data"


def test_monthly_check_saved_once_and_catch_up(conn, clock, journal):
    business_id, dir_main, _ = _business(conn, clock)
    _group(conn, clock, business_id, dir_main, capacity=60, enrolled=45)
    ensure_targets(conn, business_id, clock.now_iso())
    set_launch_date(conn, business_id, "2026-11-01", date(2026, 11, 22), clock.now_iso())

    executed = run_monthly_checks(conn, journal, clock)
    assert executed == [business_id]
    checks = monthly_checks(conn, business_id)
    assert len(checks) == 1
    assert checks[0]["period_start"] == "2026-11-01"
    assert checks[0]["snapshot"]["catch_up"] is True
    assert checks[0]["snapshot"]["seats_status"] == "met"
    statuses = {
        row["code"]: row["status"]
        for row in conn.execute("SELECT code, status FROM metric_target WHERE business_id = ?",
                                (business_id,))
    }
    assert statuses == {"seats_gain_other": "met", "chinese_fill_pct": "no_data"}

    assert run_monthly_checks(conn, journal, clock) == []
    assert len(monthly_checks(conn, business_id)) == 1

    clock.set(datetime(2026, 12, 1, 9, 0, tzinfo=MSK))
    assert run_monthly_checks(conn, journal, clock) == [business_id]
    checks = monthly_checks(conn, business_id)
    assert len(checks) == 2
    assert checks[0]["period_start"] == "2026-12-01"
    assert checks[0]["snapshot"]["catch_up"] is False

    manual = save_monthly_check(conn, business_id, date(2026, 11, 22), clock.now_iso(),
                                manual=True)
    assert manual is not None
    checks = monthly_checks(conn, business_id)
    assert len(checks) == 2
    assert any(check["snapshot"].get("manual") for check in checks)
