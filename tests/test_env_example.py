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
ACTIVE_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\s*=\s*\S+")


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


def test_env_example_contains_only_template_values():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    assert lines, "шаблон окружения пуст"
    # Ни одного активного присваивания: значения задаются локально в .env.
    active = [line for line in lines if ACTIVE_ASSIGNMENT.match(line)]
    assert active == [], f"в шаблоне есть активные значения: {active}"
    # Ни адресов, ни секретов: только имена параметров и пояснения.
    assert "@" not in text
    assert "smtp_password" in text and "telegram_bot_token" in text
    assert "telegram_chat_id" in text


def test_secrets_are_documented_as_secret_store_only():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    assert "secrets_cli" in text
    assert "DPAPI" in text or "MES-D102" in text
