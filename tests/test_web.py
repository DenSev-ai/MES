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
