"""Помощники тестов оркестратора: временный репозиторий и поддельный адаптер.

Файл не собирается pytest как тест (имя без `test_`), но импортируется из
тестовых модулей: каталог `tests` попадает в `sys.path`.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from _tools.agent.contracts import TaskContract, render_front_matter, validate_task


def run_git(cwd: Path, *args: str) -> str:
    completed = subprocess.run(
        [
            "git",
            "-c",
            "user.name=Agent Test",
            "-c",
            "user.email=agent@example.invalid",
            *args,
        ],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if completed.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {completed.stderr or completed.stdout}")
    return completed.stdout


def init_repo(root: Path, files: dict[str, str]) -> Path:
    """Создаёт временный git-репозиторий с базовой веткой main и одним коммитом."""
    root.mkdir(parents=True, exist_ok=True)
    run_git(root, "init", "-q")
    run_git(root, "checkout", "-q", "-b", "main")
    write_files(root, files)
    run_git(root, "add", "-A")
    run_git(root, "commit", "-q", "-m", "init")
    return root


def write_files(root: Path, files: dict[str, str]) -> None:
    for relative, content in files.items():
        target = Path(root) / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")


class FakeAdapter:
    """Минимальный адаптер проекта для тестов полного цикла (без MES)."""

    name = "fake"
    version = "0.0.1"
    api_version = 1
    test_root = "tests"
    code_roots = ("src/",)
    migrations_dir: str | None = None

    def __init__(
        self,
        project_root: Path,
        *,
        allowed_commands: tuple[str, ...] = ("python -c",),
        protected: tuple[str, ...] = ("protected/",),
        base_ref: str = "main",
    ) -> None:
        self.project_root = Path(project_root)
        self.base_ref = base_ref
        self._allowed_commands = allowed_commands
        self._protected = protected

    def denylist(self) -> tuple[str, ...]:
        return tuple(f"{prefix}*" for prefix in self._protected)

    def allowed_command_prefixes(self) -> tuple[str, ...]:
        return self._allowed_commands

    def is_test_command(self, command: str) -> bool:
        return "pytest" in command

    def requires_test_command(self, contract: TaskContract) -> bool:
        return False

    def validate_path(self, path: str) -> str | None:
        normalized = path.replace("\\", "/")
        if any(normalized.startswith(prefix) for prefix in self._protected):
            return "protected_path"
        return None

    def context_files(
        self,
        contract: TaskContract,
        *,
        worktree: Path | None = None,
        limit_chars: int = 4000,
    ) -> dict[str, str]:
        base = Path(worktree) if worktree is not None else self.project_root
        result: dict[str, str] = {}
        for path in contract.files_allowlist:
            target = base / path
            if not target.is_file():
                result[path] = "[файл отсутствует]"
                continue
            text = target.read_text(encoding="utf-8", errors="replace")
            result[path] = text[:limit_chars]
        return result

    def schema_checks(self, worktree: Path, contract: TaskContract) -> list[tuple[str, bool, str]]:
        return []


def make_task(**overrides) -> dict:
    """Поля корректного задания для тестов."""
    data = {
        "task_id": "agent-demo-1",
        "task_type": "coding",
        "priority": "normal",
        "objective": "Дополнить функцию sample проверкой пустой строки",
        "files_allowlist": ["src/sample.py", "tests/test_sample.py"],
        "commands_allowlist": ["python -m pytest -q tests/test_sample.py"],
        "acceptance": ["Функция возвращает пустую строку для пустого ввода"],
        "budget_usd": 1.0,
        "max_rounds": 2,
    }
    data.update(overrides)
    return data


def make_contract(adapter=None, **overrides) -> TaskContract:
    result = validate_task(make_task(**overrides), adapter=adapter)
    if not result.ok or result.contract is None:
        raise AssertionError(f"Задание не прошло проверку: {result.errors}")
    return result.contract


def write_task_file(path: Path, **overrides) -> Path:
    data = make_task(**overrides)
    body = overrides.pop("body", "") if "body" in overrides else ""
    text = render_front_matter(data) + ("\n\n" + body if body else "\n")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


SAMPLE_PROJECT = {
    "src/sample.py": "def sample(text: str) -> str:\n    return text\n",
    "tests/test_sample.py": "from src.sample import sample\n\n\ndef test_sample():\n    assert sample('a') == 'a'\n",
    "protected/decisions.md": "решения проекта\n",
}


def demo_repo(tmp_root: Path) -> Path:
    """Временный проект с одним модулем, тестом и защищённым файлом."""
    return init_repo(tmp_root / "repo", SAMPLE_PROJECT)
