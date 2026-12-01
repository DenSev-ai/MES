"""Тесты исполнителя: нормализация возврата (MES-D235, дефект D-8)."""

from __future__ import annotations

import json

from _tools.agent.executor import as_text_list, make_return_report


def test_return_report_string_becomes_single_item():
    """Строка возврата — один элемент, а не список символов (D-8)."""
    report = make_return_report(
        "agent-return-strings",
        completed="прочитал файл",
        blocked_by="нужен module.py",
        options="добавить read_files",
    )

    assert report["completed"] == ["прочитал файл"]
    assert report["blocked_by"] == ["нужен module.py"]
    assert report["options"] == ["добавить read_files"]
    # Разбиения кириллицы на символы нет.
    assert "прочитал файл"[0] not in report["completed"]


def test_return_report_list_is_kept_without_splitting():
    """Список строк сохраняется как есть, порядок не меняется."""
    report = make_return_report(
        "agent-return-list",
        completed=["прочитал файл", "сверил наряд"],
        blocked_by=["нет модуля конфигурации"],
        options=["добавить read_files", "остановить задачу"],
    )

    assert report["completed"] == ["прочитал файл", "сверил наряд"]
    assert report["blocked_by"] == ["нет модуля конфигурации"]
    assert report["options"] == ["добавить read_files", "остановить задачу"]


def test_return_report_empty_values_are_empty_lists():
    """Пустое значение даёт пустой список, а не строку и не ошибку."""
    report = make_return_report(
        "agent-return-empty", completed="", blocked_by=None, options=[]
    )

    assert report["completed"] == []
    assert report["blocked_by"] == []
    assert report["options"] == []
    assert report["reason_code"] == ""


def test_return_report_survives_json_roundtrip():
    """Повторная сериализация и чтение JSON не меняют строки возврата."""
    report = make_return_report(
        "agent-return-json",
        reason_code="missing_context",
        completed="прочитал наряд",
        blocked_by=["missing_context: _tools/agent/config.py"],
        needed_decision="добавить read_files",
    )

    restored = json.loads(json.dumps(report, ensure_ascii=False))

    assert restored == report
    assert restored["completed"] == ["прочитал наряд"]
    assert restored["blocked_by"] == ["missing_context: _tools/agent/config.py"]


def test_as_text_list_accepts_scalar_and_ignores_empty_items():
    """Посторонние скаляры превращаются в строку, пустые элементы отбрасываются."""
    assert as_text_list(7) == ["7"]
    assert as_text_list(["a", "", "  "]) == ["a"]
    assert as_text_list(None) == []
