"""Оркестратор: состояния, возвраты, Assisted-режим, журнал и метрики.

Состояния задания (предотвращают повторный запуск): `inbox`, `processing`,
`completed`, `failed`. Успешный Assisted-прогон оставляет изменения в
изолированной ветке, формирует diff и отчёт и ждёт подтверждения пользователя:
merge, tag и push не выполняются.

Журнал `journal.jsonl` не содержит полных текстов запросов и ответов: только
модель, назначение вызова, размеры, стоимость, коды ошибок и причины остановки.
"""

from __future__ import annotations

import json
import shutil
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from . import workspace
from .config import (
    AgentConfig,
    BudgetExhausted,
    BudgetGuard,
    BudgetState,
    Clock,
    SystemClock,
)
from .contracts import TaskContract, ValidationResult, load_task
from .executor import CommandRun, ExecutionResult, Executor, ExecutorError
from .llm import LlmError, LlmResponse, build_transport
from .planner import Planner, PlanError, Order, direct_order, write_order
from .router import RouteDecision, route_task, write_decision
from .verifier import Check, VerificationResult, Verifier

STATE_INBOX = "inbox"
STATE_PROCESSING = "processing"
STATE_COMPLETED = "completed"
STATE_FAILED = "failed"

STOP_VERIFIED = "verified"
STOP_VALIDATION = "validation_failed"
STOP_DUPLICATE = "duplicate_task"
STOP_MANUAL = "manual_confirmation_required"
STOP_BUDGET = "budget_exhausted"
STOP_MAX_RETURNS = "max_returns"
STOP_VERIFICATION = "verification_failed"
STOP_EXECUTOR = "executor_blocked"
STOP_MODEL = "model_error"
STOP_PLAN = "plan_rejected"
STOP_WORKTREE = "worktree_failed"
STOP_DRY_RUN = "dry_run"
STOP_UNEXPECTED = "unexpected_case"
STOP_MISSING_CONTEXT = "missing_context"

# Код возврата «нехватка контекста» (MES-D237, дефект D-10). Правило срабатывает
# только по явному коду: неоднозначность требований, ошибка кода, падающий тест,
# архитектурная проблема и нарушение allowlist идут действующим маршрутом.
MISSING_CONTEXT_CODE = "missing_context"

ASSISTED_AWAITING = "awaiting_confirmation"
ASSISTED_NOT_NEEDED = "not_applicable"

EXIT_CODES = {
    STOP_VERIFIED: 0,
    STOP_DRY_RUN: 0,
    STOP_VALIDATION: 2,
    STOP_MANUAL: 3,
    STOP_BUDGET: 4,
    STOP_MISSING_CONTEXT: 5,
}

JOURNAL_NAME = "journal.jsonl"
TASK_NAME = "task.json"
RESULT_NAME = "result.json"
RUN_NAME = "run.json"
REPORT_NAME = "report.md"
METRICS_NAME = "metrics.json"
DIFF_NAME = "diff.patch"
RETURNS_DIR = "returns"


@dataclass
class RunResult:
    """Итог прогона: что произошло, где лежит отчёт и почему остановились."""
    task_id: str
    state: str
    stop_reason: str
    run_dir: Path
    route: str = ""
    models: tuple[str, ...] = ()
    changed_files: tuple[str, ...] = ()
    commands: tuple[CommandRun, ...] = ()
    checks: tuple[Check, ...] = ()
    returns: int = 0
    rounds: int = 0
    cost_usd: float = 0.0
    duration_seconds: float = 0.0
    budget: BudgetState | None = None
    worktree: Path | None = None
    branch: str = ""
    run_report: Path | None = None
    diff_path: Path | None = None
    assisted_status: str = ""
    errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.state == STATE_COMPLETED and self.stop_reason == STOP_VERIFIED

    @property
    def exit_code(self) -> int:
        return EXIT_CODES.get(self.stop_reason, 1)

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "state": self.state,
            "stop_reason": self.stop_reason,
            "route": self.route,
            "models": list(self.models),
            "changed_files": list(self.changed_files),
            "commands": [run.as_dict() for run in self.commands],
            "checks": [check.as_dict() for check in self.checks],
            "returns": self.returns,
            "rounds": self.rounds,
            "cost_usd": round(self.cost_usd, 6),
            "duration_seconds": round(self.duration_seconds, 2),
            "budget": self.budget.to_dict() if self.budget else {},
            "worktree": str(self.worktree) if self.worktree else "",
            "branch": self.branch,
            "run_dir": str(self.run_dir),
            "report": str(self.run_report) if self.run_report else "",
            "diff": str(self.diff_path) if self.diff_path else "",
            "assisted_status": self.assisted_status,
            "errors": list(self.errors),
        }

    def summary(self) -> str:
        head = f"{self.task_id}: {self.state} ({self.stop_reason})"
        parts = [head]
        if self.route:
            parts.append(f"маршрут: {self.route}")
        if self.changed_files:
            parts.append("файлы: " + ", ".join(self.changed_files))
        if self.cost_usd:
            parts.append(f"расход: {self.cost_usd:.4f} $")
        if self.assisted_status == ASSISTED_AWAITING:
            parts.append("изменения в изолированной ветке, нужно подтверждение")
        if self.errors:
            parts.append("ошибки: " + "; ".join(self.errors))
        return "; ".join(parts)



