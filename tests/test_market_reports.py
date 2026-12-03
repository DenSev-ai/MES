"""T-FR07: снимки, изменения, отчёты и хранение мониторинга (MES-D214–MES-D222)."""

from __future__ import annotations

from datetime import timedelta

from app.domain.market import LIMIT_SOURCES
from app.services.ai import AiBlockedPii
from app.services.business import create_business, create_owner
from app.services.market import (
    add_source,
    build_monthly_report,
    build_weekly_report,
    ensure_weekly_report,
    get_report,
    list_reports,
    run_market_monthly,
    run_weekly,
    save_snapshot,
    set_status,
    week_key,
)
from app.services.retention import purge_expired

PAGE_ONE = (
    "<html><body><nav>Меню сайта</nav>"
    "<h1>Группы подготовки</h1>"
    "<p>Открыт набор в группу подготовки к занятиям для детей шести лет.</p>"
    "<p>Занятия проходят два раза в неделю по расписанию клуба.</p>"
    "</body></html>"
)
PAGE_CHANGED = (
    "<html><body><nav>Меню сайта</nav>"
    "<h1>Группы подготовки</h1>"
    "<p>Открыт набор в новую группу для детей семи лет по будним дням.</p>"
    "<p>Добавлено вечернее расписание занятий по вторникам и четвергам.</p>"
    "<p>Стоимость участия указана в разделе документов клуба.</p>"
    "</body></html>"
)


def _business(conn, clock, name: str = "Тестовый бизнес") -> int:
    owner_id = create_owner(conn, "Владелец", None, clock.now_iso())
    return create_business(conn, owner_id, name, "Севастополь", clock.now_iso(),
                           retention_days=30)


def _source(conn, clock, business_id: int) -> int:
    return add_source(conn, business_id, "https://example.com/news", now_iso=clock.now_iso())


def test_snapshot_first_change_and_unchanged(conn, clock):
    business_id = _business(conn, clock)
    source_id = _source(conn, clock, business_id)

    first = save_snapshot(conn, business_id, source_id, "https://example.com/news",
                          PAGE_ONE, clock.now_iso())
    assert first["change_kind"] == "new"
    assert first["observation_id"] is not None
    assert "Меню сайта" not in conn.execute(
        "SELECT clean_text FROM market_snapshot").fetchone()[0]

    same = save_snapshot(conn, business_id, source_id, "https://example.com/news",
                         PAGE_ONE, clock.now_iso())
    assert same["change_kind"] == "unchanged"
    assert same["observation_id"] is None

    changed = save_snapshot(conn, business_id, source_id, "https://example.com/news",
                            PAGE_CHANGED, clock.now_iso())
    assert changed["change_kind"] == "changed"
    assert changed["observation_id"] is not None
    observations = conn.execute("SELECT count(*) FROM market_observation").fetchone()[0]
    assert observations == 2


def test_snapshot_keeps_last_four(conn, clock):
    business_id = _business(conn, clock)
    source_id = _source(conn, clock, business_id)
    for index in range(6):
        html = f"<p>Уникальный абзац номер {index} с достаточной длиной текста.</p>"
        save_snapshot(conn, business_id, source_id, "https://example.com/news",
                      html, clock.now_iso())
    count = conn.execute("SELECT count(*) FROM market_snapshot").fetchone()[0]
    assert count == 4


def test_weekly_report_complete_and_partial(conn, clock):
    business_id = _business(conn, clock, name="БАБА-КЛАВА")
    source_id = _source(conn, clock, business_id)
    save_snapshot(conn, business_id, source_id, "https://example.com/news",
                  PAGE_CHANGED, clock.now_iso())

    report_id = build_weekly_report(
        conn, business_id, period_start="2026-11-16", period_end="2026-11-22",
        now_iso=clock.now_iso(),
    )
    report = get_report(conn, business_id, report_id)
    assert report["kind"] == "weekly"
    assert report["status"] == "complete"
    assert "Изменения:" in report["body"]
    assert "example.com/news" in report["body"]
    assert "требуется проверка оператором" in report["body"]

    conn.execute("UPDATE market_source SET last_status = 'unavailable',"
                 " last_error = 'timeout' WHERE id = ?", (source_id,))
    partial_id = build_weekly_report(
        conn, business_id, period_start="2026-11-16", period_end="2026-11-22",
        now_iso=clock.now_iso(),
    )
    partial = get_report(conn, business_id, partial_id)
    assert partial["status"] == "partial"
    assert "timeout" in (partial["notes"] or "")


