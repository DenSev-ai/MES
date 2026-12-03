"""T-FR10-01: адаптеры каналов — классификация ошибок без реальной сети (MES-D241)."""

from __future__ import annotations

import smtplib
import socket

from app.adapters.email_smtp import SmtpConfig, SmtpEmailAdapter, build_message
from app.adapters.telegram import TelegramAdapter

SECRET = "app-password-value"


class FakeSmtpClient:
    """Подмена smtplib.SMTP_SSL: соединений нет, вызовы записываются."""

    instances: list["FakeSmtpClient"] = []
    fail_login = False
    fail_send = None  # тип исключения при sendmail

    def __init__(self, host, port, timeout=None) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.logged_in = False
        self.sent: list[tuple[str, list[str], str]] = []
        FakeSmtpClient.instances.append(self)

    def __enter__(self) -> "FakeSmtpClient":
        return self

    def __exit__(self, *exc_info) -> bool:
        return False

    def login(self, user: str, password: str) -> None:
        self.user = user
        self.password = password
        self.logged_in = True
        if FakeSmtpClient.fail_login:
            raise smtplib.SMTPAuthenticationError(535, b"denied")

    def sendmail(self, sender: str, recipients: list[str], payload: str) -> None:
        if FakeSmtpClient.fail_send is not None:
            raise FakeSmtpClient.fail_send
        self.sent.append((sender, recipients, payload))


def _adapter(password: str | None = SECRET) -> SmtpEmailAdapter:
    FakeSmtpClient.instances = []
    FakeSmtpClient.fail_login = False
    FakeSmtpClient.fail_send = None
    return SmtpEmailAdapter(SmtpConfig(), password, client_factory=FakeSmtpClient)


def test_message_has_agreed_sender_and_recipient():
    message = build_message(SmtpConfig(), "MES: технический отчёт", "Текст")
    assert message["From"] == "ddnsev@yandex.ru"
    assert message["To"] == "ddnsev@yandex.ru"
    assert "технический отчёт" in message["Subject"]


def test_smtp_success_uses_ssl_port_465():
    adapter = _adapter()
    result = adapter.send("Тема", "Тело письма")
    assert result.outcome == "sent"
    client = FakeSmtpClient.instances[0]
    assert client.host == "smtp.yandex.ru"
    assert client.port == 465
    assert client.timeout <= 30
    assert client.sent[0][1] == ["ddnsev@yandex.ru"]
    assert "To: ddnsev@yandex.ru" in client.sent[0][2]


def test_smtp_auth_error_is_permanent_and_hides_password():
    adapter = _adapter()
    FakeSmtpClient.fail_login = True
    result = adapter.send("Тема", "Тело")
    assert result.outcome == "permanent"
    assert result.code == "SMTP_AUTH"
    assert SECRET not in result.message


def test_smtp_disconnect_after_send_is_uncertain():
    adapter = _adapter()
    FakeSmtpClient.fail_send = smtplib.SMTPServerDisconnected("connection lost")
    result = adapter.send("Тема", "Тело")
    assert result.outcome == "uncertain"
    assert result.code == "SMTP_UNCERTAIN"


def test_smtp_without_password_is_not_configured():
    result = _adapter(None).send("Тема", "Тело")
    assert result.outcome == "permanent"
    assert result.code == "CHANNEL_NOT_CONFIGURED"


def test_smtp_connection_error_is_temporary():
    adapter = _adapter()

    def broken(host, port, timeout=None):
        raise OSError("нет сети")

    adapter._client_factory = broken
    result = adapter.send("Тема", "Тело")
    assert result.outcome == "temporary"
    assert result.code == "SMTP_CONNECTION"


class FakeTelegram:
    """Транспорт Telegram: возвращает заданный ответ или исключение."""

    def __init__(self, status: int = 200, body: bytes = b'{"result": {"message_id": 42}}',
                 error: Exception | None = None) -> None:
        self.status = status
        self.body = body
        self.error = error
        self.calls: list[tuple[str, bytes, int]] = []

    def __call__(self, url: str, data: bytes, timeout: int):
        self.calls.append((url, data, timeout))
        if self.error is not None:
            raise self.error
        return self.status, self.body


def test_telegram_success_reports_message_id():
    transport = FakeTelegram()
    adapter = TelegramAdapter("secret-token", "12345", transport=transport)
    result = adapter.send("Срочно", "Текст без ПД")
    assert result.outcome == "sent"
    assert "message_id=42" in result.message
    assert "secret-token" not in result.message
    assert transport.calls[0][0].startswith("https://api.telegram.org/")


def test_telegram_error_classification():
    cases = {
        401: ("permanent", "TELEGRAM_AUTH"),
        400: ("permanent", "TELEGRAM_BAD_REQUEST"),
        429: ("temporary", "TELEGRAM_RATE_LIMIT"),
        500: ("temporary", "TELEGRAM_UNAVAILABLE"),
    }
    for status, (outcome, code) in cases.items():
        adapter = TelegramAdapter("token", "1", transport=FakeTelegram(status=status, body=b"{}"))
        result = adapter.send("Тема", "Текст")
        assert (result.outcome, result.code) == (outcome, code)


def test_telegram_timeout_is_temporary_and_reset_is_uncertain():
    timeout_adapter = TelegramAdapter(
        "token", "1", transport=FakeTelegram(error=socket.timeout())
    )
    assert timeout_adapter.send("Тема", "Текст").outcome == "temporary"

    reset_adapter = TelegramAdapter(
        "token", "1", transport=FakeTelegram(error=ConnectionResetError())
    )
    assert reset_adapter.send("Тема", "Текст").outcome == "uncertain"


def test_telegram_without_credentials_is_not_configured():
    result = TelegramAdapter(None, None, transport=FakeTelegram()).send("Тема", "Текст")
    assert result.outcome == "permanent"
    assert result.code == "CHANNEL_NOT_CONFIGURED"
