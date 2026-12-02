"""Гигиена репозитория: секреты и данные не должны попадать под контроль версий.

Проверка согласована 2026-12-01 (MES-D229): `secrets.bin` в корне проекта
раньше не игнорировался. Тесты работают без сети и без реальных ключей:
значения секретов не читаются и в отчёты не попадают.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

SECRET_PATHS = (
    ".env",
    "secrets.bin",
    "data/mes.sqlite3",
    "data/secrets.bin",
    "backups_local/mes.mesbk",
    "server.key",
    "private.pem",
)
TRACKED_FORBIDDEN_SUFFIXES = (".key", ".pem", ".pfx", ".bin", ".mesbk")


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


def test_gitignore_mentions_secrets_bin():
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    assert "secrets.bin" in text
    assert ".env" in text
    assert "data/" in text


@pytest.mark.parametrize("path", SECRET_PATHS)
def test_secret_paths_are_ignored(path: str):
    completed = _git("check-ignore", "-q", "--no-index", path)
    assert completed.returncode == 0, f"путь {path} не покрыт .gitignore"


def test_no_secret_files_are_tracked():
    tracked = _git("ls-files").stdout.splitlines()
    forbidden = [
        name
        for name in tracked
        if name in (".env", "secrets.bin")
        or name.startswith(("data/", "data_test", "backups"))
        or name.endswith(TRACKED_FORBIDDEN_SUFFIXES)
    ]
    assert forbidden == [], f"под контролем версий оказались секреты или данные: {forbidden}"


def test_ignore_rules_are_documented_for_keys():
    text = (ROOT / ".gitignore").read_text(encoding="utf-8")
    for marker in ("*.key", "*.pem", "*.pfx", "credentials*"):
        assert marker in text, f"в .gitignore нет правила {marker}"
