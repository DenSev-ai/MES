"""Изоляция работы: git worktree вне проекта и запрет опасных операций Git.

Правила (раздел 10 задания):
- основная ветка проекта не меняется напрямую;
- worktree создаётся вне каталога проекта;
- merge, tag, push, reset, rebase и clean недоступны оркестратору.

Все вызовы Git идут через `assert_git_allowed`: операция проверяется по
подкоманде, а не по тексту аргументов, чтобы сообщение коммита со словом
«merge» не блокировало работу.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path

FORBIDDEN_GIT_OPS = ("merge", "tag", "push", "reset", "rebase", "clean", "filter-branch")
ALLOWED_GIT_OPS = (
    "worktree",
    "status",
    "diff",
    "add",
    "commit",
    "rev-parse",
    "log",
    "show",
    "check-ignore",
    "ls-files",
)
DEFAULT_TIMEOUT = 180


class WorkspaceError(RuntimeError):
    """Ошибка изоляции: код пригоден для журнала и отчёта."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class WorktreeInfo:
    """Созданный worktree изолированной ветки."""

    path: Path
    branch: str
    base_ref: str
    task_id: str

    def to_dict(self) -> dict[str, object]:
        return {
            "path": str(self.path),
            "branch": self.branch,
            "base_ref": self.base_ref,
            "task_id": self.task_id,
        }


def assert_git_allowed(args: tuple[str, ...] | list[str]) -> None:
    """Запрещает опасные операции Git до запуска процесса."""
    if not args:
        raise WorkspaceError("bad_git_args", "Пустой вызов Git")
    operation = str(args[0])
    if operation in FORBIDDEN_GIT_OPS:
        raise WorkspaceError(
            "forbidden_git_op",
            f"Операция Git «{operation}» запрещена оркестратору (MES-D114, раздел 10 задания)",
        )
    if operation not in ALLOWED_GIT_OPS:
        raise WorkspaceError("unknown_git_op", f"Операция Git «{operation}» не разрешена")
    if operation == "worktree":
        action = str(args[1]) if len(args) > 1 else ""
        if action not in ("add", "list", "remove", "prune"):
            raise WorkspaceError(
                "forbidden_git_op", f"Действие worktree «{action}» не разрешено"
            )


def _git(
    cwd: Path,
    args: tuple[str, ...] | list[str],
    *,
    timeout: int = DEFAULT_TIMEOUT,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    assert_git_allowed(args)
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:  # pragma: no cover - Windows без git
        raise WorkspaceError("git_not_found", "Git не найден в PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise WorkspaceError("git_timeout", "Git не ответил вовремя") from exc
    if check and completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        raise WorkspaceError(
            "git_failed",
            f"git {' '.join(args)} завершился с кодом {completed.returncode}: "
            + (detail[-1] if detail else "без сообщения"),
        )
    return completed


def status_porcelain(repo: Path) -> tuple[str, ...]:
    """Строки `git status --porcelain`."""
    completed = _git(repo, ("status", "--porcelain", "--untracked-files=all"))
    return tuple(line for line in completed.stdout.splitlines() if line.strip())


def parse_status_lines(lines: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    """Пути из строк статуса: учитывает переименования «старый -> новый»."""
    paths: list[str] = []
    for line in lines:
        text = line.rstrip()
        if len(text) < 4:
            continue
        raw = text[3:].strip()
        if " -> " in raw:
            raw = raw.split(" -> ", 1)[1]
        path = raw.strip().strip('"').replace("\\", "/")
        if path and path not in paths:
            paths.append(path)
    return tuple(paths)


def changed_files(repo: Path) -> tuple[str, ...]:
    return parse_status_lines(status_porcelain(repo))


def current_branch(repo: Path) -> str:
    completed = _git(repo, ("rev-parse", "--abbrev-ref", "HEAD"))
    return completed.stdout.strip()


def head_sha(repo: Path) -> str:
    completed = _git(repo, ("rev-parse", "HEAD"))
    return completed.stdout.strip()


def create_worktree(
    project_root: Path,
    worktrees_dir: Path,
    task_id: str,
    *,
    branch: str | None = None,
    base_ref: str = "HEAD",
) -> WorktreeInfo:
    """Создаёт worktree вне проекта на изолированной ветке `auto/<id>`."""
    root = Path(project_root).resolve()
    target_root = Path(worktrees_dir).resolve()
    if is_inside(target_root, root):
        raise WorkspaceError(
            "worktree_inside_project",
            "Worktree должен создаваться вне каталога проекта (раздел 10 задания)",
        )
    safe_id = "".join(char if char.isalnum() or char in "-._" else "_" for char in task_id)
    target = target_root / (safe_id.strip("._") or "task")
    if target.exists():
        raise WorkspaceError("worktree_exists", f"Каталог worktree уже существует: {target}")
    branch_name = branch or f"auto/{task_id}"
    target_root.mkdir(parents=True, exist_ok=True)
    _git(root, ("worktree", "add", "-b", branch_name, str(target), base_ref))
    return WorktreeInfo(path=target, branch=branch_name, base_ref=base_ref, task_id=task_id)


def remove_worktree(project_root: Path, info: WorktreeInfo) -> None:
    """Удаляет worktree по явной команде; автоматически не вызывается."""
    root = Path(project_root).resolve()
    _git(root, ("worktree", "remove", "--force", str(info.path)))
    _git(root, ("worktree", "prune"))


def add_intent(repo: Path) -> None:
    """Помечает новые файлы как intent-to-add, чтобы `git diff` их видел."""
    _git(repo, ("add", "--intent-to-add", "--all"))


def diff_check(repo: Path) -> tuple[bool, str]:
    """`git diff --check`: пробельные ошибки и конфликтные маркеры."""
    add_intent(repo)
    completed = _git(repo, ("diff", "--check"), check=False)
    output = (completed.stdout or completed.stderr or "").strip()
    return completed.returncode == 0, output


def diff_text(repo: Path, base_ref: str = "HEAD") -> str:
    """Diff изменений относительно базовой точки."""
    add_intent(repo)
    completed = _git(repo, ("diff", base_ref), check=False)
    return completed.stdout


def stage_all(repo: Path) -> None:
    _git(repo, ("add", "--all"))


def commit_all(repo: Path, message: str) -> str:
    """Фиксирует изменения в изолированной ветке. Возвращает SHA коммита."""
    stage_all(repo)
    completed = _git(repo, ("commit", "-m", message), check=False)
    if completed.returncode != 0:
        text = (completed.stdout or "") + (completed.stderr or "")
        if "nothing to commit" in text.lower():
            raise WorkspaceError("nothing_to_commit", "Нет изменений для коммита")
        raise WorkspaceError(
            "git_failed", f"git commit завершился с ошибкой: {text.strip()[:200]}"
        )
    return head_sha(repo)


def snapshot(project_root: Path) -> dict[str, object]:
    """Снимок состояния основной копии: ветка, HEAD и строки статуса."""
    root = Path(project_root).resolve()
    return {
        "branch": current_branch(root),
        "head": head_sha(root),
        "status": list(status_porcelain(root)),
    }

    return completed


def is_inside(child: Path, parent: Path) -> bool:
    """Проверяет, находится ли путь внутри другого (после разрешения)."""
    try:
        child_path = Path(child).resolve()
        parent_path = Path(parent).resolve()
    except OSError:  # pragma: no cover - недоступный путь
        return False
    return child_path == parent_path or parent_path in child_path.parents
