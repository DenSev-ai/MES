"""Приёмочные сценарии FR-05: материалы, разрешения и ручные публикации (подэтап 4.1).

Данные только вымышленные (MES-D120); проверки T-FR05-01, 02, 03, 04, 06.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.domain.materials import package_state, restriction_hits
from app.services.business import create_business, create_owner
from app.services.consent import set_mark
from app.services.materials import (
    check_transfer,
    get_material,
    get_package,
    list_publications,
)
from app.web.common import get_conn, get_settings
from app.web.materials import get_clock, router

CHANNEL = "Официальная страница"
TODAY = "2026-11-22"
MATERIAL = {
    "title": "Текст для страницы клуба",
    "channel": CHANNEL,
    "content": "Приглашаем на пробное занятие: группа набирается по расписанию.",
}
PACKAGE = {
    "channel": CHANNEL,
    "audience": "Родители детей 5–7 лет",
    "period_start": "2026-11-20",
    "period_end": "2026-11-30",
    "material_id": ["1"],
}
PUBLICATION = {
    "channel": CHANNEL,
    "published_on": "2026-11-21",
    "published_time": "10:30",
    "note": "Размещено вручную",
}


@pytest.fixture
def business_id(conn, clock):
    owner = create_owner(conn, "Маркетинговый профиль", None, clock.now_iso())
    business = create_business(conn, owner, "Маркетинговый бизнес", "Тестовый город", clock.now_iso())
    # Рекламное согласие отмечено: сценарии 4.1 проверяют механику разрешения,
    # а гейт согласия проверяется отдельно в tests/test_consent.py (FR-08).
    set_mark(
        conn, business, "ads", present=True, marked_by="test", note=None,
        now_iso=clock.now_iso(),
    )
    return business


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


def add_material(client, **changes) -> str:
    response = client.post("/materials", data={**MATERIAL, **changes}, follow_redirects=False)
    assert response.status_code == 303, response.text
    return response.headers["location"]


def approve(client, material_id: int = 1) -> None:
    response = client.post(f"/materials/{material_id}/approve", follow_redirects=False)
    assert response.status_code == 303, response.text


def add_package(client, **changes) -> str:
    response = client.post("/packages", data={**PACKAGE, **changes}, follow_redirects=False)
    assert response.status_code == 303, response.text
    return response.headers["location"]


def activate(client, package_id: int = 1) -> None:
    response = client.post(f"/packages/{package_id}/activate", follow_redirects=False)
    assert response.status_code == 303, response.text


def publish(client, material_id: int = 1, **changes):
    return client.post(
        f"/materials/{material_id}/publications",
        data={**PUBLICATION, **changes},
        follow_redirects=False,
    )


def publications_count(conn) -> int:
    return int(conn.execute("SELECT count(*) FROM material_publication").fetchone()[0])


def test_t_fr05_01_draft_is_created_without_approval(client, conn, business_id):
    location = add_material(client)
    assert location.startswith("/materials/1")

    material = get_material(conn, business_id, 1)
    assert material["status"] == "draft"
    assert material["ai_generated"] == 0
    assert material["title"] == MATERIAL["title"]

    page = client.get("/materials/1")
    assert page.status_code == 200
    assert "Черновик" in page.text
    assert "Утвердить материал" in page.text
    assert MATERIAL["content"] in page.text

    empty = client.post(
        "/materials", data={**MATERIAL, "content": "   "}, follow_redirects=False
    )
    assert empty.status_code == 400
    assert "Текст материала обязателен" in empty.text

    approve(client)
    assert get_material(conn, business_id, 1)["status"] == "approved"

    changed = client.post(
        "/materials/1",
        data={**MATERIAL, "content": "Обновлённый текст приглашения."},
        follow_redirects=False,
    )
    assert changed.status_code == 303
    assert "material_updated_draft" in changed.headers["location"]
    assert get_material(conn, business_id, 1)["status"] == "draft"


def test_t_fr05_02_transfer_blocked_without_active_package(client, conn, business_id):
    add_material(client)
    approve(client)

    check = check_transfer(conn, business_id, 1, channel=CHANNEL, today=TODAY)
    assert check.allowed is False
    assert "ни в одно разрешение" in check.reason

    blocked = publish(client)
    assert blocked.status_code == 400
    assert "не входит ни в одно разрешение" in blocked.text
    assert publications_count(conn) == 0

    add_package(client)
    draft_check = check_transfer(conn, business_id, 1, channel=CHANNEL, today=TODAY)
    assert draft_check.allowed is False
    assert "не активировано" in draft_check.reason

    activate(client)
    allowed = check_transfer(conn, business_id, 1, channel=CHANNEL, today=TODAY)
    assert allowed.allowed is True
    assert allowed.package_id == 1
    assert allowed.package_channel == CHANNEL

    recorded = publish(client)
    assert recorded.status_code == 303
    assert publications_count(conn) == 1

    other_channel = publish(client, channel="Другой канал")
    assert other_channel.status_code == 400
    assert "разрешение оформлено на канал" in other_channel.text
    assert publications_count(conn) == 1


def test_t_fr05_03_package_stops_by_term_and_revocation(client, conn, business_id):
    add_material(client)
    approve(client)
    add_package(client, period_start="2026-11-01", period_end="2026-11-10")
    activate(client)

    expired = check_transfer(conn, business_id, 1, channel=CHANNEL, today=TODAY)
    assert expired.allowed is False
    assert "срок действия истёк" in expired.reason

    listing = client.get("/packages")
    assert listing.status_code == 200
    assert "Срок истёк" in listing.text

    add_package(client, period_start="2026-11-20", period_end="2026-11-30")
    activate(client, 2)
    assert check_transfer(conn, business_id, 1, channel=CHANNEL, today=TODAY).allowed is True

    revoked = client.post("/packages/2/revoke", follow_redirects=False)
    assert revoked.status_code == 303
    assert "package_revoked" in revoked.headers["location"]

    after_revoke = check_transfer(conn, business_id, 1, channel=CHANNEL, today=TODAY)
    assert after_revoke.allowed is False
    assert "отозвано" in after_revoke.reason

    again = client.post("/packages/2/activate", follow_redirects=False)
    assert again.status_code == 400
    assert "только черновик разрешения" in again.text


def test_t_fr05_04_paid_placement_needs_separate_approval(client, conn, business_id):
    add_material(client)
    approve(client)
    add_package(client, paid_placement="1")
    activate(client)

    blocked = check_transfer(conn, business_id, 1, channel=CHANNEL, today=TODAY)
    assert blocked.allowed is False
    assert "MES-D080" in blocked.reason

    page = publish(client)
    assert page.status_code == 400
    assert "Платное размещение запрещено" in page.text
    assert publications_count(conn) == 0

    approved = client.post("/packages/1/paid-approval", follow_redirects=False)
    assert approved.status_code == 303
    assert "paid_approved" in approved.headers["location"]

    assert check_transfer(conn, business_id, 1, channel=CHANNEL, today=TODAY).allowed is True
    assert publish(client).status_code == 303
    assert publications_count(conn) == 1


def test_t_fr05_06_publication_record_confirms_fact_without_extension(client, conn, business_id):
    add_material(client)
    approve(client)
    add_package(client)
    activate(client)

    assert publish(client).status_code == 303
    rows = list_publications(conn, business_id, 1)
    assert len(rows) == 1
    assert rows[0]["channel"] == CHANNEL
    assert (rows[0]["published_on"], rows[0]["published_time"]) == ("2026-11-21", "10:30")
    assert rows[0]["package_id"] == 1
    assert rows[0]["note"] == "Размещено вручную"
    assert get_material(conn, business_id, 1)["status"] == "used"

    package = get_package(conn, business_id, 1)
    assert (package["period_start"], package["period_end"]) == ("2026-11-20", "2026-11-30")
    assert package["status"] == "active"

    page = client.get("/materials/1")
    assert "2026-11-21" in page.text
    assert "Отметить публикацию" in page.text

    add_material(client, title="Второй текст без публикации")
    assert get_material(conn, business_id, 2)["publications_count"] == 0
    listing = client.get("/materials")
    assert "Второй текст без публикации" in listing.text

    bad_date = publish(client, published_on="21.11.2026")
    assert bad_date.status_code == 400
    assert "ГГГГ-ММ-ДД" in bad_date.text
    assert publications_count(conn) == 1


def test_restrictions_and_package_rules(client, conn):
    hits = restriction_hits(
        "Гарантируем набор и лучший результат, лицензия подтверждена."
    )
    assert len({hit.rule for hit in hits}) == 3
    assert restriction_hits("Приглашаем на пробное занятие") == ()

    assert package_state("draft", "2026-11-20", "2026-11-30", TODAY).active is False
    assert package_state("active", "2026-11-20", "2026-11-30", TODAY).active is True
    assert package_state("active", "2026-11-20", "2026-11-22", TODAY).active is True
    assert package_state("active", "2026-11-01", "2026-11-10", TODAY).effective == "expired"
    assert package_state("active", "2026-12-01", "2026-12-10", TODAY).effective == "scheduled"
    assert package_state("revoked", "2026-11-20", "2026-11-30", TODAY).effective == "revoked"

    add_material(client)
    rejected = client.post("/packages", data={**PACKAGE}, follow_redirects=False)
    assert rejected.status_code == 400
    assert "только утверждённые материалы" in rejected.text

    bad_term = client.post(
        "/packages",
        data={**PACKAGE, "period_start": "2026-11-30", "period_end": "2026-11-01"},
        follow_redirects=False,
    )
    assert bad_term.status_code == 400
    assert "раньше даты начала" in bad_term.text


def test_materials_are_isolated_by_business(client, conn, clock, business_id):
    add_material(client)
    approve(client)
    add_package(client)

    owner = create_owner(conn, "Другой профиль", None, clock.now_iso())
    other_business = create_business(
        conn, owner, "Другой бизнес", "Другой город", clock.now_iso()
    )

    with pytest.raises(PermissionError):
        get_material(conn, other_business, 1)
    with pytest.raises(PermissionError):
        get_package(conn, other_business, 1)
    with pytest.raises(PermissionError):
        check_transfer(conn, other_business, 1, channel=CHANNEL, today=TODAY)


