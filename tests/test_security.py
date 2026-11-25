"""T-NFR04-02, T-NFR04-03: защита локального интерфейса (MES-D117, MES-D156).

Проверки идут через те же маршруты этапов 1–3 с подключённым middleware,
поэтому подтверждают единое применение защиты ко всем POST.
"""

from __future__ import annotations

import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.web.groups import router as groups_router
from app.web.inquiries import router as inquiries_router
from app.web.routes import router as stage1_router
from app.web.security import (
    CSRF_FIELD,
    CSRF_TTL_SECONDS,
    SESSION_COOKIE,
    csrf_token_valid,
    install_security,
    make_csrf_token,
)

TOKEN_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
SIGNATURE_LENGTH = 64


@pytest.fixture
def base_url(settings: Settings) -> str:
    return f"http://127.0.0.1:{settings.port}"


@pytest.fixture
def secured_app(settings: Settings, conn):
    application = FastAPI()
    install_security(application, settings)
    application.state.settings = settings
    application.include_router(stage1_router)
    application.include_router(groups_router)
    application.include_router(inquiries_router)
    return application


@pytest.fixture
def client(secured_app: FastAPI, base_url: str):
    with TestClient(secured_app, base_url=base_url) as test_client:
        yield test_client


def csrf_token(client: TestClient) -> str:
    page = client.get("/")
    assert page.status_code == 200
    match = TOKEN_PATTERN.search(page.text)
    assert match is not None, "На странице нет поля csrf_token"
    return match.group(1)


def post_paths(app: FastAPI) -> list[str]:
    paths: set[str] = set()
    for route in app.routes:
        methods = getattr(route, "methods", None) or set()
        if "POST" in methods:
            paths.add(re.sub(r"\{[^}]+\}", "1", route.path))
    return sorted(paths)


def test_token_is_signed_for_session_and_expires():
    secret = b"test-secret"
    token = make_csrf_token("session", secret, now=1_000_000)
    assert csrf_token_valid(token, "session", secret, now=1_000_000)
    assert not csrf_token_valid(token, "other-session", secret, now=1_000_000)
    assert not csrf_token_valid(
        token, "session", secret, now=1_000_000 + CSRF_TTL_SECONDS + 1
    )
    issued, nonce, signature = token.split(".")
    forged = f"{issued}.{nonce}.{'0' * SIGNATURE_LENGTH}"
    assert not csrf_token_valid(forged, "session", secret, now=1_000_000)
    assert not csrf_token_valid("", "session", secret, now=1_000_000)
    assert not csrf_token_valid(None, "session", secret, now=1_000_000)


def test_get_page_sets_session_cookie_and_token(client: TestClient):
    page = client.get("/")
    assert page.status_code == 200
    cookie = page.headers.get("set-cookie", "")
    assert SESSION_COOKIE in cookie
    assert "HttpOnly" in cookie
    assert "samesite=strict" in cookie.lower()
    token = TOKEN_PATTERN.search(page.text)
    assert token is not None
    assert f"{CSRF_FIELD}={token.group(1)}" not in page.text  # токен не в URL


def test_post_without_token_is_rejected(client: TestClient, conn):
    before = conn.execute("SELECT count(*) FROM business").fetchone()[0]
    response = client.post("/businesses", data={"owner_name": "Без токена"})
    assert response.status_code == 403
    assert "Обновите страницу" in response.text
    after = conn.execute("SELECT count(*) FROM business").fetchone()[0]
    assert after == before, "POST без токена не должен менять данные"


def test_post_with_foreign_token_is_rejected(base_url: str, secured_app: FastAPI):
    with TestClient(secured_app, base_url=base_url) as first:
        with TestClient(secured_app, base_url=base_url) as second:
            foreign = csrf_token(first)
            second.get("/")  # своя сессия и куки
            response = second.post(
                "/businesses", data={CSRF_FIELD: foreign, "owner_name": "Чужой токен"}
            )
    assert response.status_code == 403


def test_post_with_tampered_token_is_rejected(client: TestClient):
    token = csrf_token(client)
    issued, nonce, signature = token.split(".")
    bad_signature = ("1" if signature[0] == "0" else "0") + signature[1:]
    response = client.post(
        "/businesses",
        data={CSRF_FIELD: f"{issued}.{nonce}.{bad_signature}", "owner_name": "Подделка"},
    )
    assert response.status_code == 403


def test_wrong_host_is_rejected(client: TestClient):
    response = client.get("/", headers={"host": "evil.example"})
    assert response.status_code == 400
    assert "Недопустимый Host" in response.text


def test_wrong_origin_is_rejected(client: TestClient, conn):
    token = csrf_token(client)
    before = conn.execute("SELECT count(*) FROM business").fetchone()[0]
    response = client.post(
        "/businesses",
        data={CSRF_FIELD: token, "owner_name": "Чужой Origin"},
        headers={"origin": "http://evil.example"},
    )
    assert response.status_code == 403
    assert "Origin" in response.text
    after = conn.execute("SELECT count(*) FROM business").fetchone()[0]
    assert after == before


def test_origin_with_other_port_is_rejected(client: TestClient):
    token = csrf_token(client)
    response = client.post(
        "/businesses",
        data={CSRF_FIELD: token, "owner_name": "Другой порт"},
        headers={"origin": "http://127.0.0.1:9999"},
    )
    assert response.status_code == 403


