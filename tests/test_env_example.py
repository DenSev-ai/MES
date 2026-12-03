"""Правила шаблона окружения: `.env.example` в Git, секретные env-файлы — нет.

Согласовано 2026-12-03 (MES-D242): разрешена точечная правка `.gitignore`,
чтобы несекретный шаблон версионировался. Реальный `.env` и любые другие
файлы окружения с значениями остаются исключёнными. Тесты работают без сети
и не читают реальные секреты.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

IGNORED_ENV_FILES = (".env", ".env.local", ".env.production", ".env.test")
# Активная (не закомментированная) строка с присваиванием значения.
ACTIVE_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*=\s*\S*")
# Разрешённые активные параметры шаблона: только несекретные значения по
# умолчанию, совпадающие с app/config.py. Список закрытый: любой другой
# активный параметр — ошибка, а не «просто значение».
ALLOWED_ACTIVE = {
    "MES_PORT": "8765",
    "MES_AI_MODEL": "deepseek/deepseek-v4.1-flash-1017",
    "MES_AI_BASE_URL": "https://openrouter.ai/api/v1",
    "MES_AI_MONTHLY_LIMIT_USD": "3.0",
}
FORBIDDEN_ACTIVE_KEYS = (
    "OPENROUTER_API_KEY",
    "MES_BACKUP_PASSPHRASE",
    "MES_SMTP_PASSWORD",
    "SMTP_PASSWORD",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)


def _active_assignments(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        key, _, value = stripped.partition("=")
        result[key.strip()] = value.strip()
    return result



def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


@pytest.fixture(scope="module", autouse=True)
def require_git() -> None:
    completed = _git("rev-parse", "--is-inside-work-tree")
    if completed.returncode != 0 or completed.stdout.strip() != "true":
        pytest.skip("проверка требует git-репозиторий")


def test_env_example_is_not_ignored():
    # `git check-ignore -q`: 0 — путь игнорируется, 1 — не игнорируется.
    assert _git("check-ignore", "-q", ".env.example").returncode == 1
    # Git не отказывается добавлять файл: исключение работает (MES-D242).
    dry_run = _git("add", "--dry-run", ".env.example")
    assert dry_run.returncode == 0
    assert "ignored" not in (dry_run.stdout + dry_run.stderr).lower()


@pytest.mark.parametrize("name", IGNORED_ENV_FILES)
def test_secret_env_files_stay_ignored(name: str):
    assert _git("check-ignore", "-q", "--no-index", name).returncode == 0


def test_env_example_is_tracked():
    tracked = _git("ls-files", ".env.example").stdout.strip()
    assert tracked.splitlines() == [".env.example"]


def test_env_example_is_copy_ready_without_secrets():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    active = _active_assignments(text)
    # Готовый к копированию в .env шаблон: только несекретные умолчания.
    assert active == ALLOWED_ACTIVE
    # Ни адресов, ни секретов: только имена параметров и безопасные значения.
    assert "@" not in text
    for key in FORBIDDEN_ACTIVE_KEYS:
        assert key not in active, f"секретный параметр {key} не должен быть активным"
    # Инструкция копирования присутствует и не требует ручной правки.
    assert "Copy-Item .env.example .env" in text


def test_env_example_names_required_secrets():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for name in ("smtp_password", "telegram_bot_token", "telegram_chat_id"):
        assert name in text
    assert "secrets_cli" in text
    assert "MES-D102" in text
    for line in text.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            assert ACTIVE_ASSIGNMENT.match(stripped), f"недопустимая строка шаблона: {stripped}"

