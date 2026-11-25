"""Сквозные проверки каркаса: интерфейс, создание бизнеса, копии, состояние."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest

_TMP = Path(tempfile.mkdtemp(prefix="mes_web_"))
os.environ["MES_DATA_DIR"] = str(_TMP / "data")
os.environ["MES_BACKUP_DIR"] = str(_TMP / "backup")
os.environ["MES_BACKUP_PASSPHRASE"] = "test-passphrase"

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    (_TMP / "backup").mkdir(parents=True, exist_ok=True)
    with TestClient(app) as test_client:
        yield test_client


def test_health_reports_schema_version(client: TestClient):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json()["schema_version"] == 3


def test_dashboard_renders(client: TestClient):
    response = client.get("/")
    assert response.status_code == 200
    assert "MES — Marketing Engine" in response.text
    assert "Модули" in response.text


def test_business_creation_flow(client: TestClient):
    response = client.post(
        "/businesses",
        data={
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


def test_backup_and_restore_check_via_interface(client: TestClient):
    created = client.post("/backup/run", follow_redirects=True)
    assert created.status_code == 200
    assert "Резервная копия создана" in created.text

    verified = client.post("/backup/verify", follow_redirects=True)
    assert verified.status_code == 200
    assert "Проверка восстановления пройдена" in verified.text