def missing_context_files(report: dict[str, Any] | None) -> list[str] | None:
    """Возврат из-за нехватки контекста: список недостающих путей или None.

    MES-D237 (дефект D-10): правило включается только явным кодом
    `missing_context` в поле `reason_code` или маркером
    `missing_context: <путь>` в `blocked_by`. Ошибка кода, падающий тест,
    архитектурная проблема, неоднозначность требований и нарушение allowlist
    сюда не относятся и идут действующим маршрутом ревизии наряда.
    """
    if not report:
        return None
    code = str(report.get("reason_code") or "").strip().lower()
    marked: list[str] = []
    for item in report.get("blocked_by") or []:
        head, separator, tail = str(item).partition(":")
        if head.strip().lower() == MISSING_CONTEXT_CODE:
            marked.append(tail.strip() if separator else "")
    if code != MISSING_CONTEXT_CODE and not marked:
        return None
    return [path for path in marked if path]


class TrackedTransport:
    """Обёртка транспорта: бюджет, один повтор и журнал без текстов запросов."""

    def __init__(self, orchestrator: "Orchestrator", run_dir: Path, task_id: str) -> None:
        self._orchestrator = orchestrator
        self._run_dir = run_dir
        self._task_id = task_id
        self.models: list[str] = []
        self.cost_usd = 0.0
        self.calls = 0

    def complete(self, *, model: str, prompt: str, purpose: str) -> LlmResponse:
        orchestrator = self._orchestrator
        state = orchestrator.budget.require()
        if state.warning:
            orchestrator.journal(
                self._run_dir,
                self._task_id,
                "budget.warning",
                detail=state.reason,
                cost_usd=state.spent_usd,
                status="warning",
            )
        attempt = 0
        while True:
            attempt += 1
            try:
                response = orchestrator.transport.complete(
                    model=model, prompt=prompt, purpose=purpose
                )
                break
            except LlmError as exc:
                orchestrator.journal(
                    self._run_dir,
                    self._task_id,
                    "model.error",
                    model=model,
                    purpose=purpose,
                    error_code=exc.code,
                    attempt=attempt,
                    reason="временная ошибка" if exc.transient else "постоянная ошибка",
                )
                if exc.transient and attempt == 1:
                    orchestrator.journal(
                        self._run_dir,
                        self._task_id,
                        "model.retry",
                        model=model,
                        purpose=purpose,
                        attempt=2,
                        reason=exc.code,
                    )
                    continue
                raise
        new_state = orchestrator.budget.record(response.cost_usd, model=response.model)
        self.models.append(response.model)
        self.cost_usd += float(response.cost_usd or 0.0)
        self.calls += 1
        orchestrator.journal(
            self._run_dir,
            self._task_id,
            "model.called",
            model=response.model,
            purpose=purpose,
            cost_usd=float(response.cost_usd or 0.0),
            tokens_in=response.tokens_in or 0,
            tokens_out=response.tokens_out or 0,
            prompt_chars=len(prompt),
            response_chars=response.chars,
            status="ok",
            detail=f"неделя {new_state.week}: израсходовано {new_state.spent_usd:.4f} $",
        )
        return response


