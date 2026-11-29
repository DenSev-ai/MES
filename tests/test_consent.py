"""Приёмочные сценарии FR-08: отметки согласий, уведомление РКН и фотографии.

Подэтап 4.2; данные только вымышленные (MES-D120). Проверки T-FR08-01–06.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services.business import create_business, create_owner
from app.services.consent import (
    ConsentError,
    ads_check,
    get_mark,
    marks_overview,
    require_rkn,
    rkn_state,
    set_mark,
    set_rkn_confirmation,
)
from app.services.materials import (
    activate_package,
    approve_material,
    create_material,
    create_package,
)
from app.web.common import get_conn, get_settings
from app.web.consent import get_clock, router
from app.web.materials import get_clock as materials_get_clock
from app.web.materials import router as materials_router
from app.web.security import _boundary, _is_multipart, _multipart_token

CHANNEL = "Официальная страница"
TODAY = "2026-11-22"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


@pytest.fixture
def business_id(conn, clock):
    owner = create_owner(conn, "Профиль согласий", None, clock.now_iso())
    return create_business(conn, owner, "Бизнес согласий", "Тестовый город", clock.now_iso())


@pytest.fixture
def client(conn, settings, clock, business_id):
    app = FastAPI()
    app.include_router(router)
    app.include_router(materials_router)
    app.dependency_overrides = {
        get_conn: lambda: conn,
        get_settings: lambda: settings,
        get_clock: lambda: clock,
        materials_get_clock: lambda: clock,
    }
    with TestClient(app) as test_client:
        yield test_client


def allow_rkn(conn, business_id, clock):
    set_rkn_confirmation(
        conn, business_id, confirmed=True, reference="RU-0001", now_iso=clock.now_iso()
    )


def upload_photo(client, **changes):
    data = {
        "child_ref": "K-014",
        "basis": "Согласие законного представителя у владельца",
        "consent_confirmed": "1",
    }
    data.update(changes)
    files = {"file": ("photo.png", PNG, "image/png")}
    data.pop("file", None)
    return client.post("/photos", data=data, files=files, follow_redirects=False)


def test_t_fr08_01_mark_records_purpose_and_datetime(client, conn, business_id):
    page = client.get("/consents")
    assert page.status_code == 200
    assert "Данные родителя" in page.text
    assert "Реестр согласий в MES не ведётся" in page.text

    saved = client.post(
        "/consents/parent_data/mark", data={"note": "Документ у владельца"},
        follow_redirects=False,
    )
    assert saved.status_code == 303
    assert "mark_saved" in saved.headers["location"]

    row = get_mark(conn, business_id, "parent_data")
    assert row is not None
    assert row["has_document"] == 1
    assert row["marked_at"] == "2026-11-22T06:00:00+00:00"
    assert row["marked_by"]

    client.post("/consents/parent_data/mark", data={"note": "Уточнено"}, follow_redirects=False)
    rows = conn.execute(
        "SELECT count(*) FROM consent_mark WHERE business_id = ? AND purpose = 'parent_data'",
        (business_id,),
    ).fetchone()[0]
    assert rows == 1
    assert get_mark(conn, business_id, "parent_data")["note"] == "Уточнено"

    rejected = client.post("/consents/unknown/mark", data={}, follow_redirects=False)
    assert rejected.status_code == 400
    assert "Неизвестная цель" in rejected.text


def test_t_fr08_02_revocation_requires_confirmation_until_new_mark(
    client, conn, business_id, clock
):
    set_mark(conn, business_id, "ads", present=True, marked_by="test", now_iso=clock.now_iso())
    assert ads_check(conn, business_id).allowed is True

    revoked = client.post("/consents/ads/revoke", data={}, follow_redirects=False)
    assert revoked.status_code == 303
    state = ads_check(conn, business_id)
    assert state.state == "revoked"
    assert state.allowed is False
    assert "MES-D173" in state.reason

    confirmed = client.post("/consents/ads/confirm", data={}, follow_redirects=False)
    assert confirmed.status_code == 303
    state = ads_check(conn, business_id)
    assert state.state == "confirmed"
    assert state.allowed is True

    client.post("/consents/ads/revoke", data={}, follow_redirects=False)
    assert get_mark(conn, business_id, "ads")["operator_confirmed_at"] is None
    assert ads_check(conn, business_id).allowed is False

    set_mark(conn, business_id, "ads", present=True, marked_by="test", now_iso=clock.now_iso())
    state = ads_check(conn, business_id)
    assert state.state == "present"
    assert state.allowed is True
    assert get_mark(conn, business_id, "ads")["revoked_marked_at"] is None


def prepare_package(conn, business_id, clock) -> int:
    material_id = create_material(
        conn, business_id, title="Текст для страницы", content="Приглашаем на занятие",
        channel=CHANNEL, now_iso=clock.now_iso(),
    )
    approve_material(conn, business_id, material_id, clock.now_iso())
    package_id = create_package(
        conn, business_id, channel=CHANNEL, period_start="2026-11-20",
        period_end="2026-11-30", material_ids=(material_id,), now_iso=clock.now_iso(),
    )
    activate_package(conn, business_id, package_id, clock.now_iso())
    return material_id


def test_t_fr08_03_publication_blocked_without_ads_consent(client, conn, business_id, clock):
    material_id = prepare_package(conn, business_id, clock)

    blocked = client.post(
        f"/materials/{material_id}/publications",
        data={"channel": CHANNEL, "published_on": "2026-11-21"},
        follow_redirects=False,
    )
    assert blocked.status_code == 400
    assert "Публикация заблокировано" in blocked.text
    assert "Рекламные сообщения" in blocked.text
    assert conn.execute("SELECT count(*) FROM material_publication").fetchone()[0] == 0

    set_mark(conn, business_id, "ads", present=True, marked_by="test", now_iso=clock.now_iso())
    allowed = client.post(
        f"/materials/{material_id}/publications",
        data={"channel": CHANNEL, "published_on": "2026-11-21"},
        follow_redirects=False,
    )
    assert allowed.status_code == 303
    assert conn.execute("SELECT count(*) FROM material_publication").fetchone()[0] == 1


def test_t_fr08_04_photo_requires_confirmed_image_consent(
    client, conn, business_id, clock, settings
):
    allow_rkn(conn, business_id, clock)

    no_consent = upload_photo(client, consent_confirmed="0")
    assert no_consent.status_code == 400
    assert "Загрузка запрещена" in no_consent.text

    no_basis = upload_photo(client, basis="")
    assert no_basis.status_code == 400
    assert "основание" in no_basis.text

    named = upload_photo(client, child_ref="Иван")
    assert named.status_code == 400
    assert "обезличенный номер" in named.text

    not_image = client.post(
        "/photos",
        data={"child_ref": "K-1", "basis": "Основание", "consent_confirmed": "1"},
        files={"file": ("note.txt", b"hello", "text/plain")},
        follow_redirects=False,
    )
    assert not_image.status_code == 400
    assert "JPEG и PNG" in not_image.text
    assert conn.execute("SELECT count(*) FROM photo").fetchone()[0] == 0

    saved = upload_photo(client)
    assert saved.status_code == 303
    photo = conn.execute("SELECT * FROM photo").fetchone()
    assert photo["mime_type"] == "image/png"
    assert photo["file_path"].startswith("photos/")
    assert (settings.files_dir / photo["file_path"]).exists()
    consent = conn.execute("SELECT * FROM image_consent").fetchone()
    assert consent["confirmed"] == 1
    assert consent["confirmed_by"]
    assert consent["child_ref"] == "K-014"


def test_t_fr08_05_processing_blocked_without_rkn_confirmation(client, conn, business_id, clock):
    assert rkn_state(conn, business_id)["confirmed"] is False
    with pytest.raises(ConsentError):
        require_rkn(conn, business_id)

    blocked = upload_photo(client)
    assert blocked.status_code == 400
    assert "Роскомнадзора" in blocked.text
    assert conn.execute("SELECT count(*) FROM photo").fetchone()[0] == 0

    saved = client.post(
        "/consents/rkn", data={"confirmed": "1", "reference": "RU-77"}, follow_redirects=False
    )
    assert saved.status_code == 303
    state = rkn_state(conn, business_id)
    assert state["confirmed"] is True
    assert state["reference"] == "RU-77"
    assert upload_photo(client).status_code == 303

    cleared = client.post(
        "/consents/rkn", data={"confirmed": "0"}, follow_redirects=False
    )
    assert cleared.status_code == 303
    assert rkn_state(conn, business_id)["confirmed"] is False


def test_t_fr08_06_no_scans_or_personal_data_in_marks(client, conn, business_id):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(consent_mark)")}
    assert columns == {
        "id", "business_id", "purpose", "has_document", "marked_at", "marked_by",
        "revoked_marked_at", "operator_confirmed_at", "note", "updated_at",
    }
    assert not columns & {"body", "version", "text", "file_path", "scan", "parent_name",
                          "child_name", "parent_contact"}

    items = marks_overview(conn, business_id)
    assert [item["purpose"] for item in items] == [
        "parent_data", "child_data", "photo", "ads", "processing_order",
    ]

    page = client.get("/consents")
    assert page.status_code == 200
    assert 'type="file"' not in page.text
    assert "multipart/form-data" not in page.text


def test_legal_consequences_and_references_are_shown_for_each_purpose(
    client, conn, business_id
):
    """MES-D198: под статусом каждой цели — последствие, наказание и ссылки на нормы."""
    page = client.get("/consents")
    html = page.text

    assert html.count("Без согласия:") == 5
    assert html.count("Наказание:") >= 6  # пять целей и блок уведомления РКН
    assert html.count("Основание:") >= 6

    for norm in (
        "ст. 152.1 ГК РФ",
        "ст. 18 38-ФЗ",
        "ч. 3 ст. 6 152-ФЗ",
        "ч. 1 ст. 13.11 КоАП РФ",
        "ст. 22 152-ФЗ",
    ):
        assert norm in html

    for money in ("10 000–15 000 ₽", "150 000–300 000 ₽", "100 000–500 000 ₽",
                  "300 000–1 000 000 ₽", "100 000–300 000 ₽"):
        assert money in html

    # Решение пользователя: должностные лица в интерфейсе не упоминаются (MES-D199).
    for removed in ("должностным лицам", "должностных лиц", "50 000–100 000 ₽",
                    "4 000–20 000 ₽", "20 000–100 000 ₽"):
        assert removed not in html

    for link in (
        "cons_doc_LAW_5142",
        "cons_doc_LAW_58968",
        "cons_doc_LAW_61801",
        "cons_doc_LAW_34661",
    ):
        assert link in html
    assert 'rel="noopener noreferrer"' in html
    assert "перед применением сверяйте" in html


def test_block_message_contains_consequence_and_norms(client, conn, business_id, clock):
    """Требование 4: отказ содержит последствие и нормы, а не только причину."""
    material_id = prepare_package(conn, business_id, clock)
    blocked = client.post(
        f"/materials/{material_id}/publications",
        data={"channel": CHANNEL, "published_on": "2026-11-21"},
        follow_redirects=False,
    )
    assert blocked.status_code == 400
    assert "Публикация заблокировано" in blocked.text
    assert "ст. 18 38-ФЗ" in blocked.text
    assert "Рекламное сообщение или публикация по каналу блокируется" in blocked.text



def test_multipart_csrf_token_is_read_from_form_field():
    boundary = "----MESBoundary123"
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"csrf_token\"\r\n\r\nabc123\r\n"
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"p.png\"\r\n"
        "Content-Type: image/png\r\n\r\n"
    ).encode("utf-8") + PNG + f"\r\n--{boundary}--\r\n".encode("utf-8")
    content_type = f"multipart/form-data; boundary={boundary}"

    assert _is_multipart(content_type) is True
    assert _is_multipart("application/x-www-form-urlencoded") is False
    assert _boundary(content_type) == boundary
    assert _multipart_token(body, boundary) == "abc123"
    assert _multipart_token(body.replace(b'name="csrf_token"', b'name="other"'), boundary) == ""
    assert _multipart_token(body, "") == ""


