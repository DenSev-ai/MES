"""Тесты детерминированного роутера: маршрут выбирается кодом, без модели."""

from __future__ import annotations

from pathlib import Path

import pytest

from _tools.agent.config import FrozenClock, ModelConfig
from _tools.agent.router import (
    REASON_AMBIGUOUS,
    REASON_CROSS_MODULE,
    REASON_DB_SCHEMA,
    REASON_EXECUTOR_RETRY,
    REASON_EXTERNAL_ACTIONS,
    REASON_FILES_OVER_LIMIT,
    REASON_NEW_SURFACE,
    REASON_NO_TESTS,
    REASON_SECURITY,
    REASON_SIMPLE_TASK,
    ROUTE_EXECUTOR,
    ROUTE_PLANNER,
    collect_reasons,
    describe,
    read_decision,
    route_task,
    write_decision,
)
from agent_fixtures import make_contract

MODELS = ModelConfig()
CLOCK = FrozenClock(__import__("datetime").datetime(2026, 12, 1, 9, 0))


def simple_contract(**overrides):
    """Простая задача: один слой, один файл, есть pytest-команда."""
    base = {
        "files_allowlist": ["src/sample.py"],
        "commands_allowlist": ["python -m pytest -q tests/test_sample.py"],
        "task_type": "coding",
    }
    base.update(overrides)
    return make_contract(**base)


def test_simple_task_goes_directly_to_executor():
    decision = route_task(simple_contract(), MODELS, clock=CLOCK)
    assert decision.route == ROUTE_EXECUTOR
    assert decision.model == MODELS.executor
    assert decision.reason_codes == (REASON_SIMPLE_TASK,)


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"new_surface": True}, REASON_NEW_SURFACE),
        ({"touches_db": True}, REASON_DB_SCHEMA),
        ({"security": True}, REASON_SECURITY),
        ({"external_actions": True}, REASON_EXTERNAL_ACTIONS),
        ({"ambiguous": True}, REASON_AMBIGUOUS),
        ({"previous_failures": 1}, REASON_EXECUTOR_RETRY),
        ({"task_type": "planning"}, "task_type_planning"),
    ],
)
def test_flags_route_to_strong_model(overrides, reason):
    decision = route_task(simple_contract(**overrides), MODELS, clock=CLOCK)
    assert decision.route == ROUTE_PLANNER
    assert decision.model == MODELS.strong
    assert reason in decision.reason_codes


@pytest.mark.parametrize(
    "files, reason",
    [
        (["app/infra/migrations/0011_new.sql"], REASON_DB_SCHEMA),
        (["app/web/security.py"], REASON_SECURITY),
        (["app/adapters/web_fetch.py"], "external_contract"),
        (["app/services/groups.py", "app/web/groups.py"], REASON_CROSS_MODULE),
    ],
)
def test_paths_route_to_strong_model(files, reason):
    decision = route_task(simple_contract(files_allowlist=files), MODELS, clock=CLOCK)
    assert decision.route == ROUTE_PLANNER
    assert reason in decision.reason_codes


def test_more_than_five_files_require_order():
    files = [f"src/module_{index}.py" for index in range(6)]
    decision = route_task(
        simple_contract(
            files_allowlist=files,
            commands_allowlist=["python -m pytest -q tests/test_sample.py"],
        ),
        MODELS,
        clock=CLOCK,
    )
    assert decision.route == ROUTE_PLANNER
    assert REASON_FILES_OVER_LIMIT in decision.reason_codes


def test_five_files_still_allowed_for_executor():
    files = [f"src/module_{index}.py" for index in range(5)]
    decision = route_task(
        simple_contract(
            files_allowlist=files,
            commands_allowlist=["python -m pytest -q tests/test_sample.py"],
        ),
        MODELS,
        clock=CLOCK,
    )
    assert decision.route == ROUTE_EXECUTOR
    assert REASON_SIMPLE_TASK in decision.reason_codes


def test_task_without_verifiable_tests_goes_to_planner():
    decision = route_task(
        simple_contract(commands_allowlist=[], files_allowlist=["src/sample.py"]),
        MODELS,
        clock=CLOCK,
    )
    assert decision.route == ROUTE_PLANNER
    assert REASON_NO_TESTS in decision.reason_codes


