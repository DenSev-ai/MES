"""Тесты оркестратора: маршрут, изоляция, возвраты, бюджет, Assisted-режим."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from _tools.agent.config import week_key
from _tools.agent.orchestrator import (
    ASSISTED_AWAITING,
    STATE_COMPLETED,
    STATE_FAILED,
    STATE_INBOX,
    STOP_BUDGET,
    STOP_DUPLICATE,
    STOP_DRY_RUN,
    STOP_EXECUTOR,
    STOP_MANUAL,
    STOP_MAX_RETURNS,
    STOP_MISSING_CONTEXT,
    STOP_VALIDATION,
    STOP_VERIFIED,
)
from agent_fixtures import (
    FIXED_NOW,
    build_agent,
    exec_answer,
    plan_answer,
    return_answer,
    run_git,
    write_task_file,
)

TASK_FILES = ["src/sample.py", "tests/test_sample.py"]
NEW_CONTENT = "def sample(text: str) -> str:\n    return text.strip()\n"


def git_status(repo: Path) -> str:
    return run_git(repo, "status", "--porcelain")


def head(repo: Path, ref: str = "HEAD") -> str:
    return run_git(repo, "rev-parse", ref).strip()


def journal_text(run_dir: Path) -> str:
    return (run_dir / "journal.jsonl").read_text(encoding="utf-8")


def planner_task(tmp_path: Path, task_id: str, name: str = "task.md", **overrides) -> Path:
    """Задание, которое маршрутизируется планировщику (новая функция)."""
    overrides.setdefault("new_surface", True)
    return write_task_file(tmp_path / name, task_id=task_id, **overrides)


def standard_responses(task_id: str, *, content: str = NEW_CONTENT):
    return {
        "planner": [plan_answer(task_id, files=TASK_FILES)],
        "executor": [
            exec_answer(task_id, changes=[{"path": "src/sample.py", "content": content}])
        ],
    }


def test_full_cycle_completes_and_awaits_confirmation(tmp_path: Path):
    task_id = "agent-demo-1"
    orchestrator, adapter, transport, repo = build_agent(
        tmp_path, standard_responses(task_id)
    )
    task_path = planner_task(tmp_path, task_id)
    status_before = git_status(repo)
    head_before = head(repo)

    result = orchestrator.run(task_path)

    assert result.state == STATE_COMPLETED
    assert result.stop_reason == STOP_VERIFIED
    assert result.assisted_status == ASSISTED_AWAITING
    assert result.changed_files == ("src/sample.py",)
    assert result.route == "planner"
    assert result.branch.startswith("auto/")

    run_dir = tmp_path / "runs" / task_id
    for name in (
        "task.json",
        "decision.json",
        "order_v1.json",
        "result.json",
        "run.json",
        "journal.jsonl",
        "report.md",
        "metrics.json",
        "diff.patch",
    ):
        assert (run_dir / name).is_file(), name

    worktree = Path(result.worktree)
    assert repo.resolve() not in worktree.resolve().parents
    assert worktree.is_dir()
    assert "strip" in (worktree / "src" / "sample.py").read_text(encoding="utf-8")

    # Основная копия проекта не изменилась, main не сдвинут.
    assert git_status(repo) == status_before
    assert head(repo, "main") == head_before
    # Изменения зафиксированы в изолированной ветке.
    assert head(worktree) != head(repo, "main")

    metrics = json.loads((run_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["success"] is True
    assert metrics["returns"] == 0
    assert metrics["manual_confirmation"] is True
    assert transport.purposes() == ("planner", "executor")


def test_journal_keeps_no_prompt_or_response_text(tmp_path: Path):
    task_id = "agent-demo-2"
    orchestrator, _, _, _ = build_agent(tmp_path, standard_responses(task_id))
    task_path = planner_task(tmp_path, task_id)
    orchestrator.run(task_path)

    text = journal_text(tmp_path / "runs" / task_id)
    assert "return text.strip()" not in text
    assert '"prompt"' not in text
    assert "текст запроса" not in text
    entries = [json.loads(line) for line in text.splitlines() if line.strip()]
    assert all("prompt" not in entry and "response" not in entry for entry in entries)
    events = {entry["event"] for entry in entries}
    assert {"run.created", "route.decided", "model.called", "verifier.checks"} <= events


def test_simple_task_goes_directly_to_executor(tmp_path: Path):
    task_id = "agent-simple-1"
    responses = {
        "executor": [
            exec_answer(task_id, changes=[{"path": "src/sample.py", "content": NEW_CONTENT}])
        ]
    }
    orchestrator, _, transport, _ = build_agent(tmp_path, responses)
    task_path = write_task_file(
        tmp_path / "task.md",
        task_id=task_id,
        files_allowlist=["src/sample.py"],
        commands_allowlist=["python -m pytest -q tests/test_sample.py"],
    )

    result = orchestrator.run(task_path)

    assert result.route == "executor"
    assert result.state == STATE_COMPLETED
    decision = json.loads((result.run_dir / "decision.json").read_text(encoding="utf-8"))
    assert decision["route"] == "executor"
    assert decision["reason_codes"] == ["simple_task"]
    order = json.loads((result.run_dir / "order_v1.json").read_text(encoding="utf-8"))
    assert order["model"] == orchestrator.config.models.executor
    assert transport.purposes() == ("executor",)


def test_change_outside_allowlist_stops_task(tmp_path: Path):
    task_id = "agent-block-1"
    responses = {
        "planner": [plan_answer(task_id, files=TASK_FILES)],
        "executor": [
            exec_answer(
                task_id,
                changes=[
                    {"path": "src/sample.py", "content": NEW_CONTENT},
                    {"path": "src/другой.py", "content": "x = 1\n"},
                ],
            )
        ],
    }
    orchestrator, _, _, _ = build_agent(tmp_path, responses)
    task_path = planner_task(tmp_path, task_id)

    result = orchestrator.run(task_path)

    assert result.state == STATE_FAILED
    assert result.stop_reason == STOP_EXECUTOR
    worktree = Path(result.worktree)
    assert not (worktree / "src" / "другой.py").exists()
    assert "strip" not in (worktree / "src" / "sample.py").read_text(encoding="utf-8")
    assert any("outside_allowlist" in error for error in result.errors)


def test_two_returns_stop_with_plan_revision(tmp_path: Path):
    task_id = "agent-return-1"
    responses = {
        "planner": [
            plan_answer(task_id, files=TASK_FILES, version=1),
            plan_answer(task_id, files=TASK_FILES, version=2),
        ],
        "executor": [return_answer(task_id), return_answer(task_id)],
    }
    orchestrator, _, transport, _ = build_agent(tmp_path, responses)
    task_path = planner_task(tmp_path, task_id)

    result = orchestrator.run(task_path)

    assert result.state == STATE_FAILED
    assert result.stop_reason == STOP_MAX_RETURNS
    assert result.returns == 2
    run_dir = result.run_dir
    assert (run_dir / "order_v2.json").is_file()
    assert (run_dir / "returns" / "return_1.json").is_file()
    assert (run_dir / "returns" / "return_2.json").is_file()
    assert transport.purposes() == ("planner", "executor", "planner", "executor")


def test_return_strings_are_saved_without_splitting(tmp_path: Path):
    """D-8: строки возврата сохраняются в returns/*.json одним элементом."""
    task_id = "agent-return-strings-1"
    string_return = json.dumps(
        {
            "task_id": task_id,
            "status": "return",
            "reason_code": "missing_context",
            "completed": "прочитал наряд",
            "blocked_by": "нужен _tools/agent/config.py",
            "unexpected_case": "в контексте нет модуля",
            "options": "добавить read_files",
            "needed_decision": "какие файлы добавить в read_files",
        },
        ensure_ascii=False,
    )
    responses = {
        "planner": [plan_answer(task_id, files=TASK_FILES)],
        "executor": [string_return, return_answer(task_id)],
    }
    orchestrator, _, _, _ = build_agent(tmp_path, responses)
    task_path = planner_task(tmp_path, task_id)

    result = orchestrator.run(task_path)

    payload = json.loads(
        (result.run_dir / "returns" / "return_1.json").read_text(encoding="utf-8")
    )
    assert payload["completed"] == ["прочитал наряд"]
    assert payload["blocked_by"] == ["нужен _tools/agent/config.py"]
    assert payload["options"] == ["добавить read_files"]
    assert payload["reason_code"] == "missing_context"


def test_read_only_context_is_passed_and_recorded_without_content(tmp_path: Path):
    """D-9: read-only файл виден исполнителю, но не считается файлом изменения."""
    task_id = "agent-readonly-1"
    responses = {
        "executor": [
            exec_answer(task_id, changes=[{"path": "src/sample.py", "content": NEW_CONTENT}])
        ]
    }
    orchestrator, _, transport, _ = build_agent(tmp_path, responses)
    task_path = write_task_file(
        tmp_path / "task.md",
        task_id=task_id,
        files_allowlist=["src/sample.py"],
        read_files=["docs/guide.md"],
    )

    result = orchestrator.run(task_path)

    assert result.state == STATE_COMPLETED, result.errors
    prompt = transport.calls[0].prompt
    assert "docs/guide.md (только для чтения)" in prompt
    assert "справочный текст для исполнителя" in prompt

    task_document = json.loads((result.run_dir / "task.json").read_text(encoding="utf-8"))
    assert task_document["read_files"] == ["docs/guide.md"]
    order = json.loads((result.run_dir / "order_v1.json").read_text(encoding="utf-8"))
    assert order["read_files"] == ["docs/guide.md"]

    journal = journal_text(result.run_dir)
    assert "readonly.context" in journal
    assert "docs/guide.md" in journal
    assert "справочный текст для исполнителя" not in journal
    assert "справочный текст для исполнителя" not in (
        result.run_dir / "report.md"
    ).read_text(encoding="utf-8")
    # Read-only файл не изменился в изолированной ветке.
    worktree = Path(result.worktree)
    assert (worktree / "docs" / "guide.md").read_text(encoding="utf-8") == (
        "справочный текст для исполнителя\n"
    )


def test_change_of_read_only_file_is_blocked(tmp_path: Path):
    """D-9: попытка изменить read-only файл останавливает задачу без записи."""
    task_id = "agent-readonly-2"
    responses = {
        "executor": [
            exec_answer(
                task_id,
                changes=[
                    {"path": "src/sample.py", "content": NEW_CONTENT},
                    {"path": "docs/guide.md", "content": "переписано\n"},
                ],
            )
        ]
    }
    orchestrator, _, _, _ = build_agent(tmp_path, responses)
    task_path = write_task_file(
        tmp_path / "task.md",
        task_id=task_id,
        files_allowlist=["src/sample.py"],
        read_files=["docs/guide.md"],
    )

    result = orchestrator.run(task_path)

    assert result.state == STATE_FAILED
    assert result.stop_reason == STOP_EXECUTOR
    assert any("read_only: docs/guide.md" in error for error in result.errors)
    worktree = Path(result.worktree)
    assert (worktree / "docs" / "guide.md").read_text(encoding="utf-8") == (
        "справочный текст для исполнителя\n"
    )
    assert "strip" not in (worktree / "src" / "sample.py").read_text(encoding="utf-8")


def test_verifier_flags_changed_read_only_file(tmp_path: Path):
    """D-9: верификатор блокирует изменение read-only файла."""
    task_id = "agent-readonly-3"
    responses = {
        "executor": [
            exec_answer(task_id, changes=[{"path": "src/sample.py", "content": NEW_CONTENT}])
        ]
    }
    orchestrator, _, _, _ = build_agent(tmp_path, responses)
    task_path = write_task_file(
        tmp_path / "task.md",
        task_id=task_id,
        files_allowlist=["src/sample.py"],
        read_files=["docs/guide.md"],
    )
    result = orchestrator.run(task_path)
    assert result.state == STATE_COMPLETED, result.errors

    (Path(result.worktree) / "docs" / "guide.md").write_text("подмена\n", encoding="utf-8")
    verification = orchestrator.verify(result.run_dir)

    checks = {check.name: check for check in verification.checks}
    assert "read_files_unchanged" in checks
    assert checks["read_files_unchanged"].ok is False
    assert not verification.ok


def test_missing_context_stops_without_strong_model(tmp_path: Path):
    """D-10: возврат «нехватка контекста» останавливает задачу без ревизии."""
    task_id = "agent-missing-context-1"
    payload = return_answer(
        task_id,
        reason_code="missing_context",
        blocked_by=["missing_context: _tools/agent/config.py"],
    )
    responses = {"executor": [{"text": payload, "cost_usd": 0.01}]}
    orchestrator, _, transport, _ = build_agent(tmp_path, responses)
    task_path = write_task_file(
        tmp_path / "task.md",
        task_id=task_id,
        files_allowlist=["src/sample.py"],
        commands_allowlist=["python -m pytest -q tests/test_sample.py"],
    )

    result = orchestrator.run(task_path)

    assert result.state == STATE_FAILED
    assert result.stop_reason == STOP_MISSING_CONTEXT
    # Сильная модель не вызывалась: только один вызов исполнителя.
    assert transport.purposes() == ("executor",)
    assert not (result.run_dir / "order_v2.json").exists()
    assert (result.run_dir / "returns" / "return_1.json").is_file()
    assert any("_tools/agent/config.py" in error for error in result.errors)
    journal = journal_text(result.run_dir)
    assert "run.missing_context" in journal
    assert "order.revised" not in journal
    assert result.cost_usd == 0.01
    metrics = json.loads((result.run_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["returns"] == 1
    assert metrics["manual_confirmation"] is False


def test_test_failure_return_still_goes_to_plan_revision(tmp_path: Path):
    """D-10: прочие возвраты по-прежнему идут на ревизию сильной модели."""
    task_id = "agent-return-plan-1"
    responses = {
        "executor": [
            return_answer(task_id, reason_code="test_failure"),
            exec_answer(task_id, changes=[{"path": "src/sample.py", "content": NEW_CONTENT}]),
        ],
        "planner": [plan_answer(task_id, version=2, files=["src/sample.py"])],
    }
    orchestrator, _, transport, _ = build_agent(tmp_path, responses)
    task_path = write_task_file(
        tmp_path / "task.md",
        task_id=task_id,
        files_allowlist=["src/sample.py"],
        commands_allowlist=["python -m pytest -q tests/test_sample.py"],
    )

    result = orchestrator.run(task_path)

    assert result.state == STATE_COMPLETED, result.errors
    assert transport.purposes() == ("executor", "planner", "executor")
    assert (result.run_dir / "order_v2.json").is_file()
    assert "order.revised" in journal_text(result.run_dir)


def test_missing_context_rule_ignores_plain_returns():
    """Явный код обязателен: обычные причины возврата не включают правило."""
    from _tools.agent.orchestrator import missing_context_files

    assert missing_context_files({"reason_code": "", "blocked_by": ["ошибка теста"]}) is None
    assert missing_context_files({"reason_code": "test_failure", "blocked_by": []}) is None
    assert missing_context_files({"reason_code": "missing_context", "blocked_by": []}) == []
    assert missing_context_files(
        {"reason_code": "", "blocked_by": ["missing_context: _tools/agent/config.py"]}
    ) == ["_tools/agent/config.py"]


def test_report_without_changes_does_not_point_to_missing_diff(tmp_path: Path):
    """D-11: без изменений report.md и result.json не указывают diff.patch."""
    task_id = "agent-diff-empty-1"
    responses = {"executor": [return_answer(task_id)]}
    orchestrator, _, _, _ = build_agent(tmp_path, responses)
    task_path = write_task_file(
        tmp_path / "task.md",
        task_id=task_id,
        files_allowlist=["src/sample.py"],
        commands_allowlist=["python -m pytest -q tests/test_sample.py"],
    )

    result = orchestrator.run(task_path)

    assert not (result.run_dir / "diff.patch").exists()
    document = json.loads((result.run_dir / "result.json").read_text(encoding="utf-8"))
    assert document["assisted"]["diff"] == ""
    assert result.to_dict()["diff"] == ""
    report = (result.run_dir / "report.md").read_text(encoding="utf-8")
    assert "diff не сформирован: изменений нет" in report
    assert "Diff: diff.patch" not in report


def test_blocked_run_without_diff_has_no_diff_reference(tmp_path: Path):
    """D-11: заблокированный прогон без diff не ссылается на файл."""
    task_id = "agent-diff-blocked-1"
    responses = {
        "executor": [
            exec_answer(
                task_id,
                changes=[
                    {"path": "src/sample.py", "content": NEW_CONTENT},
                    {"path": "src/вне-списка.py", "content": "x = 1\n"},
                ],
            )
        ]
    }
    orchestrator, _, _, _ = build_agent(tmp_path, responses)
    task_path = write_task_file(
        tmp_path / "task.md",
        task_id=task_id,
        files_allowlist=["src/sample.py"],
        commands_allowlist=["python -m pytest -q tests/test_sample.py"],
    )

    result = orchestrator.run(task_path)

    assert result.stop_reason == STOP_EXECUTOR
    assert not (result.run_dir / "diff.patch").exists()
    document = json.loads((result.run_dir / "result.json").read_text(encoding="utf-8"))
    assert document["assisted"]["diff"] == ""
    report = (result.run_dir / "report.md").read_text(encoding="utf-8")
    assert "diff не сформирован: изменений нет" in report


def test_successful_run_reports_created_diff(tmp_path: Path):
    """D-11: при реальном изменении diff.patch указан в result.json и report.md."""
    task_id = "agent-diff-created-1"
    responses = {
        "executor": [
            exec_answer(task_id, changes=[{"path": "src/sample.py", "content": NEW_CONTENT}])
        ]
    }
    orchestrator, _, _, _ = build_agent(tmp_path, responses)
    task_path = write_task_file(
        tmp_path / "task.md",
        task_id=task_id,
        files_allowlist=["src/sample.py"],
        commands_allowlist=["python -m pytest -q tests/test_sample.py"],
    )

    result = orchestrator.run(task_path)

    assert result.state == STATE_COMPLETED, result.errors
    diff_path = result.run_dir / "diff.patch"
    assert diff_path.is_file()
    assert "strip" in diff_path.read_text(encoding="utf-8")
    document = json.loads((result.run_dir / "result.json").read_text(encoding="utf-8"))
    assert document["assisted"]["diff"] == "diff.patch"
    assert result.diff_path == diff_path
    report = (result.run_dir / "report.md").read_text(encoding="utf-8")
    assert "Diff: diff.patch." in report
    assert "diff не сформирован" not in report


def test_budget_100_percent_blocks_new_model_calls(tmp_path: Path):
    task_id = "agent-budget-1"
    orchestrator, _, transport, _ = build_agent(tmp_path, standard_responses(task_id))
    orchestrator.config.budget_path.write_text(
        json.dumps({"week": week_key(FIXED_NOW), "spent_usd": 2.0, "calls": 9}, ensure_ascii=False),
        encoding="utf-8",
    )
    task_path = planner_task(tmp_path, task_id)

    result = orchestrator.run(task_path)

    assert result.state == STATE_FAILED
    assert result.stop_reason == STOP_BUDGET
    assert transport.calls == []
    assert result.budget is not None and result.budget.allowed is False


def test_budget_80_percent_warns_and_continues(tmp_path: Path):
    task_id = "agent-budget-2"
    orchestrator, _, transport, _ = build_agent(tmp_path, standard_responses(task_id))
    orchestrator.config.budget_path.write_text(
        json.dumps({"week": week_key(FIXED_NOW), "spent_usd": 1.6, "calls": 4}, ensure_ascii=False),
        encoding="utf-8",
    )
    task_path = planner_task(tmp_path, task_id)

    result = orchestrator.run(task_path)

    assert result.state == STATE_COMPLETED
    assert "budget.warning" in journal_text(result.run_dir)
    assert len(transport.calls) == 2


def test_transient_error_is_retried_once(tmp_path: Path):
    task_id = "agent-retry-1"
    responses = {
        "planner": [{"error": "timeout"}, plan_answer(task_id, files=TASK_FILES)],
        "executor": [
            exec_answer(task_id, changes=[{"path": "src/sample.py", "content": NEW_CONTENT}])
        ],
    }
    orchestrator, _, transport, _ = build_agent(tmp_path, responses)
    task_path = planner_task(tmp_path, task_id)

    result = orchestrator.run(task_path)

    assert result.state == STATE_COMPLETED
    assert transport.purposes() == ("planner", "planner", "executor")
    text = journal_text(result.run_dir)
    assert "model.retry" in text
    assert "timeout" in text


def test_permanent_error_switches_model_from_config(tmp_path: Path):
    task_id = "agent-switch-1"
    responses = {
        "planner": [plan_answer(task_id, files=TASK_FILES)],
        "executor": [
            {"error": "provider_403"},
            exec_answer(task_id, changes=[{"path": "src/sample.py", "content": NEW_CONTENT}]),
        ],
    }
    orchestrator, _, transport, _ = build_agent(tmp_path, responses)
    task_path = planner_task(tmp_path, task_id)

    result = orchestrator.run(task_path)

    assert result.state == STATE_COMPLETED
    text = journal_text(result.run_dir)
    assert "model.switched" in text
    assert orchestrator.config.models.fallback in result.models
    assert transport.calls[2].model == orchestrator.config.models.fallback


def test_dry_run_does_not_call_models_or_create_worktree(tmp_path: Path):
    task_id = "agent-dry-1"
    orchestrator, _, transport, _ = build_agent(tmp_path, {})
    task_path = planner_task(tmp_path, task_id)

    result = orchestrator.run(task_path, dry_run=True)

    assert result.state == STATE_INBOX
    assert result.stop_reason == STOP_DRY_RUN
    assert transport.calls == []
    assert result.worktree is None
    worktrees = tmp_path / "worktrees"
    assert not worktrees.exists() or not any(worktrees.iterdir())
    assert orchestrator.registered_ids() == ()
    assert (result.run_dir / "decision.json").is_file()
    journal = journal_text(result.run_dir)
    assert "run.dry_run_finished" in journal
    assert "run.failed" not in journal
    metrics = json.loads((result.run_dir / "metrics.json").read_text(encoding="utf-8"))
    assert metrics["success"] is None
    assert metrics["stop_reason"] == STOP_DRY_RUN


def test_completed_task_is_not_run_twice(tmp_path: Path):
    task_id = "agent-duplicate-1"
    orchestrator, _, transport, _ = build_agent(tmp_path, standard_responses(task_id))
    task_path = planner_task(tmp_path, task_id)
    first = orchestrator.run(task_path)
    assert first.state == STATE_COMPLETED
    calls_after_first = len(transport.calls)

    second = orchestrator.run(task_path)

    assert second.state == STATE_FAILED
    assert second.stop_reason == STOP_DUPLICATE
    assert len(transport.calls) == calls_after_first


def test_external_actions_need_confirmation(tmp_path: Path):
    task_id = "agent-external-1"
    responses = {
        "planner": [plan_answer(task_id, files=["docs/plan.md"])],
        "executor": [
            exec_answer(task_id, changes=[{"path": "docs/plan.md", "content": "# План\n"}])
        ],
    }
    orchestrator, _, transport, _ = build_agent(tmp_path, responses)
    task_path = write_task_file(
        tmp_path / "task.md",
        task_id=task_id,
        task_type="campaign",
        files_allowlist=["docs/plan.md"],
        commands_allowlist=[],
        body="Опубликовать текст в канале клуба",
    )

    blocked = orchestrator.run(task_path)
    assert blocked.stop_reason == STOP_MANUAL
    assert transport.calls == []

    allowed = orchestrator.run(task_path, confirm_external=True)
    assert allowed.state == STATE_COMPLETED
    assert allowed.route == "planner"


def test_invalid_task_is_not_started(tmp_path: Path):
    orchestrator, _, transport, _ = build_agent(tmp_path, {})
    task_path = tmp_path / "task.md"
    task_path.write_text(
        "---\ntask_id: bad-1\ntask_type: refactor\npriority: normal\n---\n", encoding="utf-8"
    )

    result = orchestrator.run(task_path)

    assert result.state == STATE_FAILED
    assert result.stop_reason == STOP_VALIDATION
    assert transport.calls == []
    assert result.errors


def test_inbox_file_starts_task_and_is_moved(tmp_path: Path):
    task_id = "agent-inbox-1"
    orchestrator, _, _, _ = build_agent(tmp_path, standard_responses(task_id))
    inbox = orchestrator.config.inbox_dir
    inbox.mkdir(parents=True, exist_ok=True)
    task_path = planner_task(inbox, task_id)

    results = orchestrator.poll_inbox(limit=5)

    assert len(results) == 1
    assert results[0].state == STATE_COMPLETED
    assert not task_path.exists()
    assert (results[0].run_dir / "task_source.md").is_file()


def test_verify_after_success_reports_all_checks_passed(tmp_path: Path):
    task_id = "agent-verify-1"
    orchestrator, _, _, _ = build_agent(tmp_path, standard_responses(task_id))
    task_path = planner_task(tmp_path, task_id)
    result = orchestrator.run(task_path)

    verification = orchestrator.verify(result.run_dir)

    assert verification.ok, verification.summary()


@pytest.mark.parametrize("operation", ["push", "merge", "tag", "reset", "rebase", "clean"])
def test_merge_tag_push_are_blocked(operation: str):
    from _tools.agent.workspace import WorkspaceError, assert_git_allowed

    with pytest.raises(WorkspaceError) as exc:
        assert_git_allowed((operation, "origin", "main"))
    assert exc.value.code == "forbidden_git_op"


def test_run_leaves_project_repository_untouched(tmp_path: Path):
    task_id = "agent-isolation-1"
    orchestrator, _, _, repo = build_agent(tmp_path, standard_responses(task_id))
    task_path = planner_task(tmp_path, task_id)
    commits_before = run_git(repo, "rev-list", "--count", "HEAD").strip()

    result = orchestrator.run(task_path)

    assert result.state == STATE_COMPLETED
    assert run_git(repo, "tag").strip() == ""
    assert run_git(repo, "rev-list", "--count", "HEAD").strip() == commits_before
    assert git_status(repo) == ""


