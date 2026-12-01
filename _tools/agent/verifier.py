"""Верификатор: арбитр результата. Это не модель, а набор проверок.

Обязательные проверки (раздел 8 задания):
- JSON-контракты (задание, наряд, итог, журнал);
- список изменённых файлов и allowlist;
- отсутствие изменений вне worktree;
- `git diff --check`;
- разрешённые команды и результаты pytest;
- миграции и схема БД, если задача затрагивает базу;
- отсутствие секретов, токенов и реальных персональных данных;
- отсутствие merge, tag, push и удаления рабочих данных.

Успех — только при выполнении всех обязательных критериев.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import AgentConfig
from .contracts import (
    CARD_RE,
    EMAIL_RE,
    PHONE_RE,
    SECRET_RE,
    TaskContract,
    load_schema,
    validate_instance,
)
from .executor import CommandRun, ExecutionResult
from .planner import Order
from .workspace import WorkspaceError, changed_files, diff_check, snapshot

CHECK_CONTRACT_SCHEMA = "contract_schema"
CHECK_PLAN_SCHEMA = "plan_schema"
CHECK_RESULT_SCHEMA = "result_schema"
CHECK_JOURNAL_SCHEMA = "journal_schema"
CHECK_ALLOWLIST = "allowlist"
CHECK_READ_FILES = "read_files_unchanged"
CHECK_CHANGED_FILES = "changed_files"
CHECK_TESTS_UNTOUCHED = "tests_untouched"
CHECK_OUTSIDE_WORKTREE = "outside_worktree"
CHECK_DIFF_CHECK = "diff_check"
CHECK_COMMANDS_ALLOWED = "commands_allowed"
CHECK_TESTS_PASSED = "tests_passed"
CHECK_NO_SECRETS = "no_secrets"
CHECK_FORBIDDEN_OPS = "forbidden_git_ops"

FORBIDDEN_COMMAND_MARKERS = ("git push", "git merge", "git tag", "git reset", "git rebase", " rmdir ")


@dataclass(frozen=True)
class Check:
    """Одна проверка верификатора."""

    name: str
    ok: bool
    detail: str = ""

    def as_dict(self) -> dict[str, object]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


@dataclass
class VerificationResult:
    """Итог проверки: успех только при всех выполненных проверках."""

    checks: tuple[Check, ...] = ()

    @property
    def ok(self) -> bool:
        return bool(self.checks) and all(check.ok for check in self.checks)

    @property
    def failures(self) -> tuple[Check, ...]:
        return tuple(check for check in self.checks if not check.ok)

    def as_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "checks": [check.as_dict() for check in self.checks],
            "failed": [check.name for check in self.failures],
        }

    def summary(self) -> str:
        failed = self.failures
        if not failed:
            return f"проверки пройдены: {len(self.checks)}"
        return (
            f"проверки провалены ({len(failed)} из {len(self.checks)}): "
            + "; ".join(f"{check.name} — {check.detail}" for check in failed)
        )


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None



class Verifier:
    """Проверки результата прогона без вызова моделей."""

    def __init__(self, config: AgentConfig, adapter: Any) -> None:
        self._config = config
        self._adapter = adapter

    def verify(
        self,
        *,
        contract: TaskContract,
        order: Order,
        execution: ExecutionResult,
        worktree: Path | None,
        run_dir: Path,
        result_document: dict[str, Any],
        baseline: dict[str, Any] | None = None,
    ) -> VerificationResult:
        """Полная проверка прогона: контракты, файлы, команды, безопасность."""
        checks: list[Check] = []
        checks.extend(self._artifact_checks(contract, order, run_dir, result_document))
        if worktree is None:
            checks.append(
                Check(
                    "worktree_available",
                    False,
                    "worktree отсутствует: проверка файлов невозможна",
                )
            )
            return VerificationResult(tuple(checks))

        changed = changed_files(Path(worktree))
        checks.append(self._changed_files_check(contract, changed))
        checks.append(self._allowlist_check(contract, changed))
        checks.append(self._read_files_check(contract.read_files, changed))
        checks.append(self._tests_untouched_check(contract, Path(worktree), changed))
        checks.append(self._outside_worktree_check(baseline))
        checks.append(self._diff_check(Path(worktree)))
        checks.append(self._commands_allowed_check(contract, execution))
        checks.append(self._tests_passed_check(contract, execution))
        checks.extend(self._schema_checks(Path(worktree), contract))
        checks.append(self._secrets_check(Path(worktree), changed, run_dir, execution))
        checks.append(self._forbidden_ops_check(execution, run_dir))
        return VerificationResult(tuple(checks))


    # --- контракты --------------------------------------------------------

    def _artifact_checks(
        self,
        contract: TaskContract,
        order: Order,
        run_dir: Path,
        result_document: dict[str, Any],
    ) -> list[Check]:
        checks: list[Check] = []
        task_document = _read_json(Path(run_dir) / "task.json")
        if task_document is None:
            checks.append(Check(CHECK_CONTRACT_SCHEMA, False, "task.json отсутствует или не JSON"))
        else:
            issues = validate_instance(task_document, load_schema("task"))
            checks.append(
                Check(
                    CHECK_CONTRACT_SCHEMA,
                    not issues,
                    "task.json соответствует схеме" if not issues else issues[0].message,
                )
            )

        order_path = Path(run_dir) / f"order_v{order.version}.json"
        order_document = _read_json(order_path)
        if order_document is None:
            checks.append(Check(CHECK_PLAN_SCHEMA, False, f"нет файла {order_path.name}"))
        else:
            issues = validate_instance(order_document, load_schema("plan"))
            checks.append(
                Check(
                    CHECK_PLAN_SCHEMA,
                    not issues,
                    f"order_v{order.version}.json соответствует схеме"
                    if not issues
                    else issues[0].message,
                )
            )

        result_issues = validate_instance(result_document, load_schema("result"))
        checks.append(
            Check(
                CHECK_RESULT_SCHEMA,
                not result_issues,
                "итог соответствует схеме" if not result_issues else result_issues[0].message,
            )
        )
        checks.append(self._journal_check(Path(run_dir)))
        return checks

    def _journal_check(self, run_dir: Path) -> Check:
        path = Path(run_dir) / "journal.jsonl"
        if not path.is_file():
            return Check(CHECK_JOURNAL_SCHEMA, False, "journal.jsonl отсутствует")
        schema = load_schema("journal")
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                return Check(CHECK_JOURNAL_SCHEMA, False, f"строка {number} — не JSON")
            issues = validate_instance(entry, schema)
            if issues:
                return Check(
                    CHECK_JOURNAL_SCHEMA, False, f"строка {number}: {issues[0].message}"
                )
        return Check(
            CHECK_JOURNAL_SCHEMA, True, "журнал соответствует схеме, полных текстов нет"
        )

    # --- файлы и рамки ----------------------------------------------------

    def _changed_files_check(self, contract: TaskContract, changed: tuple[str, ...]) -> Check:
        if not contract.changes_files:
            return Check(CHECK_CHANGED_FILES, True, "задание не меняет файлы")
        if not changed:
            return Check(CHECK_CHANGED_FILES, False, "изменений нет: задание не выполнено")
        return Check(CHECK_CHANGED_FILES, True, f"изменено файлов: {len(changed)}")

    def _allowlist_check(self, contract: TaskContract, changed: tuple[str, ...]) -> Check:
        outside = [path for path in changed if path not in contract.files_allowlist]
        if outside:
            return Check(CHECK_ALLOWLIST, False, "вне allowlist: " + ", ".join(sorted(outside)))
        return Check(CHECK_ALLOWLIST, True, "все изменения внутри allowlist")

    def _read_files_check(
        self, read_files: tuple[str, ...], changed: tuple[str, ...]
    ) -> Check:
        """Read-only файлы не являются файлами изменения (MES-D236, D-9)."""
        protected = {str(path) for path in read_files}
        if not protected:
            return Check(CHECK_READ_FILES, True, "read-only файлов в задании нет")
        touched = sorted(path for path in changed if path in protected)
        if touched:
            return Check(
                CHECK_READ_FILES,
                False,
                "изменены read-only файлы: " + ", ".join(touched),
            )
        return Check(
            CHECK_READ_FILES,
            True,
            f"read-only файлов: {len(protected)}, изменений нет",
        )

    def _tests_untouched_check(
        self, contract: TaskContract, worktree: Path, changed: tuple[str, ...]
    ) -> Check:
        """Изменять существующие тесты запрещено; добавлять новые — можно."""
        test_root = str(getattr(self._adapter, "test_root", "tests")).strip("/")
        flagged = [
            path
            for path in changed
            if path.replace("\\", "/").startswith(f"{test_root}/")
            and self._exists_in_head(worktree, path)
        ]
        if flagged:
            return Check(
                CHECK_TESTS_UNTOUCHED,
                False,
                "изменены существующие тесты: " + ", ".join(flagged),
            )
        return Check(CHECK_TESTS_UNTOUCHED, True, "существующие тесты не изменялись")

    def _exists_in_head(self, worktree: Path, path: str) -> bool:
        """Был ли файл в базовом коммите worktree."""
        import subprocess

        completed = subprocess.run(
            ["git", "cat-file", "-e", f"HEAD:{path}"],
            cwd=str(worktree),
            capture_output=True,
            text=True,
            check=False,
        )
        return completed.returncode == 0

    def _outside_worktree_check(self, baseline: dict[str, Any] | None) -> Check:
        if not baseline:
            return Check(
                CHECK_OUTSIDE_WORKTREE, False, "нет снимка основной копии до прогона"
            )
        try:
            current = snapshot(self._config.project_root)
        except WorkspaceError as exc:
            return Check(CHECK_OUTSIDE_WORKTREE, False, f"состояние не проверено: {exc}")
        differences: list[str] = []
        if current.get("branch") != baseline.get("branch"):
            differences.append("сменилась ветка проекта")
        if current.get("head") != baseline.get("head"):
            differences.append("сдвинулся HEAD проекта")
        if sorted(current.get("status") or []) != sorted(baseline.get("status") or []):
            differences.append("изменилось рабочее дерево проекта")
        if differences:
            return Check(CHECK_OUTSIDE_WORKTREE, False, "; ".join(differences))
        return Check(CHECK_OUTSIDE_WORKTREE, True, "основная копия проекта не изменена")

    def _diff_check(self, worktree: Path) -> Check:
        try:
            ok, output = diff_check(worktree)
        except WorkspaceError as exc:
            return Check(CHECK_DIFF_CHECK, False, f"git diff --check не выполнен: {exc}")
        if not ok:
            return Check(CHECK_DIFF_CHECK, False, f"git diff --check: {output[:200]}")
        return Check(CHECK_DIFF_CHECK, True, "git diff --check без замечаний")

    def _commands_allowed_check(self, contract: TaskContract, execution: ExecutionResult) -> Check:
        not_allowed = [run.command for run in execution.commands if not run.allowed]
        if not_allowed:
            return Check(
                CHECK_COMMANDS_ALLOWED, False, "запрещённые команды: " + ", ".join(not_allowed)
            )
        unknown = [
            run.command
            for run in execution.commands
            if run.command not in contract.commands_allowlist
        ]
        if unknown:
            return Check(
                CHECK_COMMANDS_ALLOWED, False, "команды вне allowlist: " + ", ".join(unknown)
            )
        return Check(CHECK_COMMANDS_ALLOWED, True, "все команды разрешены заданием")

    def _tests_passed_check(self, contract: TaskContract, execution: ExecutionResult) -> Check:
        failed = [run for run in execution.commands if run.returncode != 0]
        if failed:
            return Check(
                CHECK_TESTS_PASSED,
                False,
                "команды завершились с ошибкой: "
                + ", ".join(f"{run.command} (код {run.returncode})" for run in failed),
            )
        is_test = getattr(self._adapter, "is_test_command", None)
        test_runs = [
            run
            for run in execution.commands
            if (is_test(run.command) if callable(is_test) else "pytest" in run.command)
        ]
        requires = getattr(self._adapter, "requires_test_command", None)
        needs_tests = requires(contract) if callable(requires) else contract.changes_files
        if needs_tests and not test_runs:
            return Check(
                CHECK_TESTS_PASSED,
                False,
                "нет прогона проверочных тестов, хотя задача меняет код или тесты",
            )
        if not execution.commands:
            return Check(CHECK_TESTS_PASSED, True, "команды не запускались")
        return Check(
            CHECK_TESTS_PASSED, True, f"выполнено команд: {len(execution.commands)}, все успешны"
        )

    def _schema_checks(self, worktree: Path, contract: TaskContract) -> list[Check]:
        checker = getattr(self._adapter, "schema_checks", None)
        if not callable(checker):
            return []
        try:
            results = checker(worktree, contract)
        except Exception as exc:  # noqa: BLE001 - адаптер не должен ломать проверку
            return [Check("db_schema", False, f"проверка схемы не выполнена: {exc}")]
        return [Check(name, bool(ok), str(detail)) for name, ok, detail in results]



    def _secrets_check(
        self,
        worktree: Path,
        changed: tuple[str, ...],
        run_dir: Path,
        execution: ExecutionResult,
    ) -> Check:
        """Секреты, токены и реальные ПД не должны попадать в изменения и отчёты."""
        problems: list[str] = []
        for path in changed:
            target = Path(worktree) / path
            if not target.is_file():
                continue
            text = target.read_text(encoding="utf-8", errors="replace")
            if SECRET_RE.search(text):
                problems.append(f"{path}: ключ или токен")
            if PHONE_RE.search(text) or EMAIL_RE.search(text) or CARD_RE.search(text):
                problems.append(f"{path}: персональные данные")
        for name in ("journal.jsonl", "report.md"):
            report = Path(run_dir) / name
            if not report.is_file():
                continue
            text = report.read_text(encoding="utf-8", errors="replace")
            if SECRET_RE.search(text):
                problems.append(f"{name}: ключ или токен")
            if PHONE_RE.search(text):
                problems.append(f"{name}: телефон")
        for run in execution.commands:
            if SECRET_RE.search(run.output_tail):
                problems.append("вывод команды содержит ключ или токен")
        if problems:
            return Check(CHECK_NO_SECRETS, False, "; ".join(problems))
        return Check(CHECK_NO_SECRETS, True, "секретов и реальных ПД не найдено")

    def _forbidden_ops_check(self, execution: ExecutionResult, run_dir: Path) -> Check:
        executed = " ".join(run.command.lower() for run in execution.commands)
        journal = Path(run_dir) / "journal.jsonl"
        journal_text = journal.read_text(encoding="utf-8").lower() if journal.is_file() else ""
        offenders = [
            marker.strip()
            for marker in FORBIDDEN_COMMAND_MARKERS
            if marker in executed or marker in journal_text
        ]
        if offenders:
            return Check(
                CHECK_FORBIDDEN_OPS,
                False,
                "обнаружены запрещённые операции: " + ", ".join(offenders),
            )
        return Check(CHECK_FORBIDDEN_OPS, True, "merge, tag и push не выполнялись")

    # --- проверка готового каталога прогона -------------------------------

    def verify_run_dir(self, run_dir: Path) -> VerificationResult:
        """Повторная проверка прогона по сохранённым артефактам (CLI `verify`)."""
        directory = Path(run_dir)
        run_document = _read_json(directory / "run.json")
        result_document = _read_json(directory / "result.json")
        task_document = _read_json(directory / "task.json")
        if run_document is None or result_document is None or task_document is None:
            return VerificationResult(
                (Check("artifacts", False, "нет task.json, run.json или result.json"),)
            )
        orders = sorted(directory.glob("order_v*.json"))
        if not orders:
            return VerificationResult((Check("artifacts", False, "нет файлов наряда"),))
        order_document = _read_json(orders[-1]) or {}
        empty_execution = ExecutionResult(
            task_id=str(run_document.get("task_id") or ""),
            status=str(run_document.get("state") or ""),
            model="",
        )
        checks = [
            Check(
                CHECK_CONTRACT_SCHEMA,
                not validate_instance(task_document, load_schema("task")),
                "task.json проверен",
            ),
            Check(
                CHECK_PLAN_SCHEMA,
                not validate_instance(order_document, load_schema("plan")),
                f"{orders[-1].name} проверен",
            ),
            Check(
                CHECK_RESULT_SCHEMA,
                not validate_instance(result_document, load_schema("result")),
                "result.json проверен",
            ),
            self._journal_check(directory),
            self._secrets_check(directory, (), directory, empty_execution),
        ]
        worktree_value = run_document.get("worktree")
        worktree = Path(worktree_value) if worktree_value else None
        if worktree is not None and worktree.is_dir():
            changed = changed_files(worktree)
            allowed = {str(item) for item in task_document.get("files_allowlist") or []}
            checks.append(
                Check(
                    CHECK_ALLOWLIST,
                    all(path in allowed for path in changed),
                    "изменения сверены с allowlist",
                )
            )
            checks.append(
                self._read_files_check(
                    tuple(str(item) for item in task_document.get("read_files") or []),
                    changed,
                )
            )
            checks.append(self._diff_check(worktree))
        else:
            checks.append(
                Check("worktree_available", True, "worktree удалён: проверены только артефакты")
            )
        return VerificationResult(tuple(checks))
