"""Адаптер загрузки страниц мониторинга (FR-07, MES-D212, MES-D223).

Единственная точка сетевых запросов мониторинга: таймаут, ограничение размера,
только http/https. Сырой HTML в журналы не попадает; повтор выполняет сервис
и только для временных ошибок (MES-D220).
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

import httpx

DEFAULT_TIMEOUT = 20.0
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
USER_AGENT = "MES/0.1 (local monitoring; +http://127.0.0.1)"


class FetchError(Exception):
    """Ошибка загрузки с машинным кодом и признаком временности."""

    def __init__(self, code: str, message: str, *, transient: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.transient = transient


@dataclass(frozen=True)
class FetchResult:
    url: str
    status_code: int
    text: str


def _decode(response: httpx.Response) -> str:
    encoding = response.encoding or "utf-8"
    try:
        return response.content.decode(encoding, errors="replace")
    except LookupError:
        return response.content.decode("utf-8", errors="replace")


def fetch_text(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = DEFAULT_MAX_BYTES,
    transport: httpx.BaseTransport | None = None,
    user_agent: str = USER_AGENT,
) -> FetchResult:
    """Загружает страницу; ошибки классифицируются для отчёта оператору."""
    try:
        with httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            transport=transport,
            headers={"User-Agent": user_agent},
        ) as client:
            response = client.get(url)
    except httpx.TimeoutException as exc:
        raise FetchError("timeout", "Источник не ответил вовремя", transient=True) from exc
    except httpx.HTTPError as exc:
        raise FetchError("network", "Источник недоступен по сети", transient=True) from exc

    status = response.status_code
    if status in (401, 403):
        raise FetchError("forbidden", f"Источник закрыт для доступа: HTTP {status}")
    if status in (404, 410):
        raise FetchError("not_found", f"Страница не найдена: HTTP {status}")
    if status == 429:
        raise FetchError("rate_limited", "Источник ограничил частоту запросов")
    if status >= 500:
        raise FetchError("server_error", f"Ошибка источника: HTTP {status}", transient=True)
    if status >= 400:
        raise FetchError("http_error", f"Источник ответил ошибкой: HTTP {status}")
    if len(response.content) > max_bytes:
        raise FetchError("too_large", "Страница превышает допустимый размер")
    return FetchResult(url=str(response.url), status_code=status, text=_decode(response))


def robots_url(base_url: str) -> str:
    parts = urlsplit(base_url)
    return urlunsplit((parts.scheme, parts.netloc, "/robots.txt", "", ""))


def fetch_robots(
    base_url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = 64 * 1024,
    transport: httpx.BaseTransport | None = None,
    user_agent: str = USER_AGENT,
) -> str | None:
    """Возвращает robots.txt или None, если файла нет; ошибки передаются вызывающему."""
    try:
        return fetch_text(
            robots_url(base_url),
            timeout=timeout,
            max_bytes=max_bytes,
            transport=transport,
            user_agent=user_agent,
        ).text
    except FetchError as exc:
        if exc.code == "not_found":
            return None
        raise
