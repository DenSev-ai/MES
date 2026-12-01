"""Детерминированный роутер: маршрут выбирается кодом, без вызова модели.

Основания для сильной модели (раздел 6 задания): новая функция, экран или
модуль; миграция или изменение схемы БД; безопасность, персональные данные,
секреты и доступ; внешний API или внешний контракт; межмодульное изменение;
больше пяти файлов; неоднозначные требования; нет проверяемых тестов;
повторная неудача исполнителя.

Прямой путь исполнителю разрешён, только если выполнены все условия:
allowlist не больше пяти файлов, нет миграций, ПД, безопасности и внешних
действий, есть тесты или детерминированная проверка, критерии приёмки
однозначны. Во всех остальных случаях маршрут — сильная модель.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from .config import Clock, ModelConfig, SystemClock
from .contracts import TaskContract

ROUTE_EXECUTOR = "executor"
ROUTE_PLANNER = "planner"
MAX_EXECUTOR_FILES = 5

REASON_NEW_SURFACE = "new_surface"
REASON_DB_SCHEMA = "db_schema"
REASON_SECURITY = "security"
REASON_EXTERNAL_CONTRACT = "external_contract"
REASON_EXTERNAL_ACTIONS = "external_actions"
REASON_CROSS_MODULE = "cross_module"
REASON_FILES_OVER_LIMIT = "files_over_limit"
REASON_AMBIGUOUS = "ambiguous_requirements"
REASON_NO_TESTS = "no_verifiable_tests"
REASON_EXECUTOR_RETRY = "executor_retry"
REASON_PLANNING_TASK = "task_type_planning"
REASON_SIMPLE_TASK = "simple_task"

DB_MARKERS = ("app/infra/migrations/", ".sql")
SECURITY_MARKERS = ("security", "secret", "consent", "pii", "auth", "access", "privacy")
EXTERNAL_CONTRACT_MARKERS = ("app/adapters/", "api_", "_client", "webhook")
PLANNING_TYPES = ("planning",)
TEST_MARKERS = ("tests/", "test_")
DEFAULT_CODE_ROOTS = ("app/", "tests/", "_tools/", "run_mes.py")
DETERMINISTIC_COMMANDS = ("git diff --check",)


@dataclass(frozen=True)
class RouteDecision:
    """Результат маршрутизации; пишется в `decision.json`."""

    task_id: str
    route: str
    reason_codes: tuple[str, ...]
    model: str
    created_at: str

    @property
    def is_planner(self) -> bool:
        return self.route == ROUTE_PLANNER

    @property
    def is_executor(self) -> bool:
        return self.route == ROUTE_EXECUTOR

    def as_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "route": self.route,
            "reason_codes": list(self.reason_codes),
            "model": self.model,
            "created_at": self.created_at,
        }


def _layer(path: str) -> str:
    """Слой проекта по пути: app/services, app/web, tests, docs и т. п."""
    parts = [part for part in path.replace("\\", "/").split("/") if part]
    if not parts:
        return ""
    if parts[0] in ("app", "_tools") and len(parts) > 1:
        return "/".join(parts[:2])
    return parts[0]


def _code_layers(paths: list[str], test_root: str) -> set[str]:
    """Слои кода в allowlist. Тесты — не отдельный слой: правка модуля и его теста
    это обычная простая задача, а не межмодульное изменение."""
    layers: set[str] = set()
    for path in paths:
        if path.startswith(f"{test_root}/") or "/test_" in path:
            continue
        layers.add(_layer(path))
    return layers


def collect_reasons(
    contract: TaskContract,
    *,
    previous_failures: int = 0,
    test_root: str = "tests",
    code_roots: tuple[str, ...] = DEFAULT_CODE_ROOTS,
) -> list[str]:
    """Собирает основания для сильной модели. Порядок причин постоянен."""
    reasons: list[str] = []
    paths = [path.replace("\\", "/") for path in contract.files_allowlist]

    if contract.new_surface:
        reasons.append(REASON_NEW_SURFACE)
    if contract.touches_db or any(
        any(marker in path for marker in DB_MARKERS) or path.endswith(".sql") for path in paths
    ):
        reasons.append(REASON_DB_SCHEMA)
    if contract.security or any(
        marker in path.lower() for path in paths for marker in SECURITY_MARKERS
    ):
        reasons.append(REASON_SECURITY)
    if contract.external_actions:
        reasons.append(REASON_EXTERNAL_ACTIONS)
    if any(marker in path for path in paths for marker in EXTERNAL_CONTRACT_MARKERS):
        reasons.append(REASON_EXTERNAL_CONTRACT)
    if contract.cross_module or len(_code_layers(paths, test_root)) > 1:
        reasons.append(REASON_CROSS_MODULE)
    if len(contract.files_allowlist) > MAX_EXECUTOR_FILES:
        reasons.append(REASON_FILES_OVER_LIMIT)
    if contract.ambiguous:
        reasons.append(REASON_AMBIGUOUS)
    if contract.task_type in PLANNING_TYPES:
        reasons.append(REASON_PLANNING_TASK)
    if not has_verifiable_tests(contract, code_roots=code_roots):
        reasons.append(REASON_NO_TESTS)
    if contract.previous_failures > 0 or previous_failures > 0:
        reasons.append(REASON_EXECUTOR_RETRY)
    return reasons


def route_task(
    contract: TaskContract,
    models: ModelConfig,
    *,
    previous_failures: int = 0,
    clock: Clock | None = None,
    test_root: str = "tests",
    code_roots: tuple[str, ...] = DEFAULT_CODE_ROOTS,
) -> RouteDecision:
    """Определяет маршрут задания и модель. Модель не вызывается."""
    moment = (clock or SystemClock()).now()
    reasons = collect_reasons(
        contract,
        previous_failures=previous_failures,
        test_root=test_root,
        code_roots=code_roots,
    )
    if reasons:
        route = ROUTE_PLANNER
        model = models.strong
    else:
        route = ROUTE_EXECUTOR
        reasons = [REASON_SIMPLE_TASK]
        model = models.executor
    return RouteDecision(
        task_id=contract.task_id,
        route=route,
        reason_codes=tuple(reasons),
        model=model,
        created_at=moment.isoformat(),
    )


def write_decision(run_dir: Path, decision: RouteDecision) -> Path:
    """Сохраняет `decision.json` в каталог прогона."""
    run_dir = Path(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "decision.json"
    path.write_text(
        json.dumps(decision.as_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def read_decision(run_dir: Path) -> dict[str, object]:
    path = Path(run_dir) / "decision.json"
    return json.loads(path.read_text(encoding="utf-8"))


def describe(decision: RouteDecision) -> str:
    """Короткая строка для отчёта и вывода CLI."""
    return (
        f"Маршрут: {decision.route} ({decision.model}); "
        f"основания: {', '.join(decision.reason_codes)}"
    )



def has_verifiable_tests(
    contract: TaskContract, *, code_roots: tuple[str, ...] = DEFAULT_CODE_ROOTS
) -> bool:
    """Есть ли проверка результата: pytest, файл тестов или детерминированная команда.

    Детерминированная команда (`git diff --check`) считается проверкой только для
    задач, не затрагивающих код: правка документации проверяется ею, а изменение
    `app/`, `tests/`, `_tools/` по-прежнему требует pytest (MES-D230).
    """
    commands = [command.lower() for command in contract.commands_allowlist]
    if any("pytest" in command for command in commands):
        return True
    paths = [path.replace("\\", "/") for path in contract.files_allowlist]
    if any(path.startswith(TEST_MARKERS[0]) or TEST_MARKERS[1] in path for path in paths):
        return True
    touches_code = any(path.startswith(tuple(code_roots)) for path in paths)
    if touches_code:
        return False
    return any(marker in command for command in commands for marker in DETERMINISTIC_COMMANDS)
