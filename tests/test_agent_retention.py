"""Тесты очистки накопленных данных старше 15 дней."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from _tools.agent.retention import (
    CATEGORY_PATTERNS,
    cleanup,
    categories,
    parse_age,
)

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def make_old(path: Path, days: int = 20) -> Path:
    """Создаёт файл с давней датой изменения."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("данные\n", encoding="utf-8")
    moment = (NOW - timedelta(days=days)).timestamp()
    os.utime(path, (moment, moment))
    return path


def make_fresh(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("данные\n", encoding="utf-8")
    moment = (NOW - timedelta(days=1)).timestamp()
    os.utime(path, (moment, moment))
    return path


def test_parse_age_accepts_days():
    assert parse_age("15d") == 15
    assert parse_age("30") == 30
    assert parse_age("7 дней") == 7


@pytest.mark.parametrize("value", ["0d", "-5d", "много", ""])
def test_parse_age_rejects_bad_values(value: str):
    with pytest.raises(ValueError):
        parse_age(value)


def test_categories_cover_required_artifacts():
    assert set(categories()) == {"journal", "decision", "order", "return", "report", "metrics"}


def test_old_artifacts_are_deleted_and_fresh_kept(tmp_path: Path):
    runs = tmp_path / "runs"
    old_journal = make_old(runs / "task-a" / "journal.jsonl")
    old_decision = make_old(runs / "task-a" / "decision.json")
    old_order = make_old(runs / "task-a" / "order_v1.json")
    old_return = make_old(runs / "task-a" / "returns" / "return_1.json")
    old_report = make_old(runs / "task-a" / "report.md")
    old_metrics = make_old(runs / "task-a" / "metrics.json")
    fresh_journal = make_fresh(runs / "task-b" / "journal.jsonl")
    fresh_report = make_fresh(runs / "task-b" / "report.md")

    report = cleanup(runs, older_than_days=15, now=NOW)

    for path in (old_journal, old_decision, old_order, old_return, old_report, old_metrics):
        assert not path.exists(), path
    assert fresh_journal.exists()
    assert fresh_report.exists()
    assert report.deleted == {
        "journal": 1,
        "decision": 1,
        "order": 1,
        "return": 1,
        "report": 1,
        "metrics": 1,
    }
    assert report.removed_runs == ("task-a",)
    assert not (runs / "task-a").exists()


def test_run_directory_with_task_kept(tmp_path: Path):
    runs = tmp_path / "runs"
    run_dir = runs / "task-c"
    make_old(run_dir / "journal.jsonl")
    make_old(run_dir / "task.json")

    report = cleanup(runs, older_than_days=15, now=NOW)

    assert report.deleted == {"journal": 1}
    assert run_dir.is_dir()
    assert (run_dir / "task.json").exists()


def test_log_contains_only_categories_and_counts(tmp_path: Path):
    runs = tmp_path / "runs"
    make_old(runs / "task-d" / "journal.jsonl")
    make_old(runs / "task-d" / "decision.json")

    report = cleanup(runs, older_than_days=15, now=NOW)

    assert report.log_path is not None
    text = report.log_path.read_text(encoding="utf-8")
    assert "journal=1" in text
    assert "decision=1" in text
    assert "cutoff=" in text
    assert "данные" not in text
    assert "task-d" not in text


def test_dry_run_deletes_nothing(tmp_path: Path):
    runs = tmp_path / "runs"
    old_journal = make_old(runs / "task-e" / "journal.jsonl")
    old_decision = make_old(runs / "task-e" / "decision.json")

    report = cleanup(runs, older_than_days=15, now=NOW, dry_run=True)

    assert old_journal.exists()
    assert old_decision.exists()
    assert report.deleted == {"journal": 1, "decision": 1}
    assert report.dry_run is True
    assert not (runs / "retention.log").exists()


def test_inbox_and_rejected_are_not_touched(tmp_path: Path):
    runs = tmp_path / "runs"
    inbox_journal = make_old(runs / "inbox" / "journal.jsonl")
    rejected_journal = make_old(runs / "rejected" / "journal.jsonl")

    cleanup(runs, older_than_days=15, now=NOW)

    assert inbox_journal.exists()
    assert rejected_journal.exists()


def test_missing_runs_directory_gives_empty_report(tmp_path: Path):
    report = cleanup(tmp_path / "нет-каталога", older_than_days=15, now=NOW)

    assert report.empty
    assert report.deleted == {}
    assert "нет" in report.summary()


def test_summary_reports_cutoff(tmp_path: Path):
    runs = tmp_path / "runs"
    make_old(runs / "task-f" / "report.md")

    report = cleanup(runs, older_than_days=15, now=NOW)

    assert "Удалено" in report.summary()
    assert report.cutoff.startswith("2026-11-16")


def test_custom_retention_period(tmp_path: Path):
    runs = tmp_path / "runs"
    week_old = make_old(runs / "task-g" / "journal.jsonl", days=8)
    month_old = make_old(runs / "task-h" / "journal.jsonl", days=20)

    cleanup(runs, older_than_days=10, now=NOW)

    assert week_old.exists()
    assert not month_old.exists()


def test_patterns_cover_return_files():
    assert any("return_" in pattern for pattern in CATEGORY_PATTERNS["return"])
