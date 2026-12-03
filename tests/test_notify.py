"""T-FR10-01/T-FR10-02: очередь уведомлений, повторы и состояния (MES-D241)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.adapters.delivery import DeliveryResult
from app.infra.secrets import SecretStore
from app.services import notify


class FakeAdapter:
    """Записывающая заглушка канала: реальных сетевых вызовов нет."""

    def __init__(self, outcome: str = "sent", code: str = "OK") -> None:
        self.outcome = outcome
        self.code = code
        self.calls: list[tuple[str, str]] = []

    def send(self, subject: str, body: str) -> DeliveryResult:
        self.calls.append((subject, body))
        return DeliveryResult(self.outcome, self.code, "заглушка")


class BrokenAdapter:
    def send(self, subject: str, body: str):
        raise RuntimeError("сбой адаптера")


def _enqueue(conn, clock, event_id: str = "event-1", channel: str = "telegram",
             severity: str = "urgent") -> tuple[int, bool]:
    return notify.enqueue(
        conn,
        event_id=event_id,
        type="test.event",
        severity=severity,
        channel=channel,
        payload={"subject": "Тема", "text": "Безопасный текст"},
        now_iso=clock.now_iso(),
    )


def test_enqueue_is_idempotent_by_event_id(conn, clock):
    first_id, created = _enqueue(conn, clock)
    second_id, again = _enqueue(conn, clock)
    assert created is True
    assert again is False
    assert first_id == second_id
    assert conn.execute("SELECT count(*) FROM notification").fetchone()[0] == 1


def test_sent_notification_finishes_without_retry(conn, settings, journal, clock):
    _enqueue(conn, clock)
    adapter = FakeAdapter("sent")
    stats = notify.process_queue(conn, settings, journal, clock, adapters={"telegram": adapter})
    row = conn.execute("SELECT * FROM notification").fetchone()
    assert stats["sent"] == 1
    assert row["status"] == notify.STATUS_SENT
    assert row["attempts"] == 1
    assert row["next_attempt_at"] is None
    assert adapter.calls and adapter.calls[0][1] == "Безопасный текст"


def test_temporary_error_schedules_single_retry_in_ten_minutes(conn, settings, journal, clock):
    _enqueue(conn, clock)
    adapter = FakeAdapter("temporary", "TELEGRAM_TIMEOUT")

    notify.process_queue(conn, settings, journal, clock, adapters={"telegram": adapter})
    row = conn.execute("SELECT * FROM notification").fetchone()
    assert row["status"] == notify.STATUS_QUEUED
    assert row["attempts"] == 1
    expected = (datetime.fromisoformat(clock.now_iso()) + timedelta(minutes=10)).isoformat(
        timespec="seconds"
    )
    assert row["next_attempt_at"] == expected
    assert notify.state_label(row) == "Повтор назначен"

    # Повтор не выполняется раньше назначенного времени.
    assert notify.due_notifications(conn, clock.now_iso()) == []

    clock.set(clock.now_utc() + timedelta(minutes=10, seconds=1))
    notify.process_queue(conn, settings, journal, clock, adapters={"telegram": adapter})
    row = conn.execute("SELECT * FROM notification").fetchone()
    assert row["status"] == notify.STATUS_FAILED
    assert row["attempts"] == 2
    assert row["next_attempt_at"] is None
    assert "исчерпаны" in row["result"]


def test_permanent_error_is_not_retried(conn, settings, journal, clock):
    _enqueue(conn, clock)
    adapter = FakeAdapter("permanent", "CHANNEL_AUTH")
    notify.process_queue(conn, settings, journal, clock, adapters={"telegram": adapter})
    row = conn.execute("SELECT * FROM notification").fetchone()
    assert row["status"] == notify.STATUS_FAILED
    assert row["attempts"] == 1
    assert row["error_code"] == "CHANNEL_AUTH"
    assert row["next_attempt_at"] is None


def test_uncertain_result_is_not_retried(conn, settings, journal, clock):
    _enqueue(conn, clock)
    adapter = FakeAdapter("uncertain", "TELEGRAM_UNCERTAIN")
    notify.process_queue(conn, settings, journal, clock, adapters={"telegram": adapter})
    row = conn.execute("SELECT * FROM notification").fetchone()
    assert row["status"] == notify.STATUS_UNCERTAIN
    assert row["attempts"] == 1
    assert row["next_attempt_at"] is None
    assert notify.due_notifications(conn, clock.now_iso()) == []


def test_disabled_telegram_keeps_urgent_event_in_attention(conn, settings, journal, clock):
    _enqueue(conn, clock)
    stats = notify.process_queue(conn, settings, journal, clock, adapters={"telegram": None})
    row = conn.execute("SELECT * FROM notification").fetchone()
    assert stats["skipped"] == 1
    assert row["status"] == notify.STATUS_FALLBACK
    assert row["attempts"] == 0
    assert row["error_code"] == "CHANNEL_NOT_CONFIGURED"
    assert len(notify.urgent_notifications(conn)) == 1
    assert notify.open_attention_count(conn) == 1


def test_restart_converts_sending_to_uncertain_and_keeps_queued(conn, settings, journal, clock):
    _, _ = _enqueue(conn, clock, "event-sending")
    _, _ = _enqueue(conn, clock, "event-queued")
    conn.execute(
        "UPDATE notification SET status = ? WHERE event_id = ?",
        (notify.STATUS_SENDING, "event-sending"),
    )
    recovered = notify.recover_incomplete(conn, clock, journal)
    assert recovered == 1
    rows = {row["event_id"]: row for row in conn.execute("SELECT * FROM notification")}
    assert rows["event-sending"]["status"] == notify.STATUS_UNCERTAIN
    assert rows["event-sending"]["error_code"] == "INTERRUPTED"
    assert rows["event-queued"]["status"] == notify.STATUS_QUEUED
    # Неопределённый результат не отправляется автоматически,
    # а прежняя очередь продолжает обрабатываться.
    adapter = FakeAdapter("sent")
    stats = notify.process_queue(conn, settings, journal, clock, adapters={"telegram": adapter})
    assert stats["sent"] == 1
    assert len(adapter.calls) == 1
    assert conn.execute(
        "SELECT status FROM notification WHERE event_id = 'event-sending'"
    ).fetchone()[0] == notify.STATUS_UNCERTAIN


def test_manual_retry_returns_record_to_queue(conn, clock):
    notification_id, _ = _enqueue(conn, clock)
    conn.execute(
        "UPDATE notification SET status = ?, attempts = 1 WHERE id = ?",
        (notify.STATUS_UNCERTAIN, notification_id),
    )
    notify.retry_manual(conn, notification_id, clock)
    row = conn.execute("SELECT * FROM notification WHERE id = ?", (notification_id,)).fetchone()
    assert row["status"] == notify.STATUS_QUEUED
    assert row["attempts"] == 0
    assert row["result"] == "ручной повтор подтверждён"

    conn.execute("UPDATE notification SET status = ? WHERE id = ?", (notify.STATUS_SENT, notification_id))
    with pytest.raises(notify.NotifyError):
        notify.retry_manual(conn, notification_id, clock)


def test_adapter_failure_does_not_break_queue(conn, settings, journal, clock):
    _enqueue(conn, clock)
    stats = notify.process_queue(
        conn, settings, journal, clock, adapters={"telegram": BrokenAdapter()}
    )
    row = conn.execute("SELECT * FROM notification").fetchone()
    assert stats["uncertain"] == 1
    assert row["status"] == notify.STATUS_UNCERTAIN
    assert row["error_code"] == "ADAPTER_ERROR"


def test_urgent_event_is_deduplicated(conn, journal, clock):
    _, first = notify.raise_urgent(
        conn, journal, clock, event_id="backup.error:2026-11-22", type="backup.error",
        message="Ошибка копирования",
    )
    _, second = notify.raise_urgent(
        conn, journal, clock, event_id="backup.error:2026-11-22", type="backup.error",
        message="Ошибка копирования",
    )
    assert first is True
    assert second is False
    assert conn.execute("SELECT count(*) FROM notification").fetchone()[0] == 1


def test_channels_are_disabled_and_unconfigured_by_default(conn, settings):
    status = notify.channel_status(conn, settings)
    assert status["email"]["enabled"] is False
    assert status["email"]["configured"] is False
    assert status["telegram"]["ready"] is False
    assert notify.build_adapters(conn, settings) == {"email": None, "telegram": None}


def test_password_is_read_only_from_secret_store(conn, settings, clock):
    store = SecretStore(settings.secrets_path)
    store.set("smtp_password", "тестовый-пароль-приложения")
    notify.set_flag(conn, notify.SETTING_EMAIL_ENABLED, True, clock.now_iso())

    adapters = notify.build_adapters(conn, settings)
    assert adapters["email"] is not None
    assert adapters["email"].configured is True
    # Пароль не попадает в несекретную конфигурацию.
    config = notify.smtp_config(conn)
    assert not hasattr(config, "password")
    assert "тестовый-пароль-приложения" not in repr(config)
    assert notify.channel_status(conn, settings)["email"]["configured"] is True


def test_smtp_config_uses_yandex_ssl_465(conn):
    config = notify.smtp_config(conn)
    assert config.host == "smtp.yandex.ru"
    assert config.port == 465
    assert config.sender == "ddnsev@yandex.ru"
    assert config.recipient == "ddnsev@yandex.ru"
    assert config.timeout <= 30


def test_payload_text_is_sanitized(conn, settings, journal, clock):
    notify.enqueue(
        conn,
        event_id="event-pii",
        type="test.event",
        severity="normal",
        channel="email",
        payload={"subject": "Событие", "text": "Звонить +7 900 123-45-67 или parent@example.com"},
        now_iso=clock.now_iso(),
    )
    adapter = FakeAdapter("sent")
    notify.process_queue(conn, settings, journal, clock, adapters={"email": adapter})
    assert adapter.calls
    sent_text = adapter.calls[0][1]
    assert "+7 900" not in sent_text
    assert "parent@example.com" not in sent_text
    assert "[ТЕЛЕФОН]" in sent_text and "[EMAIL]" in sent_text
