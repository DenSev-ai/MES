"""Отправка несрочных уведомлений и отчётов через Яндекс SMTP (FR-10, MES-D038).

Правила (MES-D241):
- только `smtp.yandex.ru`, SSL, порт 465, таймаут не более 30 секунд;
- пароль приложения берётся из защищённого хранилища (MES-D102) и никогда не
  пишется в журнал, отчёт или сообщение об ошибке;
- письмо содержит простой текст без персональных данных, секретов и сырых
  журналов;
- альтернативный SMTP не подключается.

Адаптер не выполняет сетевых вызовов при импорте и не создаёт соединений,
пока не вызван `send`.
"""

from __future__ import annotations

import smtplib
import socket
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from .delivery import DeliveryResult, permanent, sent, temporary, uncertain

SMTP_HOST = "smtp.yandex.ru"
SMTP_PORT = 465
SMTP_TIMEOUT = 30
DEFAULT_ADDRESS = "ddnsev@yandex.ru"
DEFAULT_USER = "ddnsev"

AUTH_CODES = (smtplib.SMTPAuthenticationError,)
ADDRESS_CODES = (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused)


@dataclass(frozen=True)
class SmtpConfig:
    host: str = SMTP_HOST
    port: int = SMTP_PORT
    user: str = DEFAULT_USER
    sender: str = DEFAULT_ADDRESS
    recipient: str = DEFAULT_ADDRESS
    timeout: int = SMTP_TIMEOUT


def build_message(config: SmtpConfig, subject: str, body: str) -> EmailMessage:
    """Простое текстовое письмо: тема, отправитель и получатель отчёта."""
    message = EmailMessage()
    message["From"] = config.sender
    message["To"] = config.recipient
    message["Subject"] = subject
    message["Date"] = formatdate(localtime=True)
    message["Message-ID"] = make_msgid(domain="mes.local")
    message.set_content(body, subtype="plain", charset="utf-8")
    return message


class SmtpEmailAdapter:
    """Адаптер канала email. Клиент SMTP подменяется в тестах фабрикой."""

    def __init__(self, config: SmtpConfig, password: str | None, *, client_factory=None) -> None:
        self.config = config
        self._password = password
        self._client_factory = client_factory or smtplib.SMTP_SSL
        # Идентификатор последнего письма — только для протокола доставки;
        # значение не содержит секретов и персональных данных (MES-D242).
        self.last_message_id: str | None = None

    @property
    def configured(self) -> bool:
        return bool(self._password)

    def send(self, subject: str, body: str) -> DeliveryResult:
        if not self._password:
            return permanent("CHANNEL_NOT_CONFIGURED", "Пароль приложения SMTP не задан")
        message = build_message(self.config, subject, body)
        self.last_message_id = str(message["Message-ID"]) if message["Message-ID"] else None
        payload = message.as_string()
        request_sent = False
        try:
            client = self._client_factory(self.config.host, self.config.port, timeout=self.config.timeout)
            with client as smtp:
                smtp.login(self.config.user, self._password)
                request_sent = True
                smtp.sendmail(self.config.sender, [self.config.recipient], payload)
        except AUTH_CODES:
            return permanent("SMTP_AUTH", "SMTP отклонил авторизацию")
        except ADDRESS_CODES:
            return permanent("SMTP_ADDRESS", "SMTP отклонил адрес отправителя или получателя")
        except smtplib.SMTPException:
            if request_sent:
                return uncertain("SMTP_UNCERTAIN", "Соединение прервано после передачи письма")
            return temporary("SMTP_PROTOCOL", "Временный сбой SMTP")
        except (socket.timeout, TimeoutError):
            if request_sent:
                return uncertain("SMTP_UNCERTAIN", "Истекло время ожидания ответа после передачи письма")
            return temporary("SMTP_TIMEOUT", "Истекло время соединения с SMTP")
        except OSError:
            if request_sent:
                return uncertain("SMTP_UNCERTAIN", "Соединение прервано после передачи письма")
            return temporary("SMTP_CONNECTION", "SMTP недоступен")
        return sent("SMTP_ACCEPTED", "SMTP принял письмо")
