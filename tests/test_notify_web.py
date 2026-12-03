"""T-FR10-02/T-FR10-03: экран «Требует внимания» и технические отчёты (MES-D241)."""

from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.infra.db import connect
from app.services import notify
from app.web.notify import router as notify_router
from app.web.routes import router as stage1_router
from app.web.security import install_security

TOKEN_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')


@pytest.fixture
def client(settings: Settings, conn) -> TestClient:
    application = FastAPI()
    install_security(application, settings)
    application.state.settings = settings
    application.include_router(stage1_router)
    application.include_router(notify_router)
    with TestClient(
        application, base_url=f"http://127.0.0.1:{settings.port}", follow_redirects=False
    ) as test_client:
        yield test_client


def csrf_token(client: TestClient, path: str = "/notifications") -> str:
    page = client.get(path)
    assert page.status_code == 200
    match = TOKEN_PATTERN.search(page.text)
    assert match is not None, "На странице нет поля csrf_token"
    return match.group(1)


def test_notifications_page_shows_channels_and_attention(client: TestClient, conn, journal, clock):
    notify.raise_urgent(
        conn, journal, clock,
        event_id="backup.error:2026-11-22",
        type="backup.error",
        message="Ошибка при создании резервной копии",
    )
    page = client.get("/notifications")
    assert page.status_code == 200
    assert "Требует внимания" in page.text
    assert "Ошибка при создании резервной копии" in page.text
    assert "не задан" in page.text
    assert "no-store" in page.headers["cache-control"]


def test_post_without_csrf_is_rejected(client: TestClient):
    response = client.post("/notifications/process", data={})
    assert response.status_code == 403


def test_process_now_keeps_urgent_event_in_fallback(client: TestClient, conn, journal, clock):
    notify.raise_urgent(
        conn, journal, clock, event_id="job.failed:x:2026-11-22",
        type="job.failed", message="Сбой задачи",
    )
    token = csrf_token(client)
    response = client.post("/notifications/process", data={"csrf_token": token})
    assert response.status_code == 303
    row = conn.execute("SELECT * FROM notification").fetchone()
    assert row["status"] == notify.STATUS_FALLBACK


def test_manual_retry_requires_explicit_confirmation(client: TestClient, conn, journal, clock):
    notification_id, _ = notify.enqueue(
        conn, event_id="event-retry", type="test.event", severity="urgent",
        channel="telegram", payload={"subject": "Т", "text": "Текст"}, now_iso=clock.now_iso(),
    )
    conn.execute("UPDATE notification SET status = ? WHERE id = ?",
                 (notify.STATUS_UNCERTAIN, notification_id))
    token = csrf_token(client)

    without = client.post(f"/notifications/{notification_id}/retry", data={"csrf_token": token})
    assert without.status_code == 303
    assert conn.execute("SELECT status FROM notification WHERE id = ?",
                        (notification_id,)).fetchone()[0] == notify.STATUS_UNCERTAIN

    with_confirm = client.post(
        f"/notifications/{notification_id}/retry", data={"csrf_token": token, "confirm": "1"}
    )
    assert with_confirm.status_code == 303
    assert conn.execute("SELECT status FROM notification WHERE id = ?",
                        (notification_id,)).fetchone()[0] == notify.STATUS_QUEUED


def test_channel_settings_change_is_recorded_without_values(client: TestClient, conn, journal, clock):
    token = csrf_token(client)
    response = client.post(
        "/notifications/settings",
        data={
            "csrf_token": token,
            "email_enabled": "on",
            "report_weekday": "fri",
            "report_hour": "7",
            "report_minute": "30",
        },
    )
    assert response.status_code == 303
    row = conn.execute("SELECT value FROM setting WHERE key = ?",
                       (notify.SETTING_EMAIL_ENABLED,)).fetchone()
    assert row["value"] == "1"
    keys = {item["key"] for item in conn.execute("SELECT key FROM setting_change")}
    assert notify.SETTING_EMAIL_ENABLED in keys
    assert "job.report.weekly.hour" in keys
    details = [row["details_json"] for row in conn.execute(
        "SELECT details_json FROM tech_log WHERE code = 'settings.updated'"
    )]
    assert details and all("1" not in (item or "") for item in details)


def test_report_pages_and_download(client: TestClient, conn):
    token = csrf_token(client, "/reports")
    response = client.post("/reports/run", data={"csrf_token": token})
    assert response.status_code == 303

    report_id = conn.execute("SELECT id FROM tech_report").fetchone()["id"]
    page = client.get(f"/reports/{report_id}")
    assert page.status_code == 200
    assert "Технический отчёт за период" in page.text
    assert "не отправлен" in page.text

    download = client.get(f"/reports/{report_id}/download")
    assert download.status_code == 200
    assert download.headers["content-type"].startswith("text/plain")
    assert "attachment" in download.headers["content-disposition"]
    assert "еженедельный технический отчёт" in download.text

    again = client.post("/reports/run", data={"csrf_token": csrf_token(client, "/reports")})
    assert again.status_code == 303
    assert conn.execute("SELECT count(*) FROM tech_report").fetchone()[0] == 1


def test_unknown_report_redirects(client: TestClient):
    response = client.get("/reports/999", follow_redirects=False)
    assert response.status_code == 303
    assert "report_not_found" in response.headers["location"]
