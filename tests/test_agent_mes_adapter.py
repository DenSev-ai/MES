"""Тесты адаптера MES: защищённые пути, команды, контекст и миграции."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from _tools.agent.adapters import (
    AdapterCompatibilityError,
    available_adapters,
    check_compatibility,
    get_adapter,
)
from _tools.agent.adapters.mes import MesAdapter
from _tools.agent.contracts import validate_task
from agent_fixtures import make_contract, make_task


def adapter(tmp_path: Path) -> MesAdapter:
    return MesAdapter(tmp_path)


def db_contract(tmp_path: Path, files: list[str]):
    result = validate_task(
        make_task(
            task_type="maintenance",
            touches_db=True,
            files_allowlist=files,
            commands_allowlist=["python -m pytest -q tests/test_migrations.py"],
        ),
        adapter=adapter(tmp_path),
    )
    assert result.ok, result.errors
    return result.contract


def test_describe_declares_versions_and_protection(tmp_path: Path):
    info = adapter(tmp_path).describe()
    assert info["name"] == "mes"
    assert info["version"] == "0.1.0"
    assert info["api_version"] == 1
    assert "docs/DECISIONS.md" in info["protected"]
    assert info["migrations_dir"] == "app/infra/migrations"
    assert "python -m pytest" in info["allowed_commands"]


def test_adapter_is_compatible_with_package(tmp_path: Path):
    check_compatibility(adapter(tmp_path))
    assert get_adapter("mes", tmp_path).name == "mes"
    assert "mes" in available_adapters()


def test_incompatible_adapter_api_is_rejected(tmp_path: Path):
    broken = adapter(tmp_path)
    broken.api_version = 99
    with pytest.raises(AdapterCompatibilityError) as exc:
        check_compatibility(broken)
    assert exc.value.code == "adapter_incompatible"


def test_unknown_adapter_is_reported():
    with pytest.raises(AdapterCompatibilityError) as exc:
        get_adapter("нет-такого")
    assert exc.value.code == "adapter_unknown"


@pytest.mark.parametrize(
    "path, code",
    [
        ("docs/DECISIONS.md", "protected_path"),
        ("docs/ARCHIVE.md", "protected_path"),
        (".clinerules", "protected_path"),
        ("VIBE_CODING_STANDARD.docx", "protected_path"),
        ("SPECIFICATION.md", "protected_path"),
        ("ARCHITECTURE.md", "protected_path"),
        ("data/mes.sqlite3", "denied_path"),
        ("data/files/photos/x.jpg", "denied_path"),
        (".venv/Lib/site-packages/x.py", "denied_path"),
        ("secrets.bin", "denied_path"),
        ("app/services/groups.py", None),
        ("tests/test_market.py", None),
        ("docs/AI_ROUTING.md", None),
    ],
)
def test_validate_path_protects_rules_and_data(tmp_path: Path, path: str, code: str | None):
    assert adapter(tmp_path).validate_path(path) == code


def test_path_validation_is_used_by_contract(tmp_path: Path):
    result = validate_task(
        make_task(files_allowlist=["docs/DECISIONS.md"]), adapter=adapter(tmp_path)
    )
    assert not result.ok
    assert "protected_path" in {issue.code for issue in result.errors}


def test_allowed_commands_and_test_detection(tmp_path: Path):
    mes = adapter(tmp_path)
    assert "python -m pytest" in mes.allowed_command_prefixes()
    assert mes.is_test_command("python -m pytest -q tests/test_groups.py")
    assert not mes.is_test_command("python -m compileall app")


def test_requires_test_command_only_for_code(tmp_path: Path):
    mes = adapter(tmp_path)
    assert mes.requires_test_command(make_contract(files_allowlist=["app/services/groups.py"]))
    assert not mes.requires_test_command(
        make_contract(task_type="reporting", files_allowlist=["docs/summary.md"])
    )


def test_context_files_skips_protected_and_missing(tmp_path: Path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "sample.py").write_text("x = 1\n", encoding="utf-8")
    base = make_contract(files_allowlist=["app/sample.py"])
    contract = replace(
        base,
        files_allowlist=("app/sample.py", "docs/DECISIONS.md", "app/missing.py"),
    )
    context = adapter(tmp_path).context_files(contract)
    assert context["app/sample.py"].strip() == "x = 1"
    assert "docs/DECISIONS.md" not in context
    assert context["app/missing.py"].startswith("[файл отсутствует")


def test_context_files_truncates_and_skips_binary(tmp_path: Path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "big.py").write_text("a" * 50, encoding="utf-8")
    (tmp_path / "app" / "binary.py").write_bytes(b"\x00\x01\x02")
    contract = make_contract(
        files_allowlist=["app/big.py", "app/binary.py"],
        commands_allowlist=["python -m pytest -q tests/test_groups.py"],
    )
    context = adapter(tmp_path).context_files(contract, limit_chars=10)
    assert context["app/big.py"].startswith("a" * 10)
    assert "обрезан" in context["app/big.py"]
    assert context["app/binary.py"].startswith("[бинарный файл")


def test_readonly_context_reads_text_and_marks_missing_file(tmp_path: Path):
    """D-9: read-only контекст читает файл и честно помечает отсутствие."""
    root = tmp_path / "project"
    (root / "app").mkdir(parents=True)
    (root / "app" / "config.py").write_text("MODEL = 'x'\n", encoding="utf-8")
    contract = make_contract(
        adapter=adapter(root), read_files=["app/config.py", "app/missing.py"]
    )

    context = adapter(root).readonly_context_files(contract)

    assert context["app/config.py"].strip() == "MODEL = 'x'"
    assert "MODEL = 'x'" in context["app/config.py"]
    assert "отсутствует" in context["app/missing.py"]


def test_readonly_context_respects_limit(tmp_path: Path):
    root = tmp_path / "project"
    (root / "app").mkdir(parents=True)
    (root / "app" / "big.py").write_text("1234567890", encoding="utf-8")
    contract = make_contract(adapter=adapter(root), read_files=["app/big.py"])

    context = adapter(root).readonly_context_files(contract, limit_chars=5)

    assert context["app/big.py"].startswith("12345")
    assert "обрезан" in context["app/big.py"]


def test_readonly_context_skips_denied_paths(tmp_path: Path):
    """Read-only чтение не отдаёт секреты даже при прямом вызове адаптера."""
    root = tmp_path / "project"
    (root / "secrets").mkdir(parents=True)
    (root / "secrets" / "key.txt").write_text("секрет\n", encoding="utf-8")
    (root / "app").mkdir(parents=True)
    (root / "app" / "config.py").write_text("MODEL = 'x'\n", encoding="utf-8")
    contract = make_contract(
        adapter=adapter(root),
        read_files=["app/config.py"],
    )

    context = adapter(root).readonly_context_files(contract)

    assert "secrets/key.txt" not in context


def test_schema_checks_accept_sequential_migrations(tmp_path: Path):
    migrations = tmp_path / "app" / "infra" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "0001_base.sql").write_text("create table t(id integer);\n", encoding="utf-8")
    (migrations / "0002_next.sql").write_text("alter table t add column x;\n", encoding="utf-8")
    contract = db_contract(tmp_path, ["app/infra/migrations/0002_next.sql"])
    checks = {name: ok for name, ok, _ in adapter(tmp_path).schema_checks(tmp_path, contract)}
    assert checks == {"db_migrations_naming": True, "db_migrations_sequence": True}


def test_schema_checks_detect_broken_names_and_gaps(tmp_path: Path):
    migrations = tmp_path / "app" / "infra" / "migrations"
    migrations.mkdir(parents=True)
    (migrations / "0001_base.sql").write_text("-- ok\n", encoding="utf-8")
    (migrations / "0003_gap.sql").write_text("-- gap\n", encoding="utf-8")
    (migrations / "Bad Name.sql").write_text("-- bad\n", encoding="utf-8")
    contract = db_contract(tmp_path, ["app/infra/migrations/0003_gap.sql"])
    results = {
        name: (ok, detail)
        for name, ok, detail in adapter(tmp_path).schema_checks(tmp_path, contract)
    }
    assert results["db_migrations_naming"][0] is False
    assert "Bad Name.sql" in results["db_migrations_naming"][1]
    assert results["db_migrations_sequence"][0] is False
    assert "1, 3" in results["db_migrations_sequence"][1]


def test_schema_checks_are_skipped_without_database_change(tmp_path: Path):
    contract = make_contract(files_allowlist=["app/services/groups.py"])
    assert adapter(tmp_path).schema_checks(tmp_path, contract) == []

