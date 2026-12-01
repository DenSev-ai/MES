"""Исполнитель: дешёвая модель работает только в allowlist и по наряду.

Правила (раздел 7 задания):
- работать только с разрешёнными файлами; сначала прочитать их;
- небольшие изменения, разрешённые тесты;
- не менять тесты, чтобы скрыть дефект;
- не менять правила проекта, решения и секреты;
- остановиться при неожиданном сценарии и вернуть структурированный отчёт.

Изменения применяются «всё или ничего»: если хотя бы один путь выходит за
allowlist, не записывается ни один файл и задача останавливается.
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import AgentConfig
from .contracts import TaskContract, TaskParseError, extract_json_block
from .llm import LlmError, LlmResponse, LlmTransport
from .planner import Order

EXECUTOR_PROMPT_VERSION = "executor_v1"
COMMAND_TIMEOUT_SECONDS = 900
MAX_OUTPUT_CHARS = 2000
RETURN_KEYS = (
    "task_id",
    "status",
    "reason_code",
    "completed",
    "blocked_by",
    "unexpected_case",
    "options",
    "needed_decision",
)


class ExecutorError(RuntimeError):
    """Исполнитель не смог продолжить работу."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class FileChange:
    """Одно изменение файла; `content` = None означает удаление."""

    path: str
    content: str | None = None


@dataclass(frozen=True)
class CommandRun:
    """Результат разрешённой команды."""

    command: str
    returncode: int
    allowed: bool = True
    output_tail: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "command": self.command,
            "returncode": self.returncode,
            "allowed": self.allowed,
        }


@dataclass
class ExecutionResult:
    """Итог одного круга исполнителя."""

    task_id: str
    status: str
    model: str
    changes: tuple[FileChange, ...] = ()
    commands: tuple[CommandRun, ...] = ()
    report: dict[str, Any] = field(default_factory=dict)
    return_report: dict[str, Any] | None = None
    blocked_by: tuple[str, ...] = ()
    cost_usd: float = 0.0
    tokens_in: int | None = None
    tokens_out: int | None = None

    @property
    def ok(self) -> bool:
        return self.status == "done"

    @property
    def stopped(self) -> bool:
        return self.status in ("return", "blocked")

    def as_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "model": self.model,
            "changes": [change.path for change in self.changes],
            "commands": [run.as_dict() for run in self.commands],
            "blocked_by": list(self.blocked_by),
            "cost_usd": self.cost_usd,
        }


def _normalize(path: str) -> str:
    normalized = str(path).replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def as_text_list(value: Any) -> list[str]:
    """Нормализует поле возврата: строка — один элемент, список — без разбиения.

    Дефект D-8: `list("строка")` разбивал строку на символы. Здесь строка
    превращается в `["строка"]`, список строк сохраняется как есть, пустое
    значение даёт пустой список, иные скаляры — одно безопасное строковое
    значение. Содержимое не обрезается и не переписывается.
    """
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, (list, tuple)):
        items: list[str] = []
        for item in value:
            if item is None:
                continue
            text = str(item).strip()
            if text:
                items.append(text)
        return items
    text = str(value).strip()
    return [text] if text else []


def make_return_report(
    task_id: str,
    *,
    reason_code: str = "",
    completed: Any = None,
    blocked_by: Any = None,
    unexpected_case: str = "",
    options: Any = None,
    needed_decision: str = "",
) -> dict[str, Any]:
    """Возврат исполнителя: поля фиксированы (раздел 9 задания).

    Строки не разбиваются на символы (MES-D235, дефект D-8): нормализация
    выполняется через `as_text_list` независимо от того, пришла строка или
    список.
    """
    return {
        "task_id": task_id,
        "status": "return",
        "reason_code": str(reason_code or "").strip(),
        "completed": as_text_list(completed),
        "blocked_by": as_text_list(blocked_by),
        "unexpected_case": unexpected_case,
        "options": as_text_list(options),
        "needed_decision": needed_decision,
    }


