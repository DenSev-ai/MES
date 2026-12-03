"""Результат внешней доставки уведомления (FR-10, MES-D241).

Исходы:
- `sent` — внешний канал принял сообщение;
- `temporary` — временный сбой, допустим один повтор через 10 минут;
- `permanent` — постоянная ошибка (авторизация, адрес, конфигурация),
  повтор не выполняется;
- `uncertain` — результат неизвестен (соединение оборвалось после передачи
  запроса), автоматический повтор запрещён.
"""

from __future__ import annotations

from dataclasses import dataclass

OUTCOMES = frozenset({"sent", "temporary", "permanent", "uncertain"})


@dataclass(frozen=True)
class DeliveryResult:
    outcome: str
    code: str = ""
    message: str = ""

    def __post_init__(self) -> None:
        if self.outcome not in OUTCOMES:
            raise ValueError(f"Недопустимый исход доставки: {self.outcome}")


def sent(code: str = "ok", message: str = "") -> DeliveryResult:
    return DeliveryResult("sent", code, message)


def temporary(code: str, message: str = "") -> DeliveryResult:
    return DeliveryResult("temporary", code, message)


def permanent(code: str, message: str = "") -> DeliveryResult:
    return DeliveryResult("permanent", code, message)


def uncertain(code: str, message: str = "") -> DeliveryResult:
    return DeliveryResult("uncertain", code, message)
