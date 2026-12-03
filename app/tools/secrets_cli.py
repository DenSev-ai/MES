"""Безопасная локальная настройка секретов FR-10 (MES-D102, MES-D241).

Процедура выполняется только на целевом ПК оператором. Значение либо вводится
скрыто через `getpass`, либо берётся из буфера обмена (`--clipboard`): скрытый
ввод не выполняет вставку по Ctrl+V, поэтому копирование в буфер — надёжный
путь для длинных токенов. Значение не передаётся аргументом командной строки,
не выводится на экран, не пишется в журналы и отчёты. Хранилище —
`data/secrets.bin` (Windows DPAPI, MES-D102).

Примеры:
    python -m app.tools.secrets_cli status
    python -m app.tools.secrets_cli set smtp_password
    python -m app.tools.secrets_cli set telegram_bot_token --clipboard
    python -m app.tools.secrets_cli set telegram_chat_id --clipboard
    python -m app.tools.secrets_cli delete telegram_bot_token

`status` печатает только «задан/не задан» (и отметку о некорректном значении),
сами значения не раскрываются.
"""

from __future__ import annotations

import argparse
import getpass
import os
import sys
from pathlib import Path

from ..config import load_settings
from ..infra.secrets import SecretStore

ALLOWED = {
    "smtp_password": "пароль приложения Яндекс Почты (SMTP)",
    "telegram_bot_token": "токен Telegram-бота",
    "telegram_chat_id": "идентификатор получателя Telegram (chat_id)",
}


def _clipboard_text() -> str:
    """Текст из буфера обмена Windows без внешних зависимостей.

    Нужен потому, что скрытый ввод не выполняет вставку: в окне консоли
    `Ctrl+V` добавляет служебный символ 0x16. Оператор копирует значение
    (`Ctrl+C` в браузере или Блокноте), а команда берёт его из буфера —
    значение не отображается, не передаётся аргументом и не пишется в журнал.
    """
    if os.name != "nt":  # pragma: no cover - ветка только для Windows
        return ""
    import ctypes

    CF_UNICODETEXT = 13
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.GetClipboardData.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    if not user32.OpenClipboard(None):
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            return ""
        try:
            return ctypes.wstring_at(pointer)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()



def _store() -> SecretStore:
    settings = load_settings()
    return SecretStore(Path(settings.secrets_path))


def command_status() -> int:
    store = _store()
    print("Состояние секретов MES (значения не выводятся):")
    for name, title in ALLOWED.items():
        value = store.get(name)
        if not value:
            state = "не задан"
        elif _has_control_chars(value):
            # Секрет есть, но значение заведомо испорчено: обычно это след
            # Ctrl+V в скрытом вводе. Значение не печатается.
            state = "задан, но значение некорректно (служебные символы), введите заново"
        else:
            state = "задан"
        print(f"  {name} — {state} ({title})")
    return 0


def _has_control_chars(value: str) -> bool:
    """Служебные символы в значении: чаще всего Ctrl+V (0x16) вместо вставки."""
    return any(ord(symbol) < 32 or ord(symbol) == 127 for symbol in value)


def command_set(name: str, *, from_clipboard: bool = False) -> int:
    if name not in ALLOWED:
        print(f"Неизвестный параметр: {name}", file=sys.stderr)
        return 2
    second: str | None = None
    if from_clipboard:
        first = _clipboard_text()
        if not first.strip():
            print(
                "Буфер обмена пуст или недоступен: скопируйте значение"
                " (Ctrl+C в браузере или Блокноте), не очищайте буфер и повторите.",
                file=sys.stderr,
            )
            return 2
    else:
        first = getpass.getpass(f"Введите {ALLOWED[name]}: ")
    value = first.strip()
    if not value:
        print("Пустое значение не сохраняется.", file=sys.stderr)
        return 2
    if _has_control_chars(value):
        # Скрытый ввод (getpass) не выполняет вставку по Ctrl+V: в значение
        # попадает служебный символ 0x16, и секрет сохраняется испорченным.
        print(
            "Значение содержит служебный символ (обычно Ctrl+V = 0x16)."
            " Скрытый ввод не вставляет текст по Ctrl+V: используйте правую"
            " кнопку мыши, меню окна «Изменить → Вставить» или параметр"
            " --clipboard. Ничего не сохранено.",
            file=sys.stderr,
        )
        return 2
    if not from_clipboard:
        second = getpass.getpass("Повторите ввод: ")
    if second is not None and second.strip() != value:
        print("Значения не совпали, ничего не сохранено.", file=sys.stderr)
        return 2
    _store().set(name, value)
    source = "взято из буфера обмена" if from_clipboard else "введено скрыто"
    print(f"Секрет {name} сохранён в защищённом хранилище ({source}, символов: {len(value)}).")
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
    set_parser.add_argument(
        "--clipboard",
        action="store_true",
        help="взять значение из буфера обмена (скопируйте его заранее, Ctrl+C)",
    )
    delete_parser = sub.add_parser("delete", help="удалить секрет")
    delete_parser.add_argument("name", choices=sorted(ALLOWED))
    args = parser.parse_args(argv)
    if args.command == "status":
        return command_status()
    if args.command == "set":
        return command_set(args.name, from_clipboard=bool(args.clipboard))
    return command_delete(args.name)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
