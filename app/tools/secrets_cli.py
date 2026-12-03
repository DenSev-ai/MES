"""Безопасная локальная настройка секретов FR-10 (MES-D102, MES-D241).

Процедура выполняется только на целевом ПК оператором. Значение вводится
локально через `getpass`, не передаётся аргументом командной строки, не
выводится на экран, не пишется в журналы и отчёты. Хранилище — `data/secrets.bin`
(Windows DPAPI, MES-D102).

Примеры:
    python -m app.tools.secrets_cli status
    python -m app.tools.secrets_cli set smtp_password
    python -m app.tools.secrets_cli set telegram_bot_token
    python -m app.tools.secrets_cli set telegram_chat_id
    python -m app.tools.secrets_cli delete telegram_bot_token

`status` печатает только «задан/не задан», значения не раскрываются.
"""

from __future__ import annotations

import argparse
import getpass
import sys
from pathlib import Path

from ..config import load_settings
from ..infra.secrets import SecretStore

ALLOWED = {
    "smtp_password": "пароль приложения Яндекс Почты (SMTP)",
    "telegram_bot_token": "токен Telegram-бота",
    "telegram_chat_id": "идентификатор получателя Telegram (chat_id)",
}


def _store() -> SecretStore:
    settings = load_settings()
    return SecretStore(Path(settings.secrets_path))


def command_status() -> int:
    store = _store()
    print("Состояние секретов MES (значения не выводятся):")
    for name, title in ALLOWED.items():
        state = "задан" if store.get(name) else "не задан"
        print(f"  {name} — {state} ({title})")
    return 0


def command_set(name: str) -> int:
    if name not in ALLOWED:
        print(f"Неизвестный параметр: {name}", file=sys.stderr)
        return 2
    first = getpass.getpass(f"Введите {ALLOWED[name]}: ")
    if not first.strip():
        print("Пустое значение не сохраняется.", file=sys.stderr)
        return 2
    second = getpass.getpass("Повторите ввод: ")
    if first != second:
        print("Значения не совпали, ничего не сохранено.", file=sys.stderr)
        return 2
    _store().set(name, first.strip())
    print(f"Секрет {name} сохранён в защищённом хранилище.")
    return 0


def command_delete(name: str) -> int:
    if name not in ALLOWED:
        print(f"Неизвестный параметр: {name}", file=sys.stderr)
        return 2
    _store().delete(name)
    print(f"Секрет {name} удалён.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Локальная настройка секретов MES без раскрытия значений"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="показать, какие секреты заданы")
    set_parser = sub.add_parser("set", help="ввести секрет локально")
    set_parser.add_argument("name", choices=sorted(ALLOWED))
    delete_parser = sub.add_parser("delete", help="удалить секрет")
    delete_parser.add_argument("name", choices=sorted(ALLOWED))
    args = parser.parse_args(argv)
    if args.command == "status":
        return command_status()
    if args.command == "set":
        return command_set(args.name)
    return command_delete(args.name)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
