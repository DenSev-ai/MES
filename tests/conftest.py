"""Общие фикстуры тестов MES."""

from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings  # noqa: E402
from app.infra.clock import FrozenClock  # noqa: E402
from app.infra.db import connect  # noqa: E402
from app.infra.logging import Journal  # noqa: E402
from app.infra.migrate import apply_migrations  # noqa: E402

FIXED_MOMENT = datetime(2026, 11, 22, 6, 0, tzinfo=timezone.utc)  # 09:00 MSK


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("MES_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MES_BACKUP_DIR", str(tmp_path / "backup"))
    monkeypatch.setenv("MES_BACKUP_PASSPHRASE", "test-passphrase")
    result = Settings(base_dir=ROOT)
    result.ensure_dirs()
    return result


@pytest.fixture
def settings_with_disk(settings: Settings) -> Settings:
    settings.backup_dir.mkdir(parents=True, exist_ok=True)
    return settings


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(FIXED_MOMENT)


@pytest.fixture
def conn(settings: Settings):
    connection = connect(settings.db_path)
    apply_migrations(connection, settings.migrations_dir)
    try:
        yield connection
    finally:
        connection.close()


@pytest.fixture
def journal(conn, settings: Settings, clock: FrozenClock) -> Journal:
    return Journal(conn, settings.logs_dir, clock)
