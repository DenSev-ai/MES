"""T-FR07: расписание мониторинга и догоняющий запуск (MES-D219)."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from app.adapters.web_fetch import FetchResult
from app.infra.clock import MSK
from app.scheduler import catch_up, planned_times, weekly_planned
from app.services.business import create_business, create_owner
from app.services.market import (
    add_source,
    list_reports,
    list_sources,
    run_market_weekly,
)

MONDAY_1005 = datetime(2026, 11, 30, 7, 5, tzinfo=timezone.utc)  # 10:05 MSK, понедельник


def _business(conn, clock) -> int:
    owner_id = create_owner(conn, "Владелец", None, clock.now_iso())
    return create_business(conn, owner_id, "Тестовый бизнес", "Севастополь",
                           clock.now_iso(), retention_days=30)


def _transport():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, text="<html>page</html>")

    return httpx.MockTransport(handler)


def test_weekly_planned_is_monday_1000():
    assert weekly_planned(datetime(2026, 11, 30, 9, 0, tzinfo=MSK)).isoformat() == (
        "2026-11-23T10:00:00+03:00"
    )
    assert weekly_planned(datetime(2026, 11, 30, 11, 0, tzinfo=MSK)).isoformat() == (
        "2026-11-30T10:00:00+03:00"
    )


def test_planned_times_include_weekly_market():
    entries = {item["id"]: item for item in planned_times(datetime(2026, 11, 30, 9, 0, tzinfo=MSK))}
    assert "job.market.weekly" in entries
    assert entries["job.market.weekly"]["next_run"].startswith("2026-11-30T10:00")


def test_weekly_catch_up_runs_once(conn, settings, journal, clock):
    clock.set(MONDAY_1005)
    business_id = _business(conn, clock)
    add_source(conn, business_id, "https://example.com/news", now_iso=clock.now_iso())

    executed = catch_up(conn, settings, journal, clock, market_transport=_transport())

    assert "job.market.weekly" in executed
    row = list_sources(conn, business_id)[0]
    assert row["last_status"] == "ok"
    assert row["last_checked_at"] == clock.now_iso()
    assert list_reports(conn, business_id, kind="weekly")

    second = catch_up(conn, settings, journal, clock, market_transport=_transport())
    assert "job.market.weekly" not in second


def test_weekly_run_twice_creates_single_report(conn, settings, journal, clock):
    business_id = _business(conn, clock)
    add_source(conn, business_id, "https://example.com/news", now_iso=clock.now_iso())

    assert run_market_weekly(conn, clock, journal, transport=_transport()) == [business_id]
    assert run_market_weekly(conn, clock, journal, transport=_transport()) == [business_id]

    weekly = list_reports(conn, business_id, kind="weekly")
    assert len(weekly) == 1
    assert weekly[0]["period_start"] == "2026-11-16"


def test_monthly_catch_up_creates_single_report(conn, settings, journal, clock):
    clock.set(datetime(2026, 11, 1, 8, 5, tzinfo=timezone.utc))  # 11:05 MSK, 1 ноября
    business_id = _business(conn, clock)
    add_source(conn, business_id, "https://example.com/news", now_iso=clock.now_iso())

    executed = catch_up(conn, settings, journal, clock, market_transport=_transport())
    assert "job.market.monthly" in executed
    monthly = list_reports(conn, business_id, kind="monthly")
    assert len(monthly) == 1
    assert monthly[0]["period_start"] == "2026-11-01"

    second = catch_up(conn, settings, journal, clock, market_transport=_transport())
    assert "job.market.monthly" not in second
    assert len(list_reports(conn, business_id, kind="monthly")) == 1
