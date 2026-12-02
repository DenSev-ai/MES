"""Клиенты моделей: единый API OpenRouter и mock-транспорт без сети.

Обе модели вызываются по одному протоколу (решение 16 задания). Ключ
передаётся только в заголовке запроса; текст запроса и ответа не журналируется.
Временная ошибка (таймаут, сеть, 429, 5xx) помечается как `transient` и
повторяется один раз; 403 и «плохой ответ» — постоянные.

Mock-транспорт позволяет полностью отключить сеть: тесты и прогон `--mock`
работают на заранее заданных ответах.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

TRANSIENT_CODES = ("timeout", "network", "rate_limited", "provider_error_5xx")
PERMANENT_CODES = ("no_key", "provider_403", "provider_error", "bad_response", "mock_exhausted")


class LlmError(RuntimeError):
    """Ошибка вызова модели с машинным кодом для журнала."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code

    @property
    def transient(self) -> bool:
        return self.code in TRANSIENT_CODES

    def as_dict(self) -> dict[str, object]:
        return {"error_code": self.code, "transient": self.transient}


@dataclass(frozen=True)
class LlmResponse:
    """Ответ модели. Полный текст хранится только в памяти процесса."""

    text: str
    model: str
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_usd: float | None = None

    @property
    def chars(self) -> int:
        return len(self.text or "")


class LlmTransport(Protocol):
    """Минимальный контракт транспорта: одна модель, один запрос."""

    def complete(self, *, model: str, prompt: str, purpose: str) -> LlmResponse:
        ...  # pragma: no cover - протокол


def _usage_cost(usage: dict) -> float | None:
    """Стоимость запроса: OpenRouter возвращает её в usage (cost или total_cost)."""
    for key in ("cost", "total_cost"):
        value = usage.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return None


class OpenRouterTransport:
    """Единственная точка внешних вызовов моделей схемы."""

    def __init__(
        self,
        *,
        api_key: str,
        base_url: str,
        timeout: float = 120.0,
        transport: httpx.BaseTransport | None = None,
        temperature: float = 0.2,
    ) -> None:
        self._api_key = api_key
        self._base_url = base_url
        self._timeout = timeout
        self._transport = transport
        self._temperature = temperature

    def complete(self, *, model: str, prompt: str, purpose: str) -> LlmResponse:
        if not self._api_key:
            raise LlmError("no_key", "Ключ API не задан: вызов модели невозможен")
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": self._temperature,
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "X-Title": "MES agent",
        }
        try:
            with httpx.Client(
                base_url=self._base_url, timeout=self._timeout, transport=self._transport
            ) as client:
                response = client.post("/chat/completions", json=payload, headers=headers)
        except httpx.TimeoutException as exc:
            raise LlmError("timeout", "Сервис не ответил вовремя") from exc
        except httpx.HTTPError as exc:
            raise LlmError("network", "Сервис недоступен") from exc

        if response.status_code == 403:
            raise LlmError("provider_403", "Провайдер отклонил запрос (403)")
        if response.status_code == 429:
            raise LlmError("rate_limited", "Провайдер ограничил частоту запросов")
        if response.status_code >= 500:
            raise LlmError(
                "provider_error_5xx", f"Ошибка провайдера: HTTP {response.status_code}"
            )
        if response.status_code >= 400:
            raise LlmError("provider_error", f"Ошибка провайдера: HTTP {response.status_code}")

        try:
            data = response.json()
            text = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise LlmError("bad_response", "Неожиданный формат ответа") from exc
        usage = data.get("usage") or {}
        return LlmResponse(
            text=str(text).strip(),
            model=str(data.get("model") or model),
            tokens_in=usage.get("prompt_tokens"),
            tokens_out=usage.get("completion_tokens"),
            cost_usd=_usage_cost(usage),
        )


@dataclass
class MockCall:
    """Записанный вызов mock-транспорта (только в памяти процесса)."""

    model: str
    purpose: str
    prompt: str


@dataclass
class MockTransport:
    """Транспорт без сети: ответы по назначению запроса или по модели.

    `responses` — словарь «назначение → очередь ответов». Ответ строкой —
    обычный текст ответа модели, словарём — `{"error": "timeout"}` для
    проверки обработки ошибок или `{"text": ..., "cost_usd": ...}`.
    """

    responses: dict[str, list[Any]] = field(default_factory=dict)
    calls: list[MockCall] = field(default_factory=list)
    index: dict[str, int] = field(default_factory=dict)

    def queue(self, purpose: str, *answers: Any) -> "MockTransport":
        self.responses.setdefault(purpose, []).extend(answers)
        return self

    def complete(self, *, model: str, prompt: str, purpose: str) -> LlmResponse:
        self.calls.append(MockCall(model=model, purpose=purpose, prompt=prompt))
        queue = (
            self.responses.get(purpose)
            or self.responses.get(model)
            or self.responses.get("default")
        )
        if not queue:
            raise LlmError("mock_exhausted", f"Нет заготовленного ответа для {purpose}")
        position = self.index.get(purpose, 0)
        if position >= len(queue):
            raise LlmError("mock_exhausted", f"Ответы для {purpose} закончились")
        self.index[purpose] = position + 1
        item = queue[position]
        if isinstance(item, dict) and "error" in item:
            raise LlmError(str(item["error"]), f"Смоделированная ошибка {item['error']}")
        if isinstance(item, dict):
            return LlmResponse(
                text=str(item.get("text", "")),
                model=str(item.get("model") or model),
                tokens_in=item.get("tokens_in"),
                tokens_out=item.get("tokens_out"),
                cost_usd=float(item.get("cost_usd") or 0.0),
            )
        return LlmResponse(text=str(item), model=model, cost_usd=0.0)

    def purposes(self) -> tuple[str, ...]:
        return tuple(call.purpose for call in self.calls)


def build_transport(config: Any, *, responses: dict[str, list[Any]] | None = None) -> LlmTransport:
    """Mock при `config.mock`, иначе OpenRouter."""
    if getattr(config, "mock", False):
        return MockTransport(responses=responses if responses is not None else demo_responses())
    return OpenRouterTransport(
        api_key=getattr(config, "api_key", ""),
        base_url=getattr(config, "base_url", ""),
        timeout=float(getattr(config, "timeout_seconds", 120.0)),
    )


def demo_responses() -> dict[str, list[Any]]:
    """Заготовки для `--mock`: контур проверяется без сети.

    Наряд и результат исполнителя минимальны: изменения не вносятся, поэтому
    такой прогон предназначен для проверки CLI и отчёта, а не для работы.
    """
    import json

    order = {
        "task_id": "mock-task",
        "version": 1,
        "sections": {
            "objective": "Проверка контура без сети",
            "baseline": "файлы не читаются, модель не вызывается",
            "allowed_files": [],
            "forbidden": ["изменять файлы", "запускать команды"],
            "steps": ["ничего не менять"],
            "tests": [],
            "acceptance": ["прогон завершается отчётом"],
            "report_format": "краткий отчёт",
        },
    }
    execution = {
        "task_id": "mock-task",
        "status": "done",
        "changes": [],
        "commands": [],
        "report": {
            "done": ["проверка контура"],
            "tests": [],
            "notes": "mock-режим: изменения не вносились",
        },
    }
    return {
        "planner": [json.dumps(order, ensure_ascii=False)],
        "executor": [json.dumps(execution, ensure_ascii=False)],
    }
