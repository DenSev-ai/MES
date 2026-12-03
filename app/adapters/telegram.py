"""Срочные уведомления через Telegram Bot API (FR-10, MES-D139, MES-D241).

Правила:
- только официальный Bot API `https://api.telegram.org`;
- токен бота и chat_id берутся из защищённого хранилища (MES-D102) и не
  попадают в журналы, отчёты, сообщения об ошибках и аргументы процессов;
- текст без персональных данных и секретов;
- прокси, VPN, сторонние шлюзы и обход ограничений не используются;
- адаптер не создаёт соединений, пока не вызван `send`.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request

from .delivery import DeliveryResult, permanent, sent, temporary, uncertain

TELEGRAM_API = "https://api.telegram.org"
TELEGRAM_TIMEOUT = 30


def _default_transport(url: str, data: bytes, timeout: int) -> tuple[int, bytes]:
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 — адрес постоянный
            return int(response.status), response.read()
    except urllib.error.HTTPError as exc:  # ответ сервера с кодом ошибки
        return int(exc.code), exc.read()


class TelegramAdapter:
    """Адаптер канала telegram. HTTP-транспорт подменяется в тестах."""

    def __init__(
        self,
        token: str | None,
        chat_id: str | None,
        *,
        timeout: int = TELEGRAM_TIMEOUT,
        transport=None,
    ) -> None:
        self._token = token
        self._chat_id = chat_id
        self.timeout = timeout
        self._transport = transport or _default_transport

    @property
    def configured(self) -> bool:
        return bool(self._token) and bool(self._chat_id)

    def send(self, subject: str, body: str) -> DeliveryResult:
        if not self.configured:
            return permanent("CHANNEL_NOT_CONFIGURED", "Токен бота или chat_id не заданы")
        text = f"{subject}\n\n{body}".strip() if subject else body
        payload = json.dumps(
            {"chat_id": self._chat_id, "text": text, "disable_web_page_preview": True},
            ensure_ascii=False,
        ).encode("utf-8")
        url = f"{TELEGRAM_API}/bot{self._token}/sendMessage"
        try:
            status, raw = self._transport(url, payload, self.timeout)
        except (socket.timeout, TimeoutError):
            return temporary("TELEGRAM_TIMEOUT", "Истекло время ожидания ответа Telegram")
        except ConnectionResetError:
            return uncertain("TELEGRAM_UNCERTAIN", "Соединение с Telegram прервано после запроса")
        except OSError:
            return temporary("TELEGRAM_CONNECTION", "Telegram недоступен")
        return self._classify(status, raw)

    @staticmethod
    def _classify(status: int, raw: bytes) -> DeliveryResult:
        if status == 200:
            message_id = None
            try:
                data = json.loads(raw.decode("utf-8"))
                message_id = (data.get("result") or {}).get("message_id")
            except (ValueError, AttributeError):
                message_id = None
            if message_id is None:
                return uncertain("TELEGRAM_UNCERTAIN", "Ответ Telegram без message_id")
            return sent("TELEGRAM_OK", f"message_id={message_id}")
        if status in (401, 403, 404):
            return permanent("TELEGRAM_AUTH", "Telegram отклонил токен бота")
        if status == 429:
            return temporary("TELEGRAM_RATE_LIMIT", "Telegram ограничил частоту запросов")
        if status >= 500:
            return temporary("TELEGRAM_UNAVAILABLE", "Telegram временно недоступен")
        if 400 <= status < 500:
            return permanent("TELEGRAM_BAD_REQUEST", "Telegram отклонил сообщение")
        return uncertain("TELEGRAM_UNCERTAIN", "Неизвестный ответ Telegram")
