"""Адаптер проекта MES: пути, защита правил и проверки базы данных.

Знание о конкретном проекте собрано здесь:
- защищённые пути (решения, стандарт, требования, архитектура, данные);
- разрешённые команды проверки (pytest, compileall, git diff --check);
- правила схемы БД: каталог миграций и последовательность номеров;
- чтение файлов для моделей: только allowlist, только текст, с ограничением.

Адаптер не вызывает моделей и не решает, что считать успехом: это работа
планировщика, исполнителя и верификатора.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

from ..config import ADAPTER_API_VERSION

ADAPTER_NAME = "mes"
ADAPTER_VERSION = "0.1.0"
API_VERSION = ADAPTER_API_VERSION

PROTECTED_PATHS = (
    ".clinerules",
    "VIBE_CODING_STANDARD.docx",
    "docs/DECISIONS.md",
    "docs/ARCHIVE.md",
    "docs/STAGE_LOG.md",
    "SPECIFICATION.md",
    "ARCHITECTURE.md",
    "TEST_PLAN.md",
)
DENIED_PREFIXES = (
    "data/",
    "data_test",
    "backups",
    ".venv/",
    ".git/",
    "secrets",
)
ALLOWED_COMMANDS = (
    "python -m pytest",
    ".venv/scripts/python.exe -m pytest",
    "python -m compileall",
    "git diff --check",
)
CODE_ROOTS = ("app/", "tests/", "_tools/", "run_mes.py")
MIGRATION_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
CONTEXT_LIMIT_CHARS = 4000
# Read-only контекст передаётся модели в необходимом объёме (MES-D236, D-9).
READONLY_CONTEXT_LIMIT_CHARS = 2000


def _normalize(path: str) -> str:
    normalized = str(path).replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


class MesAdapter:
    """Первый проект схемы: MES (`d:\\My_projects\\MES` по умолчанию)."""

    name = ADAPTER_NAME
    version = ADAPTER_VERSION
    api_version = API_VERSION
    test_root = "tests"
    code_roots = CODE_ROOTS
    migrations_dir: str | None = "app/infra/migrations"

    def __init__(
        self,
        project_root: Path | str | None = None,
        *,
        base_ref: str = "main",
        protected: Iterable[str] = PROTECTED_PATHS,
        denied_prefixes: Iterable[str] = DENIED_PREFIXES,
        allowed_commands: Iterable[str] = ALLOWED_COMMANDS,
    ) -> None:
        self.project_root = (
            Path(project_root).expanduser().resolve()
            if project_root is not None
            else Path(__file__).resolve().parents[3]
        )
        self.base_ref = base_ref
        self._protected = tuple(_normalize(item) for item in protected)
        self._denied_prefixes = tuple(_normalize(item) for item in denied_prefixes)
        self._allowed_commands = tuple(_normalize(item).lower() for item in allowed_commands)

    def denylist(self) -> tuple[str, ...]:
        """Защищённые пути и префиксы: решения, стандарт, требования, данные."""
        return self._protected + tuple(f"{prefix}*" for prefix in self._denied_prefixes)

    def validate_path(self, path: str) -> str | None:
        """Код ошибки для запрещённого пути или None."""
        normalized = _normalize(path)
        if not normalized:
            return "empty_path"
        if normalized in self._protected:
            return "protected_path"
        if any(normalized.startswith(prefix) for prefix in self._denied_prefixes):
            return "denied_path"
        return None

    def allowed_command_prefixes(self) -> tuple[str, ...]:
        return ALLOWED_COMMANDS


    def _base(self, worktree: Path | None) -> Path:
        return Path(worktree) if worktree is not None else self.project_root

    def context_files(
        self,
        contract: Any,
        *,
        worktree: Path | None = None,
        limit_chars: int = CONTEXT_LIMIT_CHARS,
    ) -> dict[str, str]:
        """Содержимое разрешённых файлов. Защищённые и бинарные не читаются."""
        allowed: list[str] = []
        for raw_path in getattr(contract, "files_allowlist", ()):
            path = _normalize(raw_path)
            if self.validate_path(path):
                continue
            allowed.append(path)
        return self._read_files(allowed, worktree, limit_chars)

    def readonly_context_files(
        self,
        contract: Any,
        *,
        worktree: Path | None = None,
        limit_chars: int = READONLY_CONTEXT_LIMIT_CHARS,
    ) -> dict[str, str]:
        """Справочные read-only файлы: пути без секретов, содержимое с лимитом."""
        paths: list[str] = []
        for raw_path in getattr(contract, "read_files", ()):
            path = _normalize(raw_path)
            if self.validate_path(path):
                continue
            paths.append(path)
        return self._read_files(paths, worktree, limit_chars)

    def _read_files(
        self,
        paths: Iterable[str],
        worktree: Path | None,
        limit_chars: int,
    ) -> dict[str, str]:
        """Читает текстовые файлы внутри проекта; содержимое обрезается по лимиту."""
        base = self._base(worktree).resolve()
        result: dict[str, str] = {}
        for path in paths:
            target = (base / path).resolve()
            if target != base and base not in target.parents:
                continue
            if not target.is_file():
                result[path] = "[файл отсутствует в исходном состоянии]"
                continue
            try:
                raw = target.read_bytes()
            except OSError:
                result[path] = "[файл недоступен для чтения]"
                continue
            if b"\x00" in raw[:1024]:
                result[path] = "[бинарный файл: содержимое не передаётся]"
                continue
            text = raw.decode("utf-8", errors="replace")
            if len(text) > limit_chars:
                text = text[:limit_chars] + "\n[фрагмент обрезан по лимиту]"
            result[path] = text
        return result

    def schema_checks(self, worktree: Path, contract: Any) -> list[tuple[str, bool, str]]:
        """Проверки миграций: имена по шаблону и непрерывная нумерация."""
        if not self.migrations_dir:
            return []
        if not getattr(contract, "touches_db", False):
            return []
        directory = Path(worktree) / self.migrations_dir
        if not directory.is_dir():
            return [
                (
                    "db_migrations",
                    False,
                    f"Каталог миграций не найден: {self.migrations_dir}",
                )
            ]
        files = sorted(path.name for path in directory.glob("*.sql"))
        if not files:
            return [("db_migrations", False, "В каталоге миграций нет файлов *.sql")]
        bad_names = [name for name in files if not MIGRATION_RE.match(name)]
        naming_ok = not bad_names
        detail = (
            "имена миграций соответствуют шаблону NNNN_name.sql"
            if naming_ok
            else "некорректные имена миграций: " + ", ".join(bad_names)
        )
        numbers = [
            int(MIGRATION_RE.match(name).group(1))
            for name in files
            if MIGRATION_RE.match(name)
        ]
        sequence_ok = numbers == list(range(1, len(numbers) + 1))
        sequence_detail = (
            f"миграции идут подряд: 1–{len(numbers)}"
            if sequence_ok
            else "нумерация миграций не непрерывна: " + ", ".join(map(str, numbers))
        )
        return [
            ("db_migrations_naming", naming_ok, detail),
            ("db_migrations_sequence", sequence_ok, sequence_detail),
        ]

    def describe(self) -> dict[str, object]:
        return {
            "name": self.name,
            "version": self.version,
            "api_version": self.api_version,
            "project_root": str(self.project_root),
            "base_ref": self.base_ref,
            "test_root": self.test_root,
            "code_roots": list(self.code_roots),
            "migrations_dir": self.migrations_dir,
            "protected": list(self._protected),
            "denied_prefixes": list(self._denied_prefixes),
            "allowed_commands": list(ALLOWED_COMMANDS),
        }

    def is_test_command(self, command: str) -> bool:
        return "pytest" in command.lower()

    def requires_test_command(self, contract: Any) -> bool:
        """Задача, меняющая код или тесты, обязана прогнать pytest."""
        paths = [_normalize(path) for path in getattr(contract, "files_allowlist", ())]
        return any(path.startswith(root) for path in paths for root in CODE_ROOTS)
