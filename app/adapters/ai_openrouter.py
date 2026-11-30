"""Адаптер OpenRouter: единственная точка внешних вызовов модели (FR-11, MES-D098).

Ключ передаётся только в заголовке запроса и не попадает в журналы.
При ответе 403 генерация останавливается без автоматических повторов (MES-D132).
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

DEFAULT_TIMEOUT = 60.0


class AiTransportError(Exception):
    """Ошибка внешнего вызова с машинным кодом для журнала."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class AiResult:
    text: str
    model: str
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: float | None


def _usage_cost(usage: dict) -> float | None:
    """Стоимость запроса: OpenRouter возвращает её в usage (cost или total_cost)."""
    for key in ("cost", "total_cost"):
        value = usage.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return None


def generate(
    *,
    api_key: str,
    model: str,
    prompt: str,
    base_url: str,
    timeout: float = DEFAULT_TIMEOUT,
    transport: httpx.BaseTransport | None = None,
) -> AiResult:
    """Отправляет обезличенный текст задания и возвращает ответ модели."""
    if not api_key:
        raise AiTransportError("no_key", "Ключ OpenRouter не задан")
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.4,
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "X-Title": "MES",
    }
    try:
        with httpx.Client(base_url=base_url, timeout=timeout, transport=transport) as client:
            response = client.post("/chat/completions", json=payload, headers=headers)
    except httpx.TimeoutException as exc:
        raise AiTransportError("timeout", "Сервис не ответил вовремя") from exc
    except httpx.HTTPError as exc:
        raise AiTransportError("network", "Сервис недоступен") from exc

    if response.status_code == 403:
        raise AiTransportError(
            "provider_403", "Провайдер отклонил запрос (403): генерация остановлена"
        )
    if response.status_code == 429:
        raise AiTransportError("rate_limited", "Провайдер ограничил частоту запросов")
    if response.status_code >= 400:
        raise AiTransportError("provider_error", f"Ошибка провайдера: HTTP {response.status_code}")

    try:
        data = response.json()
        text = data["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise AiTransportError("bad_response", "Неожиданный формат ответа") from exc
    usage = data.get("usage") or {}
    return AiResult(
        text=str(text).strip(),
        model=str(data.get("model") or model),
        tokens_in=usage.get("prompt_tokens"),
        tokens_out=usage.get("completion_tokens"),
        cost_usd=_usage_cost(usage),
    )
