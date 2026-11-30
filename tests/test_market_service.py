"""T-FR07: источники, лимиты и недельная проверка мониторинга (MES-D212–MES-D226)."""

from __future__ import annotations

import httpx
import pytest

from app.domain.market import MarketUrlError
from app.services.business import create_business, create_owner
from app.services.market import (
    MarketError,
    _add_usage,
    add_source,
    delete_source,
    limits,
    list_sources,
    run_weekly,
    set_status,
    suggest_sources_from_html,
    usage,
    week_key,
)
from app.adapters.web_fetch import fetch_text


def _business(conn, clock, name: str = "Тестовый бизнес") -> int:
    owner_id = create_owner(conn, "Владелец", None, clock.now_iso())
    return create_business(conn, owner_id, name, "Севастополь", clock.now_iso(),
                           retention_days=30)


def _transport(routes):
    """Подставной транспорт: routes — словарь path -> функция или ответ."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        action = routes.get(path)
        if action is None:
            return httpx.Response(404)
        return action() if callable(action) else action

    return httpx.MockTransport(handler)


def test_sources_added_by_operator_are_active(conn, clock):
    business_id = _business(conn, clock)
    source_id = add_source(conn, business_id, "https://example.com/news?utm_source=x",
                           now_iso=clock.now_iso())
    rows = list_sources(conn, business_id)
    assert len(rows) == 1
    assert rows[0]["status"] == "active"
    assert rows[0]["url_clean"] == "https://example.com/news"
    assert rows[0]["approved_at"] is not None
    with pytest.raises(MarketError):
        add_source(conn, business_id, "https://example.com/news", now_iso=clock.now_iso())
    with pytest.raises(MarketUrlError):
        add_source(conn, business_id, "example.com", now_iso=clock.now_iso())
    delete_source(conn, business_id, source_id)
    assert list_sources(conn, business_id) == []


def test_discovered_source_requires_approval(conn, clock):
    business_id = _business(conn, clock)
    source_id = add_source(conn, business_id, "https://other.example/page",
                           origin="discovery", now_iso=clock.now_iso())
    assert list_sources(conn, business_id)[0]["status"] == "suggested"
    with pytest.raises(MarketError):
        set_status(conn, business_id, source_id, "paused", clock.now_iso())
    approved = set_status(conn, business_id, source_id, "active", clock.now_iso())
    assert approved["status"] == "active"
    rejected = set_status(conn, business_id, source_id, "rejected", clock.now_iso())
    assert rejected["status"] == "rejected"


def test_suggestions_are_inserted_once(conn, clock):
    business_id = _business(conn, clock)
    html = (
        '<a href="https://one.example/">one</a>'
        '<a href="https://two.example/">two</a>'
        '<a href="https://one.example/">dup</a>'
    )
    assert suggest_sources_from_html(conn, business_id, "https://base.example/", html,
                                     clock.now_iso()) == 2
    assert suggest_sources_from_html(conn, business_id, "https://base.example/", html,
                                     clock.now_iso()) == 0
    statuses = {row["status"] for row in list_sources(conn, business_id)}
    assert statuses == {"suggested"}


def test_week_key_starts_monday_msk(conn, clock):
    assert week_key("2026-11-30T06:00:00+00:00") == "2026-11-30"  # 09:00 MSK, понедельник
    assert week_key("2026-12-06T20:00:00+00:00") == "2026-11-30"  # воскресенье 23:00 MSK
    assert week_key("2026-12-06T21:30:00+00:00") == "2026-12-07"  # уже понедельник MSK


def test_limits_warn_and_stop(conn, clock):
    business_id = _business(conn, clock)
    assert limits(conn, business_id, clock.now_iso())["stop"] is False
    _add_usage(conn, business_id, week_key(clock.now_iso()), sources=8, queries=32, minutes=48)
    warned = limits(conn, business_id, clock.now_iso())
    assert warned["warn"] is True and warned["stop"] is False
    _add_usage(conn, business_id, week_key(clock.now_iso()), sources=2)
    stopped = limits(conn, business_id, clock.now_iso())
    assert stopped["stop"] is True and stopped["stop_reason"] == "sources"


ROBOTS_404 = httpx.Response(404)


def test_run_weekly_success_counts_and_discovers(conn, clock):
    business_id = _business(conn, clock)
    first = add_source(conn, business_id, "https://first.example/news", now_iso=clock.now_iso())
    add_source(conn, business_id, "https://second.example/news", now_iso=clock.now_iso())
    routes = {
        "/robots.txt": ROBOTS_404,
        "/news": lambda: httpx.Response(
            200, text='<a href="https://third.example/page">third</a>',
            headers={"Content-Type": "text/html; charset=utf-8"},
        ),
    }
    result = run_weekly(conn, business_id, now_iso=clock.now_iso(),
                        transport=_transport(routes), minutes=1)
    assert result["ok"] == 2
    assert result["suggested"] == 1
    assert result["stopped"] is False
    used = usage(conn, business_id, clock.now_iso())
    assert used["sources"] == 2
    assert used["queries"] == 4  # robots + страница на каждый источник
    assert used["minutes"] == 1
    row = [item for item in list_sources(conn, business_id) if item["id"] == first][0]
    assert row["last_status"] == "ok"
    assert [item["status"] for item in list_sources(conn, business_id)].count("suggested") == 1


def test_transient_error_is_retried_once(conn, clock):
    business_id = _business(conn, clock)
    add_source(conn, business_id, "https://retry.example/page", now_iso=clock.now_iso())
    calls = {"page": 0}

    def page():
        calls["page"] += 1
        if calls["page"] == 1:
            return httpx.Response(503)
        return httpx.Response(200, text="<html>ok</html>")

    result = run_weekly(conn, business_id, now_iso=clock.now_iso(), minutes=1,
                        transport=_transport({"/robots.txt": ROBOTS_404, "/page": page}))
    assert result["ok"] == 1
    assert calls["page"] == 2
    assert usage(conn, business_id, clock.now_iso())["queries"] == 3


def test_permanent_error_is_not_retried(conn, clock):
    business_id = _business(conn, clock)
    add_source(conn, business_id, "https://gone.example/page", now_iso=clock.now_iso())
    calls = {"page": 0}

    def page():
        calls["page"] += 1
        return httpx.Response(404)

    result = run_weekly(conn, business_id, now_iso=clock.now_iso(), minutes=1,
                        transport=_transport({"/robots.txt": ROBOTS_404, "/page": page}))
    assert result["unavailable"] == 1
    assert calls["page"] == 1
    row = list_sources(conn, business_id)[0]
    assert row["last_status"] == "unavailable"
    assert row["last_error"] == "not_found"


def test_robots_disallow_blocks_page(conn, clock):
    business_id = _business(conn, clock)
    add_source(conn, business_id, "https://blocked.example/private", now_iso=clock.now_iso())
    calls = {"page": 0}

    def page():
        calls["page"] += 1
        return httpx.Response(200, text="secret page text")

    routes = {
        "/robots.txt": lambda: httpx.Response(200, text="User-agent: *\nDisallow: /\n"),
        "/private": page,
    }
    result = run_weekly(conn, business_id, now_iso=clock.now_iso(), minutes=1,
                        transport=_transport(routes))
    assert result["blocked"] == 1
    assert calls["page"] == 0
    assert usage(conn, business_id, clock.now_iso())["queries"] == 1
    assert list_sources(conn, business_id)[0]["last_error"] == "robots_disallow"


def test_limit_reached_prevents_run(conn, clock):
    business_id = _business(conn, clock)
    add_source(conn, business_id, "https://limit.example/", now_iso=clock.now_iso())
    _add_usage(conn, business_id, week_key(clock.now_iso()), sources=10)
    calls = {"any": 0}

    def any_page():
        calls["any"] += 1
        return httpx.Response(200, text="ok")

    result = run_weekly(conn, business_id, now_iso=clock.now_iso(), minutes=1,
                        transport=_transport({"/robots.txt": any_page, "/": any_page}))
    assert result["stopped"] is True
    assert result["stop_reason"] == "sources"
    assert calls["any"] == 0


def test_business_isolation(conn, clock):
    first = _business(conn, clock, name="Первый бизнес")
    second = _business(conn, clock, name="Второй бизнес")
    add_source(conn, first, "https://one.example/", now_iso=clock.now_iso())
    result = run_weekly(conn, second, now_iso=clock.now_iso(), minutes=0,
                        transport=_transport({}))
    assert result["checked"] == 0
    assert list_sources(conn, second) == []
    assert list_sources(conn, first)[0]["last_status"] is None


def test_page_text_not_written_to_journal(conn, clock, journal):
    business_id = _business(conn, clock)
    add_source(conn, business_id, "https://journal.example/page", now_iso=clock.now_iso())
    routes = {
        "/robots.txt": ROBOTS_404,
        "/page": lambda: httpx.Response(200, text="<html>секретный текст страницы</html>"),
    }
    run_weekly(conn, business_id, now_iso=clock.now_iso(), minutes=1, journal=journal,
               transport=_transport(routes))
    messages = " ".join(
        row["message"] for row in conn.execute("SELECT message FROM tech_log")
    )
    assert "market.checked" in {
        row["code"] for row in conn.execute("SELECT code FROM tech_log")
    } or "Проверка источников" in messages
    assert "секретный текст" not in messages
