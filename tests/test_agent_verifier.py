"""Тесты верификатора: арбитр результата, а не модель."""

from __future__ import annotations

import json
from pathlib import Path

from _tools.agent import workspace
from _tools.agent.config import FrozenClock, load_config
from _tools.agent.executor import CommandRun, ExecutionResult
from _tools.agent.planner import direct_order
from _tools.agent.verifier import (
    CHECK_ALLOWLIST,
    CHECK_CHANGED_FILES,
    CHECK_COMMANDS_ALLOWED,
    CHECK_FORBIDDEN_OPS,
    CHECK_JOURNAL_SCHEMA,
    CHECK_NO_SECRETS,
    CHECK_OUTSIDE_WORKTREE,
    CHECK_TESTS_PASSED,
    CHECK_TESTS_UNTOUCHED,
    Verifier,
)
from agent_fixtures import FIXED_NOW, FakeAdapter, demo_repo, make_contract

TASK_ID = "agent-verifier-1"
GOOD_CONTENT = "x = 1\n"
MODEL = "deepseek/deepseek-v4.1-flash-1017"


def build_case(tmp_path: Path, *, allowed_commands=('python -c "print(1)"',)) -> dict:
    """Готовит worktree, каталог прогона и участников проверки."""
    repo = demo_repo(tmp_path)
    config = load_config(
        repo, runs_dir=tmp_path / "runs", worktrees_dir=tmp_path / "worktrees", mock=True
    )
    adapter = FakeAdapter(repo, allowed_commands=("python -c", "python -m pytest"))
    contract = make_contract(
        adapter=adapter,
        task_id=TASK_ID,
        files_allowlist=["src/sample.py"],
        commands_allowlist=list(allowed_commands),
    )
    baseline = workspace.snapshot(repo)
    info = workspace.create_worktree(repo, tmp_path / "worktrees", TASK_ID, base_ref="main")
    (info.path / "src" / "sample.py").write_text(GOOD_CONTENT, encoding="utf-8")

    run_dir = tmp_path / "runs" / TASK_ID
    run_dir.mkdir(parents=True)
    (run_dir / "task.json").write_text(
        json.dumps(contract.to_dict(), ensure_ascii=False), encoding="utf-8"
    )
    order = direct_order(contract, MODEL, clock=FrozenClock(FIXED_NOW))
    (run_dir / "order_v1.json").write_text(
        json.dumps(order.as_dict(), ensure_ascii=False), encoding="utf-8"
    )
    (run_dir / "journal.jsonl").write_text(
        json.dumps(
            {"ts": FIXED_NOW.isoformat(), "event": "run.created", "task_id": TASK_ID},
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    execution = ExecutionResult(task_id=TASK_ID, status="done", model=MODEL)
    return {
        "repo": repo,
        "config": config,
        "adapter": adapter,
        "contract": contract,
        "baseline": baseline,
        "worktree": info.path,
        "run_dir": run_dir,
        "order": order,
        "execution": execution,
    }


def result_document(**overrides) -> dict:
    document = {
        "task_id": TASK_ID,
        "state": "processing",
        "stop_reason": "",
        "route": "executor",
        "models": [MODEL],
        "changed_files": ["src/sample.py"],
        "commands": [],
        "checks": [],
        "returns": 0,
        "rounds": 1,
        "cost_usd": 0.0,
        "duration_seconds": 0.0,
        "assisted": {"status": "not_applicable"},
        "budget": {
            "week": "2026-W49",
            "spent_usd": 0.0,
            "limit_usd": 2.0,
            "remaining_usd": 2.0,
        },
        "created_at": FIXED_NOW.isoformat(),
    }
    document.update(overrides)
    return document


def verify(case: dict, *, execution=None, **result_overrides):
    verifier = Verifier(case["config"], case["adapter"])
    return verifier.verify(
        contract=case["contract"],
        order=case["order"],
        execution=execution or case["execution"],
        worktree=case["worktree"],
        run_dir=case["run_dir"],
        result_document=result_document(**result_overrides),
        baseline=case["baseline"],
    )


def failed_names(result) -> set[str]:
    return {check.name for check in result.failures}


def test_clean_run_passes_all_checks(tmp_path: Path):
    case = build_case(tmp_path)
    checks = {check.name: check.ok for check in verify(case).checks}
    assert checks[CHECK_TESTS_UNTOUCHED] is True
    assert checks[CHECK_ALLOWLIST] is True
    assert checks[CHECK_NO_SECRETS] is True
    assert checks[CHECK_FORBIDDEN_OPS] is True
    assert checks[CHECK_JOURNAL_SCHEMA] is True
    assert checks[CHECK_OUTSIDE_WORKTREE] is True


def test_file_outside_allowlist_fails(tmp_path: Path):
    case = build_case(tmp_path)
    (case["worktree"] / "src" / "extra.py").write_text("y = 2\n", encoding="utf-8")

    result = verify(case)

    assert CHECK_ALLOWLIST in failed_names(result)
    assert not result.ok


def test_modified_existing_test_fails(tmp_path: Path):
    case = build_case(tmp_path)
    (case["worktree"] / "tests" / "test_sample.py").write_text(
        "def test_any():\n    assert True\n", encoding="utf-8"
    )

    result = verify(case)

    assert CHECK_TESTS_UNTOUCHED in failed_names(result)


def test_new_test_file_is_allowed(tmp_path: Path):
    case = build_case(tmp_path)
    (case["worktree"] / "tests" / "test_extra.py").write_text(
        "def test_extra():\n    assert True\n", encoding="utf-8"
    )

    result = verify(case)

    assert CHECK_TESTS_UNTOUCHED not in failed_names(result)


def test_failed_command_breaks_verification(tmp_path: Path):
    case = build_case(tmp_path)
    execution = ExecutionResult(
        task_id=TASK_ID,
        status="done",
        model=MODEL,
        commands=(CommandRun(command='python -c "print(1)"', returncode=1),),
    )

    result = verify(case, execution=execution)

    assert CHECK_TESTS_PASSED in failed_names(result)


def test_command_outside_allowlist_fails(tmp_path: Path):
    case = build_case(tmp_path)
    execution = ExecutionResult(
        task_id=TASK_ID,
        status="done",
        model=MODEL,
        commands=(CommandRun(command='python -c "print(2)"', returncode=0, allowed=False),),
    )

    result = verify(case, execution=execution)

    assert CHECK_COMMANDS_ALLOWED in failed_names(result)


def test_secret_in_changed_file_fails(tmp_path: Path):
    case = build_case(tmp_path)
    (case["worktree"] / "src" / "sample.py").write_text(
        'API_KEY = "sk-abcdefghijklmnopqrstuvwx"\n', encoding="utf-8"
    )

    result = verify(case)

    assert CHECK_NO_SECRETS in failed_names(result)


def test_prompt_text_in_journal_fails(tmp_path: Path):
    case = build_case(tmp_path)
    journal = case["run_dir"] / "journal.jsonl"
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "ts": FIXED_NOW.isoformat(),
                    "event": "model.called",
                    "task_id": TASK_ID,
                    "prompt": "полный текст запроса",
                },
                ensure_ascii=False,
            )
            + "\n"
        )

    result = verify(case)

    assert CHECK_JOURNAL_SCHEMA in failed_names(result)


