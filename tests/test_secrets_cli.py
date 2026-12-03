"""Локальная настройка секретов без чтения и вывода значений (MES-D102, MES-D242).

Проверяется, что `status` показывает только «задан/не задан», значение никогда
не печатается, ввод выполняется скрыто и не передаётся аргументом командной
строки, а несовпавший повторный ввод ничего не сохраняет. Реальные секреты
в тестах не используются: значения вымышленные и остаются в тестовом каталоге.
"""

from __future__ import annotations

import pytest

from app.infra.secrets import SecretStore
from app.tools import secrets_cli

TEST_SECRET = "test-secret-value-for-cli"


@pytest.fixture
def store(settings) -> SecretStore:
    return SecretStore(settings.secrets_path)


def _feed(monkeypatch, values: list[str]) -> None:
    """Подменяет скрытый ввод: значения не появляются в выводе."""
    queue = list(values)

    def fake_getpass(prompt: str = "") -> str:
        return queue.pop(0)

    monkeypatch.setattr(secrets_cli.getpass, "getpass", fake_getpass)


def test_status_reports_only_presence(store, capsys):
    store.set("smtp_password", TEST_SECRET)
    code = secrets_cli.command_status()
    output = capsys.readouterr().out
    assert code == 0
    assert "smtp_password — задан" in output
    assert "telegram_bot_token — не задан" in output
    assert "telegram_chat_id — не задан" in output
    assert TEST_SECRET not in output


def test_set_saves_value_without_printing_it(store, monkeypatch, capsys):
    _feed(monkeypatch, [TEST_SECRET, TEST_SECRET])
    code = secrets_cli.main(["set", "smtp_password"])
    output = capsys.readouterr().out
    assert code == 0
    assert TEST_SECRET not in output
    assert "smtp_password" in output
    assert store.get("smtp_password") == TEST_SECRET


def test_mismatched_input_is_not_saved(store, monkeypatch, capsys):
    _feed(monkeypatch, [TEST_SECRET, TEST_SECRET + "-другой"])
    code = secrets_cli.main(["set", "telegram_bot_token"])
    output = capsys.readouterr().out + capsys.readouterr().err
    assert code == 2
    assert TEST_SECRET not in output
    assert store.get("telegram_bot_token") is None


def test_empty_input_is_not_saved(store, monkeypatch):
    _feed(monkeypatch, ["   "])
    code = secrets_cli.main(["set", "telegram_chat_id"])
    assert code == 2
    assert store.get("telegram_chat_id") is None


def test_unknown_name_is_rejected(monkeypatch, capsys):
    with pytest.raises(SystemExit):
        secrets_cli.main(["set", "smtp_port"])
    assert secrets_cli.command_set("smtp_port") == 2
    output = capsys.readouterr().err
    assert "Неизвестный параметр" in output


def test_delete_removes_only_named_secret(store, capsys):
    store.set("smtp_password", TEST_SECRET)
    store.set("telegram_bot_token", TEST_SECRET)
    assert secrets_cli.main(["delete", "smtp_password"]) == 0
    output = capsys.readouterr().out
    assert TEST_SECRET not in output
    assert store.get("smtp_password") is None
    assert store.get("telegram_bot_token") == TEST_SECRET


def test_status_does_not_read_values_from_environment(monkeypatch, store, capsys):
    monkeypatch.setenv("MES_SMTP_PASSWORD", TEST_SECRET)
    secrets_cli.command_status()
    output = capsys.readouterr().out
    assert TEST_SECRET not in output
    assert "не задан" in output
