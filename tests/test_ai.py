"""Проверки ИИ-подэтапа 4.3: обезличивание, проверка ПД, лимит и ошибки провайдера.

Данные вымышленные (MES-D120); проверки T-FR05-05, T-FR05-07, T-NFR03-01, T-NFR03-02
и поведения MES-D181–MES-D194.
"""

from __future__ import annotations

import json

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.ai_openrouter import AiTransportError, generate
from app.domain.ai import (
    STATUS_CLEAN,
    STATUS_PII,
    STATUS_UNCERTAIN,
    anonymize,
    budget_state,
    build_prompt,
    scan,
)
from app.services import ai as ai_service
from app.services.business import create_business, create_owner
from app.services.materials import approve_material, create_material, get_material
from app.infra.secrets import SecretStore
from app.web.ai import get_clock as ai_clock
from app.web.ai import router as ai_router
from app.web.common import get_conn, get_settings
from app.web.materials import get_clock as materials_clock
from app.web.materials import router as materials_router

KEY = "test-openrouter-key"


@pytest.fixture
def business_id(conn, clock, settings):
    SecretStore(settings.secrets_path).set("openrouter_api_key", KEY)
    owner = create_owner(conn, "ИИ-профиль", None, clock.now_iso())
    return create_business(conn, owner, "Бизнес ИИ", "Тестовый город", clock.now_iso())


@pytest.fixture
def material_id(conn, clock, business_id):
    return create_material(
        conn, business_id, title="Текст для страницы", content="Черновик",
        channel="Официальная страница", now_iso=clock.now_iso(),
    )


@pytest.fixture
def client(conn, settings, clock, business_id):
    app = FastAPI()
    app.include_router(ai_router)
    app.include_router(materials_router)
    app.dependency_overrides = {
        get_conn: lambda: conn,
        get_settings: lambda: settings,
        ai_clock: lambda: clock,
        materials_clock: lambda: clock,
    }
    with TestClient(app) as test_client:
        yield test_client


def fake_answer(calls: list[dict]):
    """Подменяет вызов адаптера и запоминает переданный payload."""

    def _fake(*, api_key, model, prompt, base_url, timeout=60.0, transport=None):
        calls.append({"api_key": api_key, "model": model, "prompt": prompt, "base_url": base_url})
        return ai_service_generate_result()

    return _fake


def ai_service_generate_result():
    from app.adapters.ai_openrouter import AiResult

    return AiResult(
        text="Готовый текст для публикации.", model="deepseek/deepseek-v4.1-flash-1017",
        tokens_in=120, tokens_out=240, cost_usd=0.0004,
    )


def db_text(conn) -> str:
    parts: list[str] = []
    for table, column in (
        ("tech_log", "message"),
        ("tech_log", "details_json"),
        ("ai_operation", "error_code"),
        ("ai_operation", "purpose"),
    ):
        for row in conn.execute(f"SELECT {column} FROM {table}"):
            if row[0]:
                parts.append(str(row[0]))
    return "\n".join(parts)