def test_no_changes_for_coding_task_fails(tmp_path: Path):
    case = build_case(tmp_path)
    (case["worktree"] / "src" / "sample.py").write_text(
        (case["repo"] / "src" / "sample.py").read_text(encoding="utf-8"), encoding="utf-8"
    )

    result = verify(case)

    assert CHECK_CHANGED_FILES in failed_names(result)


def test_project_copy_change_is_detected(tmp_path: Path):
    case = build_case(tmp_path)
    (case["repo"] / "src" / "sample.py").write_text("x = 99\n", encoding="utf-8")

    result = verify(case)

    assert CHECK_OUTSIDE_WORKTREE in failed_names(result)


def test_forbidden_git_operation_in_commands_fails(tmp_path: Path):
    case = build_case(tmp_path)
    execution = ExecutionResult(
        task_id=TASK_ID,
        status="done",
        model=MODEL,
        commands=(CommandRun(command="git push origin main", returncode=0),),
    )

    result = verify(case, execution=execution)

    assert CHECK_FORBIDDEN_OPS in failed_names(result)


def test_result_document_must_match_schema(tmp_path: Path):
    case = build_case(tmp_path)

    result = verify(case, unknown_field=1)

    assert not result.ok
    assert "result_schema" in failed_names(result)


def test_verification_summary_lists_failures(tmp_path: Path):
    case = build_case(tmp_path)
    (case["worktree"] / "src" / "extra.py").write_text("y = 2\n", encoding="utf-8")

    summary = verify(case).summary()

    assert "провалены" in summary
    assert CHECK_ALLOWLIST in summary

