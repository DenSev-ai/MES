"""Адаптеры проектов: единственная точка знания о конкретном проекте.

Универсальный пакет не знает ни одного пути MES. Проект подключается
адаптером: имя, версия, версия API, защищённые пути, разрешённые команды,
каталог миграций и правила чтения файлов для моделей.

Совместимость: адаптер объявляет `api_version`, пакет поддерживает диапазон
`SUPPORTED_ADAPTER_API`. Несовпадение — понятная ошибка, а не тихая работа.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from ..config import ADAPTER_API_VERSION, SUPPORTED_ADAPTER_API


class AdapterCompatibilityError(RuntimeError):
    """Адаптер несовместим с версией пакета."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@runtime_checkable
class ProjectAdapter(Protocol):
    """Контракт адаптера. Пакет вызывает только эти методы."""

    name: str
    version: str
    api_version: int
    project_root: Path
    base_ref: str
    test_root: str
    code_roots: tuple[str, ...]
    migrations_dir: str | None

    def denylist(self) -> tuple[str, ...]:  # pragma: no cover - протокол
        ...

    def allowed_command_prefixes(self) -> tuple[str, ...]:  # pragma: no cover - протокол
        ...

    def is_test_command(self, command: str) -> bool:  # pragma: no cover - протокол
        ...

    def requires_test_command(self, contract: Any) -> bool:  # pragma: no cover - протокол
        ...

    def validate_path(self, path: str) -> str | None:  # pragma: no cover - протокол
        ...

    def context_files(
        self, contract: Any, *, worktree: Path | None = None, limit_chars: int = 4000
    ) -> dict[str, str]:  # pragma: no cover - протокол
        ...

    def readonly_context_files(
        self,
        contract: Any,
        *,
        worktree: Path | None = None,
        limit_chars: int = 2000,
    ) -> dict[str, str]:  # pragma: no cover - протокол (необязательный метод)
        ...

    def schema_checks(
        self, worktree: Path, contract: Any
    ) -> list[tuple[str, bool, str]]:  # pragma: no cover - протокол
        ...


REQUIRED_ATTRIBUTES = (
    "name",
    "version",
    "api_version",
    "project_root",
    "base_ref",
    "test_root",
    "code_roots",
)


def check_compatibility(adapter: Any) -> None:
    """Проверяет версию API и обязательные атрибуты адаптера."""
    for attribute in REQUIRED_ATTRIBUTES:
        if not hasattr(adapter, attribute):
            raise AdapterCompatibilityError(
                "adapter_incomplete", f"Адаптер не объявляет обязательное поле «{attribute}»"
            )
    api_version = int(getattr(adapter, "api_version"))
    low, high = SUPPORTED_ADAPTER_API
    if not low <= api_version <= high:
        raise AdapterCompatibilityError(
            "adapter_incompatible",
            f"Адаптер {getattr(adapter, 'name', '?')} объявляет API {api_version}, "
            f"пакет поддерживает {low}–{high} (версия пакета {ADAPTER_API_VERSION})",
        )
    for method in (
        "denylist",
        "allowed_command_prefixes",
        "is_test_command",
        "requires_test_command",
        "validate_path",
        "context_files",
        "schema_checks",
    ):
        if not callable(getattr(adapter, method, None)):
            raise AdapterCompatibilityError(
                "adapter_incomplete", f"Адаптер не реализует метод «{method}»"
            )


def get_adapter(name: str = "mes", project_root: Path | str | None = None, **kwargs: Any) -> Any:
    """Возвращает адаптер по имени проекта."""
    registry = _registry()
    factory = registry.get(name)
    if factory is None:
        raise AdapterCompatibilityError(
            "adapter_unknown",
            f"Адаптер «{name}» не зарегистрирован; доступны: {', '.join(sorted(registry))}",
        )
    adapter = factory(project_root) if project_root is not None else factory()
    check_compatibility(adapter)
    return adapter


def _registry() -> dict[str, Any]:
    """Реестр адаптеров; импорт внутри функции исключает циклы."""
    from .mes import MesAdapter

    return {"mes": MesAdapter}


def available_adapters() -> tuple[str, ...]:
    return tuple(sorted(_registry()))
