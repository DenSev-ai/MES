"""Универсальный внутренний оркестратор двухмодельной схемы (MES-D016, MES-D094).

Пакет не зависит от бизнес-логики MES: проект подключается адаптером
(`_tools/agent/adapters`). Первый адаптер — MES (`adapters/mes.py`).

Состав:
- `contracts` — контракт задания, схемы и проверка JSON;
- `config` — конфигурация, бюджеты, часы;
- `router` — детерминированный роутер без вызова модели;
- `planner` — планировщик (сильная модель), выпускает наряд;
- `executor` — исполнитель (дешёвая модель), работает только в allowlist;
- `verifier` — верификатор без модели: арбитр результата;
- `orchestrator` — состояния, возвраты, Assisted-режим, журнал и метрики;
- `retention` — очистка накопленных данных старше 15 дней;
- `cli` — команды `python -m _tools.agent ...`.

Версионирование: пакет использует семантическое версионирование
(`AGENT_VERSION`), адаптер объявляет `api_version`, совместимость проверяется
диапазоном `SUPPORTED_ADAPTER_API`.
"""

from __future__ import annotations

from .config import (
    ADAPTER_API_VERSION,
    AGENT_VERSION,
    SUPPORTED_ADAPTER_API,
    AgentConfig,
    ModelConfig,
)

__all__ = [
    "ADAPTER_API_VERSION",
    "AGENT_VERSION",
    "SUPPORTED_ADAPTER_API",
    "AgentConfig",
    "ModelConfig",
]