class Executor:
    """Исполнитель: один вызов дешёвой модели на круг, работа в worktree."""

    def __init__(
        self,
        transport: LlmTransport,
        config: AgentConfig,
        adapter: Any,
        *,
        command_timeout: int = COMMAND_TIMEOUT_SECONDS,
    ) -> None:
        self._transport = transport
        self._config = config
        self._adapter = adapter
        self._command_timeout = command_timeout
        self._model = config.models.executor

    @property
    def model(self) -> str:
        return self._model

    def switch_model(self, model: str) -> None:
        """Переключение только между моделями из конфигурации (раздел 9)."""
        if not self._config.models.is_allowed(model):
            raise ExecutorError(
                "model_not_allowed", f"Модель {model} отсутствует в конфигурации"
            )
        self._model = model

    def build_prompt(
        self,
        contract: TaskContract,
        order: Order,
        file_context: dict[str, str],
        *,
        readonly_context: dict[str, str] | None = None,
        feedback: str = "",
    ) -> str:
        lines = [
            "Ты — исполнитель по готовому наряду. Работай только в разрешённых файлах.",
            "Ответ — только JSON без пояснений.",
            "",
            order.to_text(),
            "",
            "СОДЕРЖИМОЕ РАЗРЕШЁННЫХ ФАЙЛОВ:",
        ]
        for path, text in file_context.items():
            lines.extend([f"--- {path} ---", text, "--- конец файла ---"])
        if readonly_context:
            lines.extend(["", "СПРАВОЧНЫЕ ФАЙЛЫ ТОЛЬКО ДЛЯ ЧТЕНИЯ (менять запрещено):"])
            for path, text in readonly_context.items():
                lines.extend(
                    [f"--- {path} (только для чтения) ---", text, "--- конец файла ---"]
                )
        lines.extend(
            [
                "",
                "ЖЁСТКИЕ ПРАВИЛА:",
                "- менять только файлы из раздела 3; новых файлов вне списка не создавать;",
                "- файлы из раздела 3a и справочные read-only файлы не изменять;",
                "- не менять тесты, чтобы скрыть дефект, и не удалять проверки;",
                "- не трогать правила проекта, решения, секреты и данные;",
                "- не выполнять merge, tag, push, reset, rebase и удаление данных;",
                "- выполнять только команды из раздела 6;",
                "- при неожиданном сценарии вернуть status = \"return\" с полями возврата.",
                "",
                "ФОРМАТ ОТВЕТА:",
                '{"task_id": "...", "status": "done" | "return",',
                ' "changes": [{"path": "относительный/путь", "content": "полный текст файла"}],',
                ' "commands": ["команда из наряда"],',
                ' "report": {"done": [...], "tests": [...], "notes": "..."}}',
                "Для возврата: "
                + json.dumps({key: "..." for key in RETURN_KEYS}, ensure_ascii=False),
                "В возврате поля completed, blocked_by и options можно передавать",
                "строкой или списком строк — оба варианта допустимы.",
            ]
        )
        if feedback:
            lines.extend(["", "ЗАМЕЧАНИЯ ПРОВЕРКИ (исправить в этом круге):", feedback])
        return "\n".join(lines)

    def run(
        self,
        contract: TaskContract,
        order: Order,
        worktree: Path,
        *,
        file_context: dict[str, str],
        readonly_context: dict[str, str] | None = None,
        feedback: str = "",
    ) -> tuple[ExecutionResult, LlmResponse]:
        """Выполняет круг: запрос к модели, проверка рамок, применение, команды."""
        prompt = self.build_prompt(
            contract,
            order,
            file_context,
            readonly_context=readonly_context,
            feedback=feedback,
        )
        response = self._transport.complete(model=self._model, prompt=prompt, purpose="executor")
        result = self.apply_response(contract, response, worktree)
        return result, response

    def apply_response(
        self, contract: TaskContract, response: LlmResponse, worktree: Path
    ) -> ExecutionResult:
        """Применяет ответ модели. Рамки проверяются до записи файлов."""
        try:
            payload = extract_json_block(response.text)
        except TaskParseError as exc:
            raise ExecutorError(
                "bad_response", f"Ответ исполнителя не разобран: {exc}"
            ) from exc
        if not isinstance(payload, dict):
            raise ExecutorError("bad_response", "Ответ исполнителя должен быть JSON-объектом")

        status = str(payload.get("status") or "done")
        if status == "return":
            return self._return_result(payload, response)

        raw_changes = payload.get("changes") or []
        if not isinstance(raw_changes, list):
            raise ExecutorError("bad_response", "Поле changes должно быть списком")
        changes: list[FileChange] = []
        blocked: list[str] = []
        for item in raw_changes:
            if not isinstance(item, dict) or "path" not in item:
                raise ExecutorError("bad_response", "Каждое изменение — объект с полем path")
            path = _normalize(str(item["path"]))
            if path in contract.read_files:
                # Read-only файл не является разрешённым файлом изменения (D-9).
                blocked.append(f"read_only: {path}")
                continue
            if path not in contract.files_allowlist:
                blocked.append(f"outside_allowlist: {path}")
                continue
            problem = (
                self._adapter.validate_path(path)
                if hasattr(self._adapter, "validate_path")
                else None
            )
            if problem:
                blocked.append(f"{problem}: {path}")
                continue
            content = item.get("content")
            changes.append(
                FileChange(path=path, content=None if content is None else str(content))
            )

        if blocked:
            return ExecutionResult(
                task_id=contract.task_id,
                status="blocked",
                model=response.model,
                blocked_by=tuple(blocked),
                return_report=make_return_report(
                    contract.task_id,
                    blocked_by=blocked,
                    unexpected_case="исполнитель вышел за allowlist",
                    needed_decision="подтвердить расширение allowlist или остановить задачу",
                ),
                cost_usd=float(response.cost_usd or 0.0),
                tokens_in=response.tokens_in,
                tokens_out=response.tokens_out,
            )

        commands_requested = payload.get("commands") or []
        if not isinstance(commands_requested, list):
            raise ExecutorError("bad_response", "Поле commands должно быть списком")
        allowed_commands = set(contract.commands_allowlist)
        requested: list[str] = []
        for command in commands_requested:
            text = " ".join(str(command).split())
            if text not in allowed_commands:
                blocked.append(f"command_not_allowed: {text}")
            else:
                requested.append(text)

        if blocked:
            return ExecutionResult(
                task_id=contract.task_id,
                status="blocked",
                model=response.model,
                commands=tuple(
                    CommandRun(command=text, returncode=-1, allowed=False) for text in requested
                ),
                blocked_by=tuple(blocked),
                return_report=make_return_report(
                    contract.task_id,
                    blocked_by=blocked,
                    unexpected_case="исполнитель запросил команду вне allowlist",
                    needed_decision="подтвердить команду отдельным заданием или остановить задачу",
                ),
                cost_usd=float(response.cost_usd or 0.0),
                tokens_in=response.tokens_in,
                tokens_out=response.tokens_out,
            )

        for change in changes:
            self.write_change(worktree, change)
        commands = tuple(self._run_command(text, worktree) for text in requested)

        report = payload.get("report")
        return ExecutionResult(
            task_id=contract.task_id,
            status="done",
            model=response.model,
            changes=tuple(changes),
            commands=commands,
            report=report if isinstance(report, dict) else {},
            cost_usd=float(response.cost_usd or 0.0),
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
        )

    def _return_result(self, payload: dict[str, Any], response: LlmResponse) -> ExecutionResult:
        """Возврат исполнителя: строки и списки нормализуются одинаково (D-8)."""
        report = make_return_report(
            str(payload.get("task_id") or ""),
            reason_code=str(payload.get("reason_code") or ""),
            completed=payload.get("completed"),
            blocked_by=payload.get("blocked_by"),
            unexpected_case=str(payload.get("unexpected_case") or ""),
            options=payload.get("options"),
            needed_decision=str(payload.get("needed_decision") or ""),
        )
        return ExecutionResult(
            task_id=report["task_id"],
            status="return",
            model=response.model,
            return_report=report,
            blocked_by=tuple(report["blocked_by"]),
            cost_usd=float(response.cost_usd or 0.0),
            tokens_in=response.tokens_in,
            tokens_out=response.tokens_out,
        )

    def write_change(self, worktree: Path, change: FileChange) -> None:
        """Записывает файл внутри worktree; выход за каталог запрещён."""
        root = Path(worktree).resolve()
        target = (root / change.path).resolve()
        if target != root and root not in target.parents:
            raise ExecutorError(
                "outside_worktree", f"Путь {change.path} выходит за каталог worktree"
            )
        if change.content is None:
            if target.is_file():
                target.unlink()
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(change.content, encoding="utf-8")

    def _run_command(self, command: str, worktree: Path) -> CommandRun:
        """Выполняет разрешённую команду в worktree; вывод обрезается."""
        try:
            completed = subprocess.run(
                command,
                cwd=str(worktree),
                shell=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self._command_timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return CommandRun(
                command=command, returncode=-9, output_tail="превышен таймаут команды"
            )
        output = ((completed.stdout or "") + (completed.stderr or "")).strip()
        return CommandRun(
            command=command,
            returncode=completed.returncode,
            allowed=True,
            output_tail=output[-MAX_OUTPUT_CHARS:],
        )