def test_correct_post_with_token_and_origin_passes(client: TestClient, conn, base_url: str):
    token = csrf_token(client)
    response = client.post(
        "/businesses",
        data={
            CSRF_FIELD: token,
            "owner_name": "Корректная форма",
            "name": "Учебный бизнес",
            "city": "Тестовый город",
            "activity": "Детские занятия",
            "retention_days": "30",
        },
        headers={"origin": base_url},
        follow_redirects=False,
    )
    assert response.status_code == 303
    stored = conn.execute("SELECT count(*) FROM business").fetchone()[0]
    assert stored == 1
    assert token not in response.headers.get("location", "")


def test_security_headers_on_pages(client: TestClient):
    page = client.get("/")
    assert page.headers["x-frame-options"] == "DENY"
    csp = page.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp
    assert page.headers["x-content-type-options"] == "nosniff"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert page.headers["cache-control"] == "no-store"


def test_security_headers_on_rejected_request(client: TestClient):
    response = client.post("/businesses", data={})
    assert response.status_code == 403
    assert response.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"


def test_every_post_route_requires_token(client: TestClient, secured_app: FastAPI):
    paths = post_paths(secured_app)
    expected = {
        "/businesses",
        "/businesses/1/select",
        "/backup/run",
        "/backup/verify",
        "/directions",
        "/directions/1",
        "/groups",
        "/groups/1",
        "/inquiries",
        "/inquiries/settings",
        "/inquiries/1/action",
        "/inquiries/1/group",
        "/inquiries/1/next-action",
        "/inquiries/1/contacts",
        "/inquiries/1/contacts/1/approve",
        "/inquiries/1/contacts/1/cancel",
        "/inquiries/1/contacts/1/execute",
    }
    assert expected <= set(paths), sorted(expected - set(paths))
    for path in paths:
        response = client.post(path, data={"action": "start"})
        assert response.status_code == 403, path
        assert "Обновите страницу" in response.text, path


def test_rejections_are_logged_without_token_or_personal_data(
    client: TestClient, conn, settings: Settings
):
    token = csrf_token(client)
    response = client.post(
        "/inquiries",
        data={CSRF_FIELD: token, "parent_name": "Не должно попасть в журнал"},
        headers={"origin": "http://evil.example"},
    )
    assert response.status_code == 403
    row = conn.execute(
        "SELECT code, details_json FROM tech_log WHERE code = 'security.origin_rejected'"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    details = row["details_json"] or ""
    assert token not in details
    assert "Не должно попасть в журнал" not in details
    assert "POST" in details


def test_token_is_not_stored_in_database_or_logs(client: TestClient, conn, settings: Settings):
    token = csrf_token(client)
    response = client.post(
        "/businesses",
        data={
            CSRF_FIELD: token,
            "owner_name": "Проверка хранения",
            "name": "Бизнес без токена в базе",
            "city": "Тестовый город",
            "retention_days": "30",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    dump = "\n".join(conn.iterdump())
    assert token not in dump
    log_file = settings.logs_dir / "mes.log"
    if log_file.exists():
        assert token not in log_file.read_text(encoding="utf-8")


def test_origin_with_trailing_slash_is_accepted(client: TestClient, base_url: str):
    token = csrf_token(client)
    response = client.post(
        "/businesses",
        data={
            CSRF_FIELD: token,
            "owner_name": "Origin со слэшем",
            "name": "Бизнес со слэшем",
            "city": "Тестовый город",
            "retention_days": "30",
        },
        headers={"origin": base_url + "/"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def test_null_origin_is_accepted_for_same_origin_form(client: TestClient):
    """Chromium обнуляет Origin при Referrer-Policy: no-referrer (MES-D117)."""
    token = csrf_token(client)
    response = client.post(
        "/businesses",
        data={
            CSRF_FIELD: token,
            "owner_name": "Нулевой Origin",
            "name": "Бизнес null",
            "city": "Тестовый город",
            "retention_days": "30",
        },
        headers={"origin": "null"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def test_null_origin_with_same_origin_fetch_is_accepted(client: TestClient):
    token = csrf_token(client)
    response = client.post(
        "/businesses",
        data={
            CSRF_FIELD: token,
            "owner_name": "Same origin",
            "name": "Бизнес sec-fetch",
            "city": "Тестовый город",
            "retention_days": "30",
        },
        headers={"origin": "null", "sec-fetch-site": "same-origin"},
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text


def test_null_origin_with_cross_site_fetch_is_rejected(client: TestClient):
    token = csrf_token(client)
    response = client.post(
        "/businesses",
        data={CSRF_FIELD: token, "owner_name": "Кросс-сайт"},
        headers={"origin": "null", "sec-fetch-site": "cross-site"},
    )
    assert response.status_code == 403


def test_origin_with_query_or_foreign_host_is_rejected(client: TestClient, base_url: str):
    token = csrf_token(client)
    for origin in (base_url + "/?next=1", "http://localhost:8765", "https://127.0.0.1:8765"):
        response = client.post(
            "/businesses",
            data={CSRF_FIELD: token, "owner_name": "Чужой Origin"},
            headers={"origin": origin},
        )
        assert response.status_code == 403, origin


def test_origin_rejection_records_origin_without_token(client: TestClient, conn):
    token = csrf_token(client)
    client.post(
        "/businesses",
        data={CSRF_FIELD: token, "owner_name": "Диагностика"},
        headers={"origin": "http://evil.example/"},
    )
    row = conn.execute(
        "SELECT details_json FROM tech_log WHERE code = 'security.origin_rejected'"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    assert row is not None
    details = row["details_json"] or ""
    assert "evil.example" in details
    assert token not in details
