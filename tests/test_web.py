"""Сквозные проверки каркаса: интерфейс, создание бизнеса, копии, состояние."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="mes_web_"))
os.environ["MES_DATA_DIR"] = str(_TMP / "data")
os.environ["MES_BACKUP_DIR"] = str(_TMP / "backup")
os.environ["MES_BACKUP_PASSPHRASE"] = "test-passphrase"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app, settings  # noqa: E402

# Адрес берётся из тех же настроек, по которым проверяется Host (MES-D117):
# прогон не зависит от амбиентного MES_PORT на ПК оператора.
BASE_URL = f"http://{settings.host}:{settings.port}"
TOKEN_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')


@pytest.fixture(scope="module")
def client():
    (_TMP / "backup").mkdir(parents=True, exist_ok=True)
    with TestClient(app, base_url=BASE_URL) as test_client:
        yield test_client


def csrf_token(client: TestClient) -> str:
    """Токен из формы главной страницы (MES-D117)."""
    page = client.get("/")
    assert page.status_code == 200
    match = TOKEN_PATTERN.search(page.text)
    assert match is not None, "На странице нет поля csrf_token"
    return match.group(1)


def test_health_reports_schema_version(client: TestClient):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["schema_version"] == 10


def test_dashboard_renders(client: TestClient):
    response = client.get("/")
    assert response.status_code == 200
    assert "MES — Marketing Engine" in response.text
    assert "Модули" in response.text


def test_business_creation_flow(client: TestClient):
    response = client.post(
        "/businesses",
        data={
            "csrf_token": csrf_token(client),
            "owner_name": "Ольга",
            "owner_contact": "+7 900 111-22-33",
            "name": "БАБА-КЛАВА",
            "city": "Севастополь",
            "activity": "Детские занятия",
            "retention_days": "30",
        },
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert "Бизнес создан" in response.text
    assert "БАБА-КЛАВА" in response.text


def test_inquiries_pages_are_reachable(client: TestClient):
    listing = client.get("/inquiries")
    assert listing.status_code == 200
    assert "Обращения" in listing.text
    form = client.get("/inquiries/new")
    assert form.status_code == 200
    assert "Новое обращение" in form.text


def test_analytics_page_is_reachable(client: TestClient):
    page = client.get("/analytics")
    assert page.status_code == 200
    assert "Аналитика" in page.text
    # Обязательные поля периода размечены так же, как на остальных формах (MES-D202).
    assert 'name="date_from"' in page.text
    assert "data-hint" in page.text
    assert "required" in page.text


def test_market_page_is_reachable(client: TestClient):
    page = client.get("/market")
    assert page.status_code == 200
    assert "мониторинг рынка" in page.text.lower()
    assert 'name="csrf_token"' in page.text
    assert 'name="url"' in page.text
    assert "required" in page.text


def test_market_source_add_requires_csrf(client: TestClient):
    response = client.post("/market/sources", data={"url": "https://example.com/"})
    assert response.status_code == 403


def test_market_source_and_report_flow(client: TestClient):
    added = client.post(
        "/market/sources",
        data={"csrf_token": csrf_token(client),
              "url": "https://example.com/news?utm_source=test"},
        follow_redirects=True,
    )
    assert added.status_code == 200
    assert "Источник добавлен" in added.text
    assert "example.com/news" in added.text

    duplicate = client.post(
        "/market/sources",
        data={"csrf_token": csrf_token(client), "url": "https://example.com/news"},
        follow_redirects=True,
    )
    assert "уже есть" in duplicate.text

    from app.infra.db import connect
    from app.services.market import build_weekly_report

    conn = connect(settings.db_path)
    try:
        business_id = int(conn.execute(
            "SELECT id FROM business ORDER BY id LIMIT 1").fetchone()["id"])
        report_id = build_weekly_report(
            conn, business_id, period_start="2026-11-23", period_end="2026-11-29",
            now_iso="2026-11-30T10:00:00+03:00",
        )
    finally:
        conn.close()

    page = client.get(f"/market/reports/{report_id}")
    assert page.status_code == 200
    assert "Мониторинг конкурентов" in page.text

    download = client.get(f"/market/reports/{report_id}/download")
    assert download.status_code == 200
    assert download.headers["content-type"].startswith("text/plain")
    assert "attachment" in download.headers["content-disposition"]

    checked = client.post(
        f"/market/reports/{report_id}/checked",
        data={"csrf_token": csrf_token(client)},
        follow_redirects=True,
    )
    assert "проверенный" in checked.text


def test_market_weekly_run_does_not_create_duplicate(client: TestClient, monkeypatch):
    """Повторный запуск /market/run за ту же неделю не создаёт второй отчёт."""
    from datetime import date

    from app.domain.market import week_bounds
    from app.infra.clock import clock
    from app.infra.db import connect
    from app.services.business import get_active_business, set_active_business
    from app.services.market import find_report, list_reports

    # Сеть не опрашивается: подменяется только проверка источников.
    monkeypatch.setattr(
        "app.web.market.run_weekly", lambda *args, **kwargs: {"checked": 1}
    )
    conn = connect(settings.db_path)
    previous_active = get_active_business(conn)
    previous_active_id = None if previous_active is None else int(previous_active["id"])
    try:
        # Отдельный бизнес: результат не зависит от порядка тестов модуля.
        created = client.post(
            "/businesses",
            data={
                "csrf_token": csrf_token(client),
                "owner_name": "Владелец проверки дублей",
                "owner_contact": "+7 900 555-66-77",
                "name": "ДУБЛЬ-ОТЧЁТ",
                "city": "Севастополь",
                "activity": "Мониторинг рынка",
                "retention_days": "30",
            },
            follow_redirects=True,
        )
        assert created.status_code == 200
        assert "ДУБЛЬ-ОТЧЁТ" in created.text
        active = get_active_business(conn)
        assert active is not None and active["name"] == "ДУБЛЬ-ОТЧЁТ"
        business_id = int(active["id"])

        # Маршруту /market/run нужен активный источник текущего бизнеса.
        added = client.post(
            "/market/sources",
            data={"csrf_token": csrf_token(client),
                  "url": "https://example.com/duplicate-test"},
            follow_redirects=True,
        )
        assert added.status_code == 200
        assert "Источник добавлен" in added.text

        monday, _sunday = week_bounds(date.fromisoformat(clock.today_iso()))
        period_start = monday.isoformat()

        first = client.post(
            "/market/run", data={"csrf_token": csrf_token(client)}, follow_redirects=True
        )
        assert first.status_code == 200
        assert "недельный отчёт сформирован" in first.text
        first_report = find_report(
            conn, business_id, kind="weekly", period_start=period_start
        )
        assert first_report is not None
        report_id = int(first_report["id"])

        second = client.post(
            "/market/run", data={"csrf_token": csrf_token(client)}, follow_redirects=True
        )
        assert second.status_code == 200
        assert "Отчёт за этот период уже существует" in second.text

        same_period = [
            row for row in list_reports(conn, business_id, kind="weekly")
            if row["period_start"] == period_start
        ]
        assert len(same_period) == 1
        assert int(same_period[0]["id"]) == report_id
    finally:
        # Прежний активный бизнес возвращается: следующие тесты модуля не зависят от этого.
        if previous_active_id is not None:
            set_active_business(conn, previous_active_id, clock.now_iso())
        conn.close()


def test_market_source_can_be_paused_and_resumed(client: TestClient):
    from app.infra.db import connect

    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT id FROM market_source WHERE status = 'active' ORDER BY id LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    source_id = int(row["id"])

    paused = client.post(
        f"/market/sources/{source_id}/pause",
        data={"csrf_token": csrf_token(client)},
        follow_redirects=True,
    )
    assert "Статус источника изменён" in paused.text
    assert "Приостановлен" in paused.text

    resumed = client.post(
        f"/market/sources/{source_id}/resume",
        data={"csrf_token": csrf_token(client)},
        follow_redirects=True,
    )
    assert "Статус источника изменён" in resumed.text


def test_backup_and_restore_check_via_interface(client: TestClient):
    created = client.post(
        "/backup/run", data={"csrf_token": csrf_token(client)}, follow_redirects=True
    )
    assert created.status_code == 200
    assert "Резервная копия создана" in created.text

    verified = client.post(
        "/backup/verify", data={"csrf_token": csrf_token(client)}, follow_redirects=True
    )
    assert verified.status_code == 200
    assert "Проверка восстановления пройдена" in verified.text