class Orchestrator:
    """Главный цикл: проверка задания, маршрут, наряд, исполнение, проверка."""

    def __init__(
        self,
        config: AgentConfig,
        adapter: Any,
        *,
        transport: Any | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.config = config
        self.adapter = adapter
        self.clock = clock or SystemClock()
        self.transport = transport or build_transport(config)
        self.budget = BudgetGuard(
            config.budget_path, config.weekly_budget_usd, clock=self.clock
        )
        self.config.ensure_dirs()

    # --- журнал и реестр ---------------------------------------------------

    def journal(self, run_dir: Path, task_id: str, event: str, **fields: Any) -> None:
        """Запись в `journal.jsonl`: только машинные поля, без текстов моделей."""
        entry: dict[str, Any] = {
            "ts": self.clock.now().isoformat(),
            "event": event,
            "task_id": task_id,
        }
        for key, value in fields.items():
            if value is None or value == "":
                continue
            entry[key] = value
        path = Path(run_dir) / JOURNAL_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def _registry(self) -> dict[str, Any]:
        path = self.config.registry_path
        if not path.is_file():
            return {"tasks": {}}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"tasks": {}}
        if not isinstance(data, dict):
            return {"tasks": {}}
        data.setdefault("tasks", {})
        return data

    def registered_ids(self) -> tuple[str, ...]:
        return tuple(str(key) for key in self._registry().get("tasks", {}))

    def registry_state(self, task_id: str) -> str:
        entry = self._registry().get("tasks", {}).get(task_id) or {}
        return str(entry.get("state") or "")

    def _register(
        self, task_id: str, state: str, run_dir: Path, stop_reason: str = ""
    ) -> None:
        data = self._registry()
        data["tasks"][task_id] = {
            "state": state,
            "updated_at": self.clock.now().isoformat(),
            "run_dir": str(run_dir),
            "stop_reason": stop_reason,
        }
        path = self.config.registry_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )


    # --- публичные операции ------------------------------------------------

    def _adapter_code_roots(self) -> tuple[str, ...]:
        """Корни кода адаптера: от них зависит допустимость `git diff --check`."""
        roots = getattr(self.adapter, "code_roots", ())
        return tuple(str(root) for root in roots) or ("app/", "tests/", "_tools/", "run_mes.py")

    def _readonly_context(
        self, contract: TaskContract, worktree: Path | None = None
    ) -> dict[str, str]:
        """Содержимое read-only файлов (MES-D236): только пути из задания.

        Адаптер читает файлы внутри проекта и не передаёт секреты, данные и
        базы: контракт отклоняет такие пути ещё до вызова модели. В журнал и
        артефакты содержимое не записывается.
        """
        if not contract.read_files:
            return {}
        loader = getattr(self.adapter, "readonly_context_files", None)
        if not callable(loader):
            return {}
        try:
            return dict(loader(contract, worktree=worktree))
        except OSError:
            return {}

    def validate(self, task_path: Path | str) -> ValidationResult:
        """Проверка задания без запуска моделей."""
        return load_task(
            task_path, existing_ids=self.registered_ids(), adapter=self.adapter
        )

    def route(self, task_path: Path | str) -> tuple[ValidationResult, RouteDecision | None]:
        """Проверка и маршрутизация: модель не вызывается."""
        validation = self.validate(task_path)
        if not validation.ok or validation.contract is None:
            return validation, None
        decision = route_task(
            validation.contract,
            self.config.models,
            clock=self.clock,
            test_root=str(getattr(self.adapter, "test_root", "tests")),
            code_roots=self._adapter_code_roots(),
        )
        return validation, decision

    def verify(self, run_dir: Path | str) -> VerificationResult:
        """Повторная проверка прогона по сохранённым артефактам."""
        return Verifier(self.config, self.adapter).verify_run_dir(Path(run_dir))

    def run(
        self,
        task_path: Path | str,
        *,
        dry_run: bool | None = None,
        confirm_external: bool = False,
    ) -> RunResult:
        """Прогон задания. Assisted-режим: изменения остаются в изолированной ветке."""
        validation = self.validate(task_path)
        if not validation.ok or validation.contract is None:
            return self._rejected(validation)
        prepared = self._prepare(
            validation,
            dry_run=self.config.dry_run if dry_run is None else dry_run,
            confirm_external=confirm_external,
        )
        if isinstance(prepared, RunResult):
            return prepared
        if prepared.stop_reason:
            # Пробный прогон, повтор задания или незакрытое подтверждение:
            # модели не вызываются, итог и отчёт формируются сразу.
            return self._finish(prepared)
        return self._execute(prepared)

    def poll_inbox(self, *, limit: int = 10, **options: Any) -> list[RunResult]:
        """Обрабатывает задания из папки `inbox/`: появление файла = новое задание."""
        results: list[RunResult] = []
        inbox = self.config.inbox_dir
        if not inbox.is_dir():
            return results
        candidates = sorted(
            path
            for path in inbox.iterdir()
            if path.is_file() and path.suffix.lower() in (".md", ".json", ".txt")
        )
        for path in candidates[: max(0, limit)]:
            result = self.run(path, **options)
            results.append(result)
            destination = result.run_dir / f"task_source{path.suffix.lower()}"
            try:
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(path), str(destination))
            except OSError:
                pass
        return results

    # --- подготовка --------------------------------------------------------

    def _rejected(self, validation: ValidationResult) -> RunResult:
        """Некорректное задание: не запускается и передаётся пользователю."""
        task_id = "rejected"
        run_dir = self.config.rejected_dir
        run_dir.mkdir(parents=True, exist_ok=True)
        errors = tuple(issue.message for issue in validation.errors)
        codes = {issue.code for issue in validation.errors}
        # Повторный запуск уже зарегистрированного задания — отдельная причина.
        stop_reason = STOP_DUPLICATE if codes == {"duplicate_task_id"} else STOP_VALIDATION
        self.journal(
            run_dir,
            task_id,
            "task.rejected" if stop_reason == STOP_VALIDATION else "run.duplicate",
            status="failed",
            error_code=(validation.errors[0].code if validation.errors else "invalid_task"),
            detail="; ".join(errors)[:500],
        )
        return RunResult(
            task_id=task_id,
            state=STATE_FAILED,
            stop_reason=stop_reason,
            run_dir=run_dir,
            errors=errors,
        )

    def _prepare(
        self,
        validation: ValidationResult,
        *,
        dry_run: bool,
        confirm_external: bool,
    ) -> "_Run | RunResult":
        """Готовит прогон: файлы задания, маршрут, проверки перед моделями."""
        contract = validation.contract
        assert contract is not None
        run_dir = self.config.run_dir(contract.task_id)
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / TASK_NAME).write_text(
            json.dumps(contract.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        decision = route_task(
            contract,
            self.config.models,
            clock=self.clock,
            test_root=str(getattr(self.adapter, "test_root", "tests")),
            code_roots=self._adapter_code_roots(),
        )
        write_decision(run_dir, decision)

        run = _Run(
            contract=contract,
            decision=decision,
            run_dir=run_dir,
            started=time.monotonic(),
            dry_run=dry_run,
        )
        run.models.append(decision.model)
        self.journal(
            run_dir,
            run.task_id,
            "run.created",
            route=decision.route,
            model=decision.model,
            detail=f"task_type={contract.task_type}, priority={contract.priority}",
        )
        self.journal(
            run_dir,
            run.task_id,
            "task.validated",
            status="ok",
            files_count=len(contract.files_allowlist),
            commands_count=len(contract.commands_allowlist),
            detail="предупреждения: "
            + (", ".join(issue.code for issue in validation.warnings) or "нет"),
        )
        if contract.read_files:
            # Только пути: содержимое read-only файлов не журналируется (D-9).
            self.journal(
                run_dir,
                run.task_id,
                "readonly.context",
                status="ok",
                files_count=len(contract.read_files),
                detail="только чтение: " + ", ".join(contract.read_files),
            )
        self.journal(
            run_dir,
            run.task_id,
            "route.decided",
            route=decision.route,
            model=decision.model,
            reason=", ".join(decision.reason_codes),
        )

        if dry_run:
            run.state = STATE_INBOX
            run.stop_reason = STOP_DRY_RUN
            run.assisted = ASSISTED_NOT_NEEDED
            self.journal(
                run_dir,
                run.task_id,
                "run.dry_run",
                route=decision.route,
                model=decision.model,
                reason="пробный прогон: модели не вызывались, ветка не создавалась",
            )
            return run

        state = self.registry_state(contract.task_id)
        if state in (STATE_PROCESSING, STATE_COMPLETED):
            run.state = STATE_FAILED
            run.stop_reason = STOP_DUPLICATE
            run.errors.append(f"задание уже зарегистрировано в состоянии {state}")
            self.journal(run_dir, run.task_id, "run.duplicate", status=state)
            return run

        if contract.requires_manual_confirmation and not confirm_external:
            run.state = STATE_FAILED
            run.stop_reason = STOP_MANUAL
            run.errors.append(
                "задание содержит внешние действия: нужен запуск с подтверждением пользователя"
            )
            self.journal(run_dir, run.task_id, "run.manual_confirmation_required", status="stopped")
            return run

        try:
            state_budget = self.budget.require()
        except BudgetExhausted as exc:
            run.state = STATE_FAILED
            run.stop_reason = STOP_BUDGET
            run.errors.append(str(exc))
            run.assisted = ASSISTED_NOT_NEEDED
            self.journal(run_dir, run.task_id, "budget.blocked", status="stopped", reason=str(exc))
            return self._finish(run)

        if state_budget.warning:
            self.journal(
                run_dir,
                run.task_id,
                "budget.warning",
                status="warning",
                cost_usd=state_budget.spent_usd,
                detail=state_budget.reason,
            )
        return run

    # --- исполнение --------------------------------------------------------

    def _execute(self, run: _Run) -> RunResult:
        """Изолированный прогон: worktree, наряд, круги исполнителя, проверка."""
        tracked = TrackedTransport(self, run.run_dir, run.task_id)
        try:
            run.baseline = workspace.snapshot(self.config.project_root)
        except workspace.WorkspaceError as exc:
            return self._stop(run, STOP_WORKTREE, f"состояние проекта не прочитано: {exc}")
        try:
            run.worktree = workspace.create_worktree(
                self.config.project_root,
                self.config.worktrees_dir,
                run.task_id,
                base_ref=str(getattr(self.adapter, "base_ref", "HEAD") or "HEAD"),
            )
        except workspace.WorkspaceError as exc:
            return self._stop(run, STOP_WORKTREE, f"{exc.code}: {exc}")

        self.journal(
            run.run_dir,
            run.task_id,
            "worktree.created",
            detail=f"ветка {run.worktree.branch} вне проекта",
        )
        self._register(run.task_id, STATE_PROCESSING, run.run_dir)

        planner = Planner(tracked, self.config, self.adapter, clock=self.clock)
        executor = Executor(tracked, self.config, self.adapter)
        file_context = self.adapter.context_files(run.contract)

        if run.decision.is_planner:
            try:
                run.order, _ = planner.plan(
                    run.contract,
                    file_context=file_context,
                    readonly_context=self._readonly_context(
                        run.contract, run.worktree.path
                    ),
                )
            except PlanError as exc:
                return self._stop(run, STOP_PLAN, f"{exc.code}: {exc}")
            except LlmError as exc:
                return self._stop(run, STOP_MODEL, f"{exc.code}: {exc}")
        else:
            run.order = direct_order(run.contract, run.decision.model, clock=self.clock)
        assert run.order is not None
        write_order(run.run_dir, run.order)
        self.journal(
            run.run_dir,
            run.task_id,
            "order.created",
            model=run.order.model,
            status=f"версия {run.order.version}",
            files_count=len(run.order.allowed_files),
        )

        self._rounds(run, tracked, planner, executor, file_context)
        run.cost_usd = tracked.cost_usd
        run.models = _unique(run.models + tracked.models)
        return self._finish(run)

    def _stop(self, run: _Run, reason: str, message: str) -> RunResult:
        run.state = STATE_FAILED
        run.stop_reason = reason
        run.errors.append(message)
        run.assisted = ASSISTED_NOT_NEEDED
        self.journal(
            run.run_dir,
            run.task_id,
            "run.stopped",
            status="failed",
            reason=message[:300],
            error_code=reason,
        )
        return self._finish(run)

    def _switch_model(self, run: _Run, executor: Executor) -> bool:
        """Переключение только между моделями из конфигурации, с записью причины."""
        fallback = self.config.models.fallback
        if not fallback or not self.config.models.is_allowed(fallback):
            return False
        if executor.model == fallback:
            return False
        previous = executor.model
        executor.switch_model(fallback)
        self.journal(
            run.run_dir,
            run.task_id,
            "model.switched",
            from_model=previous,
            to_model=fallback,
            reason="постоянная ошибка провайдера",
        )
        return True

    def _rounds(
        self,
        run: _Run,
        tracked: TrackedTransport,
        planner: Planner,
        executor: Executor,
        file_context: dict[str, str],
    ) -> None:
        """Круги исполнителя: возвраты, замечания проверки, максимум кругов."""
        contract = run.contract
        assert run.worktree is not None and run.order is not None
        worktree = run.worktree.path
        feedback = ""
        for number in range(1, self.config.max_rounds + 1):
            run.rounds = number
            execution: ExecutionResult | None = None
            for attempt in (1, 2):
                try:
                    execution, _ = executor.run(
                        contract,
                        run.order,
                        worktree,
                        file_context=self.adapter.context_files(contract, worktree=worktree),
                        readonly_context=self._readonly_context(contract, worktree),
                        feedback=feedback,
                    )
                    break
                except LlmError as exc:
                    if attempt == 1 and self._switch_model(run, executor):
                        continue
                    run.state = STATE_FAILED
                    run.stop_reason = STOP_MODEL
                    run.errors.append(f"{exc.code}: {exc}")
                    return
                except ExecutorError as exc:
                    run.state = STATE_FAILED
                    run.stop_reason = STOP_UNEXPECTED
                    run.errors.append(f"{exc.code}: {exc}")
                    return
            if execution is None:
                run.state = STATE_FAILED
                run.stop_reason = STOP_MODEL
                run.errors.append("исполнитель не вернул результат")
                return

            run.execution = execution
            run.commands = list(execution.commands)
            self.journal(
                run.run_dir,
                run.task_id,
                f"executor.{execution.status}",
                model=execution.model,
                status=execution.status,
                files_count=len(execution.changes),
                commands_count=len(execution.commands),
            )

            if execution.status == "return":
                self._write_return(run, execution)
                run.returns += 1
                missing = missing_context_files(execution.return_report)
                if missing is not None:
                    # Нехватка контекста: сильная модель не вызывается (MES-D237).
                    run.state = STATE_FAILED
                    run.stop_reason = STOP_MISSING_CONTEXT
                    message = ""
                    if missing:
                        message = (
                            "нехватка контекста: сильная модель не вызывалась; "
                            "добавьте в read_files задания: " + ", ".join(missing)
                        )
                    else:
                        message = (
                            "нехватка контекста: исполнитель не указал пути; "
                            "добавьте нужные файлы в read_files задания"
                        )
                    run.errors.append(message)
                    self.journal(
                        run.run_dir,
                        run.task_id,
                        "run.missing_context",
                        status="stopped",
                        error_code=STOP_MISSING_CONTEXT,
                        returns=run.returns,
                        cost_usd=round(tracked.cost_usd, 6),
                        detail=message[:300],
                    )
                    return
                if run.returns >= self.config.max_returns:
                    run.state = STATE_FAILED
                    run.stop_reason = STOP_MAX_RETURNS
                    run.errors.append("два возврата: задача передана пользователю")
                    self.journal(
                        run.run_dir,
                        run.task_id,
                        "run.max_returns",
                        status="stopped",
                        returns=run.returns,
                        reason="лимит возвратов исчерпан",
                    )
                    return
                try:
                    run.order, _ = planner.plan(
                        contract,
                        file_context=file_context,
                        readonly_context=self._readonly_context(contract, worktree),
                        version=run.order.version + 1,
                        previous=run.order,
                        return_report=execution.return_report,
                    )
                except PlanError as exc:
                    run.state = STATE_FAILED
                    run.stop_reason = STOP_PLAN
                    run.errors.append(f"{exc.code}: {exc}")
                    return
                except LlmError as exc:
                    run.state = STATE_FAILED
                    run.stop_reason = STOP_MODEL
                    run.errors.append(f"{exc.code}: {exc}")
                    return
                write_order(run.run_dir, run.order)
                self.journal(
                    run.run_dir,
                    run.task_id,
                    "order.revised",
                    model=run.order.model,
                    status=f"версия {run.order.version}",
                    returns=run.returns,
                )
                feedback = ""
                continue

            if execution.status == "blocked":
                run.state = STATE_FAILED
                run.stop_reason = STOP_EXECUTOR
                run.errors.extend(execution.blocked_by)
                self.journal(
                    run.run_dir,
                    run.task_id,
                    "executor.blocked",
                    status="blocked",
                    reason="; ".join(execution.blocked_by)[:300],
                )
                return

            document = self._result_document(run, state=STATE_PROCESSING, stop_reason="")
            verification = Verifier(self.config, self.adapter).verify(
                contract=contract,
                order=run.order,
                execution=execution,
                worktree=worktree,
                run_dir=run.run_dir,
                result_document=document,
                baseline=run.baseline,
            )
            run.verification = verification
            run.checks = list(verification.checks)
            self.journal(
                run.run_dir,
                run.task_id,
                "verifier.checks",
                status="ok" if verification.ok else "failed",
                checks_total=len(verification.checks),
                checks_failed=len(verification.failures),
                detail=verification.summary()[:300],
            )
            if verification.ok:
                run.state = STATE_COMPLETED
                run.stop_reason = STOP_VERIFIED
                return
            run.improve_after_check = True
            feedback = verification.summary()

        run.state = STATE_FAILED
        run.stop_reason = STOP_VERIFICATION
        run.errors.append(
            run.verification.summary() if run.verification else "проверка не выполнена"
        )

    # --- завершение прогона -----------------------------------------------

    def _finish(self, run: _Run) -> RunResult:
        """Assisted-режим: коммит в изолированной ветке, diff, отчёт, ожидание."""
        changed: tuple[str, ...] = ()
        diff_path: Path | None = None
        branch = ""
        if run.worktree is not None:
            branch = run.worktree.branch
            try:
                changed = workspace.changed_files(run.worktree.path)
            except workspace.WorkspaceError:
                changed = ()
        run.changed_files = changed
        if run.stop_reason == STOP_VERIFIED and run.worktree is not None:
            try:
                workspace.commit_all(
                    run.worktree.path, f"agent: {run.task_id} (наряд v{run.order.version})"
                )
                diff = workspace.diff_text(run.worktree.path, run.worktree.base_ref)
                diff_path = run.run_dir / DIFF_NAME
                diff_path.write_text(diff, encoding="utf-8")
                run.diff_written = True
                run.assisted = ASSISTED_AWAITING
                self.journal(
                    run.run_dir,
                    run.task_id,
                    "worktree.committed",
                    detail=f"изменения в ветке {branch}, merge и push не выполнялись",
                    files_count=len(changed),
                )
            except workspace.WorkspaceError as exc:
                run.state = STATE_FAILED
                run.stop_reason = STOP_WORKTREE
                run.errors.append(f"{exc.code}: {exc}")
                run.assisted = ASSISTED_NOT_NEEDED
        elif not run.assisted:
            run.assisted = ASSISTED_NOT_NEEDED

        if run.state == STATE_COMPLETED:
            self._register(run.task_id, STATE_COMPLETED, run.run_dir, run.stop_reason)
        elif run.stop_reason not in (STOP_DRY_RUN, STOP_DUPLICATE, STOP_MANUAL):
            self._register(run.task_id, STATE_FAILED, run.run_dir, run.stop_reason)

        document = self._result_document(run, state=run.state, stop_reason=run.stop_reason)
        (run.run_dir / RESULT_NAME).write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        self._write_run(run, document)
        report_path = self._write_report(run, document)
        self._write_metrics(run, document)
        self.journal(
            run.run_dir,
            run.task_id,
            _completion_event(run.stop_reason),
            status=run.state,
            reason=run.stop_reason,
            cost_usd=round(run.cost_usd, 6),
            returns=run.returns,
            rounds=run.rounds,
            duration_seconds=round(run.duration, 2),
            checks_total=len(run.checks),
            checks_failed=len([check for check in run.checks if not check.ok]),
        )
        budget_state = self.budget.state()
        return RunResult(
            task_id=run.task_id,
            state=run.state,
            stop_reason=run.stop_reason,
            run_dir=run.run_dir,
            route=run.decision.route,
            models=tuple(run.models),
            changed_files=changed,
            commands=tuple(run.commands),
            checks=tuple(run.checks),
            returns=run.returns,
            rounds=run.rounds,
            cost_usd=run.cost_usd,
            duration_seconds=run.duration,
            budget=budget_state,
            worktree=run.worktree.path if run.worktree else None,
            branch=branch,
            run_report=report_path,
            diff_path=diff_path,
            assisted_status=run.assisted,
            errors=tuple(run.errors),
        )

    def _result_document(self, run: _Run, *, state: str, stop_reason: str) -> dict[str, Any]:
        """Итог прогона по схеме `result.schema.json`."""
        budget_state = self.budget.state()
        return {
            "task_id": run.task_id,
            "state": state,
            "stop_reason": stop_reason,
            "route": run.decision.route,
            "models": list(run.models),
            "changed_files": list(run.changed_files),
            "commands": [command.as_dict() for command in run.commands],
            "checks": [check.as_dict() for check in run.checks],
            "returns": run.returns,
            "rounds": run.rounds,
            "cost_usd": round(run.cost_usd, 6),
            "duration_seconds": round(run.duration, 2),
            "assisted": {
                "status": run.assisted or ASSISTED_NOT_NEEDED,
                "branch": run.worktree.branch if run.worktree else "",
                # Файл указывается только если он действительно создан (MES-D238, D-11).
                "diff": DIFF_NAME if run.diff_written else "",
                "worktree": str(run.worktree.path) if run.worktree else "",
            },
            "budget": {
                "week": budget_state.week,
                "spent_usd": round(budget_state.spent_usd, 6),
                "limit_usd": round(budget_state.limit_usd, 6),
                "remaining_usd": round(max(0.0, budget_state.limit_usd - budget_state.spent_usd), 6),
            },
            "created_at": self.clock.now().isoformat(),
        }


    def _write_return(self, run: _Run, execution: ExecutionResult) -> None:
        """Сохраняет структурированный возврат исполнителя."""
        directory = run.run_dir / RETURNS_DIR
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"return_{run.returns + 1}.json"
        path.write_text(
            json.dumps(execution.return_report or {}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    def _write_run(self, run: _Run, document: dict[str, Any]) -> None:
        payload = {
            "task_id": run.task_id,
            "state": document["state"],
            "stop_reason": document["stop_reason"],
            "route": document["route"],
            "models": document["models"],
            "worktree": str(run.worktree.path) if run.worktree else "",
            "branch": run.worktree.branch if run.worktree else "",
            "baseline": run.baseline,
            "changed_files": document["changed_files"],
            "commands": document["commands"],
            "returns": run.returns,
            "rounds": run.rounds,
            "cost_usd": document["cost_usd"],
            "duration_seconds": document["duration_seconds"],
            "assisted": document["assisted"],
            "task_source": run.contract.source,
            "errors": list(run.errors),
            "created_at": document["created_at"],
        }
        (run.run_dir / RUN_NAME).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    def _write_metrics(self, run: _Run, document: dict[str, Any]) -> None:
        """Метрики эффективности до оценки: расход, круги, возвраты, успех."""
        metrics = {
            "task_id": run.task_id,
            "success": (
                None if document["stop_reason"] == STOP_DRY_RUN else document["state"] == STATE_COMPLETED
            ),
            "stop_reason": document["stop_reason"],
            "route": document["route"],
            "models": document["models"],
            "cost_usd": document["cost_usd"],
            "duration_seconds": document["duration_seconds"],
            "returns": run.returns,
            "rounds": run.rounds,
            "commands": [command["command"] for command in document["commands"]],
            "checks_total": len(run.checks),
            "checks_failed": len([check for check in run.checks if not check.ok]),
            "changed_files": document["changed_files"],
            "changes_after_check": run.improve_after_check,
            "manual_confirmation": document["assisted"]["status"] == ASSISTED_AWAITING,
            "created_at": document["created_at"],
        }
        (run.run_dir / METRICS_NAME).write_text(
            json.dumps(metrics, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )


    def _write_report(self, run: _Run, document: dict[str, Any]) -> Path:
        """Технический отчёт прогона: без текстов запросов и ответов моделей."""
        order = run.order
        lines = [
            f"# Отчёт прогона {run.task_id}",
            "",
            f"- Дата: {document['created_at']}",
            f"- Состояние: {document['state']} ({document['stop_reason']})",
            f"- Маршрут: {document['route']}",
            f"- Модели: {', '.join(document['models']) or 'не вызывались'}",
            f"- Наряд: версия {order.version if order else '—'}",
            f"- Круги исполнителя: {document['rounds']}, возвратов: {document['returns']}",
            f"- Расход прогона: {document['cost_usd']:.4f} $",
            f"- Неделя {document['budget']['week']}: {document['budget']['spent_usd']:.4f} $ "
            f"из {document['budget']['limit_usd']:.2f} $",
            "",
            "## Задание",
            f"{run.contract.objective}",
            "",
            "Разрешённые файлы:",
            *[f"- {path}" for path in run.contract.files_allowlist],
            *(
                ["", "Файлы только для чтения (менять запрещено):"]
                + [f"- {path}" for path in run.contract.read_files]
                if run.contract.read_files
                else []
            ),
            "",
            "## Изменённые файлы",
            *([f"- {path}" for path in document["changed_files"]] or ["- изменений нет"]),
            "",
            "## Команды и тесты",
        ]
        if document["commands"]:
            lines.extend(
                f"- `{item['command']}` — код {item['returncode']}"
                + ("" if item["allowed"] else " (запрещена)")
                for item in document["commands"]
            )
        else:
            lines.append("- команды не запускались")
        lines.extend(["", "## Проверки верификатора"])
        lines.extend(
            f"- [{'пройдено' if check.ok else 'провалено'}] {check.name}: {check.detail}"
            for check in run.checks
        )
        if run.errors:
            lines.extend(["", "## Причины остановки и замечания"])
            lines.extend(f"- {error}" for error in run.errors)
        if run.returns:
            lines.extend(["", "## Возвраты исполнителя"])
            lines.append(
                f"- возвратов: {run.returns}; файлы: {RETURNS_DIR}/return_*.json"
            )
        lines.extend(
            [
                "",
                "## Что дальше",
                "Изменения остались в изолированной ветке: "
                + (
                    f"{document['assisted']['branch']} (worktree вне проекта)."
                    if document["assisted"]["branch"]
                    else "ветка не создавалась."
                ),
                "Merge, tag и push автоматически не выполнялись: нужно подтверждение пользователя.",
                f"Diff: {DIFF_NAME}."
                if document["assisted"].get("diff")
                else "diff не сформирован: изменений нет",
                "",
            ]
        )
        path = run.run_dir / REPORT_NAME
        path.write_text("\n".join(lines), encoding="utf-8")
        return path


def _completion_event(stop_reason: str) -> str:
    """Финальное событие журнала: пробный прогон не считается провалом (MES-D231)."""
    if stop_reason == STOP_DRY_RUN:
        return "run.dry_run_finished"
    if stop_reason == STOP_VERIFIED:
        return "run.completed"
    return "run.failed"


def _unique(values: Iterable[str]) -> list[str]:
    result: list[str] = []
    for value in values:
        if value and value not in result:
            result.append(value)
    return result


@dataclass
class _Run:
    """Состояние одного прогона внутри оркестратора."""

    contract: TaskContract
    decision: RouteDecision
    run_dir: Path
    started: float
    dry_run: bool = False
    order: Order | None = None
    worktree: Any | None = None
    baseline: dict[str, Any] = field(default_factory=dict)
    execution: ExecutionResult | None = None
    verification: VerificationResult | None = None
    checks: list[Check] = field(default_factory=list)
    commands: list[CommandRun] = field(default_factory=list)
    models: list[str] = field(default_factory=list)
    returns: int = 0
    rounds: int = 0
    cost_usd: float = 0.0
    stop_reason: str = ""
    errors: list[str] = field(default_factory=list)
    state: str = STATE_PROCESSING
    assisted: str = ""
    improve_after_check: bool = False
    changed_files: tuple[str, ...] = ()
    diff_written: bool = False

    @property
    def task_id(self) -> str:
        return self.contract.task_id

    @property
    def duration(self) -> float:
        return max(0.0, time.monotonic() - self.started)

