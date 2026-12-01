"""Конфигурация оркестратора, часы и учёт недельного бюджета.

Правила, которые задаёт этот модуль:
- единый API обеих моделей — OpenRouter (решение 16 задания);
- ключ читается из окружения или `.env` в корне проекта, в Git не попадает,
  в журналы и отчёты не выводится;
- бюджет задаётся на неделю для каждого API-ключа: 80 % — предупреждение,
  100 % — новые вызовы моделей не выполняются;
- имена моделей хранятся только здесь; переключение разрешено лишь между
  моделями из `ModelConfig.allowed`.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Protocol

AGENT_VERSION = "0.1.0"
ADAPTER_API_VERSION = 1
SUPPORTED_ADAPTER_API = (1, 1)

STRONG_MODEL = "openai/gpt-6.1-terra-pro"
EXECUTOR_MODEL = "deepseek/deepseek-v4.1-flash-1017"
FALLBACK_MODEL = "qwen3.8-max"

DEFAULT_BASE_URL = "https://openrouter.ai/api/v1"
DEFAULT_WEEKLY_BUDGET_USD = 2.00
DEFAULT_MAX_ROUNDS = 3
DEFAULT_MAX_RETURNS = 2
DEFAULT_RETENTION_DAYS = 15
BUDGET_WARN_RATIO = 0.80
MAX_TASK_BUDGET_USD = 50.0
REQUEST_TIMEOUT_SECONDS = 120.0

ENV_PREFIX = "MES_AGENT_"
ENV_FILE = ".env"


class Clock(Protocol):
    """Источник текущего времени; в тестах подменяется фиксированными часами."""

    def now(self) -> datetime:  # pragma: no cover - протокол
        ...


class SystemClock:
    """Системные часы в UTC."""

    def now(self) -> datetime:
        return datetime.now(timezone.utc)


class FrozenClock:
    """Неподвижные часы для тестов и повторяемых прогонов."""

    def __init__(self, moment: datetime) -> None:
        self._moment = moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)

    def now(self) -> datetime:
        return self._moment

    def advance(self, days: float = 0, hours: float = 0, minutes: float = 0) -> None:
        self._moment = self._moment + timedelta(days=days, hours=hours, minutes=minutes)


@dataclass(frozen=True)
class ModelConfig:
    """Модели схемы. Переключение допускается только внутри `allowed`."""

    strong: str = STRONG_MODEL
    executor: str = EXECUTOR_MODEL
    fallback: str = FALLBACK_MODEL

    @property
    def allowed(self) -> tuple[str, ...]:
        models: list[str] = []
        for name in (self.strong, self.executor, self.fallback):
            if name and name not in models:
                models.append(name)
        return tuple(models)

    def is_allowed(self, model: str) -> bool:
        return model in self.allowed

    def to_dict(self) -> dict[str, object]:
        return {"strong": self.strong, "executor": self.executor, "fallback": self.fallback}


def read_env_file(path: Path) -> dict[str, str]:
    """Читает простой `.env` (KEY=VALUE). Секреты не журналируются."""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key:
            result[key] = value
    return result


def _env_value(name: str, env_file: dict[str, str]) -> str:
    return (os.environ.get(name) or env_file.get(name) or "").strip()


def _env_float(name: str, default: float, env_file: dict[str, str]) -> float:
    raw = _env_value(name, env_file)
    if not raw:
        return default
    try:
        value = float(raw.replace(",", "."))
    except ValueError:
        return default
    return value if value >= 0 else default


def _env_int(name: str, default: int, env_file: dict[str, str]) -> int:
    raw = _env_value(name, env_file)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _safe_name(task_id: str) -> str:
    """Имя каталога из task_id: только безопасные символы."""
    cleaned = "".join(char if char.isalnum() or char in "-._" else "_" for char in task_id)
    return cleaned.strip("._") or "task"


@dataclass(frozen=True)
class AgentConfig:
    """Настройки прогона. Секреты хранятся только в `api_key` и не выводятся."""

    project_root: Path
    runs_dir: Path
    worktrees_dir: Path
    models: ModelConfig = field(default_factory=ModelConfig)
    base_url: str = DEFAULT_BASE_URL
    api_key: str = field(default="", repr=False)
    weekly_budget_usd: float = DEFAULT_WEEKLY_BUDGET_USD
    max_rounds: int = DEFAULT_MAX_ROUNDS
    max_returns: int = DEFAULT_MAX_RETURNS
    retention_days: int = DEFAULT_RETENTION_DAYS
    dry_run: bool = False
    mock: bool = False
    timeout_seconds: float = REQUEST_TIMEOUT_SECONDS

    @property
    def inbox_dir(self) -> Path:
        return self.runs_dir / "inbox"

    @property
    def rejected_dir(self) -> Path:
        return self.runs_dir / "rejected"

    @property
    def budget_path(self) -> Path:
        return self.runs_dir / "budget.json"

    @property
    def registry_path(self) -> Path:
        return self.runs_dir / "index.json"

    @property
    def cleanup_log_path(self) -> Path:
        return self.runs_dir / "retention.log"

    def ensure_dirs(self) -> None:
        for path in (self.runs_dir, self.inbox_dir, self.rejected_dir, self.worktrees_dir):
            path.mkdir(parents=True, exist_ok=True)

    def run_dir(self, task_id: str) -> Path:
        return self.runs_dir / _safe_name(task_id)

    def worktree_path(self, task_id: str) -> Path:
        return self.worktrees_dir / _safe_name(task_id)

    def with_overrides(
        self,
        *,
        budget_usd: float | None = None,
        max_rounds: int | None = None,
        dry_run: bool | None = None,
        mock: bool | None = None,
        api_key: str | None = None,
    ) -> "AgentConfig":
        changes: dict[str, object] = {}
        if budget_usd is not None:
            changes["weekly_budget_usd"] = float(budget_usd)
        if max_rounds is not None:
            changes["max_rounds"] = int(max_rounds)
        if dry_run is not None:
            changes["dry_run"] = bool(dry_run)
        if mock is not None:
            changes["mock"] = bool(mock)
        if api_key is not None:
            changes["api_key"] = api_key
        return replace(self, **changes) if changes else self

    def describe(self) -> dict[str, object]:
        """Описание конфигурации для отчёта. Ключ API сюда не попадает."""
        return {
            "agent_version": AGENT_VERSION,
            "adapter_api": {
                "supported": list(SUPPORTED_ADAPTER_API),
                "current": ADAPTER_API_VERSION,
            },
            "project_root": str(self.project_root),
            "runs_dir": str(self.runs_dir),
            "worktrees_dir": str(self.worktrees_dir),
            "models": self.models.to_dict(),
            "base_url": self.base_url,
            "weekly_budget_usd": self.weekly_budget_usd,
            "max_rounds": self.max_rounds,
            "max_returns": self.max_returns,
            "retention_days": self.retention_days,
            "dry_run": self.dry_run,
            "mock": self.mock,
            "api_key_configured": bool(self.api_key),
        }

        return {"strong": self.strong, "executor": self.executor, "fallback": self.fallback}



def default_runs_dir(project_root: Path) -> Path:
    """Накопленные данные — рядом с проектом, но не внутри него (решение 9)."""
    root = project_root.resolve()
    return root.parent / f"{root.name}_agent_runs"


def default_worktrees_dir(project_root: Path) -> Path:
    """Worktree создаётся вне основного проекта (решение 9)."""
    root = project_root.resolve()
    return root.parent / f"{root.name}_agent_worktrees"


def load_config(
    project_root: Path | str,
    *,
    runs_dir: Path | str | None = None,
    worktrees_dir: Path | str | None = None,
    dry_run: bool = False,
    mock: bool = False,
    budget_usd: float | None = None,
    max_rounds: int | None = None,
    api_key: str | None = None,
) -> AgentConfig:
    """Собирает конфигурацию из аргументов, окружения и `.env` проекта."""
    root = Path(project_root).expanduser().resolve()
    env_file = read_env_file(root / ENV_FILE)

    models = ModelConfig(
        strong=_env_value(ENV_PREFIX + "MODEL_STRONG", env_file) or STRONG_MODEL,
        executor=_env_value(ENV_PREFIX + "MODEL_EXECUTOR", env_file) or EXECUTOR_MODEL,
        fallback=_env_value(ENV_PREFIX + "MODEL_FALLBACK", env_file) or FALLBACK_MODEL,
    )
    resolved_runs = Path(
        runs_dir or _env_value(ENV_PREFIX + "RUNS_DIR", env_file) or default_runs_dir(root)
    ).expanduser().resolve()
    resolved_worktrees = Path(
        worktrees_dir
        or _env_value(ENV_PREFIX + "WORKTREES_DIR", env_file)
        or default_worktrees_dir(root)
    ).expanduser().resolve()

    return AgentConfig(
        project_root=root,
        runs_dir=resolved_runs,
        worktrees_dir=resolved_worktrees,
        models=models,
        base_url=_env_value(ENV_PREFIX + "BASE_URL", env_file) or DEFAULT_BASE_URL,
        api_key=(api_key if api_key is not None else _env_value(ENV_PREFIX + "API_KEY", env_file)),
        weekly_budget_usd=(
            float(budget_usd)
            if budget_usd is not None
            else _env_float(ENV_PREFIX + "WEEKLY_BUDGET_USD", DEFAULT_WEEKLY_BUDGET_USD, env_file)
        ),
        max_rounds=(
            int(max_rounds)
            if max_rounds is not None
            else _env_int(ENV_PREFIX + "MAX_ROUNDS", DEFAULT_MAX_ROUNDS, env_file)
        ),
        max_returns=_env_int(ENV_PREFIX + "MAX_RETURNS", DEFAULT_MAX_RETURNS, env_file),
        retention_days=_env_int(ENV_PREFIX + "RETENTION_DAYS", DEFAULT_RETENTION_DAYS, env_file),
        dry_run=dry_run,
        mock=mock,
        timeout_seconds=_env_float(
            ENV_PREFIX + "TIMEOUT_SECONDS", REQUEST_TIMEOUT_SECONDS, env_file
        ),
    )


class BudgetExhausted(RuntimeError):
    """Недельный бюджет исчерпан: новые вызовы моделей запрещены."""

    code = "budget_exhausted"


@dataclass(frozen=True)
class BudgetState:
    spent_usd: float
    limit_usd: float
    allowed: bool
    warning: bool
    reason: str
    week: str

    def to_dict(self) -> dict[str, object]:
        return {
            "spent_usd": round(self.spent_usd, 6),
            "limit_usd": round(self.limit_usd, 6),
            "remaining_usd": round(max(0.0, self.limit_usd - self.spent_usd), 6),
            "allowed": self.allowed,
            "warning": self.warning,
            "reason": self.reason,
            "week": self.week,
        }


def week_key(moment: datetime) -> str:
    year, week, _ = moment.isocalendar()
    return f"{year}-W{week:02d}"


class BudgetGuard:
    """Учёт расхода по неделе для одного API-ключа (решения 18–20 задания)."""

    def __init__(self, path: Path, limit_usd: float, *, clock: Clock | None = None) -> None:
        self._path = Path(path)
        self._limit = max(0.0, float(limit_usd))
        self._clock = clock or SystemClock()

    @property
    def path(self) -> Path:
        return self._path

    @property
    def limit_usd(self) -> float:
        return self._limit

    def _empty(self, week: str) -> dict[str, object]:
        return {"week": week, "spent_usd": 0.0, "calls": 0}

    def _read(self, week: str) -> dict[str, object]:
        if not self._path.is_file():
            return self._empty(week)
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return self._empty(week)
        if not isinstance(data, dict) or data.get("week") != week:
            # Новая неделя: накопленный расход прошлой недели в расчёт не идёт.
            return self._empty(week)
        return data

    def _write(self, data: dict[str, object]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )

    def state(self) -> BudgetState:
        week = week_key(self._clock.now())
        data = self._read(week)
        spent = float(data.get("spent_usd") or 0.0)
        limit = self._limit
        if limit <= 0:
            return BudgetState(
                spent, limit, True, False, "Лимит не задан: расход не ограничен", week
            )
        if spent >= limit:
            return BudgetState(
                spent,
                limit,
                False,
                True,
                f"Недельный бюджет {limit:.2f} $ исчерпан: новые вызовы моделей не выполняются",
                week,
            )
        warning = spent >= BUDGET_WARN_RATIO * limit
        reason = (
            f"Израсходовано {spent:.2f} $ из {limit:.2f} $ за неделю (порог 80 %)"
            if warning
            else ""
        )
        return BudgetState(spent, limit, True, warning, reason, week)

    def require(self) -> BudgetState:
        """Право на вызов модели; при 100 % поднимает BudgetExhausted."""
        state = self.state()
        if not state.allowed:
            raise BudgetExhausted(state.reason)
        return state

    def record(self, cost_usd: float | None, *, model: str = "") -> BudgetState:
        """Записывает стоимость вызова; ключ API и текст запроса не пишутся."""
        week = week_key(self._clock.now())
        data = self._read(week)
        spent = float(data.get("spent_usd") or 0.0) + max(0.0, float(cost_usd or 0.0))
        calls = int(data.get("calls") or 0) + 1
        self._write(
            {
                "week": week,
                "spent_usd": round(spent, 6),
                "calls": calls,
                "updated_at": self._clock.now().isoformat(),
                "last_model": model,
            }
        )
        return self.state()

