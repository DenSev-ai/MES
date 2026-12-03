"""T-FR10-06: ручная отправка готового отчёта через очередь (MES-D242).

Проверки без сети: SMTP подменяется записывающей заглушкой, реальные значения
секретов не читаются и не выводятся. Проверяется, что письмо не отправляется
из обработчика напрямую, а проходит через существующую очередь с её правилами
повторов, и что двойной клик не создаёт дубль.
"""

from __future__ import annotations

import re
from datetime import timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.adapters.delivery import permanent, sent, temporary, uncertain
from app.infra.secrets import SecretStore
from app.services import notify, tech_report
from app.web import notify as web_notify
from app.web.notify import router as notify_router
from app.web.routes import router as stage1_router
from app.web.security import install_security

TOKEN_PATTERN = re.compile(r'name="csrf_token" value="([^"]+)"')
REQUEST_PATTERN = re.compile(r'name="send_request_id" value="([^"]+)"')
PASSWORD = "test-app-password-value"
REQUEST_A = "aaaaaaaaaaaaaaaa"
REQUEST_B = "bbbbbbbbbbbbbbbb"


class RecordingAdapter:
    """Записывающая заглушка SMTP: реальных соединений нет."""

    def __init__(self, outcomes: list | None = None) -> None:
        self.calls: list[tuple[str, str]] = []
        self._outcomes = list(outcomes or [])

    def send(self, subject: str, body: str):
        self.calls.append((subject, body))
        if self._outcomes:
            return self._outcomes.pop(0)
        return sent("SMTP_ACCEPTED", "SMTP принял письмо")


@pytest.fixture
def client(settings, conn, clock, monkeypatch):
    # Часы экрана фиксированы: срок хранения отчёта проверяется детерминированно.
    monkeypatch.setattr(web_notify, "clock", clock)
    application = FastAPI()
    install_security(application, settings)
    application.state.settings = settings
    application.include_router(stage1_router)
    application.include_router(notify_router)
    with TestClient(
        application, base_url=f"http://127.0.0.1:{settings.port}", follow_redirects=False
    ) as test_client:
        yield test_client


@pytest.fixture
def stub_email(monkeypatch) -> RecordingAdapter:
    adapter = RecordingAdapter()
    monkeypatch.setattr(
        notify, "build_adapters", lambda conn, settings: {"email": adapter, "telegram": None}
    )
    return adapter


def enable_email(conn, settings, clock) -> None:
    """Реквизиты в защищённом хранилище и явное включение канала."""
    SecretStore(settings.secrets_path).set("smtp_password", PASSWORD)
    notify.set_flag(conn, notify.SETTING_EMAIL_ENABLED, True, clock.now_iso())


def make_report(conn, settings, journal, clock) -> int:
    report_id, created = tech_report.generate(conn, settings, journal, clock)
    assert created is True
    return report_id


def page_form(client: TestClient, report_id: int) -> tuple[str, str]:
    page = client.get(f"/reports/{report_id}", follow_redirects=False)
    assert page.status_code == 200
    token = TOKEN_PATTERN.search(page.text)
    request_id = REQUEST_PATTERN.search(page.text)
    assert token is not None and request_id is not None
    return token.group(1), request_id.group(1)


def session_token(client: TestClient) -> str:
    """Токен сессии берётся со страницы, где форма есть всегда."""
    page = client.get("/reports", follow_redirects=False)
    assert page.status_code == 200
    match = TOKEN_PATTERN.search(page.text)
    assert match is not None
    return match.group(1)


def install_adapter(monkeypatch, outcomes: list | None = None) -> RecordingAdapter:
    adapter = RecordingAdapter(outcomes)
    monkeypatch.setattr(
        notify, "build_adapters", lambda conn, settings: {"email": adapter, "telegram": None}
    )
    return adapter


def notification_rows(conn) -> list:
    return list(conn.execute("SELECT * FROM notification ORDER BY id"))



# --- доступность действия -------------------------------------------------


