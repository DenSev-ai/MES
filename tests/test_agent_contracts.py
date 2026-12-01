"""Тесты контракта задания: разбор, обязательные поля, схема, ПД и секреты."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from _tools.agent.contracts import (
    Issue,
    TaskContract,
    TaskParseError,
    extract_json_block,
    load_schema,
    load_task,
    parse_task_document,
    render_front_matter,
    validate_document,
    validate_instance,
    validate_task,
)


def task_data(**overrides):
    """Минимальное корректное задание типа coding."""
    data = {
        "task_id": "mes-agent-demo-1",
        "task_type": "coding",
        "priority": "normal",
        "objective": "Добавить проверку пустого списка в сервис групп",
        "files_allowlist": ["app/services/groups.py", "tests/test_groups.py"],
        "commands_allowlist": ["python -m pytest -q tests/test_groups.py"],
        "acceptance": ["pytest по tests/test_groups.py проходит"],
        "budget_usd": 1.5,
        "max_rounds": 3,
    }
    data.update(overrides)
    return data


def test_front_matter_and_body_are_parsed():
    text = render_front_matter(task_data()) + "\n\nТело задания: короткое описание.\n"
    data, body = parse_task_document(text)
    result = validate_task(data, body=body, source="inbox/demo.md")
    assert result.ok, result.errors
    assert result.contract is not None
    assert result.contract.task_id == "mes-agent-demo-1"
    assert body.startswith("Тело задания")
    assert result.contract.files_allowlist == ("app/services/groups.py", "tests/test_groups.py")


def test_json_document_is_supported():
    data = task_data(task_id="mes-agent-json-1")
    text = json.dumps(data, ensure_ascii=False)
    parsed, body = parse_task_document(text)
    result = validate_task(parsed, body=body)
    assert result.ok, result.errors
    assert result.contract is not None
    assert result.contract.task_type == "coding"


def test_missing_required_fields_are_reported():
    data = task_data()
    data.pop("task_type")
    data.pop("acceptance")
    result = validate_task(data)
    assert not result.ok
    codes = {issue.code for issue in result.errors}
    assert "missing_field" in codes
    fields = {issue.field_name for issue in result.errors}
    assert {"task_type", "acceptance"} <= fields


def test_unknown_field_is_error_not_silent():
    result = validate_task(task_data(owner="кто-то", db_migration=True))
    assert not result.ok
    assert {issue.code for issue in result.errors} == {"unknown_field"}
    assert {issue.field_name for issue in result.errors} == {"db_migration", "owner"}


@pytest.mark.parametrize(
    "overrides, code",
    [
        ({"task_type": "refactor"}, "bad_task_type"),
        ({"priority": "whenever"}, "bad_priority"),
        ({"task_id": "Плохой ID"}, "bad_task_id"),
        ({"files_allowlist": []}, "empty_allowlist"),
        ({"acceptance": []}, "empty_acceptance"),
        ({"budget_usd": 0}, "bad_budget"),
        ({"budget_usd": 500}, "bad_budget"),
        ({"max_rounds": 9}, "bad_max_rounds"),
        ({"commands_allowlist": ["curl http://example.com"]}, "command_not_allowed"),
        ({"commands_allowlist": ["git push origin main"]}, "forbidden_command"),
        ({"files_allowlist": ["C:/Windows/system.ini"]}, "absolute_path"),
        ({"files_allowlist": ["../../etc/passwd"]}, "path_traversal"),
        ({"files_allowlist": ["docs/DECISIONS.md"]}, "denied_path"),
        ({"files_allowlist": ["data/mes.sqlite3"]}, "denied_path"),
        ({"files_allowlist": [".clinerules"]}, "denied_path"),
    ],
)
def test_invalid_values_are_blocked_before_models(overrides, code):
    result = validate_task(task_data(**overrides))
    assert not result.ok
    assert code in {issue.code for issue in result.errors}


def test_task_type_is_required_field():
    data = task_data()
    data["task_type"] = ""
    result = validate_task(data)
    assert "missing_field" in {issue.code for issue in result.errors}


def test_duplicate_task_id_is_rejected():
    result = validate_task(task_data(), existing_ids={"mes-agent-demo-1"})
    assert not result.ok
    assert "duplicate_task_id" in {issue.code for issue in result.errors}


def test_real_personal_data_blocks_task():
    result = validate_task(
        task_data(), body="Позвонить родителю +7 900 123-45-67 и уточнить группу"
    )
    assert not result.ok
    assert "personal_data_detected" in {issue.code for issue in result.errors}


def test_secret_in_task_is_blocked():
    result = validate_task(task_data(), body="Ключ: sk-abcdefghijklmnopqrstuvwx")
    assert not result.ok
    assert "secret_detected" in {issue.code for issue in result.errors}



def test_external_actions_require_manual_confirmation():
    result = validate_task(
        task_data(task_type="campaign", files_allowlist=["docs/plan.md"]),
        body="Опубликовать текст в канале и разослать клиентам",
    )
    assert result.ok, result.errors
    assert result.contract is not None
    assert result.contract.requires_manual_confirmation is True
    assert "external_actions" in {warning.code for warning in result.warnings}


def test_task_without_tests_gets_warning_for_router():
    result = validate_task(
        task_data(commands_allowlist=[], files_allowlist=["app/services/groups.py"])
    )
    assert result.ok, result.errors
    assert "no_verifiable_tests" in {issue.code for issue in result.warnings}


def test_comments_and_inline_lists_are_supported():
    text = (
        "---\n"
        "task_id: mes-agent-inline # комментарий\n"
        "task_type: reporting\n"
        "priority: low\n"
        "objective: Собрать сводку по неделе\n"
        "files_allowlist: [docs/summary.md]\n"
        "commands_allowlist: []\n"
        "acceptance:\n"
        "  - Сводка создана\n"
        "budget_usd: 0.5\n"
        "max_rounds: 1\n"
        "---\n"
    )
    data, body = parse_task_document(text)
    assert data["task_id"] == "mes-agent-inline"
    assert data["files_allowlist"] == ["docs/summary.md"]
    result = validate_task(data, body=body)
    assert result.ok, result.errors


def test_missing_file_gives_clear_issue(tmp_path: Path):
    result = load_task(tmp_path / "нет-такого.md")
    assert not result.ok
    assert result.errors[0].code == "not_found"


def test_nested_mapping_is_rejected_with_clear_error():
    """MES-D232: вложенные словари запрещены явной ошибкой, а не «сплющиванием»."""
    text = "---\ntask_id: nested-1\ntask_type: coding\nmeta:\n  owner: кто-то\n---\n"
    with pytest.raises(TaskParseError) as exc:
        parse_task_document(text)
    assert exc.value.code == "nested_mapping"
    assert "вложен" in str(exc.value).lower() or "не поддерж" in str(exc.value).lower()


def test_deeply_nested_mapping_is_rejected_too():
    text = "---\ntask_id: nested-2\ntask_type: coding\nflags:\n    enabled: true\n---\n"
    with pytest.raises(TaskParseError) as exc:
        parse_task_document(text)
    assert exc.value.code == "nested_mapping"


def test_parse_error_for_broken_front_matter():
    with pytest.raises(TaskParseError) as exc:
        parse_task_document("task_id: broken\n")
    assert exc.value.code == "no_front_matter"



def valid_plan() -> dict:
    return {
        "task_id": "mes-agent-demo-1",
        "version": 1,
        "model": "openai/gpt-6.1-terra-pro",
        "created_at": "2026-12-01T09:00:00+00:00",
        "sections": {
            "objective": "цель",
            "baseline": "исходное состояние",
            "allowed_files": ["app/services/groups.py"],
            "forbidden": ["не менять тесты"],
            "steps": ["шаг 1"],
            "tests": ["python -m pytest -q tests/test_groups.py"],
            "acceptance": ["тесты зелёные"],
            "report_format": "кратко",
        },
    }


def test_schema_rejects_additional_fields():
    plan = valid_plan()
    assert validate_instance(plan, load_schema("plan")) == []
    broken = dict(plan)
    broken["prompt"] = "полный текст запроса"
    issues = validate_instance(broken, load_schema("plan"))
    assert [issue.code for issue in issues] == ["schema_additional"]


def test_plan_schema_requires_all_eight_sections():
    plan = valid_plan()
    plan["sections"] = {"objective": "цель"}
    codes = [issue.code for issue in validate_instance(plan, load_schema("plan"))]
    assert "schema_required" in codes


def test_journal_schema_forbids_prompt_and_response_text():
    good = {
        "ts": "2026-12-01T09:00:00+00:00",
        "event": "run.created",
        "task_id": "mes-agent-demo-1",
    }
    assert validate_document(good, "journal") == []
    leaked = dict(good, prompt="полный текст запроса к модели")
    codes = [issue.code for issue in validate_document(leaked, "journal")]
    assert codes == ["schema_additional"]


def test_contract_to_dict_matches_task_schema():
    result = validate_task(task_data())
    assert result.contract is not None
    assert validate_document(result.contract.to_dict(), "task") == []


# --- read-only контекст (MES-D236, дефект D-9) ----------------------------


def test_read_files_are_accepted_and_kept_out_of_allowlist():
    result = validate_task(task_data(read_files=["_tools/agent/config.py"]))
    assert result.ok, result.errors
    assert result.contract is not None
    assert result.contract.read_files == ("_tools/agent/config.py",)
    assert "_tools/agent/config.py" not in result.contract.files_allowlist
    assert validate_document(result.contract.to_dict(), "task") == []


def test_read_files_single_string_is_normalized():
    result = validate_task(task_data(read_files="_tools/agent/config.py"))
    assert result.ok, result.errors
    assert result.contract is not None
    assert result.contract.read_files == ("_tools/agent/config.py",)


@pytest.mark.parametrize(
    "path, code",
    [
        ("C:/Windows/system.ini", "absolute_path"),
        ("../../etc/passwd", "path_traversal"),
        ("data/mes.sqlite3", "denied_path"),
        (".env", "denied_path"),
        ("secrets.bin", "denied_path"),
        ("backups/mes.zip", "denied_path"),
        ("app/data.db", "denied_secret_path"),
        ("config/secrets/api.txt", "denied_secret_path"),
        ("backup/app.sqlite", "denied_secret_path"),
    ],
)
def test_read_files_forbidden_paths_are_blocked(path: str, code: str):
    """Запрещённый read-only путь отклоняется до вызова модели."""
    result = validate_task(task_data(read_files=[path]))
    assert not result.ok
    assert code in {issue.code for issue in result.errors}
    assert {issue.field_name for issue in result.errors} == {"read_files"}


def test_read_file_cannot_be_in_allowlist():
    result = validate_task(
        task_data(
            files_allowlist=["app/services/groups.py", "_tools/agent/config.py"],
            read_files=["_tools/agent/config.py"],
        )
    )
    assert not result.ok
    assert "read_file_in_allowlist" in {issue.code for issue in result.errors}


def test_issue_str_is_readable():
    assert "bad_task_type" in str(Issue("bad_task_type", "не тот тип", "task_type"))


def test_contract_flags_default_to_safe_values():
    result = validate_task(task_data())
    contract: TaskContract = result.contract
    assert contract.changes_files is True
    assert contract.touches_db is False
    assert contract.security is False
    assert contract.requires_manual_confirmation is False
    assert contract.test_commands == ("python -m pytest -q tests/test_groups.py",)


def test_extract_json_block_from_fenced_answer():
    payload = extract_json_block('Ответ модели:\n```json\n{"ok": true}\n```\nГотово')
    assert payload == {"ok": True}