def test_test_file_in_allowlist_counts_as_verification():
    reasons = collect_reasons(
        simple_contract(commands_allowlist=[], files_allowlist=["tests/test_sample.py"])
    )
    assert REASON_NO_TESTS not in reasons


def test_source_and_its_test_are_not_cross_module():
    """Правка модуля вместе с его тестом — простая задача, а не межмодульная."""
    decision = route_task(
        simple_contract(
            files_allowlist=["app/services/groups.py", "tests/test_groups.py"],
            commands_allowlist=["python -m pytest -q tests/test_groups.py"],
        ),
        MODELS,
        clock=CLOCK,
    )
    assert decision.route == ROUTE_EXECUTOR
    assert REASON_CROSS_MODULE not in decision.reason_codes


def test_two_code_layers_are_cross_module():
    reasons = collect_reasons(
        simple_contract(
            files_allowlist=["app/services/groups.py", "app/web/groups.py"],
            commands_allowlist=["python -m pytest -q tests/test_groups.py"],
        )
    )
    assert REASON_CROSS_MODULE in reasons


def test_documentation_with_git_diff_check_goes_to_executor():
    """MES-D230: `git diff --check` — проверка для задач без кода."""
    decision = route_task(
        simple_contract(
            files_allowlist=["docs/AI_ROUTING.md"],
            commands_allowlist=["git diff --check"],
            task_type="coding",
        ),
        MODELS,
        clock=CLOCK,
    )
    assert decision.route == ROUTE_EXECUTOR
    assert REASON_NO_TESTS not in decision.reason_codes


def test_git_diff_check_does_not_bypass_tests_for_code():
    """Код без pytest остаётся у сильной модели даже с `git diff --check`."""
    decision = route_task(
        simple_contract(
            files_allowlist=["app/services/groups.py"],
            commands_allowlist=["git diff --check"],
        ),
        MODELS,
        clock=CLOCK,
    )
    assert decision.route == ROUTE_PLANNER
    assert REASON_NO_TESTS in decision.reason_codes


def test_code_roots_of_adapter_are_respected():
    """Корни кода берутся из адаптера: src/ проекта-адаптера тоже код."""
    decision = route_task(
        simple_contract(
            files_allowlist=["src/sample.py"],
            commands_allowlist=["git diff --check"],
        ),
        MODELS,
        clock=CLOCK,
        code_roots=("src/",),
    )
    assert decision.route == ROUTE_PLANNER
    assert REASON_NO_TESTS in decision.reason_codes


def test_previous_failure_counter_forces_planner():
    reasons = collect_reasons(simple_contract(), previous_failures=2)
    assert REASON_EXECUTOR_RETRY in reasons


def test_router_is_deterministic():
    contract = simple_contract()
    first = route_task(contract, MODELS, clock=CLOCK)
    second = route_task(contract, MODELS, clock=CLOCK)
    assert first == second


def test_decision_json_is_written(tmp_path: Path):
    decision = route_task(simple_contract(), MODELS, clock=CLOCK)
    path = write_decision(tmp_path / "run", decision)
    assert path.name == "decision.json"
    payload = read_decision(tmp_path / "run")
    assert payload["task_id"] == "agent-demo-1"
    assert payload["route"] == ROUTE_EXECUTOR
    assert payload["model"] == MODELS.executor
    assert payload["reason_codes"] == [REASON_SIMPLE_TASK]
    assert payload["created_at"].startswith("2026-12-01T09:00")


def test_describe_is_short_and_explicit():
    decision = route_task(simple_contract(new_surface=True), MODELS, clock=CLOCK)
    text = describe(decision)
    assert "planner" in text
    assert MODELS.strong in text
    assert REASON_NEW_SURFACE in text


def test_planner_route_never_uses_executor_model():
    decision = route_task(simple_contract(security=True), MODELS, clock=CLOCK)
    assert decision.model != MODELS.executor
    assert decision.model in MODELS.allowed