def test_send_form_is_hidden_until_smtp_is_ready(
    client: TestClient, conn, settings, journal, clock, stub_email
):
    report_id = make_report(conn, settings, journal, clock)
    page = client.get(f"/reports/{report_id}")
    assert "Ручная отправка недоступна" in page.text
    assert f'action="/reports/{report_id}/send"' not in page.text
    assert REQUEST_PATTERN.search(page.text) is None

    enable_email(conn, settings, clock)
    ready = client.get(f"/reports/{report_id}")
    assert f'action="/reports/{report_id}/send"' in ready.text
    assert "Отправить отчёт" in ready.text
    # Подтверждение содержит период и адресата (MES-D242).
    assert "ddnsev@yandex.ru" in ready.text
    assert "2026-11-09" in ready.text and "2026-11-15" in ready.text


def test_disabled_channel_does_not_enqueue_or_send(
    client: TestClient, conn, settings, journal, clock, stub_email
):
    report_id = make_report(conn, settings, journal, clock)
    page = client.get(f"/reports/{report_id}")
    token = session_token(client)

    response = client.post(
        f"/reports/{report_id}/send",
        data={"csrf_token": token, "confirm": "1", "send_request_id": REQUEST_A},
    )
    assert response.status_code == 303
    assert "message=report_email_disabled" in response.headers["location"]
    assert notification_rows(conn) == []
    assert stub_email.calls == []
    assert tech_report.get_report(conn, report_id)["email_status"] == "disabled"


def test_expired_report_cannot_be_sent(
    client: TestClient, conn, settings, journal, clock, stub_email
):
    report_id = make_report(conn, settings, journal, clock)
    enable_email(conn, settings, clock)
    conn.execute(
        "UPDATE tech_report SET expires_at = ? WHERE id = ?",
        ("2026-01-01T00:00:00+00:00", report_id),
    )
    page = client.get(f"/reports/{report_id}")
    assert "срок хранения отчёта истёк" in page.text
    token = session_token(client)

    response = client.post(
        f"/reports/{report_id}/send",
        data={"csrf_token": token, "confirm": "1", "send_request_id": REQUEST_A},
    )
    assert "message=report_email_expired" in response.headers["location"]
    assert notification_rows(conn) == []
    assert stub_email.calls == []


def test_unknown_report_redirects(client: TestClient, conn):
    token = TOKEN_PATTERN.search(client.get("/reports").text).group(1)
    response = client.post(
        "/reports/999/send",
        data={"csrf_token": token, "confirm": "1", "send_request_id": REQUEST_A},
    )
    assert response.status_code == 303
    assert "message=report_not_found" in response.headers["location"]
    assert notification_rows(conn) == []


# --- подтверждение и защита от дублей -------------------------------------


def test_send_without_confirmation_creates_nothing(
    client: TestClient, conn, settings, journal, clock, stub_email
):
    report_id = make_report(conn, settings, journal, clock)
    enable_email(conn, settings, clock)
    token, request_id = page_form(client, report_id)

    response = client.post(
        f"/reports/{report_id}/send",
        data={"csrf_token": token, "send_request_id": request_id},
    )
    assert response.status_code == 303
    assert "message=report_email_needs_confirm" in response.headers["location"]
    assert notification_rows(conn) == []
    assert stub_email.calls == []


def test_send_without_request_id_is_rejected(
    client: TestClient, conn, settings, journal, clock, stub_email
):
    report_id = make_report(conn, settings, journal, clock)
    enable_email(conn, settings, clock)
    token, _ = page_form(client, report_id)

    response = client.post(
        f"/reports/{report_id}/send", data={"csrf_token": token, "confirm": "1"}
    )
    assert "message=report_email_needs_confirm" in response.headers["location"]
    assert notification_rows(conn) == []


def test_send_without_csrf_token_is_rejected(client: TestClient, conn):
    response = client.post(
        "/reports/1/send", data={"confirm": "1", "send_request_id": REQUEST_A}
    )
    assert response.status_code == 403
    assert notification_rows(conn) == []