def test_weekly_report_ai_blocked_note(conn, clock, monkeypatch):
    business_id = _business(conn, clock)
    source_id = _source(conn, clock, business_id)
    save_snapshot(conn, business_id, source_id, "https://example.com/news",
                  PAGE_CHANGED, clock.now_iso())

    def blocked(*args, **kwargs):
        raise AiBlockedPii("персональные данные")

    monkeypatch.setattr("app.services.market.generate_material_text", blocked)
    report_id = build_weekly_report(
        conn, business_id, period_start="2026-11-16", period_end="2026-11-22",
        now_iso=clock.now_iso(), settings=object(),
    )
    report = get_report(conn, business_id, report_id)
    assert "проверкой персональных данных" in report["body"]


def test_weekly_report_is_separate_for_each_business(conn, clock):
    first_business = _business(conn, clock, name="Первый бизнес")
    second_business = _business(conn, clock, name="Второй бизнес")
    _source(conn, clock, first_business)
    _source(conn, clock, second_business)
    period = {"period_start": "2026-11-16", "period_end": "2026-11-22"}

    first_id, first_created = ensure_weekly_report(
        conn, first_business, **period, now_iso=clock.now_iso()
    )
    second_id, second_created = ensure_weekly_report(
        conn, second_business, **period, now_iso=clock.now_iso()
    )

    assert first_created is True
    assert second_created is True
    assert first_id != second_id
    assert len(list_reports(conn, first_business, kind="weekly")) == 1
    assert len(list_reports(conn, second_business, kind="weekly")) == 1


def test_weekly_report_not_duplicated_after_limit_reached(conn, clock, journal):
    business_id = _business(conn, clock)
    _source(conn, clock, business_id)
    conn.execute(
        "INSERT INTO research_usage (business_id, week_start, sources_used, queries_used,"
        " minutes_used) VALUES (?,?,?,?,?)",
        (business_id, week_key(clock.now_iso()), LIMIT_SOURCES, 0, 0),
    )
    stopped = run_weekly(conn, business_id, now_iso=clock.now_iso(), journal=journal)
    assert stopped["stopped"] is True

    period = {"period_start": "2026-11-16", "period_end": "2026-11-22"}
    first_id, first_created = ensure_weekly_report(
        conn, business_id, **period, now_iso=clock.now_iso(), journal=journal
    )
    second_id, second_created = ensure_weekly_report(
        conn, business_id, **period, now_iso=clock.now_iso(), journal=journal
    )

    assert first_created is True
    assert second_created is False
    assert second_id == first_id
    assert len(list_reports(conn, business_id, kind="weekly")) == 1


def test_monthly_report_and_single_report_per_month(conn, clock, journal):
    business_id = _business(conn, clock)
    source_id = _source(conn, clock, business_id)
    save_snapshot(conn, business_id, source_id, "https://example.com/news",
                  PAGE_CHANGED, clock.now_iso())

    first = run_market_monthly(conn, clock, journal)
    assert first == [business_id]
    monthly = list_reports(conn, business_id, kind="monthly")
    assert len(monthly) == 1
    assert "Обзор рынка Севастополя" in monthly[0]["body"]
    assert "Конкуренты:" in monthly[0]["body"]

    assert run_market_monthly(conn, clock, journal) == []
    assert len(list_reports(conn, business_id, kind="monthly")) == 1


def test_monthly_report_marks_missing_months(conn, clock):
    business_id = _business(conn, clock)
    source_id = _source(conn, clock, business_id)
    save_snapshot(conn, business_id, source_id, "https://example.com/news",
                  PAGE_ONE, clock.now_iso())
    report_id = build_monthly_report(
        conn, business_id, period_start="2026-11-01", period_end="2026-11-30",
        now_iso=clock.now_iso(), missing_months=2,
    )
    report = get_report(conn, business_id, report_id)
    assert "пропущено месяцев: 2" in report["body"]
    assert report["catch_up"] == 1


def test_retention_deletes_old_snapshots_and_observations(conn, clock, journal, settings):
    business_id = _business(conn, clock)
    source_id = _source(conn, clock, business_id)
    old = (clock.now_utc() - timedelta(days=40)).isoformat(timespec="seconds")
    save_snapshot(conn, business_id, source_id, "https://example.com/news", PAGE_ONE, old)

    removed = purge_expired(conn, journal, clock, settings.files_dir)
    assert removed["market_snapshot"] == 1
    assert removed["market_observation"] == 1
    categories = {row["category"] for row in conn.execute("SELECT category FROM deletion_log")}
    assert {"market_snapshot", "market_observation"} <= categories
    assert conn.execute("SELECT count(*) FROM market_snapshot").fetchone()[0] == 0


def test_rejected_source_stays_in_registry(conn, clock):
    business_id = _business(conn, clock)
    source_id = add_source(conn, business_id, "https://other.example/",
                           origin="discovery", now_iso=clock.now_iso())
    set_status(conn, business_id, source_id, "rejected", clock.now_iso())
    rows = conn.execute("SELECT status FROM market_source").fetchall()
    assert [row["status"] for row in rows] == ["rejected"]
