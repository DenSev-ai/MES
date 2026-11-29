"""Реестр модулей MES (MES-D036).

Единственное место, где перечислены модули, их версии и состояние.
Состояние и версии попадают в еженедельный технический отчёт (FR-10).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

MODULE_VERSION = "0.1.0"


@dataclass(frozen=True)
class ModuleInfo:
    id: str
    title: str
    requirements: tuple[str, ...]
    version: str = MODULE_VERSION
    state: str = "enabled"          # enabled | degraded | disabled
    note: str = ""


MODULES: tuple[ModuleInfo, ...] = (
    ModuleInfo("MOD-ACCESS", "Профиль установки и доступ", ("NFR-04", "MES-D109")),
    ModuleInfo("MOD-SETTINGS", "Настройки", ("MES-D105", "MES-D106")),
    ModuleInfo("MOD-GROUPS", "Направления, группы, расписание", ("FR-01",)),
    ModuleInfo("MOD-LOAD", "Анализ загрузки", ("FR-02",)),
    ModuleInfo("MOD-INQUIRY", "Клиентский цикл", ("FR-03",)),
    ModuleInfo("MOD-CONTACT", "Повторный контакт", ("FR-04",)),
    ModuleInfo("MOD-MATERIALS", "Материалы", ("FR-05",)),
    ModuleInfo("MOD-APPROVAL", "Пакеты согласования", ("FR-05",)),
    ModuleInfo("MOD-CONSENT", "Согласия", ("FR-08",), state="planned",
               note="отметки о наличии внешних документов — подэтап 4.2"),
    ModuleInfo("MOD-MARKET", "Мониторинг рынка", ("FR-07",), state="planned"),
    ModuleInfo("MOD-ANALYTICS", "Аналитика и показатель успеха", ("FR-06",), state="planned"),
    ModuleInfo("MOD-AI", "ИИ-операции и бюджет", ("FR-11",), state="planned"),
    ModuleInfo("MOD-NOTIFY", "Уведомления", ("FR-10",), state="planned"),
    ModuleInfo("MOD-JOURNAL", "Журналы и технический отчёт", ("FR-10", "NFR-05")),
    ModuleInfo("MOD-BACKUP", "Резервное копирование", ("FR-12", "MES-D108")),
    ModuleInfo("MOD-RETENTION", "Сроки хранения и уничтожение", ("FR-09", "MES-D086")),
)


def get_module(module_id: str) -> ModuleInfo:
    for module in MODULES:
        if module.id == module_id:
            return module
    raise KeyError(f"Unknown module: {module_id}")


def enabled_modules() -> Iterable[ModuleInfo]:
    return tuple(m for m in MODULES if m.state == "enabled")


def module_report() -> list[dict[str, str]]:
    """Краткая сводка для интерфейса и технического отчёта."""
    return [
        {"id": m.id, "title": m.title, "version": m.version, "state": m.state, "note": m.note}
        for m in MODULES
    ]