def test_confirmed_send_goes_through_queue(
    client: TestClient, conn, settings, journal, clock, stub_email
):
    report_id = make_report(conn, settings, journal, clock)
    enable_email(conn, settings, clock)
    token, request_id = page_form(client, report_id)

    response = client.post(
        f"/reports/{report_id}/send",
        data={"csrf_token": token, "confirm": "1", "send_request_id": request_id},
    )
    assert response.status_code == 303
    assert "message=report_email_sent" in response.headers["location"]

    rows = notification_rows(conn)
    assert len(rows) == 1
    row = rows[0]
    assert row["channel"] == "email"
    assert row["type"] == notify.TYPE_REPORT_EMAIL
    assert row["severity"] == "normal"
    assert row["status"] == notify.STATUS_SENT
    assert row["attempts"] == 1

    assert len(stub_email.calls) == 1
    subject, body = stub_email.calls[0]
    assert "технический отчёт" in subject
    assert "2026-11-09" in subject and "2026-11-15" in subject
    assert "еженедельный технический отчёт" in body
    # Ни секретов, ни адресов, ни сырых журналов в письме.
    assert PASSWORD not in body and PASSWORD not in subject
    assert "smtp_password" not in body and "telegram_bot_token" not in body
    assert "ddnsev@" not in body
    assert notify.smtp_config(conn).recipient == "ddnsev@yandex.ru"

    report = tech_report.get_report(conn, report_id)
    assert report["email_status"] == "sent"
    assert report["email_at"]

    listed = client.get("/reports")
    assert "Ручная отправка" in listed.text
    assert "Отправлено" in listed.text


def test_double_submit_creates_single_notification(
    client: TestClient, conn, settings, journal, clock, stub_email
):
    report_id = make_report(conn, settings, journal, clock)
    enable_email(conn, settings, clock)
    token, request_id = page_form(client, report_id)
    data = {"csrf_token": token, "confirm": "1", "send_request_id": request_id}

    first = client.post(f"/reports/{report_id}/send", data=data)
    second = client.post(f"/reports/{report_id}/send", data=data)
    assert first.status_code == 303 and second.status_code == 303
    assert "message=report_email_duplicate" in second.headers["location"]
    assert len(notification_rows(conn)) == 1
    assert len(stub_email.calls) == 1


def test_new_confirmation_allows_second_send(
    client: TestClient, conn, settings, journal, clock, stub_email
):
    report_id = make_report(conn, settings, journal, clock)
    enable_email(conn, settings, clock)
    token, _ = page_form(client, report_id)

    client.post(
        f"/reports/{report_id}/send",
        data={"csrf_token": token, "confirm": "1", "send_request_id": REQUEST_A},
    )
    client.post(
        f"/reports/{report_id}/send",
        data={"csrf_token": token, "confirm": "1", "send_request_id": REQUEST_B},
    )
    assert len(notification_rows(conn)) == 2
    assert len(stub_email.calls) == 2


def test_send_event_id_deduplicates_click_but_not_confirmation():
    assert tech_report.send_event_id(3, REQUEST_A) == tech_report.send_event_id(3, REQUEST_A)
    assert tech_report.send_event_id(3, REQUEST_A) != tech_report.send_event_id(3, REQUEST_B)
    assert tech_report.send_event_id(3, REQUEST_A) != tech_report.send_event_id(4, REQUEST_A)


def test_send_request_id_validation():
    assert tech_report.send_request_valid(REQUEST_A)
    assert tech_report.send_request_valid(tech_report.new_send_request_id())
    assert not tech_report.send_request_valid("")
    assert not tech_report.send_request_valid("a")
    assert not tech_report.send_request_valid("z" * 16)
    assert not tech_report.send_request_valid("a" * (tech_report.SEND_REQUEST_MAX_LENGTH + 1))


def test_enabling_channel_does_not_send_old_reports(
    conn, settings, journal, clock, monkeypatch
):
    adapter = install_adapter(monkeypatch)
    report_id = make_report(conn, settings, journal, clock)
    enable_email(conn, settings, clock)

    notify.process_queue(conn, settings, journal, clock)

    assert adapter.calls == []
    assert tech_report.get_report(conn, report_id)["email_status"] == "disabled"


# --- политика повторов и классификация ошибок -----------------------------


def _queue_report(conn, settings, journal, clock) -> int:
    report_id = make_report(conn, settings, journal, clock)
    enable_email(conn, settings, clock)
    tech_report.enqueue_send(conn, journal, clock, report_id, REQUEST_A)
    return report_id


