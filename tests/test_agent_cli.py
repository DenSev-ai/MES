"""Тесты CLI: команды документированы и работают без сети."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from _tools.agent import cli
from agent_fixtures import build_agent, exec_answer, plan_answer


def run_cli(argv: list[str], capsys) -> tuple[int, str]:
    code = cli.main(argv)
    captured = capsys.readouterr()
    return code, captured.out + captured.err


def common_args(tmp_path: Path) -> list[str]:
    return [
        "--project-root",
        str(tmp_path / "repo"),
        "--runs-dir",
        str(tmp_path / "runs"),
        "--worktrees-dir",
        str(tmp_path / "worktrees"),
    ]


def test_validate_task_ok(tmp_path: Path, capsys):
    build_agent(tmp_path, {})
    task = tmp_path / "task.md"
    task.write_text(
        "---\ntask_id: cli-demo-1\ntask_type: reporting\npriority: normal\n"
        "objective: Собрать сводку по неделе\nfiles_allowlist: [docs/summary.md]\n"
        "commands_allowlist: []\nacceptance:\n  - Сводка создана\n"
        "budget_usd: 0.5\nmax_rounds: 1\n---\n",
        encoding="utf-8",
    )

    code, output = run_cli([*common_args(tmp_path), "validate-task", str(task)], capsys)

    assert code == 0
    assert "cli-demo-1" in output


def test_validate_task_rejects_bad_contract(tmp_path: Path, capsys):
    build_agent(tmp_path, {})
    task = tmp_path / "task.md"
    task.write_text("---\ntask_id: cli-demo-2\ntask_type: refactor\n---\n", encoding="utf-8")

    code, output = run_cli([*common_args(tmp_path), "validate-task", str(task)], capsys)

    assert code == 2
    assert "bad_task_type" in output or "missing_field" in output


def test_route_is_deterministic_and_needs_no_models(tmp_path: Path, capsys):
    orchestrator, _, transport, _ = build_agent(tmp_path, {})
    task = tmp_path / "task.md"
    task.write_text(
        "---\ntask_id: cli-demo-3\ntask_type: coding\npriority: normal\n"
        "objective: Дополнить функцию sample проверкой\n"
        "files_allowlist: [src/sample.py]\n"
        "commands_allowlist: [python -m pytest -q tests/test_sample.py]\n"
        "acceptance:\n  - Тесты проходят\nbudget_usd: 1.0\nmax_rounds: 2\n---\n",
        encoding="utf-8",
    )

    code, output = run_cli([*common_args(tmp_path), "route", str(task)], capsys)

    assert code == 0
    assert "executor" in output
    assert transport.calls == []


def test_run_dry_run_creates_report_without_models(tmp_path: Path, capsys):
    orchestrator, _, transport, _ = build_agent(tmp_path, {})
    task = tmp_path / "task.md"
    task.write_text(
        "---\ntask_id: cli-demo-4\ntask_type: coding\npriority: normal\n"
        "objective: Дополнить функцию sample\n"
        "files_allowlist: [src/sample.py]\n"
        "commands_allowlist: [python -m pytest -q tests/test_sample.py]\n"
        "acceptance:\n  - Тесты проходят\nbudget_usd: 1.0\nmax_rounds: 2\n---\n",
        encoding="utf-8",
    )

    code, output = run_cli(
        [*common_args(tmp_path), "run", str(task), "--dry-run", "--json"], capsys
    )

    assert code == 0
    payload = json.loads(output)
    assert payload["stop_reason"] == "dry_run"
    assert payload["state"] == "inbox"
    assert transport.calls == []
    assert (tmp_path / "runs" / "cli-demo-4" / "decision.json").is_file()


def test_verify_after_successful_run(tmp_path: Path, capsys):
    task_id = "cli-demo-5"
    orchestrator, _, _, _ = build_agent(tmp_path, standard_responses_for(task_id))
    task = tmp_path / "task.md"
    task.write_text(
        "---\ntask_id: cli-demo-5\ntask_type: coding\npriority: normal\n"
        "objective: Дополнить функцию sample\n"
        "files_allowlist: [src/sample.py, tests/test_sample.py]\n"
        "commands_allowlist: [python -m pytest -q tests/test_sample.py]\n"
        "acceptance:\n  - Тесты проходят\nbudget_usd: 1.0\nmax_rounds: 2\n"
        "new_surface: true\n---\n",
        encoding="utf-8",
    )
    result = orchestrator.run(task)
    assert result.state == "completed"

    code, output = run_cli(
        [*common_args(tmp_path), "verify", str(result.run_dir)], capsys
    )

    assert code == 0
    assert "проверки пройдены" in output


def test_cleanup_dry_run(tmp_path: Path, capsys):
    build_agent(tmp_path, {})

    code, output = run_cli(
        [*common_args(tmp_path), "cleanup", "--older-than", "15d", "--dry-run"], capsys
    )

    assert code == 0
    assert "нет" in output or "Будет удалено" in output


def test_cleanup_rejects_bad_period(tmp_path: Path, capsys):
    build_agent(tmp_path, {})

    code, output = run_cli([*common_args(tmp_path), "cleanup", "--older-than", "много"], capsys)

    assert code == 2


def test_inbox_without_tasks(tmp_path: Path, capsys):
    build_agent(tmp_path, {})

    code, output = run_cli([*common_args(tmp_path), "inbox"], capsys)

    assert code == 0
    assert "заданий нет" in output


def standard_responses_for(task_id: str) -> dict:
    return {
        "planner": [plan_answer(task_id, files=["src/sample.py", "tests/test_sample.py"])],
        "executor": [
            exec_answer(
                task_id,
                changes=[
                    {
                        "path": "src/sample.py",
                        "content": "def sample(text: str) -> str:\n    return text.strip()\n",
                    }
                ],
            )
        ],
    }