def test_adapter_sends_only_anonymized_payload_and_reads_cost():
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(
            200,
            json={
                "model": "deepseek/deepseek-v4.1-flash-1017",
                "choices": [{"message": {"content": "Ответ модели"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 20, "cost": 0.0012},
            },
        )

    task = "Напиши текст. Телефон +7 900 123-45-67, почта test@example.com."
    prompt = build_prompt(anonymize(task))
    result = generate(
        api_key=KEY, model="deepseek/deepseek-v4.1-flash-1017", prompt=prompt,
        base_url="https://openrouter.ai/api/v1", transport=httpx.MockTransport(handler),
    )

    assert result.text == "Ответ модели"
    assert result.cost_usd == pytest.approx(0.0012)
    assert len(captured) == 1
    body = json.loads(captured[0].content.decode("utf-8"))
    sent = body["messages"][0]["content"]
    assert "900 123-45-67" not in sent
    assert "test@example.com" not in sent
    assert "[ТЕЛЕФОН]" in sent and "[EMAIL]" in sent
    assert captured[0].headers["authorization"] == f"Bearer {KEY}"


def test_adapter_maps_403_to_stop_without_retries():
    calls = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["count"] += 1
        return httpx.Response(403, json={"error": {"message": "forbidden"}})

    with pytest.raises(AiTransportError) as exc:
        generate(
            api_key=KEY, model="m", prompt="p", base_url="https://openrouter.ai/api/v1",
            transport=httpx.MockTransport(handler),
        )
    assert exc.value.code == "provider_403"
    assert calls["count"] == 1


def test_scan_and_budget_rules():
    assert scan("Приглашаем на пробное занятие") .status == STATUS_CLEAN
    assert scan("Школа №5, класс 3, преподаватель") .status == STATUS_PII
    assert scan("Иванов Иван Иванович") .status == STATUS_UNCERTAIN
    assert anonymize("звоните +7 900 123-45-67") == "звоните [ТЕЛЕФОН]"

    ok = budget_state(1.0, 3.0)
    assert ok.allowed and not ok.warning
    near = budget_state(2.5, 3.0)
    assert near.allowed and near.warning
    stop = budget_state(3.0, 3.0)
    assert not stop.allowed and "исчерпан" in stop.reason


def test_key_is_imported_from_env_once(settings, monkeypatch, tmp_path):
    monkeypatch.setenv("OPENROUTER_API_KEY", "env-key-value")
    assert ai_service.ensure_key_import(settings) is True
    assert SecretStore(settings.secrets_path).get("openrouter_api_key") == "env-key-value"
    assert ai_service.ensure_key_import(settings) is False


def test_key_is_imported_from_dotenv_file(settings, monkeypatch, tmp_path):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# комментарий\nOPENROUTER_API_KEY=dotenv-key\nMES_AI_MODEL=test/model\n",
        encoding="utf-8",
    )
    assert ai_service.ensure_key_import(settings, env_path=env_file) is True
    assert SecretStore(settings.secrets_path).get("openrouter_api_key") == "dotenv-key"
    assert ai_service.ensure_key_import(settings, env_path=env_file) is False


def test_t_fr05_07_and_nfr03_01_prompt_has_restrictions_and_anonymized_text(
    client, conn, clock, business_id, material_id, monkeypatch
):
    calls: list[dict] = []
    monkeypatch.setattr(ai_service, "generate", fake_answer(calls))

    page = client.post(
        f"/materials/{material_id}/generate",
        data={"task": "Подготовь текст, телефон +7 900 123-45-67, почта test@example.com"},
        follow_redirects=False,
    )
    assert page.status_code == 200
    assert "Готовый текст для публикации." in page.text
    assert "Ок, вставить в материал" in page.text

    assert len(calls) == 1
    prompt = calls[0]["prompt"]
    for rule in (
        "Без гарантий результата или набора группы",
        "Без неподтверждённых заявлений о превосходстве",
        "Без давления на детей",
        "Без упоминания лицензии или статуса программы",
    ):
        assert rule in prompt
    assert "+7 900 123-45-67" not in prompt
    assert "test@example.com" not in prompt
    assert "[ТЕЛЕФОН]" in prompt and "[EMAIL]" in prompt

    row = conn.execute(
        "SELECT result_status, cost_usd, tokens_in FROM ai_operation ORDER BY id DESC"
    ).fetchone()
    assert row["result_status"] == "ok"
    assert row["cost_usd"] == pytest.approx(0.0004)
    assert row["tokens_in"] == 120


def test_pii_in_task_blocks_and_fragment_is_not_stored(
    client, conn, clock, business_id, material_id, monkeypatch
):
    calls: list[dict] = []
    monkeypatch.setattr(ai_service, "generate", fake_answer(calls))
    fragment_marker = "школа №5"

    page = client.post(
        f"/materials/{material_id}/generate",
        data={"task": f"Напиши текст для родителей: {fragment_marker}, класс 3."},
        follow_redirects=False,
    )
    assert page.status_code == 400
    assert "Передача остановлена" in page.text
    assert fragment_marker in page.text
    assert calls == []

    row = conn.execute("SELECT result_status, error_code FROM ai_operation ORDER BY id DESC").fetchone()
    assert row["result_status"] == "blocked_pii"
    assert row["error_code"] == "pii_found"
    assert fragment_marker not in db_text(conn)


def test_uncertain_task_needs_one_time_confirmation(
    client, conn, clock, business_id, material_id, monkeypatch
):
    calls: list[dict] = []
    monkeypatch.setattr(ai_service, "generate", fake_answer(calls))
    task = "Напиши поздравление для Иванов Иван Иванович"

    first = client.post(
        f"/materials/{material_id}/generate", data={"task": task}, follow_redirects=False
    )
    assert first.status_code == 400
    assert "Продолжить и передать данные" in first.text
    assert "не записывается в журнал" in first.text
    assert calls == []
    assert conn.execute("SELECT count(*) FROM ai_operation").fetchone()[0] == 0

    confirmed = client.post(
        f"/materials/{material_id}/generate",
        data={"task": task, "confirm": "1"},
        follow_redirects=False,
    )
    assert confirmed.status_code == 200
    assert len(calls) == 1
    assert "Иванов" not in db_text(conn)

    logs = " ".join(
        str(row[0]) for row in conn.execute("SELECT code FROM tech_log")
    )
    assert "confirm" not in logs


def test_month_limit_blocks_call(client, conn, clock, business_id, material_id, monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(ai_service, "generate", fake_answer(calls))
    conn.execute(
        "INSERT INTO ai_budget_usage (business_id, month, spent_usd) VALUES (?,?,?)"
        " ON CONFLICT(business_id, month) DO UPDATE SET spent_usd = excluded.spent_usd",
        (business_id, "2026-11", 3.0),
    )

    page = client.post(
        f"/materials/{material_id}/generate",
        data={"task": "Подготовь короткий текст о наборе в группу"},
        follow_redirects=False,
    )
    assert page.status_code == 400
    assert "Лимит" in page.text
    assert calls == []
    row = conn.execute("SELECT result_status, error_code FROM ai_operation ORDER BY id DESC").fetchone()
    assert row["result_status"] == "limit"
    assert row["error_code"] == "month_limit"

    warning = client.get(f"/materials/{material_id}/generate")
    assert warning.status_code == 200


def test_apply_inserts_approved_answer_into_material(
    client, conn, clock, business_id, material_id, monkeypatch
):
    """MES-D201: в материал попадает только подтверждённый ответ, задание не хранится."""
    calls: list[dict] = []
    monkeypatch.setattr(ai_service, "generate", fake_answer(calls))

    page = client.post(
        f"/materials/{material_id}/generate",
        data={"task": "Подготовь текст о наборе в группу"}, follow_redirects=False,
    )
    assert page.status_code == 200
    assert "Ок, вставить в материал" in page.text
    assert get_material(conn, business_id, material_id)["content"] == "Черновик"

    applied = client.post(
        f"/materials/{material_id}/apply",
        data={
            "text": "Готовый текст для публикации.",
            "model": "deepseek/deepseek-v4.1-flash-1017",
        },
        follow_redirects=False,
    )
    assert applied.status_code == 303
    assert "ai_text_applied" in applied.headers["location"]

    material = get_material(conn, business_id, material_id)
    assert material["content"] == "Готовый текст для публикации."
    assert material["ai_generated"] == 1
    assert material["ai_model"] == "deepseek/deepseek-v4.1-flash-1017"
    assert "Подготовь текст о наборе в группу" not in db_text(conn)


def test_apply_returns_approved_material_to_draft(
    client, conn, clock, business_id, material_id, monkeypatch
):
    approve_material(conn, business_id, material_id, clock.now_iso())
    assert get_material(conn, business_id, material_id)["status"] == "approved"
    monkeypatch.setattr(ai_service, "generate", fake_answer([]))

    client.post(
        f"/materials/{material_id}/generate",
        data={"task": "Подготовь текст о наборе"}, follow_redirects=False,
    )
    applied = client.post(
        f"/materials/{material_id}/apply",
        data={"text": "Новый текст материала", "model": "m"},
        follow_redirects=False,
    )
    assert applied.status_code == 303
    assert "ai_text_applied_draft" in applied.headers["location"]
    assert get_material(conn, business_id, material_id)["status"] == "draft"


def test_apply_rejects_empty_text(client, conn, clock, business_id, material_id):
    empty = client.post(
        f"/materials/{material_id}/apply", data={"text": "   ", "model": "m"},
        follow_redirects=False,
    )
    assert empty.status_code == 400
    assert "пуст" in empty.text
    assert get_material(conn, business_id, material_id)["content"] == "Черновик"


def test_provider_403_is_recorded_without_retry(
    client, conn, clock, business_id, material_id, monkeypatch
):
    calls = {"count": 0}

    def failing(**_kwargs):
        calls["count"] += 1
        raise AiTransportError("provider_403", "Провайдер отклонил запрос (403)")

    monkeypatch.setattr(ai_service, "generate", failing)
    page = client.post(
        f"/materials/{material_id}/generate",
        data={"task": "Подготовь текст о наборе"},
        follow_redirects=False,
    )
    assert page.status_code == 400
    assert "403" in page.text
    assert calls["count"] == 1
    row = conn.execute("SELECT result_status, error_code FROM ai_operation ORDER BY id DESC").fetchone()
    assert row["result_status"] == "limit"
    assert row["error_code"] == "provider_403"