def test_temporary_error_schedules_single_retry(
    conn, settings, journal, clock, monkeypatch
):
    adapter = install_adapter(
        monkeypatch,
        [
            temporary("SMTP_TIMEOUT", "Истекло время соединения с SMTP"),
            temporary("SMTP_TIMEOUT", "Истекло время соединения с SMTP"),
        ],
    )
    report_id = _queue_report(conn, settings, journal, clock)

    notify.process_queue(conn, settings, journal, clock)
    row = notification_rows(conn)[0]
    assert row["status"] == notify.STATUS_QUEUED
    assert row["attempts"] == 1
    expected = (clock.now_utc() + timedelta(minutes=notify.RETRY_DELAY_MINUTES)).isoformat(
        timespec="seconds"
    )
    assert row["next_attempt_at"] == expected
    assert tech_report.get_report(conn, report_id)["email_status"] == "queued"
    assert notify.state_label(row) == "Повтор назначен"

    # До наступления времени повтора повтор не выполняется.
    notify.process_queue(conn, settings, journal, clock)
    assert len(adapter.calls) == 1

    clock.set(clock.now_utc() + timedelta(minutes=notify.RETRY_DELAY_MINUTES, seconds=1))
    notify.process_queue(conn, settings, journal, clock)
    row = notification_rows(conn)[0]
    assert row["status"] == notify.STATUS_FAILED
    assert row["attempts"] == 2
    assert row["next_attempt_at"] is None
    assert tech_report.get_report(conn, report_id)["email_status"] == "failed"

    # Второго автоматического повтора нет.
    clock.set(clock.now_utc() + timedelta(minutes=30))
    notify.process_queue(conn, settings, journal, clock)
    assert len(adapter.calls) == 2
    assert notification_rows(conn)[0]["attempts"] == 2


def test_permanent_error_is_not_retried(conn, settings, journal, clock, monkeypatch):
    adapter = install_adapter(
        monkeypatch, [permanent("SMTP_AUTH", "SMTP отклонил авторизацию")]
    )
    report_id = _queue_report(conn, settings, journal, clock)

    notify.process_queue(conn, settings, journal, clock)
    row = notification_rows(conn)[0]
    assert row["status"] == notify.STATUS_FAILED
    assert row["attempts"] == 1
    assert row["next_attempt_at"] is None
    report = tech_report.get_report(conn, report_id)
    assert report["email_status"] == "failed"
    assert "SMTP_AUTH" in str(report["email_error"])
    assert PASSWORD not in str(report["email_error"])

    notify.process_queue(conn, settings, journal, clock)
    assert len(adapter.calls) == 1


def test_uncertain_result_has_no_automatic_retry(
    conn, settings, journal, clock, monkeypatch
):
    adapter = install_adapter(
        monkeypatch,
        [uncertain("SMTP_UNCERTAIN", "Соединение прервано после передачи письма")],
    )
    report_id = _queue_report(conn, settings, journal, clock)

    notify.process_queue(conn, settings, journal, clock)
    row = notification_rows(conn)[0]
    assert row["status"] == notify.STATUS_UNCERTAIN
    assert row["attempts"] == 1
    assert row["next_attempt_at"] is None
    assert tech_report.get_report(conn, report_id)["email_status"] == "uncertain"

    clock.set(clock.now_utc() + timedelta(minutes=60))
    notify.process_queue(conn, settings, journal, clock)
    assert len(adapter.calls) == 1
    assert notification_rows(conn)[0]["attempts"] == 1


def test_channel_off_after_confirmation_keeps_report_state(
    conn, settings, journal, clock, monkeypatch
):
    adapter = install_adapter(monkeypatch)
    report_id = make_report(conn, settings, journal, clock)
    enable_email(conn, settings, clock)
    tech_report.enqueue_send(conn, journal, clock, report_id, REQUEST_A)
    notify.set_flag(conn, notify.SETTING_EMAIL_ENABLED, False, clock.now_iso())

    # Адаптер выключенного канала не создаётся: письмо не отправляется,
    # состояние отчёта остаётся «ошибка», запись объясняет причину.
    notify.process_queue(conn, settings, journal, clock, adapters={"email": None, "telegram": None})

    row = notification_rows(conn)[0]
    assert row["status"] == notify.STATUS_FAILED
    assert row["error_code"] == "CHANNEL_NOT_CONFIGURED"
    assert adapter.calls == []
    assert tech_report.get_report(conn, report_id)["email_status"] == "failed"
