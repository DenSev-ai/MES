"""Команды оркестратора: `python -m _tools.agent <команда>`.

Команды:
- `validate-task TASK` — проверить контракт задания без запуска моделей;
- `route TASK` — показать маршрут и основания (детерминированно, без модели);
- `run TASK` — полный прогон в Assisted-режиме;
- `verify RUN_DIR` — повторная проверка сохранённого прогона;
- `cleanup` — очистка накопленных данных старше 15 дней;
- `inbox` — обработка заданий из папки `inbox/`.

Коды выхода: 0 — успех или пробный прогон; 1 — прогон/проверка не прошли;
2 — некорректное задание; 3 — нужно подтверждение пользователя; 4 — бюджет исчерпан;
5 — нехватка контекста (нужны read_files, сильная модель не вызывалась).
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from .adapters import AdapterCompatibilityError, get_adapter
from .config import AGENT_VERSION, load_config
from .orchestrator import Orchestrator, RunResult
from .retention import cleanup, parse_age

DEFAULT_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_ADAPTER = "mes"


def _common_parser() -> argparse.ArgumentParser:
    """Общие параметры: работают и до команды, и после неё."""
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument(
        "--project-root",
        default=argparse.SUPPRESS,
        help="корень проекта (по умолчанию — каталог пакета)",
    )
    parser.add_argument(
        "--adapter", default=argparse.SUPPRESS, help="адаптер проекта"
    )
    parser.add_argument(
        "--runs-dir", default=argparse.SUPPRESS, help="каталог накопленных данных"
    )
    parser.add_argument(
        "--worktrees-dir",
        default=argparse.SUPPRESS,
        help="каталог worktree вне проекта",
    )
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="вывод в JSON")
    return parser


def build_parser() -> argparse.ArgumentParser:
    common = _common_parser()
    parser = argparse.ArgumentParser(
        prog="python -m _tools.agent",
        description="Внутренний оркестратор двухмодельной схемы (Assisted-режим)",
        parents=[common],
    )
    parser.add_argument("--version", action="version", version=f"agent {AGENT_VERSION}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser(
        "validate-task", parents=[common], help="проверить контракт задания"
    )
    validate.add_argument("task", help="файл задания (YAML front matter или JSON)")

    route = subparsers.add_parser("route", parents=[common], help="показать маршрут задания")
    route.add_argument("task", help="файл задания")

    run = subparsers.add_parser("run", parents=[common], help="выполнить задание")
    run.add_argument("task", help="файл задания")
    run.add_argument("--budget-usd", type=float, default=None, help="недельный бюджет, $")
    run.add_argument("--max-rounds", type=int, default=None, help="кругов исполнителя")
    run.add_argument("--dry-run", action="store_true", help="только маршрут, без моделей")
    run.add_argument("--mock", action="store_true", help="вызовы моделей заменены mock")
    run.add_argument(
        "--confirm-external",
        action="store_true",
        help="подтверждение пользователя для заданий с внешними действиями",
    )

    verify = subparsers.add_parser(
        "verify", parents=[common], help="проверить сохранённый прогон"
    )
    verify.add_argument("run_dir", help="каталог прогона")

    clean = subparsers.add_parser(
        "cleanup", parents=[common], help="очистить данные старше срока"
    )
    clean.add_argument("--older-than", default="15d", help="срок хранения, например 15d")
    clean.add_argument("--dry-run", action="store_true", help="только показать, что удалится")

    inbox = subparsers.add_parser(
        "inbox", parents=[common], help="обработать задания из папки inbox"
    )
    inbox.add_argument("--limit", type=int, default=10, help="сколько заданий взять")
    inbox.add_argument("--dry-run", action="store_true", help="только маршрут, без моделей")
    inbox.add_argument("--mock", action="store_true", help="вызовы моделей заменены mock")
    return parser


def normalize_args(args: argparse.Namespace) -> argparse.Namespace:
    """Подставляет значения по умолчанию: общие параметры могли не задаваться."""
    args.project_root = getattr(args, "project_root", str(DEFAULT_PROJECT_ROOT))
    args.adapter = getattr(args, "adapter", DEFAULT_ADAPTER)
    args.runs_dir = getattr(args, "runs_dir", None)
    args.worktrees_dir = getattr(args, "worktrees_dir", None)
    args.json = bool(getattr(args, "json", False))
    return args


def create_orchestrator(args: argparse.Namespace) -> Orchestrator:
    config = load_config(
        args.project_root,
        runs_dir=args.runs_dir,
        worktrees_dir=args.worktrees_dir,
        budget_usd=getattr(args, "budget_usd", None),
        max_rounds=getattr(args, "max_rounds", None),
        dry_run=bool(getattr(args, "dry_run", False)),
        mock=bool(getattr(args, "mock", False)),
    )
    adapter = get_adapter(args.adapter, config.project_root)
    return Orchestrator(config, adapter)


def _emit(payload: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if isinstance(payload, str):
        print(payload)


def _setup_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8")
            except (ValueError, OSError):  # pragma: no cover - среда без поддержки
                pass


def _run_result_payload(result: RunResult) -> dict[str, Any]:
    payload = result.to_dict()
    payload["summary"] = result.summary()
    return payload


def command_validate(args: argparse.Namespace) -> int:
    orchestrator = create_orchestrator(args)
    validation = orchestrator.validate(args.task)
    if args.json:
        _emit(validation.as_dict(), True)
    else:
        if validation.ok and validation.contract:
            contract = validation.contract
            print(f"Задание {contract.task_id} корректно: {contract.task_type}, {contract.priority}")
            print(
                f"Файлы: {len(contract.files_allowlist)}, "
                f"только для чтения: {len(contract.read_files)}, "
                f"команды: {len(contract.commands_allowlist)}"
            )
            if contract.requires_manual_confirmation:
                print("Внимание: внешние действия — нужен запуск с подтверждением")
            for warning in validation.warnings:
                print(f"Предупреждение: {warning.message}")
        else:
            print("Задание отклонено:")
            for issue in validation.errors:
                print(f"- {issue.code}: {issue.message}")
    return 0 if validation.ok else 2


def command_route(args: argparse.Namespace) -> int:
    orchestrator = create_orchestrator(args)
    validation, decision = orchestrator.route(args.task)
    if decision is None:
        if args.json:
            _emit(validation.as_dict(), True)
        else:
            print("Задание отклонено:")
            for issue in validation.errors:
                print(f"- {issue.code}: {issue.message}")
        return 2
    if args.json:
        _emit(decision.as_dict(), True)
    else:
        print(f"Маршрут: {decision.route}")
        print(f"Модель: {decision.model}")
        print("Основания: " + ", ".join(decision.reason_codes))
    return 0


def command_run(args: argparse.Namespace) -> int:
    orchestrator = create_orchestrator(args)
    result = orchestrator.run(
        args.task, dry_run=args.dry_run, confirm_external=args.confirm_external
    )
    if args.json:
        _emit(_run_result_payload(result), True)
    else:
        print(result.summary())
        if result.run_report:
            print(f"Отчёт: {result.run_report}")
        if result.diff_path:
            print(f"Diff: {result.diff_path}")
        if result.budget:
            print(
                f"Бюджет недели {result.budget.week}: {result.budget.spent_usd:.4f} $ "
                f"из {result.budget.limit_usd:.2f} $"
            )
        for error in result.errors:
            print(f"Ошибка: {error}")
    return result.exit_code


def command_verify(args: argparse.Namespace) -> int:
    orchestrator = create_orchestrator(args)
    verification = orchestrator.verify(Path(args.run_dir))
    if args.json:
        _emit(verification.as_dict(), True)
    else:
        print(verification.summary())
        for check in verification.checks:
            mark = "ок" if check.ok else "провал"
            print(f"- [{mark}] {check.name}: {check.detail}")
    return 0 if verification.ok else 1


def command_cleanup(args: argparse.Namespace) -> int:
    try:
        days = parse_age(args.older_than)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    config = load_config(args.project_root, runs_dir=args.runs_dir)
    report = cleanup(config.runs_dir, older_than_days=days, dry_run=args.dry_run)
    if args.json:
        _emit(report.to_dict(), True)
    else:
        print(report.summary())
    return 0


def command_inbox(args: argparse.Namespace) -> int:
    orchestrator = create_orchestrator(args)
    results = orchestrator.poll_inbox(limit=args.limit, dry_run=args.dry_run)
    payload = [_run_result_payload(result) for result in results]
    if args.json:
        _emit(payload, True)
    else:
        if not results:
            print("В папке inbox заданий нет")
        for result in results:
            print(result.summary())
    if not results:
        return 0
    return max(result.exit_code for result in results)


COMMANDS = {
    "validate-task": command_validate,
    "route": command_route,
    "run": command_run,
    "verify": command_verify,
    "cleanup": command_cleanup,
    "inbox": command_inbox,
}


def main(argv: Sequence[str] | None = None) -> int:
    _setup_stdout()
    parser = build_parser()
    args = normalize_args(parser.parse_args(argv))
    handler = COMMANDS.get(args.command)
    if handler is None:  # pragma: no cover - argparse не допускает неизвестных команд
        parser.error(f"неизвестная команда {args.command}")
        return 2
    try:
        return handler(args)
    except AdapterCompatibilityError as exc:
        print(f"Адаптер несовместим: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:  # pragma: no cover - ручное прерывание
        print("Остановлено пользователем", file=sys.stderr)
        return 130


if __name__ == "__main__":  # pragma: no cover - запуск модуля
    raise SystemExit(main())

