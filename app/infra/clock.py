"""Часы: единая точка получения времени (для тестов и планировщика)."""

from __future__ import annotations

from datetime import datetime, timezone
from zoneinfo import ZoneInfo

MSK = ZoneInfo("Europe/Moscow")


class Clock:
    """Интерфейс часов. Заменяется в тестах фиксированным временем."""

    def now_utc(self) -> datetime:
        return datetime.now(timezone.utc)

    def now_iso(self) -> str:
        return self.now_utc().isoformat(timespec="seconds")

    def now_msk(self) -> datetime:
        return self.now_utc().astimezone(MSK)

    def today_iso(self) -> str:
        return self.now_msk().date().isoformat()

    def month_key(self) -> str:
        return self.now_msk().strftime("%Y-%m")


class FrozenClock(Clock):
    """Часы с фиксированным моментом времени (тесты)."""

    def __init__(self, moment: datetime) -> None:
        if moment.tzinfo is None:
            raise ValueError("FrozenClock requires timezone-aware datetime")
        self._moment = moment

    def set(self, moment: datetime) -> None:
        if moment.tzinfo is None:
            raise ValueError("FrozenClock requires timezone-aware datetime")
        self._moment = moment

    def now_utc(self) -> datetime:
        return self._moment.astimezone(timezone.utc)


clock = Clock()
